"""
Admin pages for grants (scope assignments of a service's actions on farms and parcels) and for the cached
Farm Calendar farms and parcels.
"""
import logging

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.widgets import FilteredSelectMultiple
from django.db.models import Exists, OuterRef, Subquery

from aegis.admin.mixins import (
    ActivateDeactivateActions, CSVExportMixin, HideDeletedByDefaultMixin, NoBulkHardDeleteMixin, SoftDeleteActions,
    StatusBadgeMixin, TenantCodeListFilter, TenantScopedAdminMixin,
)
from aegis.models import (
    DefaultAuthUserExtend, FarmCalendarResourceCache, ServiceMaster, ServiceRole, ServiceScopeAssignment, Tenant,
)
from aegis.services.fc_catalog_sync import ensure_farmcalendar_catalog_fresh
from aegis.services.farmcalendar import fc_service_queryset, is_farmcalendar

LOG = logging.getLogger(__name__)


class ServiceScopeAssignmentAdminForm(forms.ModelForm):
    """Grant form: a user, then a preset role (RBAC) or direct actions (OBAC), and for Farm Calendar farms or parcels.

    The hidden user, role, actions and scope_id fields are set in clean(). Roles are Farm Calendar ones; tenant admins
    get only their tenant's roles, users, farms and parcels.
    """
    PERMISSION_ACTION_CHOICES = (
        ("view", "view"),
        ("add", "add"),
        ("edit", "edit"),
        ("delete", "delete"),
    )

    role_ref = forms.ModelChoiceField(
        queryset=ServiceRole.objects.filter(status=1).select_related("service").order_by("service__service_code", "role_name"),
        required=False,
        label="Role (preset)",
        help_text=(
            "RBAC path: pick a predefined Service Role. Its permissions are used. "
            "Leave blank if you want to assign permissions directly below."
        ),
    )
    permissions_direct = forms.MultipleChoiceField(
        choices=PERMISSION_ACTION_CHOICES,
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Permissions (direct)",
        help_text=(
            "OBAC path: tick the actions to grant directly. "
            "Only used when Role is left blank."
        ),
    )
    subject_user = forms.ModelChoiceField(
        queryset=DefaultAuthUserExtend.objects.filter(
            is_tenant_admin=False, is_superuser=False
        ).order_by("email"),
        required=True,
        label="Individual user",
        help_text="Select the user who should receive this grant in the selected tenant.",
    )
    scope_farms = forms.ModelMultipleChoiceField(
        queryset=FarmCalendarResourceCache.objects.filter(resource_type="farm", status=1).order_by("name", "resource_id"),
        required=False,
        label="Farms",
        widget=FilteredSelectMultiple("Farms", is_stacked=False),
        help_text="Pick one or more farms. One grant row will be created per farm.",
    )
    scope_parcels = forms.ModelMultipleChoiceField(
        queryset=FarmCalendarResourceCache.objects.filter(resource_type="parcel", status=1).order_by("name", "resource_id"),
        required=False,
        label="Parcels",
        widget=FilteredSelectMultiple("Parcels", is_stacked=False),
        help_text="Pick one or more parcels. One grant row will be created per parcel.",
    )

    class Meta:
        model = ServiceScopeAssignment
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        request = kwargs.pop("request", None)
        self._request = request
        super().__init__(*args, **kwargs)
        self.fields["user"].widget = forms.HiddenInput()
        self.fields["scope_id"].widget = forms.HiddenInput()
        self.fields["actions"].widget = forms.HiddenInput()
        self.fields["role"].widget = forms.HiddenInput()
        self.fields["user"].required = False
        self.fields["actions"].required = False
        self.fields["role"].required = False
        self.fields["scope_type"].help_text = "Choose 'farm' or 'parcel'. Required for Farm Calendar."
        self.fields["scope_type"].required = False
        self.fields["scope_id"].required = False

        fc_services = fc_service_queryset(ServiceMaster.objects.filter(status=1))
        if request is not None and not request.user.is_superuser and getattr(request.user, "tenant_id", None):
            tenant_id = request.user.tenant_id
            self.fields["role_ref"].queryset = ServiceRole.objects.filter(
                status=1,
                tenant_id=tenant_id,
                service__in=fc_services,
            ).select_related("service", "tenant").order_by("service__service_code", "role_name")
            self.fields["subject_user"].queryset = DefaultAuthUserExtend.objects.filter(
                tenant_id=tenant_id,
                is_tenant_admin=False,
                is_superuser=False,
                status=1,
            ).order_by("email")
            self.fields["scope_farms"].queryset = FarmCalendarResourceCache.objects.filter(
                tenant_id=tenant_id, resource_type="farm", status=1,
            ).order_by("name", "resource_id")
            self.fields["scope_parcels"].queryset = FarmCalendarResourceCache.objects.filter(
                tenant_id=tenant_id, resource_type="parcel", status=1,
            ).order_by("name", "resource_id")
        else:
            self.fields["role_ref"].queryset = ServiceRole.objects.filter(
                status=1,
                service__in=fc_services,
            ).select_related("service", "tenant").order_by("tenant__code", "service__service_code", "role_name")

        self.fields["role_ref"].label_from_instance = lambda obj: (
            f"{obj.role_name} - {obj.service.service_code}"
            + (f" [{obj.tenant.code}]" if obj.tenant_id else "")
        )
        self.fields["scope_farms"].label_from_instance = lambda obj: f"{obj.name or '-'} - {obj.resource_id}"
        self.fields["scope_parcels"].label_from_instance = lambda obj: f"{obj.name or '-'} - {obj.resource_id}"

        if self.instance and self.instance.pk:
            if self.instance.user_id:
                self.fields["subject_user"].initial = self.instance.user
            if self.instance.role_ref_id:
                self.fields["role_ref"].initial = self.instance.role_ref
            elif isinstance(self.instance.actions, list) and self.instance.actions:
                # Only pre-fill direct permissions for OBAC rows (no role_ref).
                # RBAC rows also carry actions[] (copied from the role at save
                # time), but pre-filling both fields would trigger the XOR
                # validator on Save with no field changes.
                self.fields["permissions_direct"].initial = self.instance.actions
            if self.instance.scope_type == "farm":
                existing = FarmCalendarResourceCache.objects.filter(
                    resource_type="farm",
                    resource_id=self.instance.scope_id,
                ).first()
                if existing:
                    self.fields["scope_farms"].initial = [existing]
            elif self.instance.scope_type == "parcel":
                existing = FarmCalendarResourceCache.objects.filter(
                    resource_type="parcel",
                    resource_id=self.instance.scope_id,
                ).first()
                if existing:
                    self.fields["scope_parcels"].initial = [existing]

    def clean(self):
        """
        Require a user of the chosen tenant and exactly one of a role or direct actions; fill role and
        actions from that choice. Farm Calendar grants need at least one farm or parcel, which are
        passed on to save_model(); other services get no scope.
        """
        cleaned_data = super().clean()
        subject_user = cleaned_data.get("subject_user")
        scope_type = cleaned_data.get("scope_type")
        scope_farms = list(cleaned_data.get("scope_farms") or [])
        scope_parcels = list(cleaned_data.get("scope_parcels") or [])
        role_ref = cleaned_data.get("role_ref")
        permissions_direct = list(cleaned_data.get("permissions_direct") or [])
        service = cleaned_data.get("service")
        tenant = cleaned_data.get("tenant")

        if not subject_user:
            raise forms.ValidationError("Select an individual user for this assignment.")
        if tenant and getattr(subject_user, "tenant_id", None) != tenant.id:
            raise forms.ValidationError(
                "Selected user does not belong to the selected tenant."
            )
        cleaned_data["user"] = subject_user
        cleaned_data["group"] = None

        # RBAC XOR OBAC — exactly one path must be chosen.
        if role_ref and permissions_direct:
            raise forms.ValidationError(
                "Choose either a Role OR direct Permissions, not both."
            )
        if not role_ref and not permissions_direct:
            raise forms.ValidationError(
                "Choose a Role OR tick at least one direct Permission."
            )

        if role_ref:
            if service and role_ref.service_id != service.id:
                raise forms.ValidationError(
                    "Selected role does not belong to the selected service."
                )
            cleaned_data["role"] = role_ref.role_code
            cleaned_data["actions"] = list(
                role_ref.permissions.filter(status=1).order_by("action").values_list("action", flat=True)
            )
        else:
            cleaned_data["role"] = ""
            cleaned_data["actions"] = sorted(set(permissions_direct))

        service_for_scope = service or getattr(role_ref, "service", None)
        is_fc = service_for_scope is not None and is_farmcalendar(
            service_for_scope.service_code, service_for_scope.service_name
        )

        if is_fc:
            if scope_type == "farm":
                if not scope_farms:
                    raise forms.ValidationError("Select at least one farm.")
                cleaned_data["_selected_scopes"] = scope_farms
                cleaned_data["scope_id"] = scope_farms[0].resource_id
            elif scope_type == "parcel":
                if not scope_parcels:
                    raise forms.ValidationError("Select at least one parcel.")
                cleaned_data["_selected_scopes"] = scope_parcels
                cleaned_data["scope_id"] = scope_parcels[0].resource_id
            else:
                raise forms.ValidationError(
                    "Farm Calendar grants require a scope (farm or parcel)."
                )
        else:
            cleaned_data["scope_type"] = None
            cleaned_data["scope_id"] = None
            cleaned_data["_selected_scopes"] = []

        return cleaned_data


@admin.register(ServiceScopeAssignment)
class ServiceScopeAssignmentAdmin(
    NoBulkHardDeleteMixin, TenantScopedAdminMixin, HideDeletedByDefaultMixin, StatusBadgeMixin, SoftDeleteActions,
    ActivateDeactivateActions, CSVExportMixin, admin.ModelAdmin,
):
    """Grants: a user's role or direct actions on a service, for Farm Calendar per farm or parcel.

    Tenant admins see and grant only within their own tenant. Picking several farms or parcels on a new grant creates
    one row for each.
    """
    form = ServiceScopeAssignmentAdminForm
    list_display = ("tenant_display", "subject_display", "service_code", "role_display", "scope_type", "scope_display", "actions_display", "status_badge", "updated_at")
    list_filter = ("status", ("tenant", TenantCodeListFilter), "service", "scope_type", "role_ref", "updated_at", "created_at")
    search_fields = ("service__service_code", "service__service_name", "user__username", "user__email", "scope_id")
    autocomplete_fields = ()
    ordering = ("service__service_code", "scope_type", "scope_id")
    list_per_page = 50
    date_hierarchy = "created_at"
    readonly_fields = ("deleted_at", "created_at", "updated_at")
    actions = ("mark_active", "mark_inactive", "soft_delete_selected", "restore_selected", "export_as_csv")
    EXPORT_FIELDS = (
        "tenant.code", "service.service_code", "user.username", "group.name", "role", "actions",
        "scope_type", "scope_id", "status", "created_at", "updated_at", "deleted_at"
    )
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "status",
                    "tenant",
                    "service",
                    "subject_user",
                    "user",
                    "scope_type",
                    "scope_farms",
                    "scope_parcels",
                    "scope_id",
                )
            },
        ),
        (
            "Permissions",
            {
                "description": (
                    "Choose ONE of the following: either a preset Role "
                    "(RBAC) or tick permissions directly (OBAC)."
                ),
                "fields": (
                    "role_ref",
                    "permissions_direct",
                    "role",
                    "actions",
                ),
            },
        ),
        (
            "Lifecycle",
            {
                "fields": ("deleted_at", "created_at", "updated_at"),
            },
        ),
    )

    class Media:
        js = ("aegis/admin/service_scope_assignment.js",)

    @admin.display(description="Subject")
    def subject_display(self, obj):
        """The user the grant is for (e-mail, else username), or '-'."""
        if obj.user_id:
            return obj.user.email or obj.user.username
        return "-"

    @admin.display(description="Tenant")
    def tenant_display(self, obj):
        """The grant's tenant code, or '-'."""
        return obj.tenant.code if obj.tenant_id else "-"

    @admin.display(description="Service")
    def service_code(self, obj):
        """The grant's service code."""
        return obj.service.service_code

    @admin.display(description="Role")
    def role_display(self, obj):
        """The preset role's name, else the role text, else '-'."""
        if obj.role_ref_id:
            return obj.role_ref.role_name
        return obj.role or "-"

    @admin.display(description="Actions")
    def actions_display(self, obj):
        """The granted actions, comma-separated."""
        if isinstance(obj.actions, list):
            return ", ".join(obj.actions)
        return "-"

    @admin.display(description="Scope")
    def scope_display(self, obj):
        """The farm or parcel by name (a parcel with its farm) and id; the bare scope when it isn't cached."""
        if not hasattr(obj, "scope_cached"):
            obj = self._with_scope_names(type(obj).objects.filter(pk=obj.pk)).get()
        if not obj.scope_cached:
            return f"{obj.scope_type}:{obj.scope_id}"

        if obj.scope_type == "farm":
            return f"{obj.scope_name or '-'} [{obj.scope_id}]"

        parcel_name = obj.scope_name or str(obj.scope_id)
        return f"{parcel_name} ({obj.scope_farm_name or '-'}) [{obj.scope_id}]"

    @staticmethod
    def _with_scope_names(qs):
        """
        Adds the cached name of each row's farm or parcel, and a parcel's farm name, in the same query, so the list
        page doesn't query once or twice per row: scope_cached (the record is cached), scope_name, scope_farm_name.
        """
        scope = FarmCalendarResourceCache.objects.filter(
            resource_type=OuterRef("scope_type"), resource_id=OuterRef("scope_id")
        ).order_by("pk")
        farm = FarmCalendarResourceCache.objects.filter(
            resource_type="farm", resource_id=OuterRef("scope_farm_id")
        ).order_by("pk")
        return qs.annotate(
            scope_cached=Exists(scope),
            scope_name=Subquery(scope.values("name")[:1]),
            scope_farm_id=Subquery(scope.values("farm_id")[:1]),
        ).annotate(scope_farm_name=Subquery(farm.values("name")[:1]))

    def get_queryset(self, request):
        """The rows of TenantScopedAdminMixin with service, user, role and the scope names loaded in the same query."""
        qs = super().get_queryset(request)
        return self._with_scope_names(qs.select_related("service", "user", "role_ref"))

    def get_form(self, request, obj=None, change=False, **kwargs):
        """Pass the request to the form, which limits its choices; a tenant admin's tenant is fixed."""
        defaults = {"form": self.form}
        defaults.update(kwargs)
        form_class = super().get_form(request, obj, change=change, **defaults)
        admin_request = request

        class RequestAwareServiceScopeAssignmentForm(form_class):
            def __init__(self, *args, **inner_kwargs):
                inner_kwargs["request"] = admin_request
                super().__init__(*args, **inner_kwargs)

        form = RequestAwareServiceScopeAssignmentForm
        self._disable_related_widget_controls(form, "tenant")
        # The service list is limited to Farm Calendar in formfield_for_foreignkey, and the form itself
        # limits roles, users, farms and parcels to the tenant (it gets the request above). Only the
        # tenant field is set here: a tenant admin can grant in their own tenant only.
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
        """Limit the service choice to active Farm Calendar services."""
        if db_field.name == "service":
            kwargs["queryset"] = fc_service_queryset(
                ServiceMaster.objects.filter(status=1)
            ).order_by("service_code")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        """Tenant admins save into their own tenant and only for users of it.

        A new grant with several farms or parcels is saved as one row per farm or parcel, all with the same user and
        actions.
        """
        if not request.user.is_superuser:
            obj.tenant = request.user.tenant
            if obj.user_id and getattr(obj.user, "tenant_id", None) != request.user.tenant_id:
                raise forms.ValidationError("You can only assign roles to users in your tenant.")

        if change:
            super().save_model(request, obj, form, change)
            return

        selected_scopes = list(form.cleaned_data.get("_selected_scopes") or [])
        scope_type = form.cleaned_data.get("scope_type")
        if not selected_scopes:
            super().save_model(request, obj, form, change)
            return

        first = selected_scopes[0]
        obj.scope_type = scope_type
        obj.scope_id = first.resource_id
        obj.save()

        ServiceScopeAssignment.objects.bulk_create([
            ServiceScopeAssignment(
                tenant=obj.tenant,
                service=obj.service,
                user=obj.user,
                role_ref=obj.role_ref,
                role=obj.role,
                actions=obj.actions,
                scope_type=scope_type,
                scope_id=extra.resource_id,
                status=obj.status,
            )
            for extra in selected_scopes[1:]
        ])
        if len(selected_scopes) > 1:
            self.message_user(
                request,
                f"Created {len(selected_scopes)} grant rows ({scope_type} × user).",
                level=messages.SUCCESS,
            )


@admin.register(FarmCalendarResourceCache)
class FarmCalendarResourceCacheAdmin(
    NoBulkHardDeleteMixin, TenantScopedAdminMixin, HideDeletedByDefaultMixin, StatusBadgeMixin, SoftDeleteActions,
    ActivateDeactivateActions, CSVExportMixin, admin.ModelAdmin,
):
    """GateKeeper's copy of Farm Calendar farms and parcels; opening the list refreshes a stale copy.

    Rows cannot be added, deleted or saved through forms; tenant admins see only their tenant's rows.
    """
    list_display = ("tenant_display", "resource_type", "resource_display", "parent_farm_display", "status_badge", "synced_at")
    list_filter = ("status", ("tenant", TenantCodeListFilter), "resource_type", "synced_at")
    search_fields = ("resource_id", "name", "farm_id")
    ordering = ("resource_type", "name", "resource_id")
    list_per_page = 100
    date_hierarchy = "synced_at"
    readonly_fields = (
        "status", "resource_type", "resource_id", "name", "farm_id", "payload",
        "synced_at", "created_at", "updated_at", "deleted_at",
    )
    actions = ("mark_active", "mark_inactive", "soft_delete_selected", "restore_selected", "export_as_csv")
    EXPORT_FIELDS = (
        "tenant.code", "resource_type", "resource_id", "name", "farm_id", "status",
        "synced_at", "created_at", "updated_at", "deleted_at"
    )

    @admin.display(description="Tenant")
    def tenant_display(self, obj):
        """The cached record's tenant code, or '-'."""
        return obj.tenant.code if obj.tenant_id else "-"

    @admin.display(description="Resource")
    def resource_display(self, obj):
        """The farm or parcel name and its id."""
        label = obj.name or "-"
        return f"{label} [{obj.resource_id}]"

    @admin.display(description="Parent Farm")
    def parent_farm_display(self, obj):
        """A farm's own name; for a parcel, its farm's name and id; '-' when unknown."""
        if obj.resource_type == "farm":
            return obj.name or "-"
        if not obj.farm_id:
            return "-"
        if hasattr(obj, "parent_farm_name"):
            farm_name = obj.parent_farm_name
        else:
            farm_name = FarmCalendarResourceCache.objects.filter(
                resource_type="farm",
                resource_id=obj.farm_id,
            ).values_list("name", flat=True).first()
        return f"{farm_name or '-'} [{obj.farm_id}]"

    def get_queryset(self, request):
        """The rows of TenantScopedAdminMixin with each parcel's farm name loaded in the same query."""
        parent = FarmCalendarResourceCache.objects.filter(
            resource_type="farm", resource_id=OuterRef("farm_id")
        ).order_by("pk")
        return super().get_queryset(request).annotate(parent_farm_name=Subquery(parent.values("name")[:1]))

    def changelist_view(self, request, extra_context=None):
        """Refresh the copy from Farm Calendar first if over an hour old; show the counts or the error."""
        try:
            refresh = ensure_farmcalendar_catalog_fresh(ttl_seconds=3600, timeout=10)
            if refresh["synced"]:
                result = refresh["result"] or {}
                self.message_user(
                    request,
                    "FarmCalendar catalog refreshed from FC: "
                    f"farms={result.get('farms', 0)} "
                    f"parcels={result.get('parcels', 0)} "
                    f"deactivated_scope_assignments={result.get('deactivated_scope_assignments', 0)}",
                    level=messages.INFO,
                )
        except Exception:
            # The page still opens with the cached copy; the reason (which may name internal addresses) goes to the log.
            LOG.warning("FarmCalendar catalog auto-refresh from the admin failed", exc_info=True)
            self.message_user(
                request,
                "FarmCalendar catalog auto-refresh failed; the page shows the cached copy. The reason is in the GateKeeper log.",
                level=messages.WARNING,
            )
        return super().changelist_view(request, extra_context=extra_context)

    def has_add_permission(self, request):
        """No one adds rows here: the cache is filled from Farm Calendar."""
        return False

    def has_delete_permission(self, request, obj=None):
        """No one deletes rows here: the sync deactivates what Farm Calendar no longer has."""
        return False

    def has_change_permission(self, request, obj=None):
        """True only for GET, HEAD and OPTIONS requests, so rows can be opened but never saved."""
        return request.method in ("GET", "HEAD", "OPTIONS")
