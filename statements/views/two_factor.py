import hashlib
import logging
from datetime import timedelta

import pyotp
from cryptography.fernet import InvalidToken
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.exceptions import Throttled
from rest_framework.response import Response

from ..audit import record_audit_event
from ..models import (
    TwoFactorLoginChallenge,
    TwoFactorRecoveryCode,
    UserSecuritySettings,
)
from ..serializers import (
    TwoFactorCodeSerializer,
    TwoFactorDisableSerializer,
    TwoFactorLoginSerializer,
    TwoFactorSetupSerializer,
)
from ..sessions import end_all_sessions, start_session
from ..throttles import two_factor_failures
from ..two_factor import (
    consume_recovery_code,
    consume_totp_code,
    decrypt_totp_secret,
    encrypt_totp_secret,
    generate_recovery_codes,
    get_security_settings,
    issue_token_pair,
)

logger = logging.getLogger(__name__)


def _two_factor_unavailable_response():
    return Response(
        {'error': 'Two-factor authentication is not available.', 'code': 'two_factor_unavailable'},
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
                {'error': 'Password confirmation failed.', 'code': 'wrong_password'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        security_settings = get_security_settings(request.user)
        if security_settings.two_factor_enabled:
            return Response(
                {
                    'error': 'Two-factor authentication is already enabled.',
                    'code': 'two_factor_already_enabled',
                },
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
                    {
                        'error': 'Two-factor setup has expired. Start setup again.',
                        'code': 'two_factor_setup_expired',
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                pending_secret = decrypt_totp_secret(
                    security_settings.encrypted_pending_totp_secret
                )
            except InvalidToken:
                logger.exception('Could not decrypt pending TOTP secret for user %s.', request.user.pk)
                return Response(
                    {
                        'error': 'Two-factor setup is invalid. Start setup again.',
                        'code': 'two_factor_setup_invalid',
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # The last used code belongs to an earlier secret, if there was one.
            security_settings.last_totp_counter = None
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
                    {'error': 'The verification code is invalid.', 'code': 'invalid_two_factor_code'},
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
            end_all_sessions(request.user)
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
                {'error': 'Password confirmation failed.', 'code': 'wrong_password'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            security_settings = UserSecuritySettings.objects.select_for_update().filter(
                user=request.user,
                two_factor_enabled=True,
            ).first()
            if security_settings is None:
                return Response(
                    {'error': 'Two-factor authentication is not enabled.', 'code': 'two_factor_not_enabled'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                secret = decrypt_totp_secret(security_settings.encrypted_totp_secret)
            except InvalidToken:
                return Response(
                    {
                        'error': 'Two-factor authentication could not be verified.',
                        'code': 'two_factor_unverifiable',
                    },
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
                    {'error': 'The verification code is invalid.', 'code': 'invalid_two_factor_code'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            security_settings.two_factor_enabled = False
            security_settings.encrypted_totp_secret = ''
            security_settings.encrypted_pending_totp_secret = ''
            security_settings.pending_totp_expires_at = None
            security_settings.auth_version += 1
            security_settings.save()
            end_all_sessions(request.user)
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
                {'error': 'Password confirmation failed.', 'code': 'wrong_password'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            security_settings = UserSecuritySettings.objects.select_for_update().filter(
                user=request.user,
                two_factor_enabled=True,
            ).first()
            if security_settings is None:
                return Response(
                    {'error': 'Two-factor authentication is not enabled.', 'code': 'two_factor_not_enabled'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                secret = decrypt_totp_secret(security_settings.encrypted_totp_secret)
            except InvalidToken:
                return Response(
                    {
                        'error': 'Two-factor authentication could not be verified.',
                        'code': 'two_factor_unverifiable',
                    },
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
                    {'error': 'The verification code is invalid.', 'code': 'invalid_two_factor_code'},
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
                    {
                        'error': 'Invalid or expired two-factor challenge.',
                        'code': 'invalid_two_factor_challenge',
                    },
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
                    {
                        'error': 'Invalid or expired two-factor challenge.',
                        'code': 'invalid_two_factor_challenge',
                    },
                    status=status.HTTP_401_UNAUTHORIZED,
                )

            challenge.consumed_at = now
            challenge.save(update_fields=['consumed_at'])
            token_pair = issue_token_pair(
                challenge.user,
                security_settings.auth_version,
                start_session(
                    challenge.user, request, serializer.validated_data.get('device_name', '')
                ),
            )
            record_audit_event(
                'auth.login.succeeded',
                request=request,
                actor=challenge.user,
                target_type='user',
                target_id=challenge.user.pk,
                details={'two_factor': True},
            )

        return Response(
            {**token_pair, 'username': challenge.user.get_username()}, status=status.HTTP_200_OK
        )
