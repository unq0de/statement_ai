import logging
import math

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import F, Q
from django.http import FileResponse, Http404
from django.urls import reverse
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from ..audit import record_audit_event
from ..models import (
    BankStatement,
    MonthlyUploadCount,
    Transaction,
)
from ..serializers import (
    BankStatementListSerializer,
    BankStatementSerializer,
    TransactionSerializer,
)
from ..signals import delete_stored_file
from ..tasks import (
    process_statement_task,
)
from ..usage import get_current_month_window

logger = logging.getLogger(__name__)

MAX_UPLOAD_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_ID = 2**63 - 1


def _query_value(request, name):
    """A query parameter that is safe to pass to PostgreSQL."""
    value = request.query_params.get(name)
    if value and '\0' in value:
        raise ValidationError({name: ['Null characters are not allowed.']})
    return value


def _query_id(request, name):
    value = _query_value(request, name)
    if not value:
        return None
    if not value.isascii() or not value.isdigit() or int(value[:20]) > MAX_ID:
        raise ValidationError({name: ['A valid ID is required.']})
    return int(value)


def _is_valid_pdf_file(file_obj):
    if file_obj is None:
        return False

    # Judge by content. Clients choose the filename and may leave it empty.
    sample = file_obj.read(4096)
    file_obj.seek(0)
    if not sample:
        return False

    if sample.startswith(b'%PDF'):
        return True

    file_name = (file_obj.name or '').lower()
    return file_name.endswith('.pdf') and b'%PDF' in sample[:2048]


class StatementListView(generics.ListAPIView):

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = BankStatementListSerializer

    def get_queryset(self):
        queryset = BankStatement.objects.filter(user=self.request.user)

        processed_value = self.request.query_params.get('processed')
        if processed_value is not None:
            queryset = queryset.filter(is_processed=processed_value.lower() in {'1', 'true', 'yes', 'on'})

        ordering = self.request.query_params.get('ordering', '-uploaded_at')
        if ordering not in {'uploaded_at', '-uploaded_at'}:
            ordering = '-uploaded_at'
        # The ID makes the order, and with it the paging, unambiguous.
        return queryset.order_by(ordering, '-id')


class StatementDetailView(generics.RetrieveDestroyAPIView):

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = BankStatementSerializer

    def get_queryset(self):
        return BankStatement.objects.filter(user=self.request.user)

    def perform_destroy(self, instance):
        record_audit_event(
            'statement.deleted',
            request=self.request,
            actor=self.request.user,
            target_type='statement',
            target_id=instance.pk,
        )
        instance.delete()

    def delete(self, request, *args, **kwargs):
        super().delete(request, *args, **kwargs)
        return Response(
            {
                "message": "Bank statement and all related transactions were deleted successfully."
            },
            status=status.HTTP_200_OK,
        )


class StatementUploadView(generics.CreateAPIView):

    permission_classes = [permissions.IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser)

    def post(self, request, *args, **kwargs):

        file_obj = request.FILES.get("file") or request.FILES.get("document")
        if not file_obj:

            return Response(
                {"error": "No file uploaded (field 'file' is required)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        content_type = (file_obj.content_type or '').split(';', 1)[0].strip().lower()
        if content_type not in {"application/pdf", "application/octet-stream", "binary/octet-stream"}:
            return Response(
                {"error": "Only PDF files are allowed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not _is_valid_pdf_file(file_obj):
            return Response(
                {"error": "Uploaded file is not a valid PDF."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if file_obj.size > MAX_UPLOAD_SIZE_BYTES:
            return Response(
                {"error": "File too large (max. 10 MB)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        statement = BankStatement(user=request.user, file=file_obj)
        try:
            with transaction.atomic():
                # The row lock makes parallel uploads of one user count correctly.
                User.objects.select_for_update().get(pk=request.user.pk)
                month_start, next_month = get_current_month_window()
                usage, _ = MonthlyUploadCount.objects.get_or_create(
                    user=request.user, month=month_start.date()
                )
                limit = settings.GEMINI_MONTHLY_LIMIT_PER_USER
                if limit and usage.count >= limit:
                    return self._limit_reached(request, limit, usage.count, next_month)

                usage.count += 1
                usage.save(update_fields=['count'])
                statement.save()
                record_audit_event(
                    'statement.upload.accepted',
                    request=request,
                    actor=request.user,
                    target_type='statement',
                    target_id=statement.pk,
                    details={'file_size_bytes': file_obj.size},
                )
        except Exception:
            logger.exception('Could not store statement for processing.')
            if statement.file and statement.file._committed:
                delete_stored_file(statement.file.storage, statement.file.name)
            return Response(
                {'error': 'The file could not be stored for processing.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # Only after the commit, so the worker is sure to find the statement.
        try:
            process_statement_task.delay(statement.pk)
        except Exception:
            logger.exception('Could not queue statement for processing.')
            statement.processing_status = 'failed'
            statement.processing_error = 'Processing could not be queued.'
            statement.save(update_fields=['processing_status', 'processing_error'])
            MonthlyUploadCount.objects.filter(pk=usage.pk).update(count=F('count') - 1)
            record_audit_event(
                'statement.processing.enqueue_failed',
                request=request,
                actor=request.user,
                target_type='statement',
                target_id=statement.pk,
                outcome='failure',
            )
            return Response(
                {
                    'error': statement.processing_error,
                    'statement_id': statement.pk,
                    'processing_status': statement.processing_status,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(
            {
                'message': 'Bank statement accepted for processing.',
                'statement_id': statement.pk,
                'processing_status': statement.processing_status,
                'status_url': reverse(
                    'statement_processing_status',
                    kwargs={'pk': statement.pk},
                ),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @staticmethod
    def _limit_reached(request, limit, used, next_month):
        record_audit_event(
            'statement.upload.limit_reached',
            request=request,
            actor=request.user,
            outcome='failure',
            details={'limit': limit, 'used': used},
        )
        retry_after = max(1, math.ceil((next_month - timezone.localtime()).total_seconds()))
        return Response(
            {
                'error': 'Monthly statement processing limit reached.',
                'limit': limit,
                'used': used,
            },
            status=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={'Retry-After': str(retry_after)},
        )


class StatementProcessingStatusView(generics.GenericAPIView):
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return BankStatement.objects.filter(user=self.request.user)

    def get(self, request, *args, **kwargs):
        statement = self.get_object()
        return Response(
            {
                'statement_id': statement.pk,
                'processing_status': statement.processing_status,
                'is_processed': statement.is_processed,
                'skipped_transactions': statement.skipped_transactions,
                'error': statement.processing_error or None,
                'ai_evaluation': statement.ai_evaluation,
            },
            status=status.HTTP_200_OK,
        )


class TransactionListView(generics.ListAPIView):

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TransactionSerializer

    def get_queryset(self):
        queryset = Transaction.objects.filter(statement__user=self.request.user)

        statement_id = _query_id(self.request, 'statement_id')
        if statement_id is not None:
            queryset = queryset.filter(statement_id=statement_id)

        category = _query_value(self.request, 'category')
        if category:
            queryset = queryset.filter(category__iexact=category)

        search = _query_value(self.request, 'q')
        if search:
            queryset = queryset.filter(
                Q(description__icontains=search) |
                Q(payee_payer__icontains=search) |
                Q(category__icontains=search)
            )

        ordering = self.request.query_params.get('ordering', '-date')
        if ordering not in {'date', '-date', 'amount', '-amount'}:
            ordering = '-date'
        return queryset.order_by(ordering, '-id')


class TransactionDetailView(generics.RetrieveAPIView):

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TransactionSerializer

    def get_queryset(self):
        return Transaction.objects.filter(statement__user=self.request.user)


class AnalyticsView(generics.GenericAPIView):

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, *args, **kwargs):

        statements = BankStatement.objects.filter(
            user=request.user, is_processed=True
        )
        evaluations = [
            {"id": s.id, "evaluation": s.ai_evaluation}
            for s in statements
            if s.ai_evaluation
        ]
        return Response({"evaluations": evaluations}, status=status.HTTP_200_OK)


class StatementBulkDeleteView(generics.GenericAPIView):

    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, *args, **kwargs):

        # Files are removed by a post_delete signal, transactions by cascade.
        _, per_model = BankStatement.objects.filter(user=request.user).delete()
        count = per_model.get(BankStatement._meta.label, 0)

        record_audit_event(
            'statement.bulk_deleted',
            request=request,
            actor=request.user,
            target_type='statement_collection',
            details={'count': count},
        )

        return Response(
            {
                'message': (
                    f'{count} bank statement(s) and all related transactions '
                    'were deleted successfully.'
                )
            },
            status=status.HTTP_200_OK,
        )


class StatementFileDownloadView(APIView):
    """
    Serves the original uploaded PDF only to its owner. Media files must
    never be exposed via a public webserver/static route in production;
    this authenticated endpoint is the only supported way to retrieve them.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk, *args, **kwargs):

        statement = BankStatement.objects.filter(pk=pk, user=request.user).first()
        if statement is None or not statement.file:
            raise Http404
        try:
            stored_file = statement.file.open('rb')
        except FileNotFoundError:
            logger.error('The file of statement %s is missing.', statement.pk)
            raise Http404 from None

        record_audit_event(
            'statement.file_downloaded',
            request=request,
            actor=request.user,
            target_type='statement',
            target_id=statement.pk,
        )

        return FileResponse(
            stored_file,
            as_attachment=True,
            filename=f'statement-{statement.pk}.pdf',
            content_type="application/pdf",
        )
