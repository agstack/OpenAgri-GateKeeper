"""The public pages: sign-in tokens only go to configured services, the admin sign-in has the lockout, and the pages
send a Content-Security-Policy that keeps out injected script."""

from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.test import Client, TestCase, override_settings
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from aegis.views.auth_views import token_destination

SERVICES = {
    "FarmCalendar": {"api": "https://fc.example.org/api/", "post_auth": "https://fc.example.org/post_auth/"},
    "IrrigationManagement": {"api": "https://irm.example.org/api/", "post_auth": "https://irm.example.org/post_auth/"},
}


@override_settings(AVAILABLE_SERVICES=SERVICES, LOGIN_THROTTLE_ATTEMPTS=3, LOGIN_THROTTLE_WINDOW_SECONDS=600)
class SignInTokenDestinationTests(TestCase):
    def setUp(self):
        caches["security"].clear()
        get_user_model().objects.create_user("someone", "someone@example.org", "Right-Pass-1234")

    def sign_in(self, next_value, password="Right-Pass-1234"):
        # The page checks the password itself; no request leaves the process (it used to call /api/login/).
        with mock.patch("requests.post", side_effect=AssertionError("the sign-in page made an HTTP request")):
            return Client().post("/login/", {"username": "someone", "password": password, "next": next_value})

    def test_other_website_gets_no_tokens(self):
        for next_value in ("https://attacker.example/collect", "//attacker.example/collect",
                           "https://fc.example.org.attacker.example/post_auth/", "javascript:alert(1)"):
            with self.subTest(next_value=next_value):
                response = self.sign_in(next_value)

                self.assertEqual(response.status_code, 302)
                self.assertEqual(response["Location"], "/")
                self.assertNotIn("token", response["Location"])

    def test_named_service_gets_its_tokens_at_its_post_auth_page(self):
        response = self.sign_in("FarmCalendar")

        self.assertTrue(response["Location"].startswith("https://fc.example.org/post_auth/?"))
        query = parse_qs(urlparse(response["Location"]).query)
        self.assertEqual(AccessToken(query["access_token"][0])["username"], "someone")
        self.assertEqual(RefreshToken(query["refresh_token"][0])["username"], "someone")

    def test_configured_post_auth_address_is_accepted_as_written(self):
        response = self.sign_in("https://irm.example.org/post_auth/")

        self.assertTrue(response["Location"].startswith("https://irm.example.org/post_auth/?access_token="))

    def test_a_wrong_password_is_refused_and_counted_once(self):
        # Two failures under a limit of three: still allowed (counted twice, they would have locked the account).
        for _ in range(2):
            response = self.sign_in("FarmCalendar", password="wrong")
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Invalid credentials")
        self.assertEqual(self.sign_in("FarmCalendar").status_code, 302)

        caches["security"].clear()
        for _ in range(3):
            self.sign_in("FarmCalendar", password="wrong")
        self.assertContains(self.sign_in("FarmCalendar"), "Too many login attempts")

    def test_token_destination(self):
        self.assertEqual(token_destination("FarmCalendar"), "https://fc.example.org/post_auth/")
        self.assertEqual(token_destination("https://irm.example.org/post_auth/"), "https://irm.example.org/post_auth/")
        self.assertIsNone(token_destination("https://irm.example.org/post_auth/?x=1"))
        self.assertIsNone(token_destination("https://attacker.example/"))
        self.assertIsNone(token_destination(""))


@override_settings(LOGIN_THROTTLE_ATTEMPTS=5, LOGIN_THROTTLE_WINDOW_SECONDS=600)
class AdminSignInLockoutTests(TestCase):
    def setUp(self):
        caches["security"].clear()
        get_user_model().objects.create_superuser("site_admin", "site_admin@example.org", "Right-Pass-1234")

    def post(self, client, password):
        return client.post("/admin/login/", {"username": "site_admin", "password": password, "next": "/admin/"})

    def test_right_password_after_repeated_failures_is_refused(self):
        client = Client()
        for attempt in range(5):
            self.assertContains(self.post(client, f"wrong-{attempt}"), "Please enter the correct")

        response = self.post(client, "Right-Pass-1234")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Too many sign-in attempts")
        self.assertNotIn("_auth_user_id", client.session)

    def test_success_clears_the_count(self):
        client = Client()
        for attempt in range(4):
            self.post(client, f"wrong-{attempt}")
        self.assertEqual(self.post(client, "Right-Pass-1234").status_code, 302)

        other = Client()
        for attempt in range(4):
            self.post(other, f"wrong-again-{attempt}")
        self.assertEqual(self.post(other, "Right-Pass-1234").status_code, 302)

    def test_the_lockout_is_shared_with_the_sign_in_api(self):
        client = Client()
        for attempt in range(5):
            client.post("/api/login/", {"username": "site_admin", "password": f"wrong-{attempt}"})

        self.assertContains(self.post(client, "Right-Pass-1234"), "Too many sign-in attempts")


class ContentSecurityPolicyTests(TestCase):
    def test_pages_allow_only_gatekeepers_own_scripts(self):
        for path in ("/login/", "/admin/login/", "/no-such-page/"):
            with self.subTest(path=path):
                policy = Client().get(path)["Content-Security-Policy"]

                self.assertIn("script-src 'self';", policy)
                self.assertIn("frame-ancestors 'none'", policy)
                self.assertIn("object-src 'none'", policy)
                self.assertNotIn("unsafe-eval", policy)

    def test_no_inline_script_in_gatekeepers_templates(self):
        for template in Path(settings.BASE_DIR, "templates").rglob("*.html"):
            with self.subTest(template=template.name):
                self.assertNotIn("<script>", template.read_text())

    def test_admin_session_is_short(self):
        self.assertLessEqual(settings.SESSION_COOKIE_AGE, 8 * 3600)
