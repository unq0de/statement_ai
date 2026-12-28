import hashlib
import hmac
import secrets
import time
from datetime import timedelta

import pyotp
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework_simplejwt.tokens import RefreshToken

from .models import (
    TwoFactorLoginChallenge,
    TwoFactorRecoveryCode,
    UserSecuritySettings,
)
from .sessions import SESSION_CLAIM


def get_security_settings(user, create=True):
    if create:
        return UserSecuritySettings.objects.get_or_create(user=user)[0]
    return UserSecuritySettings.objects.filter(user=user).first()


def _fernet():
    return MultiFernet([Fernet(key) for key in settings.TWO_FACTOR_ENCRYPTION_KEYS])


def encrypt_totp_secret(secret):
    return _fernet().encrypt(secret.encode()).decode()


def decrypt_totp_secret(encrypted_secret):
    return _fernet().decrypt(encrypted_secret.encode()).decode()


def consume_totp_code(security_settings, secret, code):
    # isdigit() alone accepts non-ASCII digits, which compare_digest() rejects.
    if not isinstance(code, str) or not code.isascii() or not code.isdigit() or len(code) != 6:
        return False

    totp = pyotp.TOTP(secret)
    current_counter = int(time.time() // totp.interval)
    previous_counter = security_settings.last_totp_counter
    for counter in range(current_counter - 1, current_counter + 2):
        if previous_counter is not None and counter <= previous_counter:
            continue
        if hmac.compare_digest(totp.generate_otp(counter), code):
            security_settings.last_totp_counter = counter
            security_settings.save(update_fields=['last_totp_counter', 'updated_at'])
            return True
    return False


def hash_recovery_code(code):
    normalized = ''.join(character for character in code.upper() if character.isalnum())
    return hmac.new(
        settings.RECOVERY_CODE_KEY.encode(),
        normalized.encode(),
        hashlib.sha256,
    ).hexdigest()


def generate_recovery_codes(user):
    TwoFactorRecoveryCode.objects.filter(user=user).delete()
    recovery_codes = []
    for _ in range(settings.TWO_FACTOR_RECOVERY_CODE_COUNT):
        raw_code = secrets.token_hex(8).upper()
        recovery_codes.append(f'{raw_code[:8]}-{raw_code[8:]}')
        TwoFactorRecoveryCode.objects.create(
            user=user,
            code_hash=hash_recovery_code(raw_code),
        )
    return recovery_codes


def consume_recovery_code(user, code):
    code_hash = hash_recovery_code(code)
    recovery_code = TwoFactorRecoveryCode.objects.select_for_update().filter(
        user=user,
        code_hash=code_hash,
        used_at__isnull=True,
    ).first()
    if recovery_code is None:
        return False

    recovery_code.used_at = timezone.now()
    recovery_code.save(update_fields=['used_at'])
    return True


def requires_second_factor(user):
    if not settings.TWO_FACTOR_ENABLED:
        return False
    security_settings = get_security_settings(user, create=False)
    return security_settings is not None and security_settings.two_factor_enabled


def verify_second_factor(user, code):
    """Consume a TOTP or recovery code. True only for a valid, unused code."""
    if not code:
        return False
    with transaction.atomic():
        security_settings = UserSecuritySettings.objects.select_for_update().get(user=user)
        if len(code) != 6:
            return consume_recovery_code(user, code)
        try:
            secret = decrypt_totp_secret(security_settings.encrypted_totp_secret)
        except InvalidToken:
            return False
        return consume_totp_code(security_settings, secret, code)


def create_login_challenge(user, auth_version):
    raw_challenge = secrets.token_urlsafe(32)
    TwoFactorLoginChallenge.objects.create(
        user=user,
        challenge_hash=hashlib.sha256(raw_challenge.encode()).hexdigest(),
        auth_version=auth_version,
        expires_at=timezone.now() + timedelta(
            seconds=settings.TWO_FACTOR_CHALLENGE_TIMEOUT_SECONDS
        ),
    )
    return raw_challenge


def issue_token_pair(user, auth_version, session=None):
    refresh = RefreshToken.for_user(user)
    refresh['auth_version'] = auth_version
    if session is not None:
        refresh[SESSION_CLAIM] = session.pk
    return {
        'refresh': str(refresh),
        'access': str(refresh.access_token),
    }
