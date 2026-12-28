"""JSON answers where Django would otherwise send an HTML page."""

from django.http import JsonResponse
from django.views import defaults


def not_found(request, exception):
    if request.path_info.startswith('/api/'):
        return JsonResponse({'detail': 'Not found.', 'code': 'not_found'}, status=404)
    return defaults.page_not_found(request, exception)


def server_error(request):
    if request.path_info.startswith('/api/'):
        return JsonResponse(
            {'error': 'An unexpected server error occurred.', 'code': 'server_error'}, status=500
        )
    return defaults.server_error(request)
