"""
URL configuration for certify_project project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static

from django.http import Http404


def _not_found(request, *args, **kwargs):
    raise Http404


urlpatterns = [
    # Sign-in is Google only: the password, email-change and sign-up pages of django-allauth are switched off.
    path('accounts/password/', _not_found),
    path('accounts/password/<path:rest>', _not_found),
    path('accounts/email/', _not_found),
    path('accounts/confirm-email/', _not_found),
    path('accounts/confirm-email/<path:rest>', _not_found),
    path('accounts/signup/', _not_found),
    path('accounts/', include('allauth.urls')),
    path('', include('certificates.urls')),
]
if settings.ADMIN_URL:
    urlpatterns.insert(0, path(settings.ADMIN_URL, admin.site.urls))

# Friendly page when the database is unreachable (see certificates/views.py).
handler500 = 'certificates.views.server_error'

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
