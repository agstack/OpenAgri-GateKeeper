"""
Security hardening tests: sign-in lockout, client address behind proxies, refresh-token
rotation, upload size, proxied error bodies, per-service action checks, time limits on calls to the
services and the server limits that keep slow requests from blocking GateKeeper.
"""
from unittest.mock import Mock, patch

import requests

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache, caches
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from aegis.models import PermissionMaster, RegisteredService, ServiceMaster, Tenant
from aegis.throttles import get_client_ip
from aegis.views.api.service_registry_views import _redact_preview
from gatekeeper.server_options import waitress_options


@override_settings(LOGIN_THROTTLE_ATTEMPTS=5, LOGIN_THROTTLE_WINDOW_SECONDS=600)
class LoginLockoutTests(TestCase):
    def setUp(self):
        cache.clear()
        caches["security"].clear()
        self.client = APIClient()
        self.user = get_user_model().objects.create_user(username="farmer", password="Correct-horse-1")

    def _login(self, password, ip="203.0.113.10", username="farmer"):
        return self.client.post(
            reverse("api_login"),
            {"username": username, "password": password},
            format="json",
            REMOTE_ADDR=ip,
        )

    def test_sixth_wrong_password_is_refused_with_retry_after(self):
        for _ in range(5):
            self.assertIn(self._login("wrong").status_code, (400, 401))
        blocked = self._login("wrong")
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Retry-After", blocked)
        self.assertGreater(int(blocked["Retry-After"]), 0)
        self.assertIn("detail", blocked.json())

    def _login_from(self, password, forwarded, username="farmer"):
        return self.client.post(
            reverse("api_login"),
            {"username": username, "password": password},
            format="json",
            REMOTE_ADDR="10.0.0.2",
            HTTP_X_FORWARDED_FOR=forwarded,
        )

    @override_settings(GATEKEEPER_TRUSTED_PROXY_COUNT=1)
    def test_fake_forwarded_addresses_do_not_reset_the_count(self):
        # The client writes the left part; the proxy appends the real address on the right.
        for i in range(5):
            self._login_from("wrong", f"10.9.9.{i}, 198.51.100.7")
        self.assertEqual(self._login_from("wrong", "10.9.9.99, 198.51.100.7").status_code, 429)

    def test_another_address_can_still_sign_in_after_a_lockout(self):
        for _ in range(5):
            self._login("wrong", ip="203.0.113.10")
        self.assertEqual(self._login("Correct-horse-1", ip="203.0.113.10").status_code, 429)
        self.assertEqual(self._login("Correct-horse-1", ip="203.0.113.20").status_code, 200)

    def test_successful_sign_in_clears_the_account_count(self):
        for _ in range(4):
            self._login("wrong")
        self.assertEqual(self._login("Correct-horse-1").status_code, 200)
        for _ in range(4):
            self.assertIn(self._login("wrong").status_code, (400, 401))
        self.assertEqual(self._login("Correct-horse-1").status_code, 200)

    @override_settings(LOGIN_THROTTLE_IDENTIFIER_ATTEMPTS=8)
    def test_one_account_from_many_addresses_is_limited(self):
        for i in range(8):
            self._login("wrong", ip=f"198.51.100.{i + 1}")
        self.assertEqual(self._login("Correct-horse-1", ip="198.51.100.200").status_code, 429)


class ClientAddressTests(SimpleTestCase):
    def _request(self, forwarded=None, remote="10.0.0.2"):
        meta = {"REMOTE_ADDR": remote}
        if forwarded:
            meta["HTTP_X_FORWARDED_FOR"] = forwarded
        return RequestFactory().get("/", **meta)

    @override_settings(GATEKEEPER_TRUSTED_PROXY_COUNT=1)
    def test_one_proxy_uses_the_address_it_appended(self):
        self.assertEqual(get_client_ip(self._request("9.9.9.9, 198.51.100.7")), "198.51.100.7")

    @override_settings(GATEKEEPER_TRUSTED_PROXY_COUNT=2)
    def test_two_proxies_skip_the_inner_proxy(self):
        self.assertEqual(get_client_ip(self._request("9.9.9.9, 198.51.100.7, 10.0.0.5")), "198.51.100.7")

    @override_settings(GATEKEEPER_TRUSTED_PROXY_COUNT=0)
    def test_no_proxy_uses_the_socket_address(self):
        self.assertEqual(get_client_ip(self._request("9.9.9.9")), "10.0.0.2")

    @override_settings(GATEKEEPER_TRUSTED_PROXY_COUNT=1)
    def test_no_header_uses_the_socket_address(self):
        self.assertEqual(get_client_ip(self._request()), "10.0.0.2")


class RefreshRotationTests(TestCase):
    def setUp(self):
        cache.clear()
        caches["security"].clear()
        self.client = APIClient()
        get_user_model().objects.create_user(username="grower", password="Correct-horse-1")

    def _tokens(self):
        response = self.client.post(
            reverse("api_login"), {"username": "grower", "password": "Correct-horse-1"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def _refresh(self, token):
        return self.client.post(reverse("token_refresh"), {"refresh": token}, format="json")

    def test_without_rotation_refresh_returns_only_an_access_token(self):
        response = self._refresh(self._tokens()["refresh"])
        self.assertEqual(response.status_code, 200)
        self.assertIn("access", response.json())
        self.assertNotIn("refresh", response.json())

    def test_rotation_setting_turns_on_both_simplejwt_options(self):
        self.assertEqual(settings.SIMPLE_JWT["ROTATE_REFRESH_TOKENS"], settings.JWT_ROTATE_REFRESH_TOKENS)
        self.assertEqual(settings.SIMPLE_JWT["BLACKLIST_AFTER_ROTATION"], settings.JWT_ROTATE_REFRESH_TOKENS)

    def test_with_rotation_each_refresh_token_works_once(self):
        # SimpleJWT's serializers keep their own reference to its settings object, so
        # override_settings would not reach them; switch the two options on that object.
        from rest_framework_simplejwt import serializers as jwt_serializers
        with patch.multiple(jwt_serializers.api_settings, ROTATE_REFRESH_TOKENS=True, BLACKLIST_AFTER_ROTATION=True):
            first = self._tokens()["refresh"]
            renewed = self._refresh(first)
            self.assertEqual(renewed.status_code, 200)
            second = renewed.json()["refresh"]
            self.assertNotEqual(first, second)
            self.assertEqual(self._refresh(first).status_code, 401)
            self.assertEqual(self._refresh(second).status_code, 200)


def _upstream(status=200, content_type="application/json", body=b"{}"):
    response = Mock(status_code=status, headers={"Content-Type": content_type})
    response.iter_content.return_value = iter([body])
    response.text = body.decode()
    response.json.side_effect = lambda: __import__("json").loads(body)
    return response


@override_settings(
    GATEKEEPER_ALLOWED_UPSTREAMS=("http://127.0.0.1:8002/",),
    GATEKEEPER_ALLOW_PRIVATE_UPSTREAMS=True,
    GATEKEEPER_ALLOW_HTTP_UPSTREAMS=True,
    GATEKEEPER_READ_ONLY_POST_ALLOWLIST=("pdm:api/v1/forecast/",),
    GATEKEEPER_SERVICE_CODE_MAP={"pdm": "PDM", "weather_data": "WD"},
)
class ProxyHardeningTests(TestCase):
    def setUp(self):
        users = get_user_model()
        self.tenant = Tenant.objects.create(code="sip-hardening", slug="sip-hardening", name="Hardening SIP")
        self.member = users.objects.create_user(
            username="member", email="member@example.com", password="x-Pass-123", tenant=self.tenant, status=1
        )
        self.viewer = users.objects.create_user(
            username="viewer", email="viewer@example.com", password="x-Pass-123",
            tenant=self.tenant, is_read_only=True, status=1,
        )
        self.outsider = users.objects.create_user(
            username="outsider", email="outsider@example.com", password="x-Pass-123", status=1
        )
        pdm = ServiceMaster.objects.create(service_code="PDM", service_name="Pest and disease")
        for action in ("view", "add", "edit", "delete"):
            PermissionMaster.objects.get_or_create(service=pdm, action=action)
        for endpoint, methods in (("api/v1/thing/", ["GET", "POST", "DELETE"]), ("api/v1/forecast/", ["POST"])):
            RegisteredService.objects.create(
                base_url="http://127.0.0.1:8002/", service_name="pdm", endpoint=endpoint, methods=methods
            )
        RegisteredService.objects.create(
            base_url="http://127.0.0.1:8002/", service_name="weather_data", endpoint="api/data/", methods=["GET"]
        )
        self.client = APIClient()

    def _call(self, user, method, path, upstream=None, fails_with=None, **extra):
        self.client.force_authenticate(user)
        with patch(
            "aegis.views.api.service_registry_views.requests.request",
            return_value=upstream or _upstream(),
            side_effect=fails_with,
        ) as request_mock:
            response = getattr(self.client, method)(
                reverse("new_reverse_proxy", kwargs={"path": path}), **extra
            )
        return response, request_mock

    def test_tenant_member_may_use_the_service(self):
        for method in ("get", "post", "delete"):
            response, upstream = self._call(self.member, method, "pdm/api/v1/thing/")
            self.assertEqual(response.status_code, 200, method)
            upstream.assert_called_once()

    def test_user_without_the_service_is_refused_without_calling_it(self):
        response, upstream = self._call(self.outsider, "get", "pdm/api/v1/thing/")
        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.json())
        upstream.assert_not_called()

    def test_view_only_user_may_post_to_a_reading_route_but_not_delete(self):
        response, upstream = self._call(self.viewer, "post", "pdm/api/v1/forecast/")
        self.assertEqual(response.status_code, 200)
        upstream.assert_called_once()
        response, upstream = self._call(self.viewer, "delete", "pdm/api/v1/thing/")
        self.assertEqual(response.status_code, 403)
        upstream.assert_not_called()

    def test_service_missing_from_the_entitlement_table_is_unchanged(self):
        # weather_data maps to WD, but WD is not in ServiceMaster here: no new check applies.
        response, upstream = self._call(self.outsider, "get", "weather_data/api/data/")
        self.assertEqual(response.status_code, 200)
        upstream.assert_called_once()

    def test_upstream_html_error_page_becomes_a_json_message(self):
        page = _upstream(500, "text/html; charset=utf-8", b"<html><body>Traceback: SECRET_KEY=...</body></html>")
        response, _ = self._call(self.member, "get", "pdm/api/v1/thing/", upstream=page)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertIn("pdm", response.json()["detail"])
        self.assertNotIn(b"Traceback", response.content)

    def test_upstream_json_error_passes_through(self):
        error = _upstream(400, "application/json", b'{"detail": "name: required"}')
        response, _ = self._call(self.member, "post", "pdm/api/v1/thing/", upstream=error)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"name: required", b"".join(response.streaming_content))

    @override_settings(GATEKEEPER_UPSTREAM_CONNECT_TIMEOUT=5.0, GATEKEEPER_UPSTREAM_READ_TIMEOUT=120.0)
    def test_calls_to_a_service_have_connect_and_read_time_limits(self):
        _, upstream = self._call(self.member, "get", "pdm/api/v1/thing/")
        self.assertEqual(upstream.call_args.kwargs["timeout"], (5.0, 120.0))

    def test_default_time_limits(self):
        self.assertEqual(settings.GATEKEEPER_UPSTREAM_CONNECT_TIMEOUT, 5.0)
        self.assertEqual(settings.GATEKEEPER_UPSTREAM_READ_TIMEOUT, 120.0)

    def test_closing_the_answer_closes_the_connection_to_the_service(self):
        answer = _upstream(200, "application/json", b'{"ok": true}')
        response, _ = self._call(self.member, "get", "pdm/api/v1/thing/", upstream=answer)
        # Closed before anything was sent, e.g. the browser went away straight away.
        response.close()
        answer.close.assert_called()

    def test_the_answer_still_reaches_the_browser_whole(self):
        answer = _upstream(200, "application/json", b'{"ok": true}')
        answer.iter_content.return_value = iter([b'{"ok"', b': true}'])
        response, _ = self._call(self.member, "get", "pdm/api/v1/thing/", upstream=answer)
        self.assertEqual(b"".join(response.streaming_content), b'{"ok": true}')

    def test_a_service_that_takes_too_long_gives_a_504(self):
        response, _ = self._call(self.member, "get", "pdm/api/v1/thing/", fails_with=requests.ReadTimeout())
        self.assertEqual(response.status_code, 504)
        self.assertIn("too long", response.json()["detail"])

    def test_a_service_that_cannot_be_reached_gives_a_502(self):
        response, _ = self._call(self.member, "get", "pdm/api/v1/thing/", fails_with=requests.ConnectionError())
        self.assertEqual(response.status_code, 502)
        self.assertIn("could not be reached", response.json()["detail"])

    def test_default_upload_limit_is_10_mb(self):
        self.assertEqual(settings.GATEKEEPER_MAX_UPLOAD_MB, 10)
        self.assertEqual(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, 10 * 1024 * 1024)

    @override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=100, GATEKEEPER_MAX_UPLOAD_MB=0.0001)
    def test_oversized_upload_gets_a_json_413(self):
        response, upstream = self._call(
            self.member, "post", "pdm/api/v1/thing/",
            data=b"x" * 500, content_type="application/octet-stream",
        )
        self.assertEqual(response.status_code, 413)
        self.assertIn("too large", response.json()["detail"])
        upstream.assert_not_called()


class LogRedactionTests(SimpleTestCase):
    def test_password_and_token_fields_are_masked(self):
        text = '{"username": "anna", "password": "hunter2", "refresh": "abc.def", "new_password1": "x"}'
        redacted = _redact_preview(text)
        self.assertIn('"username": "anna"', redacted)
        for secret in ("hunter2", "abc.def", '"x"'):
            self.assertNotIn(secret, redacted)


class ServerOptionsTests(SimpleTestCase):
    def test_defaults(self):
        self.assertEqual(
            waitress_options({}),
            {"threads": 16, "channel_timeout": 60, "outbuf_high_watermark": 64 * 1024 * 1024},
        )

    def test_values_from_the_environment(self):
        options = waitress_options({
            "GATEKEEPER_SERVER_THREADS": "24",
            "GATEKEEPER_CHANNEL_TIMEOUT_SECONDS": "90",
            "GATEKEEPER_OUTPUT_BUFFER_MB": "32",
        })
        self.assertEqual(options, {"threads": 24, "channel_timeout": 90, "outbuf_high_watermark": 32 * 1024 * 1024})

    def test_unusable_values_fall_back_or_stay_positive(self):
        options = waitress_options({"GATEKEEPER_SERVER_THREADS": "lots", "GATEKEEPER_CHANNEL_TIMEOUT_SECONDS": "0"})
        self.assertEqual(options["threads"], 16)
        self.assertEqual(options["channel_timeout"], 1)
