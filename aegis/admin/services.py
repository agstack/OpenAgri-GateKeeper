"""
Admin pages for services and their actions, the service registry, preset roles, and the older per-group
permissions and group access (hidden from the menu).
"""
from django.contrib import admin

from aegis.admin.mixins import (
    ActivateDeactivateActions, BoolBadgeMixin, CSVExportMixin, HiddenAdminMixin, HideDeletedByDefaultMixin,
    NoBulkHardDeleteMixin, ReleasingSoftDeleteActions, SoftDeleteActions, StatusBadgeMixin, SuperuserOnlyAdminMixin,
    TenantCodeListFilter, TenantScopedAdminMixin,
)
from aegis.models import (
    GroupCustomPermissions, GroupServiceAccess, PermissionMaster, RegisteredService, ServiceMaster, ServiceRole, Tenant,
)
from aegis.services.farmcalendar import fc_service_queryset


@admin.register(ServiceMaster)
class ServiceMasterAdmin(
    NoBulkHardDeleteMixin, SuperuserOnlyAdminMixin, HideDeletedByDefaultMixin, StatusBadgeMixin,
    ReleasingSoftDeleteActions, ActivateDeactivateActions, CSVExportMixin, admin.ModelAdmin,
):
    """Services known to GateKeeper. Only platform admins see it; soft delete releases code and name."""
    list_display = ("service_code", "service_name", "status_badge", "updated_at")
    list_display_links = ("service_code", "service_name")
    list_filter  = ("status", "updated_at", "created_at")
    search_fields = ("service_code", "service_name", "service_description")
    ordering = ("service_code",)
    date_hierarchy = "created_at"
    list_per_page = 50

    prepopulated_fields = {"service_code": ("service_name",)}

    readonly_fields = ("deleted_at", "created_at", "updated_at")
    actions = ("mark_active", "mark_inactive", "soft_delete_selected", "restore_selected", "export_as_csv")
    EXPORT_FIELDS = ("service_code", "service_name", "service_description", "status", "created_at", "updated_at", "deleted_at")

    soft_delete_message = "{count} service record(s) soft-deleted and identifiers released."


@admin.register(PermissionMaster)
class PermissionMasterAdmin(
    NoBulkHardDeleteMixin, SuperuserOnlyAdminMixin, HideDeletedByDefaultMixin, StatusBadgeMixin, SoftDeleteActions,
    ActivateDeactivateActions, CSVExportMixin, admin.ModelAdmin,
):
    """Actions (view, add, edit, delete) per service. Only platform admins see this page."""
    list_display = ("id", "service_code", "action", "status_badge", "updated_at")
    list_filter = ("action", "is_virtual", "status", "updated_at", "created_at")
    search_fields = ("service__service_code", "service__service_name", "action")
    autocomplete_fields = ("service",)
    ordering = ("service__service_code", "action")
    list_per_page = 50
    date_hierarchy = "created_at"

    readonly_fields = ("deleted_at", "created_at", "updated_at")
    actions = ("mark_active", "mark_inactive", "soft_delete_selected", "restore_selected", "export_as_csv")
    EXPORT_FIELDS = ("id", "service.service_code", "action", "is_virtual", "status", "created_at", "updated_at", "deleted_at")

    @admin.display(description="Service")
    def service_code(self, obj):
        """The action's service code."""
        return getattr(obj.service, "service_code", "")

    @admin.display(description="Virtual")
    def virtual_badge(self, obj):
        """The action's is_virtual flag, shown as Virtual or Real."""
        return BoolBadgeMixin.bool_badge(bool(obj.is_virtual), true_label="Virtual", false_label="Real")

    def get_queryset(self, request):
        """The rows with their service loaded in the same query."""
        qs = super().get_queryset(request)
        return qs.select_related("service")


@admin.register(GroupCustomPermissions)
class GroupCustomPermissionsAdmin(
    NoBulkHardDeleteMixin, HiddenAdminMixin, SuperuserOnlyAdminMixin, HideDeletedByDefaultMixin, StatusBadgeMixin,
    SoftDeleteActions, ActivateDeactivateActions, CSVExportMixin, admin.ModelAdmin,
):
    """Permissions of Django groups. Hidden from the menu; only platform admins may view or edit them."""
    list_display = ("group_name", "permission_count", "status_badge", "updated_at")
    list_display_links = ("group_name",)
    list_filter = ("status", "updated_at", "created_at")
    search_fields = ("group__name", "permission_names__service__service_code", "permission_names__action")
    autocomplete_fields = ("group",)
    filter_horizontal = ("permission_names",)
    ordering = ("group__name",)
    list_per_page = 50
    date_hierarchy = "created_at"

    readonly_fields = ("deleted_at", "created_at", "updated_at")
    actions = ("mark_active", "mark_inactive", "soft_delete_selected", "restore_selected", "export_as_csv")
    EXPORT_FIELDS = ("group.name", "status", "created_at", "updated_at", "deleted_at")

    def group_name(self, obj):
        """The group's name."""
        return obj.group.name
    group_name.short_description = "Group"
    group_name.admin_order_field = "group__name"

    @admin.display(description="Permissions")
    def permission_count(self, obj):
        """How many actions the group has."""
        return obj.permission_names.count()

    def get_queryset(self, request):
        # Use prefetch_related for the M2M to avoid N+1 on permission_count view clicks
        """The rows with their group and actions loaded up front."""
        qs = super().get_queryset(request)
        return qs.select_related("group").prefetch_related("permission_names")


@admin.register(RegisteredService)
class RegisteredServiceAdmin(
    SuperuserOnlyAdminMixin, HideDeletedByDefaultMixin, StatusBadgeMixin, SoftDeleteActions, ActivateDeactivateActions,
    CSVExportMixin, admin.ModelAdmin,
):
    """Endpoints that services registered; the proxy at /api/proxy/<service>/<path> forwards to them.

    Only platform admins see this page. Django's bulk delete (a hard delete) is still offered here.
    """
    list_display = ("service_name", "endpoint", "base_url", "status_badge", "updated_at")
    list_display_links = ("service_name",)
    search_fields = ("service_name", "endpoint", "base_url", "service_url", "params", "comments")
    list_filter = ("status", "updated_at", "created_at")
    ordering = ("service_name",)
    date_hierarchy = "created_at"
    list_per_page = 50

    readonly_fields = ("deleted_at", "created_at", "updated_at")
    actions = ("mark_active", "mark_inactive", "soft_delete_selected", "restore_selected", "export_as_csv")
    EXPORT_FIELDS = ("service_name", "base_url", "endpoint", "methods", "params", "service_url",
                     "status", "created_at", "updated_at", "deleted_at")


@admin.register(GroupServiceAccess)
class GroupServiceAccessAdmin(
    NoBulkHardDeleteMixin, HiddenAdminMixin, TenantScopedAdminMixin, HideDeletedByDefaultMixin, StatusBadgeMixin,
    SoftDeleteActions, ActivateDeactivateActions, CSVExportMixin, admin.ModelAdmin,
):
    """Group access to services. Hidden from the menu; tenant admins see only their own tenant's rows."""
    list_display = ("tenant_display", "group_name", "service_code", "status_badge", "updated_at")
    list_filter = ("status", ("tenant", TenantCodeListFilter), "updated_at", "created_at", "group")
    search_fields = ("group__name", "service__service_code", "service__service_name")
    autocomplete_fields = ("group", "service")
    ordering = ("group__name", "service__service_code")
    list_per_page = 50
    date_hierarchy = "created_at"
    readonly_fields = ("deleted_at", "created_at", "updated_at")
    actions = ("mark_active", "mark_inactive", "soft_delete_selected", "restore_selected", "export_as_csv")
    EXPORT_FIELDS = ("tenant.code", "group.name", "service.service_code", "service.service_name",
                     "status", "created_at", "updated_at", "deleted_at")

    @admin.display(description="Tenant")
    def tenant_display(self, obj):
        """The row's tenant code, or '-'."""
        return obj.tenant.code if obj.tenant_id else "-"

    @admin.display(description="Group")
    def group_name(self, obj):
        """The group's name."""
        return obj.group.name

    @admin.display(description="Service")
    def service_code(self, obj):
        """The service's code."""
        return obj.service.service_code

    def get_queryset(self, request):
        """The rows of TenantScopedAdminMixin with group and service loaded in the same query."""
        qs = super().get_queryset(request)
        return qs.select_related("group", "service")


@admin.register(ServiceRole)
class ServiceRoleAdmin(
    NoBulkHardDeleteMixin, TenantScopedAdminMixin, HideDeletedByDefaultMixin, StatusBadgeMixin, SoftDeleteActions,
    ActivateDeactivateActions, CSVExportMixin, admin.ModelAdmin,
):
    """Preset roles: named sets of actions on a service.

    Platform admins see all roles; tenant admins see and edit only their own tenant's roles. Forms offer only Farm
    Calendar services and actions.
    """
    list_display = ("tenant_display", "role_name", "role_code", "service_code", "permission_list", "status_badge", "updated_at")
    list_filter = ("status", ("tenant", TenantCodeListFilter), "service", "updated_at", "created_at")
    search_fields = ("role_name", "role_code", "tenant__code", "tenant__name", "service__service_code", "service__service_name", "description")
    autocomplete_fields = ()
    filter_horizontal = ("permissions",)
    ordering = ("tenant__code", "service__service_code", "role_name")
    list_per_page = 50
    date_hierarchy = "created_at"
    readonly_fields = ("deleted_at", "created_at", "updated_at")
    actions = ("mark_active", "mark_inactive", "soft_delete_selected", "restore_selected", "export_as_csv")
    EXPORT_FIELDS = (
        "tenant.code", "service.service_code", "role_code", "role_name", "description",
        "status", "created_at", "updated_at", "deleted_at"
    )

    @admin.display(description="Tenant")
    def tenant_display(self, obj):
        """The role's tenant code, or '-' for a role every tenant can use."""
        return obj.tenant.code if obj.tenant_id else "-"

    @admin.display(description="Service")
    def service_code(self, obj):
        """The role's service code."""
        return obj.service.service_code

    @admin.display(description="Permissions")
    def permission_list(self, obj):
        # From the permissions get_queryset prefetches, so the list page doesn't query once per role
        """The role's active actions, in alphabetical order."""
        return ", ".join(sorted(perm.action for perm in obj.permissions.all() if perm.status == 1))

    def get_queryset(self, request):
        """TenantScopedAdminMixin's rows (a tenant admin's own tenant), with tenant, service and permissions loaded."""
        return super().get_queryset(request).select_related("tenant", "service").prefetch_related("permissions")

    def get_form(self, request, obj=None, change=False, **kwargs):
        """Remove the related links beside tenant and fix a tenant admin's tenant to their own.

        The service and permission choices are limited in formfield_for_foreignkey and formfield_for_manytomany.
        """
        form = super().get_form(request, obj, change=change, **kwargs)
        self._disable_related_widget_controls(form, "tenant")
        if not request.user.is_superuser and "tenant" in form.base_fields:
            form.base_fields["tenant"].queryset = Tenant.objects.filter(id=request.user.tenant_id)
            form.base_fields["tenant"].initial = request.user.tenant_id
            form.base_fields["tenant"].disabled = True
        return form

    def get_autocomplete_fields(self, request):
        """Return autocomplete_fields (empty here) for platform admins and no autocomplete for others."""
        if request.user.is_superuser:
            return self.autocomplete_fields
        return ()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        """Limit tenant to a tenant admin's own tenant and service to active Farm Calendar services."""
        queryset = kwargs.get("queryset")
        if not request.user.is_superuser and db_field.name == "tenant":
            kwargs["queryset"] = Tenant.objects.filter(id=request.user.tenant_id)
        elif db_field.name == "service":
            kwargs["queryset"] = fc_service_queryset(
                ServiceMaster.objects.filter(status=1)
            ).order_by("service_code")
        elif queryset is not None:
            kwargs["queryset"] = queryset
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        """Limit the permissions choice to active actions of active Farm Calendar services."""
        if db_field.name == "permissions":
            kwargs["queryset"] = PermissionMaster.objects.filter(
                status=1,
                service__in=fc_service_queryset(ServiceMaster.objects.filter(status=1)),
            ).select_related("service").order_by("service__service_code", "action")
        return super().formfield_for_manytomany(db_field, request, **kwargs)
