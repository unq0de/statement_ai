import logging
import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import JsonResponse
from rest_framework.throttling import BaseThrottle
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings as jwt_api_settings
from rest_framework_simplejwt.tokens import AccessToken

from .audit import record_audit_event
from .throttles import hit_rate_limit

logger = logging.getLogger(__name__)


class RequestSizeLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        limit = settings.MAX_REQUEST_BYTES
        if request.path_info == '/api/statements/upload/':
            limit = settings.MAX_UPLOAD_REQUEST_BYTES
        try:
            # Django reads at most this many bytes, so the header can be trusted.
            size = int(request.META.get('CONTENT_LENGTH') or 0)
        except ValueError:
            size = 0
        if size > limit:
            return JsonResponse({'error': 'Request body too large.', 'code': 'request_too_large'}, status=413)
        return self.get_response(request)


class APIUsageTrackingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            not settings.API_USAGE_TRACKING_ENABLED
            or not request.path_info.startswith('/api/')
        ):
            return self.get_response(request)

        started_at = time.monotonic()
        try:
            response = self.get_response(request)
        except Exception:
            self._record(request, 500, started_at)
            raise

        # Rejected requests must stay cheap: a flood would otherwise write one
        # row per request. The rate limiter audits the first one per window.
        if not getattr(request, 'rate_limited', False):
            self._record(request, response.status_code, started_at)
        return response

    @staticmethod
    def _record(request, status_code, started_at):
        from .models import APIUsageRecord

        try:
            user = getattr(request, 'user', None)
            user_state = getattr(user, '_state', None)
            if (
                not getattr(user, 'is_authenticated', False)
                or getattr(user, 'pk', None) is None
                or getattr(user_state, 'adding', False)
            ):
                user_id = APIRateLimitMiddleware._get_access_token_user_id(request)
                user = None
                if user_id is not None:
                    user = get_user_model().objects.filter(pk=user_id).only('pk').first()

            route = getattr(getattr(request, 'resolver_match', None), 'route', None)
            endpoint = route or 'unmatched'
            try:
                request_size = max(0, int(request.META.get('CONTENT_LENGTH') or 0))
            except (TypeError, ValueError):
                request_size = 0

            APIUsageRecord.objects.create(
                user=user,
                endpoint=endpoint[:255],
                method=request.method[:10],
                status_code=status_code,
                duration_ms=max(0, int((time.monotonic() - started_at) * 1000)),
                request_size_bytes=request_size,
            )
        except Exception:
            logger.exception('Could not save API usage record for %s.', request.path_info)


class APIRateLimitMiddleware:
    endpoint_rules = {
        ('POST', '/admin/login/'): ('admin_login', 'ip'),
        ('POST', '/api/auth/register/'): ('registration', 'ip'),
        ('POST', '/api/auth/register/confirm/'): ('registration_confirmation', 'ip'),
        ('POST', '/api/auth/register/resend-confirmation/'): ('registration_confirmation', 'ip'),
        ('POST', '/api/auth/login/'): ('login', 'ip'),
        ('POST', '/api/auth/password-reset/'): ('password_reset', 'ip'),
        ('POST', '/api/auth/password-reset/confirm/'): ('password_reset_confirm', 'ip'),
        ('POST', '/api/auth/login/2fa/'): ('two_factor_login', 'ip'),
        ('POST', '/api/auth/2fa/setup/'): ('two_factor_management', 'user'),
        ('POST', '/api/auth/2fa/enable/'): ('two_factor_management', 'user'),
        ('POST', '/api/auth/2fa/disable/'): ('two_factor_management', 'user'),
        ('POST', '/api/auth/2fa/recovery-codes/'): ('two_factor_management', 'user'),
        ('DELETE', '/api/auth/account/'): ('account_delete', 'user'),
        ('GET', '/api/auth/export/'): ('data_export', 'user'),
        ('POST', '/api/statements/upload/'): ('upload', 'user'),
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        limits = self._limits_for(request)
        for scope, identity in limits:
            retry_after, first_block = hit_rate_limit(scope, identity)
            if retry_after is None:
                continue

            request.rate_limited = True
            if first_block:
                self._audit(request, scope)
            return JsonResponse(
                {'error': 'Rate limit exceeded.', 'code': 'rate_limited'},
                status=429,
                headers={'Retry-After': str(retry_after)},
            )

        return self.get_response(request)

    def _limits_for(self, request):
        rule = self.endpoint_rules.get((request.method, request.path_info))
        is_api = request.path_info.startswith('/api/')
        if rule is None and not is_api:
            return []

        by_ip = f'ip:{BaseThrottle().get_ident(request)}'
        user_id = self._get_access_token_user_id(request)
        by_user = by_ip if user_id is None else f'user:{user_id}'

        limits = []
        if is_api:
            limits.append(('anonymous' if user_id is None else 'authenticated', by_user))
        if rule is not None:
            scope, identity_type = rule
            limits.append((scope, by_user if identity_type == 'user' else by_ip))
        return limits

    def _audit(self, request, scope):
        user_id = self._get_access_token_user_id(request)
        actor = None
        if user_id is not None:
            actor = get_user_model().objects.filter(pk=user_id).only('pk').first()
        record_audit_event(
            'api.rate_limit.exceeded',
            request=request,
            actor=actor,
            outcome='failure',
            details={'status_code': 429, 'scope': scope},
        )

    @staticmethod
    def _get_access_token_user_id(request):
        authorization = request.META.get('HTTP_AUTHORIZATION', '').split()
        valid_header_types = {header.lower() for header in jwt_api_settings.AUTH_HEADER_TYPES}
        if len(authorization) != 2 or authorization[0].lower() not in valid_header_types:
            return None

        try:
            token = AccessToken(authorization[1])
        except (TokenError, TypeError, ValueError):
            return None

        return token.get(jwt_api_settings.USER_ID_CLAIM)
