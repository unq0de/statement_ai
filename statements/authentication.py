from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication

from .models import UserSecuritySettings, UserSession
from .sessions import SESSION_CLAIM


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
