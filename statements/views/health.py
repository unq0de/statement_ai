import logging

from django.core.cache import cache
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

logger = logging.getLogger(__name__)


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
