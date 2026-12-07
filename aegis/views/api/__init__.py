"""API views of the aegis app: sign-in and tokens, account rights, the service registry and the proxy."""

from .auth_views import (
    LoginAPIView, LogoutAPIView, TokenValidationAPIView, MeAPIView, FarmCalendarScopeAPIView,
    FarmCalendarCatalogAPIView
)
from .service_registry_views import *
