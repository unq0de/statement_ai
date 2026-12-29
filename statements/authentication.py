from django.contrib.auth.models import User
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication

from .models import UserSecuritySettings, UserSession
from .sessions import SESSION_CLAIM


def resolve_username(login):
    """The username for what someone typed at login: a username or an email.

    Without an active account for the email, the input itself is returned, so
    the normal password check runs and fails like for any unknown username.

    Resolve the original input only once. The result can be an old username
    that contains "@" and equals the email of someone else.
    """
    login = login.strip()
    if '@' in login:
        # At most one: the database allows an email for one active account only.
        username = User.objects.filter(email__iexact=login, is_active=True).values_list(
            'username', flat=True
        ).first()
        if username is not None:
            return username
    return User.normalize_username(login)  # Usernames are stored in this form.


class SecurityVersionJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        security_settings = UserSecuritySettings.objects.filter(user=user).only(
            'auth_version'
        ).first()
        current_version = security_settings.auth_version if security_settings else 0
        try:
            token_version = int(validated_token.get('auth_version', 0))
        except (TypeError, ValueError) as error:
            raise AuthenticationFailed(
                'Token is invalid or expired.', code='token_not_valid'
            ) from error

        if token_version != current_version:
            raise AuthenticationFailed(
                'Token is invalid or expired.', code='token_not_valid'
            )

        # Tokens issued before sessions existed have no session ID.
        if SESSION_CLAIM in validated_token and not UserSession.objects.filter(
            user=user, pk=validated_token[SESSION_CLAIM]
        ).exists():
            raise AuthenticationFailed('Token is invalid or expired.', code='token_not_valid')
        return user
