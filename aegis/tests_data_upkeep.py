"""
Tests of how GateKeeper keeps its own data: the Farm Calendar cache (one bulk upsert after a write and in the full
sync), the services, actions and roles seeded at start-up, the actions a new service gets, and the admin pages that
show roles and grants.
"""
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase

from aegis.management.commands.initial_setup import ACTIONS, ROLES, SERVICES, Command
from aegis.models import (
    FarmCalendarResourceCache, PermissionMaster, ServiceMaster, ServiceRole, ServiceScopeAssignment, Tenant,
)
from aegis.services import fc_catalog_sync as sync

FARM_A, FARM_B = "aaaaaaaa-0000-4000-8000-000000000001", "aaaaaaaa-0000-4000-8000-000000000002"
PARCEL_A, PARCEL_B = "cccccccc-0000-4000-8000-000000000001", "cccccccc-0000-4000-8000-000000000002"


def cached(resource_id):
    return FarmCalendarResourceCache.objects.get(resource_id=resource_id)


class CacheAfterWriteTests(TestCase):
    def setUp(self):
        self.writer = Tenant.objects.create(code="w", slug="w", name="Writer")
        self.owner = Tenant.objects.create(code="o", slug="o", name="Owner")

    def test_new_records_get_the_writers_tenant_and_existing_ones_keep_theirs(self):
        FarmCalendarResourceCache.objects.create(resource_type="farm", resource_id=FARM_A, name="old", farm_id=FARM_A,
                                                 tenant=self.owner, status=0)
        payload = [
            {"@id": f"urn:farmcalendar:Farm:{FARM_A}", "@type": "Farm", "name": "Farm A"},
            {"@id": f"urn:farmcalendar:Parcel:{PARCEL_A}", "@type": "Parcel", "identifier": "P-1",
             "farm": {"@id": f"urn:farmcalendar:Farm:{FARM_A}"}},
        ]
        rows = sync.upsert_fc_cache_from_payload(payload, tenant=self.writer)
        self.assertEqual([(t, str(i)) for t, i in rows], [("farm", FARM_A), ("parcel", PARCEL_A)])
        farm, parcel = cached(FARM_A), cached(PARCEL_A)
        self.assertEqual((farm.name, farm.status, farm.tenant_id), ("Farm A", 1, self.owner.id))
        self.assertEqual((parcel.name, str(parcel.farm_id), parcel.tenant_id), ("P-1", FARM_A, self.writer.id))

    def test_the_last_copy_of_a_record_in_one_answer_wins(self):
        payload = [{"@id": FARM_B, "@type": "Farm", "name": "first"}, {"@id": FARM_B, "@type": "Farm", "name": "second"}]
        self.assertEqual(len(sync.upsert_fc_cache_from_payload(payload, tenant=None)), 2)
        self.assertEqual(cached(FARM_B).name, "second")
        self.assertEqual(FarmCalendarResourceCache.objects.filter(resource_id=FARM_B).count(), 1)

    def test_an_update_refreshes_synced_at(self):
        row = FarmCalendarResourceCache.objects.create(resource_type="farm", resource_id=FARM_A, farm_id=FARM_A)
        sync.upsert_fc_cache_from_payload({"@id": FARM_A, "@type": "Farm", "name": "again"})
        self.assertGreater(cached(FARM_A).synced_at, row.synced_at)
        self.assertGreater(cached(FARM_A).updated_at, row.updated_at)

    def test_an_id_that_is_not_a_uuid_stops_before_anything_is_written(self):
        payload = [{"@id": FARM_A, "@type": "Farm"}, {"@id": "urn:farmcalendar:Farm:not-a-uuid", "@type": "Farm"}]
        with self.assertRaises(ValidationError):
            sync.upsert_fc_cache_from_payload(payload)
        self.assertFalse(FarmCalendarResourceCache.objects.exists())

    def test_a_record_cached_meanwhile_by_another_request_is_updated(self):
        # Another request caches the farm after this one has looked: its first read misses the row, the insert
        # clashes, and the second try updates the row instead.
        FarmCalendarResourceCache.objects.create(resource_type="farm", resource_id=FARM_A, name="other request")
        real_filter, reads = FarmCalendarResourceCache.objects.filter, []

        def first_read_misses(*args, **kwargs):
            if "resource_id__in" in kwargs:
                reads.append(1)
                if len(reads) == 1:
                    return FarmCalendarResourceCache.objects.none()
            return real_filter(*args, **kwargs)

        with patch.object(FarmCalendarResourceCache.objects, "filter", side_effect=first_read_misses):
            sync.upsert_fc_cache_from_payload({"@id": FARM_A, "@type": "Farm", "name": "this request"})
        self.assertEqual(len(reads), 2)
        self.assertEqual(cached(FARM_A).name, "this request")
        self.assertEqual(FarmCalendarResourceCache.objects.filter(resource_id=FARM_A).count(), 1)

    def test_items_without_type_or_id_are_skipped(self):
        self.assertEqual(sync.upsert_fc_cache_from_payload([{"@type": "Farm"}, {"@id": FARM_A}, "x"]), [])
        self.assertEqual(sync.upsert_fc_cache_from_payload({"detail": "Not found."}), [])


class FullSyncTests(TestCase):
    def run_sync(self, farms, parcels):
        answers = {"Farm/": {"@graph": farms}, "FarmParcels/": {"@graph": parcels}}

        def get(url, **kwargs):
            return Mock(status_code=200, json=lambda: answers[url.rsplit("/v1/", 1)[-1]], raise_for_status=lambda: None)
        login = Mock(status_code=200, json=lambda: {"access": "token"}, raise_for_status=lambda: None)
        with patch.object(sync, "_normalize_fc_api_root", return_value="http://fc/api/v1/"), \
                patch.object(sync, "_get_fc_access_token", return_value="token"), \
                patch.object(sync.requests, "post", return_value=login), \
                patch.object(sync.requests, "get", side_effect=get):
            return sync.sync_farmcalendar_catalog()

    def test_farms_and_parcels_are_added_updated_and_gone_ones_deactivated_with_their_grants(self):
        service = ServiceMaster.objects.get_or_create(service_code="FC", defaults={"service_name": "Farm Calendar"})[0]
        user = get_user_model().objects.create_user(username="u", email="u@example.com", password=None)
        FarmCalendarResourceCache.objects.create(resource_type="farm", resource_id=FARM_B, name="gone", farm_id=FARM_B)
        grant = ServiceScopeAssignment.objects.create(service=service, user=user, scope_type="farm", scope_id=FARM_B,
                                                      actions=["view"], status=1)
        result = self.run_sync(
            [{"@id": f"urn:farmcalendar:Farm:{FARM_A}", "name": "Farm A"}],
            [{"@id": f"urn:farmcalendar:Parcel:{PARCEL_A}", "identifier": "P-1", "farm": {"@id": FARM_A}},
             {"@id": "", "identifier": "no id"}],
        )
        self.assertEqual(result, {"farms": 1, "parcels": 1, "deactivated_scope_assignments": 1})
        self.assertEqual((cached(FARM_A).name, cached(FARM_A).status), ("Farm A", 1))
        self.assertEqual((cached(PARCEL_A).name, str(cached(PARCEL_A).farm_id)), ("P-1", FARM_A))
        gone = cached(FARM_B)
        self.assertEqual(gone.status, 0)
        self.assertIsNotNone(gone.deleted_at)
        grant.refresh_from_db()
        self.assertEqual(grant.status, 0)

    def test_a_farm_that_comes_back_is_active_again(self):
        FarmCalendarResourceCache.objects.create(resource_type="farm", resource_id=FARM_A, farm_id=FARM_A, status=0)
        self.run_sync([{"@id": FARM_A, "name": "back"}], [])
        self.assertEqual((cached(FARM_A).status, cached(FARM_A).deleted_at, cached(FARM_A).name), (1, None, "back"))


class SeedServicesTests(TestCase):
    def seed(self):
        out = io.StringIO()
        Command(stdout=out).seed_services()
        return out.getvalue()

    def catalogue(self):
        return {
            "services": sorted(ServiceMaster.objects.values_list("service_code", flat=True)),
            "actions": sorted(PermissionMaster.objects.values_list("service__service_code", "action")),
            "roles": sorted((r.service.service_code, r.role_code, tuple(sorted(r.permissions.values_list("action", flat=True))))
                            for r in ServiceRole.objects.filter(tenant__isnull=True)),
        }

    def expected(self):
        return {
            "services": sorted(code for code, _ in SERVICES),
            "actions": sorted((code, action) for code, _ in SERVICES for action in ACTIONS),
            "roles": sorted((code, role, tuple(sorted(actions))) for code, _ in SERVICES for role, actions in ROLES.items()),
        }

    def test_an_empty_database_gets_every_service_action_and_role(self):
        ServiceRole.objects.all().delete()
        PermissionMaster.objects.all().delete()
        ServiceMaster.objects.all().delete()
        self.assertIn(f"({len(SERVICES)} created)", self.seed())
        self.assertEqual(self.catalogue(), self.expected())
        self.assertIn("(0 created)", self.seed())
        self.assertEqual(self.catalogue(), self.expected())

    def test_only_what_is_missing_is_added_and_existing_rows_are_left_alone(self):
        self.seed()
        fc = ServiceMaster.objects.get(service_code="FC")
        PermissionMaster.objects.filter(service=fc, action="delete").delete()
        PermissionMaster.objects.filter(service=fc, action="add").update(status=0)
        viewer = ServiceRole.objects.get(service=fc, tenant=None, role_code="viewer")
        viewer.permissions.set(PermissionMaster.objects.filter(service=fc, action="edit"))
        ServiceRole.objects.filter(service=fc, tenant=None, role_code="admin").delete()
        self.seed()
        self.assertEqual(PermissionMaster.objects.get(service=fc, action="add").status, 0)
        self.assertEqual(list(viewer.permissions.values_list("action", flat=True)), ["edit"])
        admin_role = ServiceRole.objects.get(service=fc, tenant=None, role_code="admin")
        self.assertEqual(sorted(admin_role.permissions.values_list("action", flat=True)), sorted(ROLES["admin"]))
        self.assertTrue(PermissionMaster.objects.filter(service=fc, action="delete", status=1).exists())


class NewServiceActionsTests(TestCase):
    def test_a_new_service_gets_its_four_actions(self):
        service = ServiceMaster.objects.create(service_code="NEW", service_name="New service")
        self.assertEqual(sorted(PermissionMaster.objects.filter(service=service).values_list("action", "status")),
                         [("add", 1), ("delete", 1), ("edit", 1), ("view", 1)])

    def test_saving_an_existing_service_adds_nothing(self):
        service = ServiceMaster.objects.create(service_code="NEW", service_name="New service")
        PermissionMaster.objects.filter(service=service, action="delete").delete()
        service.service_name = "Renamed"
        service.save()
        self.assertEqual(PermissionMaster.objects.filter(service=service).count(), 3)


class RoleAdminRulesTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.ta = Tenant.objects.create(code="ta", slug="ta", name="A")
        tb = Tenant.objects.create(code="tb", slug="tb", name="B")
        fc = ServiceMaster.objects.get_or_create(service_code="FC", defaults={"service_name": "Farm Calendar"})[0]
        self.own = ServiceRole.objects.create(tenant=self.ta, service=fc, role_code="crew", role_name="Crew")
        self.own.permissions.set(PermissionMaster.objects.filter(service=fc, action__in=["view", "edit"]))
        self.other = ServiceRole.objects.create(tenant=tb, service=fc, role_code="crew", role_name="Crew")
        self.page = admin.site._registry[ServiceRole]
        self.accounts = {
            "platform admin": users.create_superuser(username="su", email="su@example.com", password=None),
            "tenant admin": users.create_user(username="ta", email="ta@example.com", password=None, tenant=self.ta,
                                              is_tenant_admin=True, is_staff=True),
            "inactive tenant admin": users.create_user(username="ia", email="ia@example.com", password=None,
                                                       tenant=self.ta, is_tenant_admin=True, is_active=False),
            "tenant admin without tenant": users.create_user(username="nt", email="nt@example.com", password=None,
                                                             is_tenant_admin=True),
            "member": users.create_user(username="m", email="m@example.com", password=None, tenant=self.ta),
        }

    def request(self, who):
        request = RequestFactory().get("/admin/")
        request.user = self.accounts[who]
        return request

    def test_platform_admins_manage_every_role(self):
        request = self.request("platform admin")
        self.assertTrue(self.page.has_module_permission(request) and self.page.has_add_permission(request))
        self.assertTrue(self.page.has_change_permission(request, self.other))
        self.assertEqual(self.page.get_queryset(request).filter(role_code="crew").count(), 2)

    def test_tenant_admins_manage_only_their_tenants_roles(self):
        request = self.request("tenant admin")
        self.assertTrue(self.page.has_module_permission(request) and self.page.has_add_permission(request))
        self.assertTrue(self.page.has_delete_permission(request, self.own))
        self.assertFalse(self.page.has_view_permission(request, self.other))
        self.assertEqual(list(self.page.get_queryset(request).filter(role_code="crew")), [self.own])

    def test_others_get_nothing(self):
        for who in ("inactive tenant admin", "tenant admin without tenant", "member"):
            with self.subTest(who=who):
                request = self.request(who)
                self.assertFalse(self.page.has_module_permission(request))
                self.assertFalse(self.page.has_add_permission(request))
                self.assertFalse(self.page.has_view_permission(request, self.own))
                self.assertFalse(self.page.get_queryset(request).exists())

    def test_the_permissions_column_lists_active_actions_in_order(self):
        PermissionMaster.objects.filter(service=self.own.service, action="edit").update(status=0)
        role = self.page.get_queryset(self.request("platform admin")).get(pk=self.own.pk)
        self.assertEqual(self.page.permission_list(role), "view")


class GrantAdminScopeColumnTests(TestCase):
    def setUp(self):
        service = ServiceMaster.objects.get_or_create(service_code="FC", defaults={"service_name": "Farm Calendar"})[0]
        user = get_user_model().objects.create_user(username="u", email="u@example.com", password=None)
        cache = FarmCalendarResourceCache.objects
        cache.create(resource_type="farm", resource_id=FARM_A, name="Farm A", farm_id=FARM_A)
        cache.create(resource_type="parcel", resource_id=PARCEL_A, name="", farm_id=FARM_A)
        cache.create(resource_type="parcel", resource_id=PARCEL_B, name="P-2", farm_id=None)
        self.grants = {
            name: ServiceScopeAssignment.objects.create(service=service, user=user, scope_type=kind, scope_id=scope_id,
                                                        actions=["view"])
            for name, kind, scope_id in (("farm", "farm", FARM_A), ("parcel", "parcel", PARCEL_A),
                                         ("loose parcel", "parcel", PARCEL_B), ("uncached", "farm", FARM_B))
        }
        self.page = admin.site._registry[ServiceScopeAssignment]
        request = RequestFactory().get("/admin/")
        request.user = get_user_model().objects.create_superuser(username="su", email="su@example.com", password=None)
        self.request = request

    def expected(self):
        return {"farm": f"Farm A [{FARM_A}]", "parcel": f"{PARCEL_A} (Farm A) [{PARCEL_A}]",
                "loose parcel": f"P-2 (-) [{PARCEL_B}]", "uncached": f"farm:{FARM_B}"}

    def test_names_come_with_the_list_query(self):
        rows = {g.pk: g for g in self.page.get_queryset(self.request)}
        with self.assertNumQueries(0):
            shown = {name: self.page.scope_display(rows[grant.pk]) for name, grant in self.grants.items()}
        self.assertEqual(shown, self.expected())

    def test_a_grant_loaded_elsewhere_is_shown_the_same(self):
        shown = {name: self.page.scope_display(ServiceScopeAssignment.objects.get(pk=grant.pk))
                 for name, grant in self.grants.items()}
        self.assertEqual(shown, self.expected())

    def test_a_new_grant_on_several_parcels_becomes_one_row_each(self):
        service, user = self.grants["farm"].service, self.grants["farm"].user
        request = self.request
        request._messages = Mock()
        grant = ServiceScopeAssignment(service=service, user=user, actions=["view", "edit"], status=1)
        form = SimpleNamespace(cleaned_data={"scope_type": "parcel", "_selected_scopes": [
            SimpleNamespace(resource_id=PARCEL_A), SimpleNamespace(resource_id=PARCEL_B)]})
        with patch.object(self.page, "message_user"):
            self.page.save_model(request, grant, form, change=False)
        rows = ServiceScopeAssignment.objects.filter(actions=["view", "edit"])
        self.assertEqual(sorted(str(r.scope_id) for r in rows), [PARCEL_A, PARCEL_B])
        self.assertEqual({(r.scope_type, r.user_id, json.dumps(r.actions)) for r in rows},
                         {("parcel", user.id, json.dumps(["view", "edit"]))})
