import logging

from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.db import IntegrityError, transaction
from django.db.models import F, Prefetch
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings as jwt_api_settings
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from ..audit import record_audit_event
from ..models import (
    Account,
    APIUsageRecord,
    AuditEvent,
    BankStatement,
    CategoryRule,
    DeletedStatement,
    GeminiUsageRecord,
    OwnName,
    Transaction,
    UserSecuritySettings,
    UserSession,
)
from ..serializers import (
    AccountDeleteSerializer,
    BankStatementSerializer,
    LogoutSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PasswordRevokingTokenRefreshSerializer,
    RateLimitedTokenObtainPairSerializer,
    RegistrationConfirmSerializer,
    UserRegistrationSerializer,
    UserSessionSerializer,
)
from ..sessions import SESSION_CLAIM, SessionRefreshToken, end_all_sessions
from ..tasks import (
    send_password_reset_email_task,
    send_registration_confirmation_email_task,
)
from ..throttles import FailedLoginThrottle, enforce_email_limit
from ..tokens import email_confirmation_token_generator
from ..two_factor import (
    get_security_settings,
    requires_second_factor,
    verify_second_factor,
)
from ..usage import lock_user

logger = logging.getLogger(__name__)


def _queue_email(task, argument):
    """Queue a mail task without revealing problems (or accounts) to the client."""
    try:
        task.delay(argument)
    except Exception:
        logger.exception('Could not queue %s.', task.name)


class RegisterView(generics.CreateAPIView):

    queryset = User.objects.all()
    permission_classes = [permissions.AllowAny]
    serializer_class = UserRegistrationSerializer

    def perform_create(self, serializer):
        enforce_email_limit(
            self.request, 'registration_confirmation_email', serializer.validated_data['email']
        )
        user = serializer.save()
        _queue_email(send_registration_confirmation_email_task, [user.pk])


class RegistrationConfirmationRequestView(generics.GenericAPIView):
    permission_classes = [permissions.AllowAny]
    serializer_class = PasswordResetRequestSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email']
        enforce_email_limit(request, 'registration_confirmation_email', email)
        # Someone else may have registered the same address first. Serve the
        # newest registrations instead of none, so they cannot block the owner.
        user_ids = list(
            User.objects.filter(
                email__iexact=email,
                is_active=False,
                security_settings__email_confirmation_pending=True,
            ).order_by('-pk').values_list('pk', flat=True)[:3]
        )
        _queue_email(send_registration_confirmation_email_task, user_ids)

        record_audit_event(
            'auth.registration_confirmation.requested',
            request=request,
            target_type='user' if user_ids else '',
            target_id=user_ids[0] if user_ids else '',
            details={'account_match': bool(user_ids)},
        )

        return Response(
            {'message': 'If an unconfirmed account uses that email, a confirmation email has been sent.'},
            status=status.HTTP_200_OK,
        )


class RegistrationConfirmView(generics.GenericAPIView):
    permission_classes = [permissions.AllowAny]
    serializer_class = RegistrationConfirmSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except ValidationError:
            record_audit_event(
                'auth.registration_confirmation.failed',
                request=request,
                outcome='failure',
            )
            raise
        validated_data = serializer.validated_data

        with transaction.atomic():
            user = User.objects.select_for_update().filter(pk=validated_data['user'].pk).first()
            confirmed = (
                user is not None
                and not user.is_active
                and email_confirmation_token_generator.check_token(user, validated_data['token'])
                and self._activate(user)
            )
            if not confirmed:
                record_audit_event(
                    'auth.registration_confirmation.failed',
                    request=request,
                    actor=user,
                    target_type='user',
                    target_id=validated_data['user'].pk,
                    outcome='failure',
                )
                return Response(
                    {'error': 'This email confirmation link is invalid or expired.', 'code': 'invalid_link'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            record_audit_event(
                'auth.registration.confirmed',
                request=request,
                actor=user,
                target_type='user',
                target_id=user.pk,
            )

        return Response(
            {'message': 'Your email address has been confirmed. You can now log in.'},
            status=status.HTTP_200_OK,
        )

    @staticmethod
    def _activate(user):
        """False if another active account already owns the address.

        A signal ends the confirmation phase when the user becomes active.
        """
        user.is_active = True
        try:
            with transaction.atomic():
                user.save(update_fields=['is_active'])
        except IntegrityError:
            return False
        return True


class LoginView(TokenObtainPairView):

    serializer_class = RateLimitedTokenObtainPairSerializer
    throttle_classes = [FailedLoginThrottle]


class PasswordRevokingTokenRefreshView(TokenRefreshView):

    serializer_class = PasswordRevokingTokenRefreshSerializer


class LogoutView(generics.GenericAPIView):
    """End one session (`refresh`) or every session of the account (`all`)."""

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = LogoutSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if serializer.validated_data['all']:
            get_security_settings(request.user)
            UserSecuritySettings.objects.filter(user=request.user).update(
                auth_version=F('auth_version') + 1
            )
            end_all_sessions(request.user)
        else:
            try:
                refresh = SessionRefreshToken(serializer.validated_data['refresh'])
            except TokenError:
                refresh = None
            claim = jwt_api_settings.USER_ID_CLAIM
            if refresh is None or str(refresh.get(claim)) != str(request.user.pk):
                return Response(
                    {'error': 'The refresh token is invalid or expired.', 'code': 'invalid_refresh_token'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            refresh.blacklist()
            if SESSION_CLAIM in refresh.payload:
                UserSession.objects.filter(
                    user=request.user, pk=refresh.payload[SESSION_CLAIM]
                ).delete()

        record_audit_event(
            'auth.logout',
            request=request,
            actor=request.user,
            target_type='user',
            target_id=request.user.pk,
            details={'all_sessions': serializer.validated_data['all']},
        )
        return Response({'message': 'You have been logged out.'}, status=status.HTTP_200_OK)


class SessionListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = UserSessionSerializer

    def get_queryset(self):
        return UserSession.objects.filter(
            user=self.request.user, expires_at__gt=timezone.now()
        ).order_by('-last_used_at', '-id')


class SessionDetailView(generics.DestroyAPIView):
    """End one session. Its access tokens stop working at once."""

    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return UserSession.objects.filter(user=self.request.user)

    def delete(self, request, *args, **kwargs):
        session = self.get_object()
        record_audit_event(
            'auth.session.ended',
            request=request,
            actor=request.user,
            target_type='session',
            target_id=session.pk,
        )
        session.delete()
        return Response({'message': 'The session has been ended.'}, status=status.HTTP_200_OK)


class PasswordResetRequestView(generics.GenericAPIView):

    permission_classes = [permissions.AllowAny]
    serializer_class = PasswordResetRequestSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email']
        enforce_email_limit(request, 'password_reset_email', email)
        users = User.objects.filter(
            email__iexact=email,
            is_active=True,
        )
        user = users.first() if users.count() == 1 else None

        _queue_email(send_password_reset_email_task, user.pk if user is not None else None)

        record_audit_event(
            'auth.password_reset.requested',
            request=request,
            target_type='user' if user is not None else '',
            target_id=user.pk if user is not None else '',
            details={'account_match': user is not None},
        )

        return Response(
            {'message': 'If an active account uses that email, reset instructions have been sent.'},
            status=status.HTTP_200_OK,
        )


class PasswordResetConfirmView(generics.GenericAPIView):

    permission_classes = [permissions.AllowAny]
    serializer_class = PasswordResetConfirmSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except ValidationError:
            record_audit_event(
                'auth.password_reset.failed',
                request=request,
                outcome='failure',
            )
            raise
        validated_data = serializer.validated_data

        with transaction.atomic():
            user = User.objects.select_for_update(no_key=True).filter(  # See lock_user().
                pk=validated_data['user'].pk, is_active=True
            ).first()
            if user is None or not default_token_generator.check_token(
                user, validated_data['token']
            ):
                record_audit_event(
                    'auth.password_reset.failed',
                    request=request,
                    actor=user,
                    target_type='user',
                    target_id=validated_data['user'].pk,
                    outcome='failure',
                )
                return Response(
                    {'error': 'This password reset link is invalid or expired.', 'code': 'invalid_link'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            user.set_password(validated_data['new_password'])
            user.save(update_fields=['password'])
            record_audit_event(
                'auth.password_reset.completed',
                request=request,
                actor=user,
                target_type='user',
                target_id=user.pk,
            )

        return Response(
            {'message': 'Your password has been reset. Please log in again.'},
            status=status.HTTP_200_OK,
        )


class AccountDeleteView(generics.GenericAPIView):
    """
    Permanently deletes the authenticated user's account, including all
    bank statements, transactions and uploaded PDF files (GDPR Art. 17 -
    right to erasure). Requires password confirmation.
    """

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = AccountDeleteSerializer

    def delete(self, request, *args, **kwargs):

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if not request.user.check_password(serializer.validated_data["password"]):

            record_audit_event(
                'account.delete.rejected',
                request=request,
                actor=request.user,
                target_type='user',
                target_id=request.user.pk,
                outcome='failure',
            )

            return Response(
                {'error': "Incorrect password.", 'code': 'wrong_password'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user
        if requires_second_factor(user) and not verify_second_factor(
            user, serializer.validated_data.get('code')
        ):
            record_audit_event(
                'account.delete.rejected',
                request=request,
                actor=user,
                target_type='user',
                target_id=user.pk,
                outcome='failure',
                details={'reason': 'second_factor'},
            )
            return Response(
                {
                    'error': 'A valid two-factor or recovery code is required.',
                    'code': 'two_factor_code_required',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        record_audit_event(
            'account.deleted',
            request=request,
            actor=user,
            target_type='user',
            target_id=user.pk,
        )
        with transaction.atomic():
            # First, like every other change. Deleting starts with the statements.
            lock_user(user)
            user.delete()  # Cascades to statements, their files and transactions.

        return Response(
            {"message": "Your account and all associated data were permanently deleted."},
            status=status.HTTP_200_OK,
        )


class DataExportView(generics.GenericAPIView):
    """
    Returns all personal data stored about the authenticated user as JSON
    (GDPR Art. 15 - right of access / Art. 20 - data portability). Original
    PDF files can be retrieved individually via the file download endpoint.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, *args, **kwargs):

        user = request.user
        statements = (
            BankStatement.objects.filter(user=user)
            .prefetch_related(Prefetch('transactions', queryset=Transaction.objects.for_api()))
            .order_by('-id')
        )

        data = {
            "user": {
                "username": user.username,
                "email": user.email,
                "date_joined": user.date_joined,
            },
            "statements": [
                {
                    **BankStatementSerializer(statement).data,
                    "file_download_url": f"/api/statements/{statement.id}/file/",
                }
                for statement in statements
            ],
            'deleted_statements': DeletedStatement.objects.filter(user=user).order_by('id').values(
                'statement_id', 'deleted_at'
            ),
            'accounts': Account.objects.filter(user=user).order_by('id').values(
                'id', 'name', 'last4', 'created_at'
            ),
            'own_names': OwnName.objects.filter(user=user).order_by('id').values('id', 'name', 'created_at'),
            'category_rules': CategoryRule.objects.filter(user=user).order_by('id').values(
                'id', 'payee', 'category', 'created_at'
            ),
            'sessions': UserSession.objects.filter(user=user).order_by('-id').values(
                'id', 'device_name', 'created_at', 'last_used_at', 'expires_at'
            ),
            'audit_events': AuditEvent.objects.filter(actor=user).values(
                'created_at', 'event_type', 'outcome', 'target_type', 'target_id', 'details'
            ),
            'api_usage': APIUsageRecord.objects.filter(user=user).values(
                'created_at', 'method', 'endpoint', 'status_code', 'request_size_bytes'
            ),
            'gemini_usage': GeminiUsageRecord.objects.filter(user=user).values(
                'created_at', 'provider', 'model_name', 'status', 'statement_id', 'total_tokens', 'pages'
            ),
        }
        record_audit_event(
            'data.exported',
            request=request,
            actor=user,
            target_type='user',
            target_id=user.pk,
            details={'statement_count': len(data['statements'])},
        )
        return Response(data, status=status.HTTP_200_OK)
