"""Four repairs of the 22 December audit: no entitlement table in the tokens, Inactive accounts refused by the
admin and site sign-in too, the catalogue closed to accounts without a tenant, lockout counts kept atomically,
and the expired token records flushed once a day."""
import datetime
import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache, caches
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from aegis import throttles
from aegis.auth_backends import EmailOrUsernameModelBackend
from aegis.models import FarmCalendarResourceCache, SignInFailure, Tenant
from aegis.serializers import EXPIRED_TOKENS_FLUSHED_KEY, issue_token_pair

PASSWORD = "Right-Pass-1234"


def account(username, **fields):
    return get_user_model().objects.create_user(username=username, email=f"{username}@farm.test", password=PASSWORD, **fields)


class TokensCarryNoEntitlementsTests(TestCase):
    def setUp(self):
        cache.clear()
        caches["security"].clear()
        self.user = account("someone")

    def test_a_fresh_pair_has_the_names_but_not_the_entitlement_table(self):
        response = APIClient().post("/api/login/", {"username": "someone", "password": PASSWORD}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        for token in (AccessToken(response.data["access"]), RefreshToken(response.data["refresh"])):
            self.assertEqual(token["username"], "someone")
            self.assertNotIn("service_access", token.payload)


class AdminSignInHonoursTheStatusTests(TestCase):
    def test_an_inactive_or_deleted_account_cannot_sign_in_to_the_admin(self):
        user = account("paused")
        backend = EmailOrUsernameModelBackend()
        self.assertEqual(backend.authenticate(None, username="paused", password=PASSWORD), user)
        for status in (0, 2):  # Inactive, Deleted
            user.status = status
            user.save(update_fields=["status"])
            self.assertIsNone(backend.authenticate(None, username="paused", password=PASSWORD), status)
            self.assertIsNone(backend.authenticate(None, username="paused@farm.test", password=PASSWORD), status)


class CatalogueTenancyTests(TestCase):
    def setUp(self):
        cache.clear()
        self.ours = Tenant.objects.create(code="ours", slug="ours", name="Ours")
        theirs = Tenant.objects.create(code="theirs", slug="theirs", name="Theirs")
        for tenant, name in ((self.ours, "Our farm"), (theirs, "Their farm"), (None, "Nobody's farm")):
            FarmCalendarResourceCache.objects.create(resource_type="farm", resource_id=__import__("uuid").uuid4(),
                                                     tenant=tenant, name=name, status=1)

    def names(self, user):
        client = APIClient()
        client.force_authenticate(user)
        response = client.get("/api/farmcalendar-catalog/")
        self.assertEqual(response.status_code, 200, response.content)
        return sorted(farm["name"] for farm in response.data["farms"])

    def test_an_account_without_a_tenant_sees_no_farms(self):
        self.assertEqual(self.names(account("tenantless")), [])

    def test_an_account_with_a_tenant_sees_only_its_own(self):
        self.assertEqual(self.names(account("member", tenant=self.ours)), ["Our farm"])

    def test_a_platform_admin_sees_them_all(self):
        self.assertEqual(self.names(account("root", is_superuser=True)), ["Nobody's farm", "Our farm", "Their farm"])


@override_settings(LOGIN_THROTTLE_ATTEMPTS=100, LOGIN_THROTTLE_IDENTIFIER_ATTEMPTS=100, LOGIN_THROTTLE_IP_ATTEMPTS=100)
class LockoutCountsAreKeptByTheDatabaseTests(TestCase):
    """The counts are rows changed by one UPDATE each (count = count + 1), never read, added to and written back,
    so parallel failures cannot lose each other's. SQLite's file lock keeps a threaded test from running here;
    the shape of the update is what the tests pin down."""

    def setUp(self):
        caches["security"].clear()
        cache.clear()
        self.request = RequestFactory().post("/api/login/", REMOTE_ADDR="10.0.0.7")
        self.key = throttles._keys(self.request, "someone")["identifier"]

    def test_sixteen_failures_are_sixteen(self):
        for _ in range(16):
            throttles.register_login_failure(self.request, "someone")
        count, until = throttles._read(self.key)
        self.assertEqual(count, 16)
        self.assertIsNotNone(until)

    def test_a_count_is_changed_in_place_not_from_a_stale_read(self):
        throttles._bump(self.key)
        throttles._bump(self.key)
        # Another thread's read-add-write with a stale count of 1 would leave 2; the UPDATE on the row gives 3.
        with patch.object(throttles, "_read", return_value=(1, time.time() + 600)):
            self.assertEqual(throttles._bump(self.key), 3)
        self.assertEqual(SignInFailure.objects.get(key=self.key).count, 3)

    def test_the_window_starts_at_the_first_failure_and_a_success_clears_it(self):
        throttles._bump(self.key)
        _, first_until = throttles._read(self.key)
        throttles._bump(self.key)
        self.assertEqual(throttles._read(self.key), (2, first_until))
        throttles.clear_login_failures(self.request, "someone")
        self.assertEqual(throttles._read(self.key), (0, None))
        self.assertFalse(SignInFailure.objects.filter(key=self.key).exists())

    def test_an_ended_window_starts_again_at_one(self):
        throttles._bump(self.key)
        SignInFailure.objects.filter(key=self.key).update(until=time.time() - 1)
        self.assertEqual(throttles._read(self.key), (0, None))
        self.assertEqual(throttles._bump(self.key), 1)


class ExpiredTokenRecordsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = account("someone")

    def outstanding(self, jti, days):
        return OutstandingToken.objects.create(user=self.user, jti=jti, token="x", created_at=timezone.now(),
                                               expires_at=timezone.now() + datetime.timedelta(days=days))

    def test_a_sign_in_flushes_the_expired_records_once_a_day(self):
        expired, current = self.outstanding("old", -1), self.outstanding("new", 1)
        issue_token_pair(self.user)
        self.assertFalse(OutstandingToken.objects.filter(pk=expired.pk).exists())
        self.assertTrue(OutstandingToken.objects.filter(pk=current.pk).exists())
        self.assertIsNotNone(cache.get(EXPIRED_TOKENS_FLUSHED_KEY))
        # The next sign-ins of the day leave the table alone
        later = self.outstanding("later", -1)
        issue_token_pair(self.user)
        self.assertTrue(OutstandingToken.objects.filter(pk=later.pk).exists())
