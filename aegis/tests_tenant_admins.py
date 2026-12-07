"""Tests of creating and updating tenant admin accounts (aegis.services.tenant_admins), as the commands use it."""
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.test import TestCase

from aegis.models import Tenant
from aegis.services.tenant_admins import create_or_update_tenant_admin, load_tenant_admin_rows

PASSWORD = "tenant-admin-test-only-9"


class CreateOrUpdateTenantAdminTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(code="sip01", slug="sip01", name="SIP 01")
        self.other = Tenant.objects.create(code="sip02", slug="sip02", name="SIP 02")

    def make(self, **values):
        fields = {"tenant_code": " SIP01 ", "username": "sip01_admin", "email": "Admin@Example.org", "password": PASSWORD}
        fields.update(values)
        return create_or_update_tenant_admin(**fields)

    def test_a_new_account_becomes_the_tenants_admin(self):
        user, tenant, created = self.make(first_name=" Ana ")
        self.assertTrue(created)
        self.assertEqual((tenant, user.tenant, user.email, user.first_name), (self.tenant, self.tenant, "admin@example.org", "Ana"))
        self.assertTrue(user.is_tenant_admin and user.is_staff and user.is_active)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.check_password(PASSWORD))

    def test_an_existing_account_of_the_tenant_is_updated_and_reactivated(self):
        existing = get_user_model().objects.create_user(username="old_name", email="admin@example.org",
                                                        password=None, tenant=self.tenant, last_name="Keep")
        existing.is_superuser, existing.is_active, existing.status = True, False, 2
        existing.save()
        user, _, created = self.make()
        self.assertFalse(created)
        self.assertEqual(user.pk, existing.pk)
        user.refresh_from_db()
        self.assertEqual((user.username, user.last_name, user.status, user.deleted_at), ("sip01_admin", "Keep", 1, None))
        self.assertTrue(user.is_active and user.is_tenant_admin)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.check_password(PASSWORD))

    def test_an_account_of_another_tenant_is_left_alone(self):
        theirs = get_user_model().objects.create_user(username="sip01_admin", email="x@example.org", password=None,
                                                      tenant=self.other)
        with self.assertRaisesMessage(CommandError, "already belongs to tenant 'sip02'"):
            self.make()
        theirs.refresh_from_db()
        self.assertEqual((theirs.tenant, theirs.is_tenant_admin), (self.other, False))

    def test_missing_values_and_unknown_or_inactive_tenants_are_refused(self):
        self.other.status = 0
        self.other.save()
        for values in ({"password": ""}, {"username": "  "}, {"tenant_code": "nope"}, {"tenant_code": "sip02"}):
            with self.subTest(values=values), self.assertRaises(CommandError):
                self.make(**values)
        self.assertFalse(get_user_model().objects.filter(username="sip01_admin").exists())


class LoadTenantAdminRowsTests(TestCase):
    def write(self, text):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "admins.csv"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_rows_are_read_as_dicts(self):
        path = self.write("tenant_code,username,email,password,first_name\nsip01,a1,a1@example.org,pw,Ana\n")
        self.assertEqual(load_tenant_admin_rows(path), [
            {"tenant_code": "sip01", "username": "a1", "email": "a1@example.org", "password": "pw", "first_name": "Ana"}])

    def test_a_missing_file_or_column_is_refused(self):
        with self.assertRaisesMessage(CommandError, "CSV file was not found"):
            load_tenant_admin_rows("/nonexistent/admins.csv")
        with self.assertRaisesMessage(CommandError, "missing required columns: email, password"):
            load_tenant_admin_rows(self.write("tenant_code,username\nsip01,a1\n"))
