"""Installation settings saved from the dashboard: who may see and change them, what is stored, what is sent back."""
import json

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from aegis.models import InstallationSettings
from aegis.utils.secret_box import seal, unseal

OWM_KEY = "0123456789abcdef0123456789abcdef"
MAPBOX = "pk.eyJ1IjoidGVzdCIsImEiOiJ0ZXN0In0.abcDEF123_-xyz"


class InstallationSettingsTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin_user = users.create_superuser(username="su", email="su@example.com", password=None)
        self.admin = APIClient()
        self.admin.force_authenticate(self.admin_user)
        self.member = APIClient()
        self.member.force_authenticate(users.create_user(username="m", email="m@example.com", password=None))
        self.service = APIClient()
        self.service.force_authenticate(
            users.create_superuser(username="openagri_services", email="s@service.invalid", password=None)
        )
        self.url = reverse("api_installation_settings")
        self.keys_url = reverse("api_installation_service_keys")

    def save(self, **values):
        return self.admin.patch(self.url, values, format="json")

    def test_only_platform_admins_see_and_change_the_settings(self):
        self.assertEqual(APIClient().get(self.url).status_code, 401)
        self.assertEqual(self.member.get(self.url).status_code, 403)
        self.assertEqual(self.member.patch(self.url, {"mapbox_token": MAPBOX}, format="json").status_code, 403)
        response = self.admin.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response.json()["openweathermap_api_key"], {"saved": False, "ends_with": "", "unreadable": False})
        self.assertEqual(response.json()["mapbox_token"], {"saved": False, "ends_with": ""})
        self.assertIsNone(response.json()["updated_at"])
        self.assertFalse(InstallationSettings.objects.exists(), "reading must not create the row")

    def test_a_saved_key_is_encrypted_and_never_sent_back(self):
        response = self.save(openweathermap_api_key=f"  {OWM_KEY} ")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["openweathermap_api_key"], {"saved": True, "ends_with": "cdef", "unreadable": False})
        self.assertEqual(body["updated_by"], "su")
        self.assertNotIn(OWM_KEY, json.dumps(body))
        self.assertNotIn(OWM_KEY, json.dumps(self.admin.get(self.url).json()))
        stored = InstallationSettings.current().openweathermap_api_key
        self.assertNotIn(OWM_KEY, stored)
        self.assertEqual(unseal(stored), OWM_KEY)

    def test_the_services_account_alone_reads_the_key(self):
        self.save(openweathermap_api_key=OWM_KEY)
        response = self.service.get(self.keys_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"openweathermap_api_key": OWM_KEY})
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(self.admin.get(self.keys_url).status_code, 403)
        self.assertEqual(self.member.get(self.keys_url).status_code, 403)
        self.assertEqual(APIClient().get(self.keys_url).status_code, 401)

    @override_settings(GATEKEEPER_SERVICE_ACCOUNT="su")
    def test_the_services_account_is_configurable(self):
        self.save(openweathermap_api_key=OWM_KEY)
        self.assertEqual(self.admin.get(self.keys_url).json(), {"openweathermap_api_key": OWM_KEY})
        self.assertEqual(self.service.get(self.keys_url).status_code, 403)

    def test_nothing_saved_means_an_empty_key_for_the_services(self):
        self.assertEqual(self.service.get(self.keys_url).json(), {"openweathermap_api_key": ""})

    def test_removing_a_key(self):
        self.save(openweathermap_api_key=OWM_KEY)
        response = self.save(openweathermap_api_key="")
        self.assertEqual(response.json()["openweathermap_api_key"]["saved"], False)
        self.assertEqual(self.service.get(self.keys_url).json(), {"openweathermap_api_key": ""})
        response = self.save(openweathermap_api_key=None)
        self.assertEqual(response.status_code, 200)

    def test_wrong_values_are_refused_and_nothing_is_saved(self):
        for values in (
            {"openweathermap_api_key": "short"},
            {"openweathermap_api_key": "has spaces in it 1234567"},
            {"openweathermap_api_key": 12345678901234567},
            {"mapbox_token": "sk.eyJ1Ijoic2VjcmV0In0.abc"},
            {"mapbox_token": "pk.only-one-part"},
            {"mapbox_token": MAPBOX, "openweathermap_api_key": "bad"},
            {"something_else": "x"},
            {},
        ):
            response = self.save(**values)
            self.assertEqual(response.status_code, 400, values)
            self.assertIn("error", response.json())
        self.assertFalse(InstallationSettings.objects.exists())

    def test_the_mapbox_token_reaches_every_signed_in_account(self):
        self.assertIsNone(self.member.get(reverse("api_me")).json()["installation"]["mapbox_token"])
        response = self.save(mapbox_token=MAPBOX)
        self.assertEqual(response.json()["mapbox_token"], {"saved": True, "ends_with": "_-xyz"[-4:]})
        self.assertEqual(self.member.get(reverse("api_me")).json()["installation"], {"mapbox_token": MAPBOX})

    def test_me_never_carries_the_weather_key(self):
        self.save(openweathermap_api_key=OWM_KEY, mapbox_token=MAPBOX)
        for client in (self.member, self.admin, self.service):
            self.assertNotIn(OWM_KEY, json.dumps(client.get(reverse("api_me")).json()))

    def test_saving_one_setting_keeps_the_other(self):
        self.save(openweathermap_api_key=OWM_KEY)
        self.save(mapbox_token=MAPBOX)
        self.assertEqual(self.service.get(self.keys_url).json(), {"openweathermap_api_key": OWM_KEY})
        self.assertEqual(self.admin.get(self.url).json()["mapbox_token"]["saved"], True)

    def test_a_key_saved_under_another_secret_key_needs_saving_again(self):
        with override_settings(SECRET_KEY="an-earlier-secret-key"):
            sealed = seal(OWM_KEY)
        row = InstallationSettings.for_update()
        row.openweathermap_api_key = sealed
        row.save()
        self.assertEqual(
            self.admin.get(self.url).json()["openweathermap_api_key"],
            {"saved": False, "ends_with": "", "unreadable": True},
        )
        self.assertEqual(self.service.get(self.keys_url).json(), {"openweathermap_api_key": ""})

    def test_inactive_or_suspended_admins_are_refused(self):
        self.admin_user.status = 0
        self.admin_user.save()
        self.assertEqual(self.admin.get(self.url).status_code, 403)

    def test_the_log_names_what_changed_but_not_the_value(self):
        with self.assertLogs("aegis.views.api.installation_settings_views", level="INFO") as logs:
            self.save(openweathermap_api_key=OWM_KEY)
        self.assertIn("openweathermap_api_key saved", logs.output[0])
        self.assertNotIn(OWM_KEY, "".join(logs.output))
