"""The installation's versions for platform admins: what each part runs and whether a newer build is available."""
from unittest.mock import patch

import requests
import requests_mock
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from aegis.models import RegisteredService
from aegis.services import versions

GK_RUNNING = "1" * 40
WEATHER_RUNNING = "2" * 40
WEATHER_LATEST = "3" * 40
PDM_LATEST = "4" * 40
DASHBOARD = "5" * 40
API = "https://api.github.com/repos/openagri-eu"


def runs_url(repository):
    return f"{API}/{repository}/actions/workflows/docker-image.yml/runs?branch=main&status=success&per_page=1"


def latest(sha):
    return {"workflow_runs": [{"head_sha": sha, "updated_at": "2026-12-11T15:00:00Z"}]}


@override_settings(OPENAGRI_COMMIT=GK_RUNNING, GATEKEEPER_UPDATE_CHECK=True, GATEKEEPER_UPDATE_SOURCE="openagri-eu")
class InstallationVersionsTests(TestCase):
    def setUp(self):
        cache.clear()
        users = get_user_model().objects
        self.admin = APIClient()
        self.admin.force_authenticate(users.create_superuser(username="su", email="su@example.com", password=None))
        self.member = APIClient()
        self.member.force_authenticate(users.create_user(username="m", email="m@example.com", password=None))
        for name, base in (("weather_data", "http://weathersrv:8004/"), ("pdm", "http://pdm:8003/")):
            for endpoint in ("api/a/", "api/b/"):   # several endpoints per service, as registered
                RegisteredService.objects.create(service_name=name, base_url=base, endpoint=endpoint, methods=["GET"])
        self.url = reverse("api_installation_versions")
        self.http = requests_mock.Mocker()
        self.http.start()
        self.addCleanup(self.http.stop)
        self.http.get("http://weathersrv:8004/version", json={"service": "weather", "commit": WEATHER_RUNNING})
        self.http.get("http://pdm:8003/version", status_code=404)       # an image from before /version
        self.http.get(runs_url("OpenAgri-gatekeeper"), json=latest(GK_RUNNING))
        self.http.get(runs_url("OpenAgri-UserDashboard"), json=latest(DASHBOARD))
        self.http.get(runs_url("OpenAgri-WeatherService"), json=latest(WEATHER_LATEST))
        self.http.get(runs_url("OpenAgri-PestAndDiseaseManagement"), json=latest(PDM_LATEST))
        self.http.get(f"{API}/OpenAgri-WeatherService/compare/{WEATHER_RUNNING}...{WEATHER_LATEST}",
                      json={"status": "ahead", "ahead_by": 3, "files": [{"filename": "src/x.py"}]})

    def parts(self, **query):
        response = self.admin.get(self.url, query)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        return response.json(), {p["key"]: p for p in response.json()["components"]}

    def test_platform_admins_only(self):
        self.assertEqual(APIClient().get(self.url).status_code, 401)
        self.assertEqual(self.member.get(self.url).status_code, 403)

    def test_each_installed_part_with_its_state(self):
        body, parts = self.parts(dashboard=DASHBOARD)
        self.assertEqual(list(parts), ["gatekeeper", "dashboard", "weather", "pdm"], "not installed: not listed")
        self.assertEqual(parts["gatekeeper"]["state"], "up_to_date")
        self.assertEqual(parts["dashboard"]["state"], "up_to_date")
        self.assertEqual(parts["weather"]["state"], "update_available")
        self.assertEqual(parts["weather"]["commits_behind"], 3)
        self.assertEqual(parts["weather"]["running"], WEATHER_RUNNING)
        self.assertEqual(parts["weather"]["latest"], WEATHER_LATEST)
        self.assertEqual(parts["weather"]["repository"], "https://github.com/openagri-eu/OpenAgri-WeatherService")
        self.assertEqual(parts["pdm"]["state"], "unknown")
        self.assertIn("built before versions were recorded", parts["pdm"]["reason"])
        self.assertTrue(body["update_available"])
        self.assertEqual(body["source"], "openagri-eu")

    def test_a_merge_commit_with_the_same_files_is_not_newer(self):
        self.http.get(f"{API}/OpenAgri-WeatherService/compare/{WEATHER_RUNNING}...{WEATHER_LATEST}",
                      json={"status": "ahead", "ahead_by": 1, "files": []})
        _, parts = self.parts()
        self.assertEqual(parts["weather"]["state"], "up_to_date")

    def test_a_local_build_is_unknown(self):
        self.http.get(f"{API}/OpenAgri-WeatherService/compare/{WEATHER_RUNNING}...{WEATHER_LATEST}", status_code=404)
        _, parts = self.parts()
        self.assertEqual(parts["weather"]["state"], "unknown")
        self.assertIn("built locally", parts["weather"]["reason"])

    def test_a_running_version_newer_than_the_latest_build_is_not_an_update(self):
        self.http.get(f"{API}/OpenAgri-WeatherService/compare/{WEATHER_RUNNING}...{WEATHER_LATEST}",
                      json={"status": "behind", "behind_by": 2, "ahead_by": 0, "files": [{"filename": "x"}]})
        # The lookups run in worker threads, each with its own cache object: patch the class they all use.
        with patch.object(LocMemCache, "touch", autospec=True, side_effect=LocMemCache.touch) as touch:
            _, parts = self.parts()
        self.assertEqual(parts["weather"]["state"], "unknown")
        self.assertIn("newer version than the latest published build", parts["weather"]["reason"])
        # Deployed before its build was published: GitHub is asked again in 10 minutes, not in 6 hours.
        self.assertEqual([c.args[1:] for c in touch.call_args_list],
                         [("versions:latest:openagri-eu:OpenAgri-WeatherService", versions.RUNNING_SECONDS)])

    def test_the_dashboard_sends_its_own_version_and_nonsense_is_ignored(self):
        _, parts = self.parts(dashboard="not-a-commit")
        self.assertEqual(parts["dashboard"]["running"], "")
        self.assertEqual(parts["dashboard"]["state"], "unknown")

    def test_github_down_means_unknown_and_is_not_asked_again_at_once(self):
        for repository in ("OpenAgri-gatekeeper", "OpenAgri-UserDashboard", "OpenAgri-WeatherService",
                           "OpenAgri-PestAndDiseaseManagement"):
            self.http.get(runs_url(repository), exc=requests.ConnectionError)
        _, parts = self.parts(dashboard=DASHBOARD)
        self.assertEqual({p["state"] for p in parts.values()}, {"unknown"})
        self.assertIn("GitHub couldn't be asked", parts["gatekeeper"]["reason"])
        asked = self.http.call_count
        self.parts(dashboard=DASHBOARD)
        github_calls = [r for r in self.http.request_history[asked:] if "api.github.com" in r.url]
        self.assertEqual(github_calls, [], "a failure is remembered for an hour")

    def test_answers_are_kept_so_github_and_the_services_are_not_asked_every_time(self):
        self.parts(dashboard=DASHBOARD)
        asked = self.http.call_count
        self.parts(dashboard=DASHBOARD)
        self.assertEqual(self.http.call_count, asked)

    @override_settings(GATEKEEPER_UPDATE_CHECK=False)
    def test_checking_can_be_switched_off(self):
        _, parts = self.parts(dashboard=DASHBOARD)
        self.assertEqual(parts["weather"]["running"], WEATHER_RUNNING, "versions are still shown")
        self.assertEqual(parts["weather"]["state"], "unknown")
        self.assertIn("switched off", parts["weather"]["reason"])
        self.assertFalse(any("api.github.com" in r.url for r in self.http.request_history))

    @override_settings(GATEKEEPER_UPDATE_SOURCE="agstack")
    def test_another_source_organisation(self):
        self.http.get(runs_url("OpenAgri-gatekeeper").replace("openagri-eu", "agstack"), json=latest(GK_RUNNING))
        _, parts = self.parts()
        self.assertEqual(parts["gatekeeper"]["repository"], "https://github.com/agstack/OpenAgri-gatekeeper")
        self.assertEqual(parts["gatekeeper"]["state"], "up_to_date")

    def test_a_service_that_does_not_answer(self):
        self.http.get("http://weathersrv:8004/version", exc=requests.ConnectTimeout)
        _, parts = self.parts()
        self.assertEqual(parts["weather"]["running"], "")
        self.assertEqual(parts["weather"]["state"], "unknown")

    def test_clean_commit(self):
        self.assertEqual(versions.clean_commit(" ABCDEF1 "), "abcdef1")
        for value in ("", None, "abc", "g" * 40, "1" * 41, "1234567; rm"):
            self.assertEqual(versions.clean_commit(value), "")
