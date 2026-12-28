from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from statements.views.health import health_check

handler404 = 'statements.views.errors.not_found'
handler500 = 'statements.views.errors.server_error'

urlpatterns = [
    path('health/', health_check, name='health_check'),
    path('api/', include('statements.urls')),
]

if settings.ADMIN_ENABLED:
    urlpatterns.append(path('admin/', admin.site.urls))

