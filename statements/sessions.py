"""Login sessions: one per login, shared by all tokens that follow from it."""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings as jwt_api_settings
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import RefreshToken

from .models import UserSession

SESSION_CLAIM = 'sid'
DEVICE_NAME_LENGTH = UserSession._meta.get_field('device_name').max_length


class SessionRefreshToken(RefreshToken):
    """A replaced refresh token keeps working for a short time.

    Otherwise a client that never received the answer to a refresh would be
    logged out. This is only safe for tokens with a session: logging out deletes
    the session, so the grace period cannot bring it back.
    """

    def check_blacklist(self):
        entry = BlacklistedToken.objects.filter(
            token__jti=self.payload[jwt_api_settings.JTI_CLAIM]
        ).first()
        if entry is None:
            return
        grace = timedelta(seconds=settings.REFRESH_TOKEN_GRACE_SECONDS)
        if SESSION_CLAIM in self.payload and timezone.now() - entry.blacklisted_at <= grace:
            return
        raise TokenError('Token is blacklisted')


def _expires_at():
    return timezone.now() + settings.SIMPLE_JWT['REFRESH_TOKEN_LIFETIME']


def start_session(user, request=None, device_name=''):
    if not device_name and request is not None:
        device_name = request.META.get('HTTP_USER_AGENT', '').replace('\0', '')
    return UserSession.objects.create(
        user=user, device_name=device_name[:DEVICE_NAME_LENGTH], expires_at=_expires_at()
    )


def continue_session(user, session_id):
    """Extend a session. None if it has been ended. Needs `lock_user`: a password
    change locks the user first and the sessions second, so must this."""
    session = UserSession.objects.select_for_update().filter(user=user, pk=session_id).first()
    if session is not None:
        session.last_used_at = timezone.now()
        session.expires_at = _expires_at()
        session.save(update_fields=['last_used_at', 'expires_at'])
    return session


def end_all_sessions(user):
    UserSession.objects.filter(user=user).delete()
