from django.contrib import admin
from django.urls import path, include
from django.conf import settings

from statements.views import health_check

urlpatterns = [
    path('health/', health_check, name='health_check'),
    path('api/', include('statements.urls')),
]

if settings.ADMIN_ENABLED:
    urlpatterns.append(path('admin/', admin.site.urls))

