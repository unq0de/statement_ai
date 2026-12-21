import logging

from django.core.exceptions import RequestDataTooBig, SuspiciousOperation
from rest_framework import status
from rest_framework.exceptions import Throttled
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

logger = logging.getLogger(__name__)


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
            response.data = {"error": str(exc.detail)}
        return response

    if isinstance(exc, RequestDataTooBig):
        return Response(
            {'error': 'Request body too large.'}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        )
    if isinstance(exc, SuspiciousOperation):
        return Response({'error': 'Bad request.'}, status=status.HTTP_400_BAD_REQUEST)

    # Anything else is a genuine unexpected server error. Log it with the
    # full traceback for debugging, but never leak internal details to the
    # client - keep the response generic and consistent with the rest of
    # the API's error format.
    logger.exception("Unhandled exception in API view", exc_info=exc)
    return Response(
        {"error": "An unexpected server error occurred."},
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )
