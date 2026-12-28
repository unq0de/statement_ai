import logging
import math
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F, Prefetch
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.exceptions import APIException
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from ..audit import record_audit_event
from ..models import Account, BankStatement, DeletedStatement, Transaction
from ..query_params import query_bool, query_datetime, query_id
from ..serializers import (
    BankStatementListSerializer,
    BankStatementSerializer,
    BankStatementUpdateSerializer,
)
from ..signals import delete_stored_file
from ..tasks import (
    process_statement_task,
)
from ..transfers import delete_statements, recalculate_transfers
from ..usage import (
    MonthlyLimitReached,
    count_statement,
    file_sha256,
    get_current_month_window,
    get_monthly_usage,
    lock_user,
    release_statement,
)

logger = logging.getLogger(__name__)

MAX_UPLOAD_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
SYNC_OVERLAP = timedelta(minutes=1)
MAX_RETRIES = 3  # Per statement, requested by the user.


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


class UpdatedSinceTooOld(APIException):
    """Deletions from that time are forgotten, so the answer would be incomplete."""

    status_code = status.HTTP_400_BAD_REQUEST
    default_detail = 'updated_since is too old. Load all statements again.'
    default_code = 'updated_since_too_old'


def _queue_statement(request, statement, message):
    """Call after the commit, so the worker is sure to find the statement."""
    try:
        process_statement_task.delay(statement.pk)
    except Exception:
        logger.exception('Could not queue statement for processing.')
        statement.processing_status = 'failed'
        statement.processing_error = 'Processing could not be queued.'
        statement.error_code = 'internal_error'
        statement.save(update_fields=['processing_status', 'processing_error', 'error_code'])
        release_statement(statement.pk)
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
                'code': 'queue_failed',
                'statement_id': statement.pk,
                'processing_status': statement.processing_status,
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    return Response(
        {
            'message': message,
            'statement_id': statement.pk,
            'processing_status': statement.processing_status,
            'status_url': reverse('statement_processing_status', kwargs={'pk': statement.pk}),
        },
        status=status.HTTP_202_ACCEPTED,
    )


def _limit_reached_response(request, error):
    record_audit_event(
        'statement.upload.limit_reached',
        request=request,
        actor=request.user,
        outcome='failure',
        details={'limit': error.limit, 'used': error.used},
    )
    next_month = get_current_month_window()[1]
    retry_after = max(1, math.ceil((next_month - timezone.localtime()).total_seconds()))
    return Response(
        {
            'error': 'Monthly statement processing limit reached.',
            'code': 'monthly_limit_reached',
            'limit': error.limit,
            'used': error.used,
        },
        status=status.HTTP_429_TOO_MANY_REQUESTS,
        headers={'Retry-After': str(retry_after)},
    )


class StatementListView(generics.ListAPIView):

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = BankStatementListSerializer

    def get_queryset(self):
        queryset = BankStatement.objects.filter(user=self.request.user)

        processed = query_bool(self.request, 'processed')
        if processed is not None:
            queryset = queryset.filter(is_processed=processed)

        account_id = query_id(self.request, 'account_id')
        if account_id is not None:
            queryset = queryset.filter(account_id=account_id)

        updated_since = self.updated_since()
        if updated_since is not None:
            queryset = queryset.filter(updated_at__gte=updated_since)

        ordering = self.request.query_params.get('ordering', '-uploaded_at')
        if ordering not in {'uploaded_at', '-uploaded_at'}:
            ordering = '-uploaded_at'
        # The ID makes the order, and with it the paging, unambiguous.
        return queryset.order_by(ordering, '-id')


    def updated_since(self):
        value = query_datetime(self.request, 'updated_since')
        oldest = timezone.now() - timedelta(days=settings.DELETED_STATEMENT_RETENTION_DAYS)
        if value is not None and value < oldest:
            raise UpdatedSinceTooOld
        return value

    def list(self, request, *args, **kwargs):
        # Determined before the query. The overlap covers changes that were made
        # earlier but are not committed yet.
        synced_at = timezone.now() - SYNC_OVERLAP
        response = super().list(request, *args, **kwargs)
        response.data['synced_at'] = synced_at
        updated_since = self.updated_since()
        if updated_since is not None:
            response.data['deleted_ids'] = list(
                DeletedStatement.objects.filter(user=request.user, deleted_at__gte=updated_since)
                .order_by('statement_id')
                .values_list('statement_id', flat=True)
            )
        return response


class StatementDetailView(generics.RetrieveDestroyAPIView):

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = BankStatementSerializer

    def get_queryset(self):
        return BankStatement.objects.filter(user=self.request.user).prefetch_related(
            Prefetch('transactions', queryset=Transaction.objects.for_api())
        )

    def patch(self, request, *args, **kwargs):
        serializer = BankStatementUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        account_id = serializer.validated_data['account_id']
        with transaction.atomic():
            lock_user(request.user)
            statement = get_object_or_404(
                BankStatement.objects.filter(user=request.user), pk=self.kwargs['pk']
            )
            if account_id is not None:
                get_object_or_404(Account.objects.filter(user=request.user), pk=account_id)
            BankStatement.objects.filter(pk=statement.pk).update(
                account_id=account_id, account_edited=True
            )
            recalculate_transfers(request.user.pk)
            record_audit_event(
                'statement.account_changed',
                request=request,
                actor=request.user,
                target_type='statement',
                target_id=statement.pk,
            )
        return Response(self.get_serializer(self.get_queryset().get(pk=statement.pk)).data)

    def perform_destroy(self, instance):
        record_audit_event(
            'statement.deleted',
            request=self.request,
            actor=self.request.user,
            target_type='statement',
            target_id=instance.pk,
        )
        delete_statements(self.request.user.pk, BankStatement.objects.filter(pk=instance.pk))

    def delete(self, request, *args, **kwargs):
        with transaction.atomic():
            lock_user(request.user)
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
                {'error': "No file uploaded (field 'file' is required).", 'code': 'no_file'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        content_type = (file_obj.content_type or '').split(';', 1)[0].strip().lower()
        if content_type not in {"application/pdf", "application/octet-stream", "binary/octet-stream"}:
            return Response(
                {'error': "Only PDF files are allowed.", 'code': 'unsupported_file_type'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not _is_valid_pdf_file(file_obj):
            return Response(
                {'error': "Uploaded file is not a valid PDF.", 'code': 'invalid_pdf'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if file_obj.size > MAX_UPLOAD_SIZE_BYTES:
            return Response(
                {'error': "File too large (max. 10 MB).", 'code': 'file_too_large'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        digest = file_sha256(file_obj)
        statement = BankStatement(
            user=request.user, file=file_obj, file_sha256=digest, queued_at=timezone.now()
        )
        try:
            with transaction.atomic():
                # Parallel uploads of one user wait here, so they are counted
                # correctly and the second copy of a file finds the first one.
                lock_user(request.user)
                duplicate = BankStatement.objects.filter(
                    user=request.user, file_sha256=digest
                ).first()
                if duplicate is not None:
                    return Response(
                        {
                            'error': 'This file has already been uploaded.',
                            'code': 'duplicate_statement',
                            'statement_id': duplicate.pk,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                count_statement(statement)
                statement.save()
                record_audit_event(
                    'statement.upload.accepted',
                    request=request,
                    actor=request.user,
                    target_type='statement',
                    target_id=statement.pk,
                    details={'file_size_bytes': file_obj.size},
                )
        except MonthlyLimitReached as error:
            return _limit_reached_response(request, error)
        except Exception:
            logger.exception('Could not store statement for processing.')
            if statement.file and statement.file._committed:
                delete_stored_file(statement.file.storage, statement.file.name)
            return Response(
                {'error': 'The file could not be stored for processing.', 'code': 'storage_failed'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return _queue_statement(request, statement, 'Bank statement accepted for processing.')


class StatementRetryView(generics.GenericAPIView):
    """Process a failed statement again without a new upload."""

    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return BankStatement.objects.filter(user=self.request.user)

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                lock_user(request.user)
                statement = get_object_or_404(
                    self.get_queryset().select_for_update(), pk=self.kwargs['pk']
                )
                if statement.processing_status != 'failed':
                    return Response(
                        {
                            'error': 'Only failed statements can be processed again.',
                            'code': 'statement_not_failed',
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                if statement.retry_count >= MAX_RETRIES:
                    return Response(
                        {
                            'error': f'A statement can be processed again at most {MAX_RETRIES} times.',
                            'code': 'retry_limit_reached',
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                if statement.counted_month is None:
                    count_statement(statement)
                statement.retry_count += 1
                statement.processing_status = 'pending'
                statement.processing_error = ''
                statement.error_code = None
                statement.queued_at = timezone.now()
                statement.processing_started_at = None
                statement.save()
                record_audit_event(
                    'statement.retry.accepted',
                    request=request,
                    actor=request.user,
                    target_type='statement',
                    target_id=statement.pk,
                    details={'retry_count': statement.retry_count},
                )
        except MonthlyLimitReached as error:
            return _limit_reached_response(request, error)

        response = _queue_statement(request, statement, 'The statement is processed again.')
        if response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            # Not the user's fault, so it does not use up a retry.
            BankStatement.objects.filter(pk=statement.pk).update(retry_count=F('retry_count') - 1)
        return response


class UsageView(APIView):
    """How much of the monthly processing limit is used."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, *args, **kwargs):
        return Response(get_monthly_usage(request.user))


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
                'error_code': statement.error_code,
                'ai_evaluation': statement.ai_evaluation,
            },
            status=status.HTTP_200_OK,
        )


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
        with transaction.atomic():
            lock_user(request.user)
            count = delete_statements(request.user.pk, BankStatement.objects.filter(user=request.user))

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
