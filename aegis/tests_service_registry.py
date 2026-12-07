"""
Tests of the service registry API: how services register their endpoints with GateKeeper (/api/register_service/),
how platform admins list them (/api/service_directory/) and remove them or one of their methods
(/api/delete_service/).
"""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from aegis.models import RegisteredService

UPSTREAM = "http://127.0.0.1:8002/"


@override_settings(
    GATEKEEPER_ALLOWED_UPSTREAMS=(UPSTREAM,),
    GATEKEEPER_ALLOW_PRIVATE_UPSTREAMS=True,
    GATEKEEPER_ALLOW_HTTP_UPSTREAMS=True,
)
class RegistryTestCase(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin = APIClient()
        self.admin.force_authenticate(users.create_superuser(username="su", email="su@example.com", password=None))
        self.member = APIClient()
        self.member.force_authenticate(users.create_user(username="m", email="m@example.com", password=None))

    def register(self, client=None, **fields):
        data = {"base_url": UPSTREAM, "service_name": "pdm", "endpoint": "api/v1/disease/", "methods": ["GET"]}
        data.update(fields)
        return (client or self.admin).post(reverse("register_service"), data, format="json")


class RegisterServiceTests(RegistryTestCase):
    def test_a_new_endpoint_is_registered(self):
        response = self.register(params="lat={float}& lon={float} &bad", comments="Diseases")
        self.assertEqual(response.status_code, 201)
        row = RegisteredService.objects.get(id=response.json()["service_id"])
        self.assertEqual((row.service_name, row.endpoint, row.methods), ("pdm", "api/v1/disease/", ["GET"]))
        self.assertEqual(row.comments, "Diseases")
        self.assertEqual(row.service_url, "http://127.0.0.1:8001/api/proxy/pdm/api/v1/disease/?lat={float}&lon={float}")

    def test_registering_again_merges_the_methods_into_the_same_row(self):
        first = self.register(methods=["get"]).json()["service_id"]
        response = self.register(methods=["POST", "GET"], endpoint="api/v1/disease")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["service_id"], first)
        self.assertEqual(sorted(RegisteredService.objects.get(id=first).methods), ["GET", "POST"])
        self.assertEqual(RegisteredService.objects.count(), 1)

    def test_a_literal_and_a_templated_route_stay_two_rows(self):
        self.register(endpoint="openagri-report/irrigation-report/")
        self.register(endpoint="openagri-report/{report_id}/")
        self.assertEqual(sorted(RegisteredService.objects.values_list("endpoint", flat=True)),
                         ["openagri-report/irrigation-report/", "openagri-report/{report_id}/"])

    def test_an_inactive_row_is_reused(self):
        row_id = self.register().json()["service_id"]
        RegisteredService.objects.filter(id=row_id).update(status=0)
        self.assertEqual(self.register(methods=["DELETE"]).json()["service_id"], row_id)

    def test_invalid_registrations_are_refused(self):
        cases = {
            "missing field": {"endpoint": ""},
            "not strings": {"service_name": ["pdm"]},
            "blank name": {"service_name": "   "},
            "methods not a list": {"methods": "GET"},
            "empty methods": {"methods": []},
            "unsupported method": {"methods": ["GET", "TRACE"]},
            "params not a string": {"params": {"a": 1}},
            "upstream not allowed": {"base_url": "http://elsewhere.example/"},
            "leading slash": {"endpoint": "/api/v1/disease/"},
            "query string": {"endpoint": "api/v1/disease/?x=1"},
            "parent segment": {"endpoint": "api/../admin/"},
            "bad service name": {"service_name": "_pdm"},
            "long service name": {"service_name": "p" * 30},
        }
        for case, fields in cases.items():
            with self.subTest(case=case):
                response = self.register(**fields)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("error", response.json())
        self.assertFalse(RegisteredService.objects.exists())

    def test_a_body_that_is_not_an_object_is_refused(self):
        response = self.admin.post(reverse("register_service"), [UPSTREAM, "pdm"], format="json")
        self.assertEqual((response.status_code, response.json()), (400, {"error": "The request body must be a JSON object."}))

    def test_only_platform_admins_may_register(self):
        self.assertEqual(self.register(client=self.member).status_code, 403)
        self.assertEqual(self.register(client=APIClient()).status_code, 401)


class ServiceDirectoryTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.register(endpoint="api/v1/disease/", methods=["GET", "POST"])
        self.register(service_name="irrigation", endpoint="api/v1/location/", methods=["GET"])
        gone = self.register(service_name="weather", endpoint="api/data/forecast/").json()["service_id"]
        RegisteredService.objects.filter(id=gone).update(status=0)

    def directory(self, **query):
        return self.admin.get(reverse("service_directory"), query)

    def test_lists_active_endpoints(self):
        response = self.directory()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(sorted(row["service_name"] for row in response.json()), ["irrigation", "pdm"])
        self.assertEqual(set(response.json()[0]), {"base_url", "service_name", "endpoint", "methods", "params", "comments"})

    def test_filters(self):
        self.assertEqual([r["service_name"] for r in self.directory(service_name="IRRIG").json()], ["irrigation"])
        self.assertEqual([r["endpoint"] for r in self.directory(endpoint="disease").json()], ["api/v1/disease/"])
        self.assertEqual([r["service_name"] for r in self.directory(method="POST").json()], ["pdm"])

    def test_only_platform_admins_may_list(self):
        self.assertEqual(self.member.get(reverse("service_directory")).status_code, 403)


class DeleteServiceTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.row_id = self.register(methods=["GET", "POST"]).json()["service_id"]

    def delete(self, **query):
        query = {"base_url": UPSTREAM, "service_name": "pdm", "endpoint": "api/v1/disease/", **query}
        url = reverse("delete_service") + "?" + "&".join(f"{k}={v}" for k, v in query.items() if v is not None)
        return self.admin.delete(url)

    def test_one_method_can_be_removed(self):
        response = self.delete(method="POST")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(RegisteredService.objects.get(id=self.row_id).methods, ["GET"])
        self.assertEqual(self.delete(method="PATCH").status_code, 400)

    def test_without_a_method_the_endpoint_is_soft_deleted(self):
        self.assertEqual(self.delete().status_code, 200)
        row = RegisteredService.objects.get(id=self.row_id)
        self.assertEqual(row.status, 2)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual(self.delete().status_code, 404)

    def test_missing_or_unknown_endpoints(self):
        self.assertEqual(self.delete(endpoint=None).status_code, 400)
        self.assertEqual(self.delete(endpoint="api/v1/other/").status_code, 404)

    def test_only_platform_admins_may_delete(self):
        url = reverse("delete_service") + f"?base_url={UPSTREAM}&service_name=pdm&endpoint=api/v1/disease/"
        self.assertEqual(self.member.delete(url).status_code, 403)
        self.assertEqual(RegisteredService.objects.get(id=self.row_id).status, 1)
