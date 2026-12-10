"""
Admin pages for tenants and user accounts, Django's groups (hidden from the menu, kept for group
autocompletes), and the admin sign-in form.
"""
from django import forms
from django.core.exceptions import ValidationError
from django.contrib import admin
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import Group

from aegis.admin.mixins import (
    ActivateDeactivateActions, BoolBadgeMixin, CSVExportMixin, HideDeletedByDefaultMixin, NoBulkHardDeleteMixin,
    ReleasingSoftDeleteActions, StatusBadgeMixin, SuperuserOnlyAdminMixin, TenantCodeListFilter,
    TenantScopedAdminMixin,
)
from aegis.models import DefaultAuthUserExtend, Tenant
from aegis.throttles import check_login_allowed, clear_login_failures, register_login_failure


class HiddenGroupAdmin(admin.ModelAdmin):
    """Django auth groups, hidden from the admin menu; its search fields serve group autocompletes."""
    search_fields = ("name",)
    ordering = ("name",)

    def get_model_perms(self, request):
        """No rights shown, so groups are left out of the admin index."""
        return {}


try:
    admin.site.unregister(Group)
except admin.sites.NotRegistered:
    pass

admin.site.register(Group, HiddenGroupAdmin)


class GKAdminAuthenticationForm(AdminAuthenticationForm):
    """Admin sign-in form: the username field says "Username or Email", and the sign-in lockout applies.

    The lockout is the one of the sign-in API and page (aegis.throttles): failures counted per name and address, per
    name and per address; while one count is at its limit even the right password is refused.
    """
    username = forms.CharField(
        label="Username or Email",
        widget=forms.TextInput(attrs={"autofocus": True}),
    )

    def clean(self):
        """Refuses while locked out, counts a failed sign-in, and clears the counts after a successful one."""
        username = self.cleaned_data.get("username")
        password = self.cleaned_data.get("password")
        if not (username and password):
            return super().clean()

        allowed, retry_after = check_login_allowed(self.request, identifier=username)
        if not allowed:
            raise ValidationError(
                "Too many sign-in attempts. Try again in %(seconds)s seconds.",
                code="locked",
                params={"seconds": retry_after},
            )
        try:
            cleaned = super().clean()
        except ValidationError:
            register_login_failure(self.request, identifier=username)
            raise
        clear_login_failures(self.request, identifier=username)
        return cleaned


@admin.register(Tenant)
class TenantAdmin(
    NoBulkHardDeleteMixin, SuperuserOnlyAdminMixin, HideDeletedByDefaultMixin, StatusBadgeMixin,
    ReleasingSoftDeleteActions, ActivateDeactivateActions, CSVExportMixin, admin.ModelAdmin,
):
    """Tenants (organisations).

    Only platform admins see this page. Soft delete renames the code, slug and name so they can be used again; deleted
    tenants are hidden unless filtered by status.
    """
    list_display = ("code", "slug", "name", "status_badge", "updated_at")
    list_filter = ("status", "updated_at", "created_at")
    search_fields = ("code", "slug", "name")
    ordering = ("code",)
    list_per_page = 50
    date_hierarchy = "created_at"
    readonly_fields = ("deleted_at", "created_at", "updated_at")
    actions = ("mark_active", "mark_inactive", "soft_delete_selected", "restore_selected", "export_as_csv")
    EXPORT_FIELDS = ("code", "slug", "name", "status", "created_at", "updated_at", "deleted_at")

    soft_delete_message = "{count} tenant record(s) soft-deleted and identifiers released."

@admin.register(DefaultAuthUserExtend)
class DefaultAuthUserExtendAdmin(
    NoBulkHardDeleteMixin, TenantScopedAdminMixin, HideDeletedByDefaultMixin, UserAdmin, CSVExportMixin,
    StatusBadgeMixin, BoolBadgeMixin, ReleasingSoftDeleteActions, ActivateDeactivateActions,
):
    """
        Polished user admin for DefaultAuthUserExtend (inherits BaseModel):
        - Status badge, soft-delete/restore, activate/deactivate
        - CSV export
        - Self-edit safety
        """
    list_display = (
        'email',
        'first_name',
        'last_name',
        'tenant_display',
        'platform_admin_display',
        'is_tenant_admin',
        'is_read_only',
        'uuid',
        'status_badge',
        'date_joined',
        'last_login',
    )
    list_display_links = ('email',)
    search_fields = ('email', 'first_name', 'last_name', 'username', 'uuid')
    list_filter = ('status', ('tenant', TenantCodeListFilter), 'is_tenant_admin', 'is_read_only', 'is_active', 'is_staff', 'is_superuser', 'date_joined', 'last_login')
    ordering = ('email',)
    date_hierarchy = 'date_joined'
    list_per_page = 50

    # System fields read-only; deleted_at set via soft delete action
    readonly_fields = ('deleted_at', 'created_at', 'updated_at')
    fieldsets = UserAdmin.fieldsets
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("username", "email", "tenant", "is_tenant_admin", "is_read_only", "password1", "password2"),
            },
        ),
        (
            "Permissions",
            {
                "fields": ("is_active", "is_staff"),
            },
        ),
        (
            "Lifecycle",
            {"fields": ("status", "deleted_at", "created_at", "updated_at")}
        ),
    )

    actions = ("mark_active", "mark_inactive", "soft_delete_selected", "restore_selected", "export_as_csv")
    EXPORT_FIELDS = ("email", "first_name", "last_name", "username",
                     "tenant.code", "is_tenant_admin", "is_read_only",
                     "uuid", "status", "is_active", "is_staff", "is_superuser",
                     "date_joined", "last_login", "created_at", "updated_at", "deleted_at")

    def get_fieldsets(self, request, obj=None):
        """Drop groups and user permissions, and is_superuser for non-platform admins.

        On the edit form add tenant, is_tenant_admin and is_read_only to Permissions; add a Lifecycle section if
        missing.
        """
        base = super().get_fieldsets(request, obj)
        cleaned = []
        has_lifecycle = False
        is_add_form = obj is None
        for name, opts in base:
            opts = dict(opts)
            fields = opts.get('fields', ())
            if name == "Lifecycle":
                has_lifecycle = True
            if isinstance(fields, (list, tuple)):
                fields = tuple(
                    f for f in fields
                    if f not in {'user_permissions', 'groups'}
                    and (request.user.is_superuser or f != 'is_superuser')
                )
                if name == "Permissions" and not is_add_form:
                    fields = tuple(fields) + ("tenant", "is_tenant_admin", "is_read_only")
                opts['fields'] = fields
            cleaned.append((name, opts))
        if not has_lifecycle:
            cleaned.append((
                "Lifecycle",
                {"fields": ("status", "deleted_at", "created_at", "updated_at")}
            ))
        return tuple(cleaned)

    @admin.display(description="Tenant")
    def tenant_display(self, obj):
        """The account's tenant code, or '-'."""
        if not obj.tenant_id:
            return "-"
        return f"{obj.tenant.code}"

    @admin.display(description="Platform Admin", boolean=False)
    def platform_admin_display(self, obj):
        """Whether the account is a platform admin (superuser), as a label."""
        return self.bool_badge(bool(getattr(obj, "is_superuser", False)), true_label="Yes", false_label="No")

    def get_readonly_fields(self, request, obj=None):
        """Timestamps are always read-only; email, username and user permissions too on one's own account."""
        base = super().get_readonly_fields(request, obj)
        ro = set(base) | {"deleted_at", "created_at", "updated_at"}
        if obj is not None and obj == request.user:
            ro |= {"email", "username", "user_permissions"}
        return tuple(sorted(ro))

    def get_form(self, request, obj=None, change=False, **kwargs):
        """Require email and remove the related links beside tenant.

        Platform admins pick any active tenant; tenant admins get their own tenant fixed and cannot change is_staff or
        is_superuser.
        """
        form = super().get_form(request, obj, change=change, **kwargs)
        self._disable_related_widget_controls(form, "tenant")
        if "email" in form.base_fields:
            form.base_fields["email"].required = True
            form.base_fields["email"].help_text = "Required. Must be unique."
        if "tenant" in form.base_fields:
            if request.user.is_superuser:
                form.base_fields["tenant"].queryset = Tenant.objects.filter(status=1).order_by("code")
            else:
                form.base_fields["tenant"].queryset = Tenant.objects.filter(id=request.user.tenant_id, status=1)
                form.base_fields["tenant"].initial = request.user.tenant_id
                form.base_fields["tenant"].disabled = True
        if not request.user.is_superuser and "is_superuser" in form.base_fields:
            form.base_fields["is_superuser"].disabled = True
        if not request.user.is_superuser and "is_staff" in form.base_fields:
            form.base_fields["is_staff"].disabled = True
        return form

    def save_model(self, request, obj, form, change):
        """Strip and require the email; tenant admins save users into their tenant, never as superusers."""
        obj.email = (obj.email or "").strip()
        if not obj.email:
            raise forms.ValidationError("Email is required.")
        if not request.user.is_superuser:
            obj.tenant = request.user.tenant
            obj.is_superuser = False
        super().save_model(request, obj, form, change)

    soft_delete_message = "{count} user record(s) soft-deleted and login identifiers released."

    # Show all (including deleted); default manager already does that
    def get_queryset(self, request):
        """Add select_related(); the mixins still apply the tenant filter and hide deleted rows by default."""
        qs = super().get_queryset(request)
        return qs.select_related()

    def has_delete_permission(self, request, obj=None):
        """Non-platform admins cannot delete their own account; otherwise the tenant rule applies."""
        if obj is not None and obj == request.user and not request.user.is_superuser:
            return False
        return super().has_delete_permission(request, obj=obj)
