"""
Unit tests of the proxy's rules and steps, without a whole request: Farm Calendar scopes (aegis.services.fc_scope),
the read-only and service-action rules (aegis.services.proxy_access), and the steps of the proxy view.
"""
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from aegis.models import FarmCalendarResourceCache, RegisteredService, ServiceMaster, Tenant
from aegis.services import fc_scope, proxy_access
from aegis.services.fc_scope import (
    extract_uuidish, filter_payload, has_service_wide_action, resolve_write_targets, resource_maps,
    scope_action_maps, scopes_with_action, targets_within_scope,
)
from aegis.views.api import service_registry_views as proxy

FARM_A, FARM_B, FARM_C = (f"aaaaaaaa-0000-4000-8000-00000000000{i}" for i in (1, 2, 3))
PARCEL_A, PARCEL_B, PARCEL_LOOSE = (f"cccccccc-0000-4000-8000-00000000000{i}" for i in (1, 2, 3))


def farm(farm_id, name="Farm"):
    return {"@id": f"urn:farmcalendar:Farm:{farm_id}", "@type": "Farm", "name": name}


def parcel(parcel_id, farm_id=None):
    item = {"@id": f"urn:farmcalendar:Parcel:{parcel_id}", "@type": "Parcel"}  # as Farm Calendar sends it
    if farm_id:
        item["farm"] = {"@id": f"urn:farmcalendar:Farm:{farm_id}"}
    return item


def json_answer(status, payload=None, content_type="application/json"):
    resp = Mock(status_code=status, headers={"Content-Type": content_type})
    resp.json.return_value = payload
    return resp


class ExtractUuidishTests(SimpleTestCase):
    def test_the_last_part_of_a_urn(self):
        self.assertEqual(extract_uuidish(f"urn:farmcalendar:Farm:{FARM_A}"), FARM_A)

    def test_a_reference_object_and_a_list(self):
        self.assertEqual(extract_uuidish({"@id": f"urn:farmcalendar:Farm:{FARM_A}"}), FARM_A)
        self.assertEqual(extract_uuidish([None, "", {"id": FARM_B}]), FARM_B)

    def test_nothing_usable(self):
        for value in (None, "", "   ", 42, [], {}):
            with self.subTest(value=value):
                self.assertIsNone(extract_uuidish(value))


class ScopeActionMapTests(SimpleTestCase):
    entitlement = {
        "roles": ["editor"],
        "actions": ["view", "edit"],
        "assignments": [
            {"scope_type": "farm", "scope_id": FARM_A, "actions": ["view", "edit"]},
            {"scope_type": "farm", "scope_id": FARM_A, "actions": ["add"]},
            {"scope_type": "parcel", "scope_id": PARCEL_B, "actions": ["view"]},
            {"scope_type": "parcel", "scope_id": PARCEL_A, "actions": []},
            {"scope_type": "service", "scope_id": None, "actions": ["delete"]},
        ],
    }

    def test_actions_are_kept_per_farm_and_parcel(self):
        farms, parcels = scope_action_maps(self.entitlement)
        self.assertEqual(farms, {FARM_A: {"view", "edit", "add"}})
        self.assertEqual(parcels, {PARCEL_B: {"view"}})

    def test_scopes_that_grant_one_action(self):
        farms, parcels = scope_action_maps(self.entitlement)
        self.assertEqual(scopes_with_action("view", farms, parcels), ({FARM_A}, {PARCEL_B}))
        self.assertEqual(scopes_with_action("add", farms, parcels), ({FARM_A}, set()))
        self.assertEqual(scopes_with_action(None, farms, parcels), (set(), set()))

    def test_service_wide_action_needs_an_admin_role(self):
        self.assertFalse(has_service_wide_action(self.entitlement, "edit"))
        admin = dict(self.entitlement, roles=["tenant_admin"])
        self.assertTrue(has_service_wide_action(admin, "edit"))
        self.assertFalse(has_service_wide_action(admin, "delete"))
        self.assertFalse(has_service_wide_action(admin, None))


class TargetsWithinScopeTests(SimpleTestCase):
    parcel_to_farm = {PARCEL_A: FARM_A, PARCEL_B: FARM_B, PARCEL_LOOSE: None}
    farm_tenants = {FARM_A: "t1", FARM_B: "t2"}
    parcel_tenants = {PARCEL_A: "t1", PARCEL_B: "t2"}

    def within(self, farms, parcels, allowed_farms=(), allowed_parcels=(), tenant="t1"):
        return targets_within_scope(set(farms), set(parcels), set(allowed_farms), set(allowed_parcels),
                                    self.parcel_to_farm, tenant, self.farm_tenants, self.parcel_tenants)

    def test_nothing_to_check(self):
        self.assertTrue(self.within((), ()))

    def test_a_farm_must_be_allowed_and_in_the_tenant(self):
        self.assertTrue(self.within({FARM_A}, (), allowed_farms={FARM_A}))
        self.assertFalse(self.within({FARM_A}, ()))
        self.assertFalse(self.within({FARM_B}, (), allowed_farms={FARM_B}))

    def test_a_parcel_is_allowed_itself_or_through_its_farm(self):
        self.assertTrue(self.within((), {PARCEL_A}, allowed_parcels={PARCEL_A}))
        self.assertTrue(self.within((), {PARCEL_A}, allowed_farms={FARM_A}))
        self.assertFalse(self.within((), {PARCEL_A}))

    def test_a_parcel_of_another_tenant_is_refused_even_when_listed(self):
        self.assertFalse(self.within((), {PARCEL_B}, allowed_parcels={PARCEL_B}))

    def test_without_a_tenant_only_the_scopes_count(self):
        self.assertTrue(self.within({FARM_B}, (), allowed_farms={FARM_B}, tenant=None))
        self.assertFalse(self.within((), {PARCEL_LOOSE}, tenant=None))


class ResourceMapTests(TestCase):
    def setUp(self):
        self.t1 = Tenant.objects.create(code="t1", slug="t1", name="T1")
        cache = FarmCalendarResourceCache.objects
        cache.create(resource_type="farm", resource_id=FARM_A, farm_id=FARM_A, tenant=self.t1)
        cache.create(resource_type="farm", resource_id=FARM_C, farm_id=FARM_C, tenant=self.t1, status=0)
        cache.create(resource_type="parcel", resource_id=PARCEL_A, farm_id=FARM_A, tenant=self.t1)
        cache.create(resource_type="parcel", resource_id=PARCEL_LOOSE, farm_id=None, tenant=None)

    def test_the_parcels_farms_are_read_too(self):
        parcel_to_farm, farm_tenants, parcel_tenants = resource_maps({PARCEL_A, PARCEL_LOOSE, "not-a-uuid"})
        self.assertEqual(parcel_to_farm, {PARCEL_A: FARM_A, PARCEL_LOOSE: None})
        self.assertEqual(farm_tenants, {FARM_A: str(self.t1.id)})
        self.assertEqual(parcel_tenants, {PARCEL_A: str(self.t1.id), PARCEL_LOOSE: None})

    def test_inactive_rows_and_unknown_ids_are_left_out(self):
        self.assertEqual(resource_maps({FARM_C, str(uuid.uuid4())}), ({}, {}, {}))
        self.assertEqual(resource_maps(set()), ({}, {}, {}))

    def test_a_long_list_reads_the_whole_active_cache_once(self):
        with patch.object(fc_scope, "RESOURCE_MAP_MAX_IDS", 1), self.assertNumQueries(1):
            parcel_to_farm, farm_tenants, _ = resource_maps({PARCEL_A, FARM_A})
        self.assertEqual((parcel_to_farm, set(farm_tenants)), ({PARCEL_A: FARM_A, PARCEL_LOOSE: None}, {FARM_A}))


class FilterPayloadTests(TestCase):
    def setUp(self):
        t1 = Tenant.objects.create(code="t1", slug="t1", name="T1")
        t2 = Tenant.objects.create(code="t2", slug="t2", name="T2")
        self.tenant = str(t1.id)
        cache = FarmCalendarResourceCache.objects
        cache.create(resource_type="farm", resource_id=FARM_A, farm_id=FARM_A, tenant=t1)
        cache.create(resource_type="farm", resource_id=FARM_B, farm_id=FARM_B, tenant=t2)
        cache.create(resource_type="parcel", resource_id=PARCEL_A, farm_id=FARM_A, tenant=t1)
        cache.create(resource_type="parcel", resource_id=PARCEL_B, farm_id=FARM_B, tenant=t2)

    def test_a_list_keeps_allowed_items_and_items_without_farm_or_parcel(self):
        data = [farm(FARM_A), farm(FARM_B), {"@type": "Note", "text": "x"}, "plain"]
        filtered, changed = filter_payload(data, {FARM_A}, set(), self.tenant)
        self.assertTrue(changed)
        self.assertEqual(filtered, [farm(FARM_A), {"@type": "Note", "text": "x"}, "plain"])

    def test_a_graph_updates_its_counts_and_hydra_member(self):
        graph = [parcel(PARCEL_A, FARM_A), parcel(PARCEL_B, FARM_B)]
        data = {"@graph": graph, "hydra:member": graph, "count": 2, "hydra:totalItems": 2}
        filtered, changed = filter_payload(data, {FARM_A}, set(), self.tenant)
        self.assertTrue(changed)
        self.assertEqual(filtered["@graph"], [parcel(PARCEL_A, FARM_A)])
        self.assertEqual(filtered["hydra:member"], filtered["@graph"])
        self.assertEqual((filtered["count"], filtered["hydra:totalItems"]), (1, 1))

    def test_results_keep_their_count_when_nothing_is_removed(self):
        data = {"count": 7, "results": [parcel(PARCEL_A, FARM_A)]}
        self.assertEqual(filter_payload(data, set(), {PARCEL_A}, self.tenant), (data, False))

    def test_a_single_record_outside_becomes_not_found(self):
        self.assertEqual(filter_payload(farm(FARM_B), {FARM_B}, set(), self.tenant), ({"detail": "Not found."}, True))
        self.assertEqual(filter_payload(farm(FARM_A), {FARM_A}, set(), self.tenant), (farm(FARM_A), False))

    def test_other_answers_pass(self):
        self.assertEqual(filter_payload("text", set(), set(), self.tenant), ("text", False))


class ResolveWriteTargetsTests(SimpleTestCase):
    def resolve(self, method, body=b"", existing=None):
        with patch.object(fc_scope.requests, "get", side_effect=existing) as getter:
            result = resolve_write_targets(method=method, upstream_url="http://fc/api/v1/X/1/", headers={"A": "b"},
                                           raw_body=body, content_type="application/json")
        return result, getter

    def test_a_new_record_is_checked_by_what_its_body_refers_to(self):
        body = b'{"@type": "Observation", "parcel": {"@id": "urn:farmcalendar:Parcel:%s"}}' % PARCEL_A.encode()
        result, getter = self.resolve("POST", body)
        self.assertEqual(result, (set(), {PARCEL_A}))
        getter.assert_not_called()

    def test_a_change_also_counts_the_owners_of_the_existing_record(self):
        body = b'{"farm": {"@id": "urn:farmcalendar:Farm:%s"}}' % FARM_B.encode()
        result, getter = self.resolve("PATCH", body, existing=lambda *a, **k: json_answer(200, parcel(PARCEL_A, FARM_A)))
        self.assertEqual(result, ({FARM_B}, {PARCEL_A}))
        self.assertEqual(getter.call_args.kwargs["params"], {"format": "json"})

    def test_a_farm_or_parcel_record_is_owned_by_itself(self):
        result, _ = self.resolve("DELETE", existing=lambda *a, **k: json_answer(200, farm(FARM_A)))
        self.assertEqual(result, ({FARM_A}, set()))

    def test_an_unreadable_existing_record_gives_none(self):
        for existing in (requests.ConnectionError("down"),
                         lambda *a, **k: json_answer(404, {"detail": "Not found."}),
                         lambda *a, **k: json_answer(200, None, content_type="text/html")):
            with self.subTest(existing=existing):
                self.assertIsNone(self.resolve("PUT", b"{}", existing=existing)[0])

    def test_a_body_that_is_not_json_refers_to_nothing(self):
        self.assertEqual(self.resolve("POST", b"{not json")[0], (set(), set()))


class ReadOnlyRuleTests(SimpleTestCase):
    entry = SimpleNamespace(service_name="pdm", endpoint="api/v1/forecast/")

    def test_safe_methods_are_allowed(self):
        for method in ("GET", "head", "OPTIONS"):
            self.assertTrue(proxy_access.read_only_request_allowed(method, self.entry))

    @override_settings(GATEKEEPER_READ_ONLY_POST_ALLOWLIST=("pdm:/api/v1/forecast/",))
    def test_post_only_to_listed_routes(self):
        self.assertTrue(proxy_access.read_only_request_allowed("POST", self.entry))
        other = SimpleNamespace(service_name="pdm", endpoint="api/v1/disease/")
        self.assertFalse(proxy_access.read_only_request_allowed("POST", other))
        for method in ("PUT", "PATCH", "DELETE", "", None):
            self.assertFalse(proxy_access.read_only_request_allowed(method, self.entry))


class ServiceActionRuleTests(TestCase):
    def setUp(self):
        ServiceMaster.objects.get_or_create(service_code="PDM", defaults={"service_name": "Pest & Disease", "status": 1})
        self.user = SimpleNamespace(is_superuser=False)
        self.pdm = SimpleNamespace(service_name="pdm", endpoint="api/v1/disease/")

    def denial(self, method, entitlements, entry=None):
        with patch.object(proxy_access, "resolve_service_entitlements_for_user", return_value=entitlements):
            return proxy_access.service_action_denial(self.user, entry or self.pdm, method)

    def test_the_action_must_be_granted(self):
        granted = [{"code": "PDM", "actions": ["view"]}]
        self.assertIsNone(self.denial("GET", granted))
        self.assertEqual(self.denial("DELETE", granted), "Action 'delete' is not allowed for this service.")

    def test_without_an_entitlement(self):
        self.assertEqual(self.denial("GET", []), "You do not have access to this service.")

    @override_settings(GATEKEEPER_READ_ONLY_POST_ALLOWLIST=("pdm:api/v1/disease/",))
    def test_a_post_that_only_reads_needs_view(self):
        self.assertIsNone(self.denial("POST", [{"code": "pdm", "actions": ["view"]}]))

    def test_unmapped_services_and_platform_admins_are_not_checked(self):
        self.assertIsNone(self.denial("DELETE", [], SimpleNamespace(service_name="other", endpoint="x/")))
        self.user.is_superuser = True
        self.assertIsNone(self.denial("DELETE", []))


class ProxyStepTests(SimpleTestCase):
    def call(self, method="GET", headers=None, user=None, path="pdm/api/v1/disease/"):
        request = getattr(RequestFactory(), method.lower())("/api/proxy/" + path, **(headers or {}))
        request.user = user or SimpleNamespace(username="u", tenant_id=None)
        return proxy._ProxyCall.start(request, path, "corr-1")

    def test_placeholders_are_filled_from_the_path(self):
        self.assertEqual(proxy._resolve_placeholders("api/v1/report/{id}/pdf/", "api/v1/report/42/pdf/"),
                         "api/v1/report/42/pdf/")
        self.assertEqual(proxy._resolve_placeholders("api/v1/report/", "api/v1/report/"), "api/v1/report/")

    def test_forwarded_headers_drop_cookies_and_forged_forwarding(self):
        call = self.call(headers={"HTTP_COOKIE": "a=b", "HTTP_X_FORWARDED_FOR": "6.6.6.6", "HTTP_X_CUSTOM": "kept",
                                  "HTTP_X_REQUEST_ID": "client-id", "REMOTE_ADDR": "10.0.0.5"})
        headers = proxy._forward_headers(call)
        self.assertNotIn("Cookie", headers)
        self.assertEqual(headers["X-Custom"], "kept")
        self.assertEqual(headers["X-Forwarded-For"], "10.0.0.5")
        self.assertEqual(headers["X-Request-ID"], "corr-1")
        self.assertEqual(headers["X-Forwarded-Proto"], "http")

    def test_authorization_is_hidden_in_logs(self):
        self.assertEqual(proxy._scrub_auth("Bearer abc"), "Bearer ***")
        self.assertEqual(proxy._scrub_auth("basic abc"), "Basic ***")
        self.assertEqual(proxy._scrub_auth("Token abc"), "***")
        self.assertEqual(proxy._scrub_auth(None), "-")

    def test_the_call_knows_its_tenant_and_scope(self):
        call = self.call(method="post", user=SimpleNamespace(username="u", tenant_id=uuid.UUID(FARM_A)))
        self.assertEqual((call.method, call.tenant_id), ("POST", FARM_A))
        self.assertFalse(call.scoped)
        call.fc_entitlement = {"unrestricted": True}
        self.assertFalse(call.scoped)
        call.fc_entitlement = {"assignments": []}
        self.assertTrue(call.scoped)

    def test_granted_actions_add_a_service_wide_one(self):
        call = self.call()
        call.fc_entitlement = {"roles": ["admin"], "actions": ["delete"]}
        call.farm_actions, call.parcel_actions = {FARM_A: {"view"}}, {PARCEL_A: {"edit"}}
        self.assertEqual(proxy._granted_actions(call, "delete"), {"view", "edit", "delete"})
        self.assertEqual(proxy._granted_actions(call, "add"), {"view", "edit"})


class ProxyAnswerTests(TestCase):
    def setUp(self):
        self.entry = RegisteredService.objects.create(base_url="http://127.0.0.1:8002/", service_name="pdm",
                                                      endpoint="api/v1/disease/", methods=["GET"])

    def answer(self, resp, method="GET"):
        request = getattr(RequestFactory(), method.lower())("/api/proxy/pdm/api/v1/disease/")
        request.user = SimpleNamespace(username="u", tenant_id=None)
        call = proxy._ProxyCall.start(request, "pdm/api/v1/disease/", "corr-1")
        call.service_entry, call.upstream_url = self.entry, "http://127.0.0.1:8002/api/v1/disease/"
        return proxy._answer(call, resp)

    def test_an_error_page_that_is_not_json_becomes_a_plain_message(self):
        resp = Mock(status_code=502, headers={"Content-Type": "text/html"}, text="<h1>Bad gateway</h1>")
        answer = self.answer(resp)
        self.assertEqual(answer.status_code, 502)
        self.assertIn(b"ran into a problem (HTTP 502)", answer.content)
        resp.close.assert_called_once()

    def test_other_answers_are_streamed_without_hop_by_hop_headers(self):
        resp = Mock(status_code=201, headers={"Content-Type": "text/csv", "Connection": "close", "X-Total": "3"})
        resp.iter_content.return_value = iter([b"a,b\n", b"1,2\n"])
        answer = self.answer(resp, method="POST")
        self.assertEqual(b"".join(answer.streaming_content), b"a,b\n1,2\n")
        self.assertEqual((answer.status_code, answer["X-Total"]), (201, "3"))
        self.assertFalse(answer.has_header("Connection"))
