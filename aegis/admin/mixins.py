"""
Building blocks of the admin pages: status badges, activate/deactivate and soft-delete actions, CSV export,
hiding deleted rows by default, the tenant-code list filter, and the access rules (platform admins only,
hidden from the menu, or tenant-scoped).
"""
from django.contrib import admin, messages
from django.utils import timezone
from django.utils.html import format_html


class TenantCodeListFilter(admin.RelatedFieldListFilter):
    """Keep tenant changelist filters compact by showing the tenant code only."""

    def field_choices(self, field, request, model_admin):
        """List every tenant, soft-deleted ones included, as (id, code) in admin ordering or by code."""
        remote_model = field.remote_field.model
        ordering = self.field_admin_ordering(field, request, model_admin) or ("code",)
        return [
            (tenant.pk, tenant.code)
            for tenant in remote_model._default_manager.order_by(*ordering)
        ]


class StatusBadgeMixin:
    """
    Renders a coloured pill for a 'status' IntegerField with choices like:
      1=Active, 0=Inactive, 2=Deleted
    """
    STATUS_COLOURS = {1: "#16a34a", 0: "#ef4444", 2: "#6b7280"}  # green/red/grey

    @admin.display(description="Status")
    def status_badge(self, obj):
        """The row's status as a coloured label: Active, Inactive or Deleted."""
        value = getattr(obj, "status", None)
        labels = dict(getattr(obj, "STATUS_CHOICES", [])) if hasattr(obj, "STATUS_CHOICES") else {
            1: "Active", 0: "Inactive", 2: "Deleted"
        }
        return format_html(
            '<span style="padding:2px 8px;border-radius:12px;background:{bg};color:#fff;">{text}</span>',
            bg=self.STATUS_COLOURS.get(value, "#6b7280"),
            text=labels.get(value, value),
        )

class BoolBadgeMixin:
    """Show boolean values as coloured badges."""
    @staticmethod
    def bool_badge(value: bool, true_label="Yes", false_label="No"):
        """A yes/no value as a green or red label."""
        colour = "#16a34a" if value else "#ef4444"
        label = true_label if value else false_label
        return format_html(
            '<span style="padding:2px 8px;border-radius:12px;background:{bg};color:#fff;">{text}</span>',
            bg=colour,
            text=label,
        )

class ActivateDeactivateActions(admin.ModelAdmin):
    """Bulk activate/deactivate by setting status=1/0."""
    @admin.action(description="Mark selected as Active")
    def mark_active(self, request, queryset):
        """Set status 1 (active) and clear deleted_at; soft-deleted rows become active too."""
        updated = queryset.update(status=1, deleted_at=None)
        self.message_user(request, f"{updated} record(s) marked Active.", level=messages.SUCCESS)

    @admin.action(description="Mark selected as Inactive")
    def mark_inactive(self, request, queryset):
        """Set status 0 (inactive) on the selected rows."""
        updated = queryset.update(status=0)
        self.message_user(request, f"{updated} record(s) marked Inactive.", level=messages.WARNING)


class SoftDeleteActions(admin.ModelAdmin):
    """Soft delete / restore using BaseModel fields."""
    @admin.action(description="Soft delete selected")
    def soft_delete_selected(self, request, queryset):
        """Set status 2 and deleted_at on selected rows not already deleted; no row is removed."""
        updated = queryset.exclude(status=2).update(status=2, deleted_at=timezone.now())
        self.message_user(request, f"{updated} record(s) soft-deleted.", level=messages.WARNING)

    @admin.action(description="Restore selected (set Active)")
    def restore_selected(self, request, queryset):
        """Set status 1 and clear deleted_at; other fields, such as released identifiers, are unchanged."""
        updated = queryset.update(status=1, deleted_at=None)
        self.message_user(request, f"{updated} record(s) restored.", level=messages.SUCCESS)


class NoBulkHardDeleteMixin:
    """Takes away Django's bulk "Delete selected" action, so records are soft-deleted instead."""

    def get_actions(self, request):
        """The page's actions without Django's "Delete selected"."""
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


class ReleasingSoftDeleteActions(SoftDeleteActions):
    """
    Soft delete through each record's own soft_delete(), which also releases its unique
    identifiers (names, codes, login names) so they can be used again.
    """
    soft_delete_message = "{count} record(s) soft-deleted and identifiers released."

    @admin.action(description="Soft delete selected")
    def soft_delete_selected(self, request, queryset):
        """Call soft_delete() on each selected row that is not already deleted, one row at a time."""
        updated = 0
        for obj in queryset.exclude(status=2):
            obj.soft_delete()
            updated += 1
        self.message_user(
            request,
            self.soft_delete_message.format(count=updated),
            level=messages.WARNING,
        )


class HideDeletedByDefaultMixin:
    """Hide soft-deleted rows from changelists unless the admin explicitly filters for a specific status."""
    deleted_status_value = "2"

    def get_queryset(self, request):
        """Leave out status 2 rows unless the request filters on a status (0, 1 or 2)."""
        qs = super().get_queryset(request)
        if request.GET.get("status__exact") in {"0", "1", "2"}:
            return qs
        return qs.exclude(status=2)


class CSVExportMixin:
    """
    Minimal CSV export. In each admin class set:
      EXPORT_FIELDS = ("field1", "related.field2", ...)
    """
    EXPORT_FIELDS: tuple[str, ...] = ()

    @admin.action(description="Export selected to CSV")
    def export_as_csv(self, request, queryset):
        """Return the selected rows as a CSV download, one column per EXPORT_FIELDS entry.

        Dotted paths follow related objects and callables are called; missing values give empty cells.
        """
        import csv
        from django.http import HttpResponse

        if not self.EXPORT_FIELDS:
            self.message_user(request, "No EXPORT_FIELDS defined.", level=messages.ERROR)
            return

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="{queryset.model.__name__.lower()}_export.csv"'
        writer = csv.writer(response)
        writer.writerow(self.EXPORT_FIELDS)

        for obj in queryset:
            row = []
            for path in self.EXPORT_FIELDS:
                value = obj
                for part in path.split("."):
                    value = getattr(value, part, "")
                    if callable(value):
                        value = value()
                row.append(value)
            writer.writerow(row)
        return response


class SuperuserOnlyAdminMixin:
    """Only active platform admins see this page in the menu or may view, add, change or delete rows."""
    def has_module_permission(self, request):
        """Shown in the menu to active platform admins only."""
        return bool(request.user and request.user.is_active and request.user.is_superuser)

    def has_view_permission(self, request, obj=None):
        """Only active platform admins may view rows."""
        return bool(request.user and request.user.is_active and request.user.is_superuser)

    def has_add_permission(self, request):
        """Only active platform admins may add rows."""
        return bool(request.user and request.user.is_active and request.user.is_superuser)

    def has_change_permission(self, request, obj=None):
        """Only active platform admins may change rows."""
        return bool(request.user and request.user.is_active and request.user.is_superuser)

    def has_delete_permission(self, request, obj=None):
        """Only active platform admins may delete rows."""
        return bool(request.user and request.user.is_active and request.user.is_superuser)


class HiddenAdminMixin:
    """Hides a page from the admin index and menu for everyone; view and edit rights are not changed."""
    def get_model_perms(self, request):
        """No rights shown, so the page is left out of the admin index."""
        return {}

    def has_module_permission(self, request):
        """Never shown in the menu."""
        return False


class TenantScopedAdminMixin:
    """Opens a page to platform admins and tenant admins.

    Tenant admins see and change only rows of their own tenant (found through tenant_field_name), and rows they save go
    into their tenant. Other users get no rows.
    """
    tenant_field_name = "tenant"

    @staticmethod
    def _disable_related_widget_controls(form, *field_names):
        for field_name in field_names:
            if field_name not in getattr(form, "base_fields", {}):
                continue
            widget = form.base_fields[field_name].widget
            for attr_name in ("can_add_related", "can_change_related", "can_delete_related", "can_view_related"):
                if hasattr(widget, attr_name):
                    setattr(widget, attr_name, False)

    def _is_tenant_admin(self, request):
        return bool(
            request.user
            and request.user.is_active
            and getattr(request.user, "is_tenant_admin", False)
            and getattr(request.user, "tenant_id", None)
        )

    def _tenant_filter_kwargs(self, request):
        tenant_field = self.tenant_field_name
        return {f"{tenant_field}_id": request.user.tenant_id}

    def _filter_foreignkey_queryset(self, request, db_field, queryset):
        if request.user.is_superuser or queryset is None:
            return queryset

        model_name = db_field.remote_field.model._meta.model_name
        if model_name == "tenant":
            return queryset.filter(id=request.user.tenant_id)
        if hasattr(db_field.remote_field.model, "tenant_id"):
            return queryset.filter(tenant_id=request.user.tenant_id)
        return queryset

    def get_queryset(self, request):
        """Platform admins get all rows, tenant admins their own tenant's rows, everyone else none."""
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            return qs
        if self._is_tenant_admin(request):
            return qs.filter(**self._tenant_filter_kwargs(request))
        return qs.none()

    def has_module_permission(self, request):
        """Show the page in the menu to active platform admins and tenant admins."""
        return bool(request.user and request.user.is_active and (request.user.is_superuser or self._is_tenant_admin(request)))

    def has_view_permission(self, request, obj=None):
        """Platform admins may view any row; tenant admins only rows of their own tenant."""
        if request.user.is_superuser:
            return True
        if not self._is_tenant_admin(request):
            return False
        if obj is None:
            return True
        return getattr(obj, f"{self.tenant_field_name}_id", None) == request.user.tenant_id

    def has_add_permission(self, request):
        """Active platform admins and tenant admins (with a tenant) may add rows."""
        return bool(request.user and request.user.is_active and (request.user.is_superuser or self._is_tenant_admin(request)))

    def has_change_permission(self, request, obj=None):
        """Same rule as viewing: tenant admins may change only their own tenant's rows."""
        return self.has_view_permission(request, obj=obj)

    def has_delete_permission(self, request, obj=None):
        """Same rule as viewing: tenant admins may delete only their own tenant's rows."""
        return self.has_view_permission(request, obj=obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        """For non-platform admins, narrow a passed-in choice queryset to their tenant and its rows."""
        queryset = kwargs.get("queryset")
        filtered = self._filter_foreignkey_queryset(request, db_field, queryset)
        if filtered is not None:
            kwargs["queryset"] = filtered
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        """For anyone but a platform admin, set the row's tenant to their own tenant before saving."""
        if not request.user.is_superuser:
            setattr(obj, self.tenant_field_name, request.user.tenant)
        super().save_model(request, obj, form, change)
