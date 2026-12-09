"""
Tests of the admin's list actions, run as a platform admin through the admin pages: activate and deactivate, soft
delete and restore (with released identifiers for tenants), CSV export, deleted rows hidden by default, and no bulk
hard delete where records must be kept.
"""
import csv
import io
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse

from aegis.models import RegisteredService, ServiceMaster, ServiceRole, Tenant


class AdminActionsTestCase(TestCase):
    def setUp(self):
        self.superuser = get_user_model().objects.create_superuser(username="su", email="su@example.com",
                                                                   password=None)
        self.client.force_login(self.superuser)

    def run_action(self, model, action, rows, status=None):
        """Runs a list action; deleted rows are only listed (and so only selectable) under the status filter."""
        url = reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist")
        if status is not None:
            url += f"?status__exact={status}"
        return self.client.post(url, {"action": action, "_selected_action": [row.pk for row in rows]})


class StatusActionsTests(AdminActionsTestCase):
    def setUp(self):
        super().setUp()
        self.rows = [RegisteredService.objects.create(base_url="http://127.0.0.1:8002/", service_name="pdm",
                                                      endpoint=f"api/v1/x{i}/", methods=["GET"]) for i in range(3)]

    def statuses(self):
        return [RegisteredService.objects.get(pk=row.pk).status for row in self.rows]

    def test_deactivate_and_activate(self):
        self.run_action(RegisteredService, "mark_inactive", self.rows[:2])
        self.assertEqual(self.statuses(), [0, 0, 1])
        self.run_action(RegisteredService, "mark_active", self.rows[:1])
        self.assertEqual(self.statuses(), [1, 0, 1])

    def test_soft_delete_keeps_the_rows_and_restore_brings_them_back(self):
        self.run_action(RegisteredService, "soft_delete_selected", self.rows[1:])
        self.assertEqual(self.statuses(), [1, 2, 2])
        self.assertIsNotNone(RegisteredService.objects.get(pk=self.rows[1].pk).deleted_at)
        self.run_action(RegisteredService, "restore_selected", self.rows[2:], status=2)
        restored = RegisteredService.objects.get(pk=self.rows[2].pk)
        self.assertEqual((restored.status, restored.deleted_at), (1, None))

    def test_a_soft_deleted_row_keeps_its_first_deletion_time(self):
        self.run_action(RegisteredService, "soft_delete_selected", self.rows[:1])
        first = RegisteredService.objects.get(pk=self.rows[0].pk).deleted_at
        self.run_action(RegisteredService, "soft_delete_selected", self.rows[:1], status=2)
        self.assertEqual(RegisteredService.objects.get(pk=self.rows[0].pk).deleted_at, first)

    def test_deleted_rows_are_hidden_unless_the_list_is_filtered_on_status(self):
        RegisteredService.objects.filter(pk=self.rows[0].pk).update(status=2)
        page = admin.site._registry[RegisteredService]
        request = RequestFactory().get("/admin/")
        request.user = self.superuser
        self.assertNotIn(self.rows[0], page.get_queryset(request))
        request = RequestFactory().get("/admin/", {"status__exact": "2"})
        request.user = self.superuser
        self.assertEqual(list(page.get_queryset(request).filter(pk=self.rows[0].pk)), [self.rows[0]])


class ReleasingSoftDeleteTests(AdminActionsTestCase):
    def test_a_deleted_tenants_code_slug_and_name_can_be_used_again(self):
        tenant = Tenant.objects.create(code="farmco", slug="farmco", name="Farm Co")
        self.run_action(Tenant, "soft_delete_selected", [tenant])
        tenant.refresh_from_db()
        self.assertEqual(tenant.status, 2)
        self.assertTrue(tenant.code.startswith("deleted__") and tenant.code.endswith("farmco"))
        Tenant.objects.create(code="farmco", slug="farmco", name="Farm Co")
        self.run_action(Tenant, "soft_delete_selected", [tenant], status=2)
        self.assertEqual(Tenant.objects.get(pk=tenant.pk).code, tenant.code)


class ExportAndBulkDeleteTests(AdminActionsTestCase):
    def test_csv_export_follows_related_fields(self):
        tenant = Tenant.objects.create(code="ta", slug="ta", name="A")
        service = ServiceMaster.objects.get_or_create(service_code="FC", defaults={"service_name": "Farm Calendar"})[0]
        own = ServiceRole.objects.create(tenant=tenant, service=service, role_code="crew", role_name="Crew")
        common = ServiceRole.objects.create(tenant=None, service=service, role_code="guest", role_name="Guest")
        response = self.run_action(ServiceRole, "export_as_csv", [own, common])
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertIn('filename="servicerole_export.csv"', response["Content-Disposition"])
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(rows[0][:4], ["tenant.code", "service.service_code", "role_code", "role_name"])
        self.assertEqual(sorted(row[:4] for row in rows[1:]), [["", "FC", "guest", "Guest"], ["ta", "FC", "crew", "Crew"]])

    def test_records_that_must_be_kept_cannot_be_bulk_deleted(self):
        request = RequestFactory().get("/admin/")
        request.user = self.superuser
        for model in (Tenant, ServiceMaster, ServiceRole):
            with self.subTest(model=model.__name__):
                actions = admin.site._registry[model].get_actions(request)
                self.assertNotIn("delete_selected", actions)
                self.assertIn("soft_delete_selected", actions)

    def test_status_badges(self):
        page = admin.site._registry[RegisteredService]
        self.assertIn("Active", page.status_badge(RegisteredService(status=1)))
        self.assertIn("#ef4444", page.status_badge(RegisteredService(status=0)))


class CatalogueRefreshTests(AdminActionsTestCase):
    def test_a_failed_refresh_is_logged_and_the_cached_copy_shown_without_internal_details(self):
        url = reverse("admin:aegis_farmcalendarresourcecache_changelist")
        failure = RuntimeError("http://10.0.0.5:8002/api/v1/Farm/ refused the connection")
        with patch("aegis.admin.scopes.ensure_farmcalendar_catalog_fresh", side_effect=failure), \
                self.assertLogs("aegis.admin.scopes", "WARNING") as logs:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The reason is in the GateKeeper log.")
        self.assertNotContains(response, "10.0.0.5")
        self.assertIs(logs.records[0].exc_info[1], failure)
