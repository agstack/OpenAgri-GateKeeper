"""The "page not found" and "server error" answers: OpenAgri pages for people, JSON for API calls, no details."""

from unittest import mock

from django.contrib.staticfiles import finders
from django.test import RequestFactory, SimpleTestCase, override_settings

from gatekeeper import urls
from gatekeeper.common import custom_page_not_found_view, custom_server_error_view


@override_settings(DEBUG=False, GATEKEEPER_DASHBOARD_URL="")
class PageNotFoundTests(SimpleTestCase):
    def test_unknown_page_gets_the_openagri_page_not_the_url_list(self):
        response = self.client.get("/ad/")

        self.assertEqual(response.status_code, 404)
        self.assertTemplateUsed(response, "errors/404.html")
        self.assertContains(response, "This page doesn't exist", status_code=404)
        self.assertNotContains(response, "/login/", status_code=404)
        self.assertNotContains(response, "Go to OpenAgri", status_code=404)
        self.assertNotContains(response, "URLconf", status_code=404)
        self.assertNotContains(response, "api/proxy", status_code=404)

    @override_settings(GATEKEEPER_DASHBOARD_URL="https://fmis.example.org/")
    def test_page_has_no_links_even_with_a_dashboard_address(self):
        response = self.client.get("/no-such-page/")

        self.assertNotContains(response, "<a ", status_code=404)
        self.assertNotContains(response, "fmis.example.org", status_code=404)
        self.assertNotContains(response, 'class="actions"', status_code=404)

    def test_unknown_api_path_gets_json(self):
        response = self.client.get("/api/no-such-endpoint/")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(response.json(), {"detail": "Not found."})

    def test_client_asking_for_json_gets_json(self):
        response = self.client.get("/no-such-page/", HTTP_ACCEPT="application/json")

        self.assertEqual(response.json(), {"detail": "Not found."})

    def test_project_uses_these_handlers(self):
        self.assertIs(urls.handler404, custom_page_not_found_view)
        self.assertIs(urls.handler500, custom_server_error_view)

    def test_logo_is_a_static_file(self):
        self.assertIsNotNone(finders.find("images/openagri-logo.png"))


@override_settings(DEBUG=False, GATEKEEPER_DASHBOARD_URL="https://fmis.example.org/")
class ServerErrorTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_page_for_people_shows_no_details(self):
        response = custom_server_error_view(self.factory.get("/admin/some/page/"))

        self.assertEqual(response.status_code, 500)
        body = response.content.decode()
        self.assertIn("Something went wrong", body)
        self.assertIn('href="https://fmis.example.org/"', body)
        self.assertNotIn("Traceback", body)

    @override_settings(GATEKEEPER_DASHBOARD_URL="javascript:alert(1)")
    def test_dashboard_address_must_be_http(self):
        body = custom_server_error_view(self.factory.get("/admin/")).content.decode()

        self.assertNotIn("javascript:", body)
        self.assertNotIn("Go to OpenAgri", body)
        self.assertIn("Try again", body)

    def test_api_call_gets_json(self):
        response = custom_server_error_view(self.factory.get("/api/me/"))

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertJSONEqual(response.content, {"detail": "Server error."})

    def test_plain_text_if_the_page_itself_fails(self):
        with mock.patch("gatekeeper.common.render_to_string", side_effect=RuntimeError("template broken")), \
                self.assertLogs("gatekeeper.common", level="ERROR"):
            response = custom_server_error_view(self.factory.get("/admin/"))

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.assertIn(b"Something went wrong", response.content)

    def test_view_that_raises_gets_the_page_through_django(self):
        """A real exception inside a view ends at the 500 page, not a traceback."""
        self.client.raise_request_exception = False
        with mock.patch("aegis.views.home_view.HomeView.get", side_effect=RuntimeError("boom")), \
                self.assertLogs("django.request", level="ERROR"):
            response = self.client.get("/")

        self.assertEqual(response.status_code, 500)
        self.assertContains(response, "Something went wrong", status_code=500)
        self.assertNotContains(response, "boom", status_code=500)
