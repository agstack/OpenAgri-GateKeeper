"""Django admin pages for GateKeeper: tenants, users, services, roles, grants and cached farms.

Some pages are for platform admins only; on the others tenant admins see only their tenant's rows. Most pages replace
Django's bulk delete with a soft delete action; some are hidden from the menu.

Importing this package registers the pages, by area: accounts (tenants, users, groups), services (services,
actions, the registry, roles) and scopes (grants and the Farm Calendar cache); mixins holds what they share.
"""
from django.contrib import admin

from aegis.models import BlacklistedAccess, BlacklistedRefresh, CustomPermissions, RequestLog

from .accounts import DefaultAuthUserExtendAdmin, GKAdminAuthenticationForm, HiddenGroupAdmin, TenantAdmin
from .scopes import FarmCalendarResourceCacheAdmin, ServiceScopeAssignmentAdmin, ServiceScopeAssignmentAdminForm
from .services import (
    GroupCustomPermissionsAdmin, GroupServiceAccessAdmin, PermissionMasterAdmin, RegisteredServiceAdmin,
    ServiceMasterAdmin, ServiceRoleAdmin,
)

try:
    from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
except Exception:  # pragma: no cover - optional import for admin cleanup only
    OutstandingToken = None

__all__ = [
    "DefaultAuthUserExtendAdmin", "FarmCalendarResourceCacheAdmin", "GKAdminAuthenticationForm",
    "GroupCustomPermissionsAdmin", "GroupServiceAccessAdmin", "HiddenGroupAdmin", "PermissionMasterAdmin",
    "RegisteredServiceAdmin", "ServiceMasterAdmin", "ServiceRoleAdmin", "ServiceScopeAssignmentAdmin",
    "ServiceScopeAssignmentAdminForm", "TenantAdmin",
]

# Hide low-signal or legacy models from the admin menu while preserving
# the underlying runtime functionality.
for model in (CustomPermissions, BlacklistedRefresh, BlacklistedAccess, RequestLog, OutstandingToken):
    if model is None:
        continue
    try:
        admin.site.unregister(model)
    except admin.sites.NotRegistered:
        pass

admin.site.site_header = "OpenAgri GateKeeper Admin"
admin.site.site_title = "OpenAgri Admin"
admin.site.index_title = "Administration"
admin.site.login_form = GKAdminAuthenticationForm
