import logging
import hashlib
import math
from datetime import timedelta

import pyotp
from cryptography.fernet import InvalidToken
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q
from django.http import FileResponse, Http404, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET
from rest_framework import generics, permissions, status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings as jwt_api_settings
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from .models import (
    APIUsageRecord,
    AuditEvent,
    BankStatement,
    GeminiUsageRecord,
    MonthlyUploadCount,
    Transaction,
    TwoFactorLoginChallenge,
    TwoFactorRecoveryCode,
    UserSecuritySettings,
)
from .audit import record_audit_event
from .serializers import (
    AccountDeleteSerializer,
    BankStatementListSerializer,
    BankStatementSerializer,
    LogoutSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PasswordRevokingTokenRefreshSerializer,
    TwoFactorCodeSerializer,
    TwoFactorDisableSerializer,
    TwoFactorLoginSerializer,
    TwoFactorSetupSerializer,
    RegistrationConfirmSerializer,
    RateLimitedTokenObtainPairSerializer,
    TransactionSerializer,
    UserRegistrationSerializer,
)
from .signals import delete_stored_file
from .tasks import (
    process_statement_task,
    send_password_reset_email_task,
    send_registration_confirmation_email_task,
)
from .throttles import FailedLoginThrottle, enforce_email_limit, two_factor_failures
from .tokens import email_confirmation_token_generator
from .two_factor import (
    consume_recovery_code,
    consume_totp_code,
    decrypt_totp_secret,
    encrypt_totp_secret,
    generate_recovery_codes,
    get_security_settings,
    issue_token_pair,
    requires_second_factor,
    verify_second_factor,
)
from .usage import get_current_month_window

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


def _queue_email(task, argument):
    """Queue a mail task without revealing problems (or accounts) to the client."""
    try:
        task.delay(argument)
    except Exception:
        logger.exception('Could not queue %s.', task.name)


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


# ------------------------------------------------------------------
# Views
# ------------------------------------------------------------------


@csrf_exempt
@require_GET
def health_check(request):
    """Health probe for load balancers and container health checks.

    Mounted outside /api/, so usage tracking and rate limiting do not apply.
    """
    healthy = True
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
    except Exception:
        logger.exception('Health check database probe failed.')
        healthy = False

    try:
        cache.set('health-check', 'ok', timeout=10)
        if cache.get('health-check') != 'ok':
            raise RuntimeError('The cache did not return the stored value.')
    except Exception:
        logger.exception('Health check cache probe failed.')
        healthy = False

    # The endpoint is public, so the failing component is only named in the log.
    return JsonResponse(
        {'status': 'ok' if healthy else 'error'}, status=200 if healthy else 503
    )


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
                    {'error': 'This email confirmation link is invalid or expired.'},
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
        """False if another active account already owns the address."""
        user.is_active = True
        try:
            with transaction.atomic():
                user.save(update_fields=['is_active'])
        except IntegrityError:
            return False
        UserSecuritySettings.objects.filter(user=user).update(email_confirmation_pending=False)
        return True


class LoginView(TokenObtainPairView):

    serializer_class = RateLimitedTokenObtainPairSerializer
    throttle_classes = [FailedLoginThrottle]


def _two_factor_unavailable_response():
    return Response(
        {'error': 'Two-factor authentication is not available.'},
        status=status.HTTP_404_NOT_FOUND,
    )


class TwoFactorStatusView(generics.GenericAPIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, *args, **kwargs):
        if not settings.TWO_FACTOR_ENABLED:
            return _two_factor_unavailable_response()

        security_settings = get_security_settings(request.user)
        recovery_codes_remaining = TwoFactorRecoveryCode.objects.filter(
            user=request.user,
            used_at__isnull=True,
        ).count()
        return Response(
            {
                'enabled': security_settings.two_factor_enabled,
                'recovery_codes_remaining': recovery_codes_remaining,
            },
            status=status.HTTP_200_OK,
        )


class TwoFactorSetupView(generics.GenericAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TwoFactorSetupSerializer

    def post(self, request, *args, **kwargs):
        if not settings.TWO_FACTOR_ENABLED:
            return _two_factor_unavailable_response()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not request.user.check_password(serializer.validated_data['password']):
            record_audit_event(
                'auth.two_factor.setup_rejected',
                request=request,
                actor=request.user,
                target_type='user',
                target_id=request.user.pk,
                outcome='failure',
            )
            return Response(
                {'error': 'Password confirmation failed.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        security_settings = get_security_settings(request.user)
        if security_settings.two_factor_enabled:
            return Response(
                {'error': 'Two-factor authentication is already enabled.'},
                status=status.HTTP_409_CONFLICT,
            )

        secret = pyotp.random_base32()
        security_settings.encrypted_pending_totp_secret = encrypt_totp_secret(secret)
        security_settings.pending_totp_expires_at = (
            timezone.now()
            + timedelta(seconds=settings.TWO_FACTOR_CHALLENGE_TIMEOUT_SECONDS * 2)
        )
        security_settings.save(
            update_fields=[
                'encrypted_pending_totp_secret',
                'pending_totp_expires_at',
                'updated_at',
            ]
        )
        record_audit_event(
            'auth.two_factor.setup_started',
            request=request,
            actor=request.user,
            target_type='user',
            target_id=request.user.pk,
        )
        account_name = request.user.email or request.user.get_username()
        return Response(
            {
                'secret': secret,
                'otpauth_url': pyotp.TOTP(secret).provisioning_uri(
                    name=account_name,
                    issuer_name=settings.TWO_FACTOR_ISSUER,
                ),
                'expires_in': settings.TWO_FACTOR_CHALLENGE_TIMEOUT_SECONDS * 2,
            },
            status=status.HTTP_200_OK,
        )


class TwoFactorEnableView(generics.GenericAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TwoFactorCodeSerializer

    def post(self, request, *args, **kwargs):
        if not settings.TWO_FACTOR_ENABLED:
            return _two_factor_unavailable_response()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        get_security_settings(request.user)
        with transaction.atomic():
            security_settings = UserSecuritySettings.objects.select_for_update().get(
                user=request.user
            )
            if (
                not security_settings.encrypted_pending_totp_secret
                or security_settings.pending_totp_expires_at is None
                or security_settings.pending_totp_expires_at <= timezone.now()
            ):
                return Response(
                    {'error': 'Two-factor setup has expired. Start setup again.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                pending_secret = decrypt_totp_secret(
                    security_settings.encrypted_pending_totp_secret
                )
            except InvalidToken:
                logger.exception('Could not decrypt pending TOTP secret for user %s.', request.user.pk)
                return Response(
                    {'error': 'Two-factor setup is invalid. Start setup again.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if not consume_totp_code(
                security_settings, pending_secret, serializer.validated_data['code']
            ):
                record_audit_event(
                    'auth.two_factor.enable_failed',
                    request=request,
                    actor=request.user,
                    target_type='user',
                    target_id=request.user.pk,
                    outcome='failure',
                )
                return Response(
                    {'error': 'The verification code is invalid.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            security_settings.two_factor_enabled = True
            security_settings.encrypted_totp_secret = (
                security_settings.encrypted_pending_totp_secret
            )
            security_settings.encrypted_pending_totp_secret = ''
            security_settings.pending_totp_expires_at = None
            security_settings.auth_version += 1
            security_settings.save()
            recovery_codes = generate_recovery_codes(request.user)
            record_audit_event(
                'auth.two_factor.enabled',
                request=request,
                actor=request.user,
                target_type='user',
                target_id=request.user.pk,
            )

        return Response(
            {
                'message': 'Two-factor authentication is enabled.',
                'recovery_codes': recovery_codes,
            },
            status=status.HTTP_200_OK,
        )


class TwoFactorDisableView(generics.GenericAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TwoFactorDisableSerializer

    def post(self, request, *args, **kwargs):
        if not settings.TWO_FACTOR_ENABLED:
            return _two_factor_unavailable_response()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not request.user.check_password(serializer.validated_data['password']):
            record_audit_event(
                'auth.two_factor.disable_failed',
                request=request,
                actor=request.user,
                target_type='user',
                target_id=request.user.pk,
                outcome='failure',
            )
            return Response(
                {'error': 'Password confirmation failed.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            security_settings = UserSecuritySettings.objects.select_for_update().filter(
                user=request.user,
                two_factor_enabled=True,
            ).first()
            if security_settings is None:
                return Response(
                    {'error': 'Two-factor authentication is not enabled.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                secret = decrypt_totp_secret(security_settings.encrypted_totp_secret)
            except InvalidToken:
                return Response(
                    {'error': 'Two-factor authentication could not be verified.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not consume_totp_code(
                security_settings, secret, serializer.validated_data['code']
            ):
                record_audit_event(
                    'auth.two_factor.disable_failed',
                    request=request,
                    actor=request.user,
                    target_type='user',
                    target_id=request.user.pk,
                    outcome='failure',
                )
                return Response(
                    {'error': 'The verification code is invalid.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            security_settings.two_factor_enabled = False
            security_settings.encrypted_totp_secret = ''
            security_settings.encrypted_pending_totp_secret = ''
            security_settings.pending_totp_expires_at = None
            security_settings.auth_version += 1
            security_settings.save()
            TwoFactorRecoveryCode.objects.filter(user=request.user).delete()
            TwoFactorLoginChallenge.objects.filter(
                user=request.user, consumed_at__isnull=True
            ).update(consumed_at=timezone.now())
            record_audit_event(
                'auth.two_factor.disabled',
                request=request,
                actor=request.user,
                target_type='user',
                target_id=request.user.pk,
            )

        return Response(
            {'message': 'Two-factor authentication is disabled. Please log in again.'},
            status=status.HTTP_200_OK,
        )


class TwoFactorRecoveryCodesView(generics.GenericAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TwoFactorDisableSerializer

    def post(self, request, *args, **kwargs):
        if not settings.TWO_FACTOR_ENABLED:
            return _two_factor_unavailable_response()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if not request.user.check_password(serializer.validated_data['password']):
            record_audit_event(
                'auth.two_factor.recovery_codes_failed',
                request=request,
                actor=request.user,
                target_type='user',
                target_id=request.user.pk,
                outcome='failure',
            )
            return Response(
                {'error': 'Password confirmation failed.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            security_settings = UserSecuritySettings.objects.select_for_update().filter(
                user=request.user,
                two_factor_enabled=True,
            ).first()
            if security_settings is None:
                return Response(
                    {'error': 'Two-factor authentication is not enabled.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                secret = decrypt_totp_secret(security_settings.encrypted_totp_secret)
            except InvalidToken:
                return Response(
                    {'error': 'Two-factor authentication could not be verified.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not consume_totp_code(
                security_settings, secret, serializer.validated_data['code']
            ):
                record_audit_event(
                    'auth.two_factor.recovery_codes_failed',
                    request=request,
                    actor=request.user,
                    target_type='user',
                    target_id=request.user.pk,
                    outcome='failure',
                )
                return Response(
                    {'error': 'The verification code is invalid.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            recovery_codes = generate_recovery_codes(request.user)
            record_audit_event(
                'auth.two_factor.recovery_codes_regenerated',
                request=request,
                actor=request.user,
                target_type='user',
                target_id=request.user.pk,
            )

        return Response(
            {'recovery_codes': recovery_codes},
            status=status.HTTP_200_OK,
        )


class TwoFactorLoginView(generics.GenericAPIView):
    permission_classes = [permissions.AllowAny]
    serializer_class = TwoFactorLoginSerializer

    def post(self, request, *args, **kwargs):
        if not settings.TWO_FACTOR_ENABLED:
            return _two_factor_unavailable_response()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        challenge_value = serializer.validated_data['challenge']
        challenge_hash = hashlib.sha256(challenge_value.encode()).hexdigest()
        now = timezone.now()

        with transaction.atomic():
            challenge = TwoFactorLoginChallenge.objects.select_for_update().select_related(
                'user'
            ).filter(challenge_hash=challenge_hash).first()
            security_settings = (
                UserSecuritySettings.objects.select_for_update().filter(
                    user=challenge.user
                ).first()
                if challenge is not None
                else None
            )
            valid_challenge = (
                challenge is not None
                and challenge.consumed_at is None
                and challenge.expires_at > now
                and challenge.failed_attempts < settings.TWO_FACTOR_MAX_CHALLENGE_ATTEMPTS
                and challenge.user.is_active
                and security_settings is not None
                and security_settings.two_factor_enabled
                and challenge.auth_version == security_settings.auth_version
            )
            if not valid_challenge:
                record_audit_event(
                    'auth.login.mfa_failed',
                    request=request,
                    outcome='failure',
                )
                return Response(
                    {'error': 'Invalid or expired two-factor challenge.'},
                    status=status.HTTP_401_UNAUTHORIZED,
                )

            failures = two_factor_failures(challenge.user)
            retry_after = failures.retry_after()
            if retry_after is not None:
                raise Throttled(wait=retry_after)

            if serializer.validated_data.get('code'):
                try:
                    secret = decrypt_totp_secret(
                        security_settings.encrypted_totp_secret
                    )
                    valid_code = consume_totp_code(
                        security_settings,
                        secret,
                        serializer.validated_data['code'],
                    )
                except InvalidToken:
                    valid_code = False
            else:
                valid_code = consume_recovery_code(
                    challenge.user,
                    serializer.validated_data['recovery_code'],
                )

            if not valid_code:
                failures.record()
                challenge.failed_attempts += 1
                if challenge.failed_attempts >= settings.TWO_FACTOR_MAX_CHALLENGE_ATTEMPTS:
                    challenge.consumed_at = now
                challenge.save(update_fields=['failed_attempts', 'consumed_at'])
                record_audit_event(
                    'auth.login.mfa_failed',
                    request=request,
                    actor=challenge.user,
                    target_type='user',
                    target_id=challenge.user.pk,
                    outcome='failure',
                    details={'failed_attempts': challenge.failed_attempts},
                )
                return Response(
                    {'error': 'Invalid or expired two-factor challenge.'},
                    status=status.HTTP_401_UNAUTHORIZED,
                )

            challenge.consumed_at = now
            challenge.save(update_fields=['consumed_at'])
            token_pair = issue_token_pair(
                challenge.user, security_settings.auth_version
            )
            record_audit_event(
                'auth.login.succeeded',
                request=request,
                actor=challenge.user,
                target_type='user',
                target_id=challenge.user.pk,
                details={'two_factor': True},
            )

        return Response(token_pair, status=status.HTTP_200_OK)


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
        else:
            try:
                refresh = RefreshToken(serializer.validated_data['refresh'])
            except TokenError:
                refresh = None
            claim = jwt_api_settings.USER_ID_CLAIM
            if refresh is None or str(refresh.get(claim)) != str(request.user.pk):
                return Response(
                    {'error': 'The refresh token is invalid or expired.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            refresh.blacklist()

        record_audit_event(
            'auth.logout',
            request=request,
            actor=request.user,
            target_type='user',
            target_id=request.user.pk,
            details={'all_sessions': serializer.validated_data['all']},
        )
        return Response({'message': 'You have been logged out.'}, status=status.HTTP_200_OK)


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
            user = User.objects.select_for_update().filter(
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
                    {'error': 'This password reset link is invalid or expired.'},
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
                {"error": "Incorrect password."},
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
                {'error': 'A valid two-factor or recovery code is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        record_audit_event(
            'account.deleted',
            request=request,
            actor=user,
            target_type='user',
            target_id=user.pk,
        )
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
            .prefetch_related('transactions')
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
            'audit_events': AuditEvent.objects.filter(actor=user).values(
                'created_at', 'event_type', 'outcome', 'target_type', 'target_id', 'details'
            ),
            'api_usage': APIUsageRecord.objects.filter(user=user).values(
                'created_at', 'method', 'endpoint', 'status_code', 'request_size_bytes'
            ),
            'gemini_usage': GeminiUsageRecord.objects.filter(user=user).values(
                'created_at', 'model_name', 'status', 'statement_id', 'total_tokens'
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
