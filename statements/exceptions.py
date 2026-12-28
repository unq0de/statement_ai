import logging

from django.core.exceptions import RequestDataTooBig, SuspiciousOperation
from rest_framework import status
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

logger = logging.getLogger(__name__)


def _error_code(exc, data):
    if isinstance(exc, ValidationError):
        # A code of our own if there is one, not those of single DRF checks.
        return 'invalid_link' if _all_codes(exc.get_codes()) == {'invalid_link'} else 'invalid_input'
    return getattr(data.get('detail'), 'code', None) or 'error'


def _all_codes(codes):
    if isinstance(codes, dict):
        codes = codes.values()
    elif not isinstance(codes, list):
        return {codes}
    return {code for item in codes for code in _all_codes(item)}


def custom_exception_handler(exc, context):
    """
    Project-wide DRF exception handler.

    Ensures every API error - including ones DRF itself doesn't normally
    handle - comes back as a clean `{"error": "..."}` JSON response instead
    of leaking a raw Django debug traceback (or an opaque 500) to the client.
    """
    # Let DRF handle everything it already knows about (ValidationError,
    # NotAuthenticated, PermissionDenied, Http404, simplejwt's
    # InvalidToken/TokenError, etc.) first.
    response = drf_exception_handler(exc, context)
    if response is not None:
        if isinstance(exc, Throttled):
            response.data = {'error': str(exc.detail), 'code': 'rate_limited'}
        elif isinstance(response.data, dict):
            # A field that is itself called "code" keeps its messages.
            response.data.setdefault('code', _error_code(exc, response.data))
        return response

    if isinstance(exc, RequestDataTooBig):
        return Response(
            {
                'error': 'Request body too large.',
                'code': 'request_too_large',
            },
            status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )
    if isinstance(exc, SuspiciousOperation):
        return Response({'error': 'Bad request.', 'code': 'bad_request'}, status=status.HTTP_400_BAD_REQUEST)

    # Anything else is a genuine unexpected server error. Log it with the
    # full traceback for debugging, but never leak internal details to the
    # client - keep the response generic and consistent with the rest of
    # the API's error format.
    logger.exception("Unhandled exception in API view", exc_info=exc)
    return Response(
        {'error': "An unexpected server error occurred.", 'code': 'server_error'},
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )
