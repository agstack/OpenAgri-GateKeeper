# gatekeeper/urls.py
"""GateKeeper's URL routes: web pages, the sign-in and token API, the service registry and the proxy."""

import logging

from django.contrib import admin
from django.contrib.auth import logout
from django.db import connection
from django.http import HttpResponse, JsonResponse, HttpResponseRedirect
from django.urls import path, re_path

from aegis.views import LoginView, RegisterView, WhoAmIView
from aegis.views.home_view import HomeView
from aegis.views.api.auth_views import (
    DemoLoginAPIView, LoginAPIView, LogoutAPIView, RegisterAPIView, TokenRefreshAPIView, TokenValidationAPIView,
    MeAPIView, FarmCalendarScopeAPIView, FarmCalendarCatalogAPIView
)
from aegis.views.api.service_registry_views import (ServiceDirectoryAPIView, RegisterServiceAPIView,
                                                    DeleteServiceAPIView, NewReverseProxyAPIView)
from aegis.views.api.installation_settings_views import (InstallationSettingsAPIView, InstallationVersionsAPIView,
                                                         ServiceKeysAPIView)
from .common import custom_page_not_found_view, custom_server_error_view

LOG = logging.getLogger(__name__)


def robots_txt(request):
    """Serves a robots.txt that asks all crawlers to stay away from every path."""
    return HttpResponse("User-agent: *\nDisallow: /", content_type="text/plain")

def health_check(request):
    """/healthz: answers 200 when the database responds, 500 otherwise (the error is only logged)."""
    try:
        # Check database connectivity
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return JsonResponse({"status": "ready"}, status=200)
    except Exception:
        # The page is public: log the database error, don't show it.
        LOG.exception("Health check: database not reachable")
        return JsonResponse({"status": "error"}, status=500)


def admin_logout_redirect(request):
    """Ends the session and redirects to the admin sign-in page."""
    logout(request)
    return HttpResponseRedirect("/admin/login/?next=/admin/")

urlpatterns = [
    path('', HomeView.as_view(), name='home'),

    path('admin/logout/', admin_logout_redirect, name='admin_logout_redirect'),
    path('admin/', admin.site.urls),

    path('login/', LoginView.as_view(), name='login'),
    path('register/', RegisterView.as_view(), name='register'),

    path('api/me/', MeAPIView.as_view(), name='api_me'),
    path('api/farmcalendar-scopes/', FarmCalendarScopeAPIView.as_view(), name='api_farmcalendar_scopes'),
    path('api/farmcalendar-catalog/', FarmCalendarCatalogAPIView.as_view(), name='api_farmcalendar_catalog'),
    path('api/installation-settings/', InstallationSettingsAPIView.as_view(), name='api_installation_settings'),
    path('api/installation-settings/service-keys/', ServiceKeysAPIView.as_view(),
         name='api_installation_service_keys'),
    path('api/installation-versions/', InstallationVersionsAPIView.as_view(), name='api_installation_versions'),
    path('api/login/', LoginAPIView.as_view(), name='api_login'),
    path('api/demo-login/', DemoLoginAPIView.as_view(), name='api_demo_login'),
    path('api/logout/', LogoutAPIView.as_view(), name='api_logout'),
    path('api/register/', RegisterAPIView.as_view(), name='api_register'),
    path('api/validate_token/', TokenValidationAPIView.as_view(), name='validate_token'),
    path('api/token/refresh/', TokenRefreshAPIView.as_view(), name='token_refresh'),

    path('api/register_service/', RegisterServiceAPIView.as_view(), name='register_service'),
    path('api/service_directory/', ServiceDirectoryAPIView.as_view(), name='service_directory'),
    path('api/delete_service/', DeleteServiceAPIView.as_view(), name='delete_service'),

    re_path(r'^api/proxy/(?P<path>.*)$', NewReverseProxyAPIView.as_view(), name='new_reverse_proxy'),


    path("healthz", health_check, name="health_check"),
    path("robots.txt", robots_txt),

    path("api/whoami/", WhoAmIView.as_view(), name="whoami"),
]

handler404 = custom_page_not_found_view
handler500 = custom_server_error_view
