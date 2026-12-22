"""
Security hardening tests: sign-in lockout (also per account), request rates of sign-in and session
renewal, client address behind proxies, refresh-token rotation, upload size, proxied error bodies, per-service action checks, time limits on calls to the
services and the server limits that keep slow requests from blocking GateKeeper.
"""
import time

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import requests

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.cache import cache, caches
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle

from aegis.models import PermissionMaster, RegisteredService, ServiceMaster, Tenant
from aegis.throttles import UserOrDemoRateThrottle, get_client_ip, is_demo_sign_in_name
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


@override_settings(
    LOGIN_THROTTLE_ATTEMPTS=5, LOGIN_THROTTLE_IDENTIFIER_ATTEMPTS=8, LOGIN_THROTTLE_WINDOW_SECONDS=600
)
class AccountLockoutTests(TestCase):
    """A username and the email of one account share one budget, without a 429 that would show it."""

    def setUp(self):
        cache.clear()
        caches["security"].clear()
        self.client = APIClient()
        get_user_model().objects.create_user(
            username="farmer", email="farmer@example.com", password="Correct-horse-1"
        )

    def _login(self, username, password, ip="203.0.113.10"):
        return self.client.post(
            reverse("api_login"), {"username": username, "password": password}, format="json", REMOTE_ADDR=ip
        )

    def test_username_and_email_share_one_budget_per_address(self):
        for name in ("farmer", "farmer", "farmer", "FARMER@example.com", "farmer@example.com"):
            self.assertEqual(self._login(name, "Wrong-horse-1").status_code, 401)
        # Neither name has five failures of its own, but the account has.
        self.assertEqual(self._login("farmer", "Correct-horse-1").status_code, 401)
        self.assertEqual(self._login("farmer", "Correct-horse-1", ip="203.0.113.20").status_code, 200)

    def test_username_and_email_share_one_budget_from_anywhere(self):
        for i in range(4):
            self._login("farmer", "Wrong-horse-1", ip=f"198.51.100.{i + 1}")
            self._login("farmer@example.com", "Wrong-horse-1", ip=f"198.51.100.{i + 101}")
        self.assertEqual(self._login("farmer", "Correct-horse-1", ip="198.51.100.200").status_code, 401)

    def test_other_name_of_a_locked_account_answers_like_an_unknown_name(self):
        for _ in range(5):
            self._login("farmer", "Wrong-horse-1")
        self.assertEqual(self._login("farmer", "Correct-horse-1").status_code, 429)

        def attempts(name, password):
            return [self._login(name, password) for _ in range(6)]

        own_email = attempts("farmer@example.com", "Correct-horse-1")
        unknown = attempts("nobody@example.com", "Correct-horse-1")
        self.assertEqual([r.status_code for r in own_email], [401] * 5 + [429])
        self.assertEqual([r.status_code for r in own_email], [r.status_code for r in unknown])
        self.assertEqual(own_email[0].json(), unknown[0].json())
        self.assertEqual(own_email[-1].json().keys(), unknown[-1].json().keys())

    def test_a_paused_account_is_refused_without_checking_the_password(self):
        for _ in range(5):
            self._login("farmer@example.com", "Wrong-horse-1")
        # Same work as for an unknown name: one hash of the typed password, no check against the account's.
        with patch("django.contrib.auth.base_user.make_password", wraps=make_password) as hashed, \
                patch("django.contrib.auth.base_user.AbstractBaseUser.check_password") as checked:
            self.assertEqual(self._login("farmer", "Correct-horse-1").status_code, 401)
        hashed.assert_called_once_with("Correct-horse-1")
        checked.assert_not_called()

    def test_successful_sign_in_clears_the_account_count(self):
        for _ in range(4):
            self._login("farmer@example.com", "Wrong-horse-1")
        self.assertEqual(self._login("farmer", "Correct-horse-1").status_code, 200)
        for _ in range(4):
            self._login("farmer", "Wrong-horse-1")
        self.assertEqual(self._login("farmer", "Correct-horse-1").status_code, 200)


@override_settings(
    LOGIN_THROTTLE_ATTEMPTS=5,
    LOGIN_THROTTLE_IDENTIFIER_ATTEMPTS=8,
    LOGIN_THROTTLE_IP_ATTEMPTS=8,
    LOGIN_THROTTLE_WINDOW_SECONDS=600,
    GATEKEEPER_DEMO_SIGN_IN_NAMES=("demo", "demo@example.com"),
)
class DemoAccountLockoutTests(TestCase):
    """A demo account whose password is published keeps only the per-address count, so a flood of
    wrong passwords cannot take it away from the people it was given to."""

    def setUp(self):
        cache.clear()
        caches["security"].clear()
        self.client = APIClient()
        get_user_model().objects.create_user(
            username="demo", email="demo@example.com", password="Public-demo-1", is_read_only=True
        )
        get_user_model().objects.create_user(
            username="farmer", email="farmer@example.com", password="Correct-horse-1"
        )

    def _login(self, username, password, ip="203.0.113.10"):
        return self.client.post(
            reverse("api_login"), {"username": username, "password": password}, format="json", REMOTE_ADDR=ip
        )

    def test_a_flood_of_wrong_passwords_leaves_the_demo_account_usable(self):
        for i in range(30):
            self.assertEqual(self._login("demo", "Wrong-demo-1", ip=f"198.51.100.{i + 1}").status_code, 401)
        self.assertEqual(self._login("demo", "Public-demo-1", ip="203.0.113.77").status_code, 200)

    def test_the_other_name_of_the_demo_account_does_not_pause_it_either(self):
        for i in range(12):
            self._login("demo@example.com", "Wrong-demo-1", ip=f"198.51.100.{i + 1}")
        self.assertEqual(self._login("demo", "Public-demo-1", ip="203.0.113.77").status_code, 200)

    def test_wrong_passwords_from_one_address_are_still_limited(self):
        for _ in range(8):
            self.assertEqual(self._login("demo", "Wrong-demo-1").status_code, 401)
        self.assertEqual(self._login("demo", "Public-demo-1").status_code, 429)
        # Only that address: everyone else still gets in.
        self.assertEqual(self._login("demo", "Public-demo-1", ip="203.0.113.20").status_code, 200)

    def test_an_account_that_can_change_data_keeps_the_lockout(self):
        get_user_model().objects.filter(username="demo").update(is_read_only=False)
        for _ in range(5):
            self._login("demo", "Wrong-demo-1")
        self.assertEqual(self._login("demo", "Public-demo-1").status_code, 429)

    def test_a_read_only_tenant_admin_keeps_the_lockout(self):
        get_user_model().objects.filter(username="demo").update(is_tenant_admin=True)
        for _ in range(5):
            self._login("demo", "Wrong-demo-1")
        self.assertEqual(self._login("demo", "Public-demo-1").status_code, 429)

    def test_a_name_in_the_setting_without_an_account_is_counted_as_usual(self):
        with override_settings(GATEKEEPER_DEMO_SIGN_IN_NAMES=("nobody",)):
            for _ in range(5):
                self._login("nobody", "Wrong-demo-1")
            self.assertEqual(self._login("nobody", "Wrong-demo-1").status_code, 429)

    def test_other_accounts_are_unaffected(self):
        for _ in range(5):
            self._login("farmer", "Wrong-horse-1")
        self.assertEqual(self._login("farmer", "Correct-horse-1").status_code, 429)

    @override_settings(GATEKEEPER_DEMO_SIGN_IN_NAMES=())
    def test_without_the_setting_the_demo_account_is_an_ordinary_account(self):
        for _ in range(5):
            self._login("demo", "Wrong-demo-1")
        self.assertEqual(self._login("demo", "Public-demo-1").status_code, 429)


@override_settings(GATEKEEPER_DEMO_ACCOUNT="demo", GATEKEEPER_DEMO_REFRESH_DAYS=1)
class DemoSignInTests(TestCase):
    """POST /api/demo-login/ hands out a session on the demo account, with no password anywhere."""

    def setUp(self):
        cache.clear()
        caches["security"].clear()
        self.client = APIClient()
        self.demo = get_user_model().objects.create_user(
            username="demo", email="demo@example.com", password="Not-published-1", is_read_only=True
        )

    def _demo_login(self, ip="203.0.113.10"):
        return self.client.post(reverse("api_demo_login"), {}, format="json", REMOTE_ADDR=ip)

    def _rates(self, **rates):
        return patch.dict(SimpleRateThrottle.THROTTLE_RATES, rates)

    def test_it_hands_out_a_session_that_works(self):
        answer = self._demo_login()
        self.assertEqual(answer.status_code, 200)
        body = answer.json()
        self.assertTrue(body["access"] and body["refresh"])
        me = self.client.get(
            reverse("api_me"), HTTP_AUTHORIZATION=f"Bearer {body['access']}", REMOTE_ADDR="203.0.113.10"
        )
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["user"]["username"], "demo")
        self.assertIs(me.json()["user"]["is_read_only"], True)

    def test_the_session_is_renewable_for_a_day_not_a_month(self):
        from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
        from rest_framework_simplejwt.tokens import RefreshToken

        refresh = RefreshToken(self._demo_login().json()["refresh"])
        lifetime = datetime.fromtimestamp(refresh["exp"], tz=timezone.utc) - datetime.now(timezone.utc)
        self.assertLess(lifetime, timedelta(days=1, minutes=1))
        self.assertGreater(lifetime, timedelta(hours=23))
        # The saved copy expires with it, so flushexpiredtokens clears it after a day as well.
        saved = OutstandingToken.objects.get(jti=str(refresh["jti"]))
        self.assertLess(saved.expires_at, datetime.now(timezone.utc) + timedelta(days=1, minutes=1))
        # And it really renews a session.
        renewed = self.client.post(
            reverse("token_refresh"), {"refresh": str(refresh)}, format="json", REMOTE_ADDR="203.0.113.10"
        )
        self.assertEqual(renewed.status_code, 200)

    def test_a_password_is_not_needed_at_all(self):
        self.demo.set_unusable_password()
        self.demo.save()
        self.assertEqual(self._demo_login().status_code, 200)
        # And nobody can sign in as it with a password either.
        refused = self.client.post(
            reverse("api_login"), {"username": "demo", "password": "Not-published-1"},
            format="json", REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(refused.status_code, 401)

    @override_settings(GATEKEEPER_DEMO_ACCOUNT="")
    def test_without_the_setting_the_route_is_not_there(self):
        self.assertEqual(self._demo_login().status_code, 404)

    def test_an_account_that_can_change_data_is_never_handed_out(self):
        for field in ("is_read_only", "is_staff", "is_superuser", "is_tenant_admin", "is_active"):
            with self.subTest(field=field):
                # is_read_only off, or any kind of administrator, or not active.
                value = field in ("is_staff", "is_superuser", "is_tenant_admin")
                get_user_model().objects.filter(username="demo").update(**{field: value})
                answer = self._demo_login()
                self.assertEqual(answer.status_code, 503)
                self.assertNotIn("access", answer.json())
                get_user_model().objects.filter(username="demo").update(
                    is_read_only=True, is_staff=False, is_superuser=False, is_tenant_admin=False, is_active=True
                )

    @override_settings(GATEKEEPER_DEMO_ACCOUNT="nobody")
    def test_a_name_without_an_account_refuses_and_says_nothing(self):
        answer = self._demo_login()
        self.assertEqual(answer.status_code, 503)
        self.assertEqual(answer.json()["detail"], "The demo account is not available.")

    def test_only_by_posting(self):
        self.assertEqual(self.client.get(reverse("api_demo_login")).status_code, 405)

    def test_sessions_are_limited_per_address(self):
        with self._rates(demo_login="2/hour"):
            self.assertEqual(self._demo_login().status_code, 200)
            self.assertEqual(self._demo_login().status_code, 200)
            refused = self._demo_login()
            self.assertEqual(refused.status_code, 429)
            self.assertIn("Retry-After", refused)
            self.assertEqual(self._demo_login(ip="203.0.113.20").status_code, 200)

    def test_the_default_rate(self):
        self.assertEqual(settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["demo_login"], "20/hour")


@override_settings(GATEKEEPER_RECAPTCHA_SECRET="a-secret", GATEKEEPER_RECAPTCHA_MIN_SCORE=0.5)
class RecaptchaTests(TestCase):
    """Where reCAPTCHA is on, a sign-in has to bring a token Google likes."""

    def setUp(self):
        cache.clear()
        caches["security"].clear()
        self.client = APIClient()
        get_user_model().objects.create_user(username="farmer", password="Correct-horse-1")

    def _login(self, recaptcha="a-token", password="Correct-horse-1", through_the_proxy=True):
        body = {"username": "farmer", "password": password}
        if recaptcha is not None:
            body["recaptcha"] = recaptcha
        extra = {"HTTP_X_FORWARDED_FOR": "203.0.113.10"} if through_the_proxy else {}
        return self.client.post(reverse("api_login"), body, format="json", REMOTE_ADDR="172.29.0.4", **extra)

    def _google_says(self, **answer):
        return patch("aegis.services.recaptcha.requests.post", return_value=Mock(json=lambda: answer))

    def test_a_good_token_signs_in(self):
        with self._google_says(success=True, action="login", score=0.9) as posted:
            self.assertEqual(self._login().status_code, 200)
        self.assertEqual(posted.call_args.kwargs["data"]["secret"], "a-secret")
        self.assertEqual(posted.call_args.kwargs["data"]["remoteip"], "203.0.113.10")

    def test_what_google_turns_down(self):
        for answer in (
            {"success": False, "error-codes": ["timeout-or-duplicate"]},
            {"success": True, "action": "register", "score": 0.9},  # a token made for another page
            {"success": True, "action": "login", "score": 0.1},     # too likely a bot
            {"success": True, "action": "login"},                   # a v2 key: no score
        ):
            with self.subTest(answer=answer), self._google_says(**answer):
                self.assertEqual(self._login().status_code, 400)

    def test_no_token_never_reaches_the_password(self):
        with patch("aegis.services.recaptcha.requests.post") as posted:
            self.assertEqual(self._login(recaptcha=None).status_code, 400)
            self.assertEqual(self._login(recaptcha="  ").status_code, 400)
        posted.assert_not_called()

    def test_being_stopped_does_not_use_up_the_lockout(self):
        with self._google_says(success=True, action="login", score=0.1):
            for _ in range(10):
                self.assertEqual(self._login().status_code, 400)
        with self._google_says(success=True, action="login", score=0.9):
            self.assertEqual(self._login().status_code, 200)

    def test_google_being_down_does_not_shut_everyone_out(self):
        with patch("aegis.services.recaptcha.requests.post", side_effect=requests.Timeout("no answer")):
            self.assertEqual(self._login().status_code, 200)

    def test_a_service_signing_in_from_inside_is_not_asked_for_one(self):
        """What took FMIS down on 21 December: the services sign in at every start and have no browser."""
        with patch("aegis.services.recaptcha.requests.post") as posted:
            self.assertEqual(self._login(recaptcha=None, through_the_proxy=False).status_code, 200)
        posted.assert_not_called()

    @override_settings(GATEKEEPER_TRUSTED_PROXY_COUNT=0)
    def test_with_no_proxy_in_front_nobody_is_let_through_that_way(self):
        """Without a proxy adding the header, its absence means nothing and everyone is asked."""
        with patch("aegis.services.recaptcha.requests.post") as posted:
            self.assertEqual(self._login(recaptcha=None, through_the_proxy=False).status_code, 400)
        posted.assert_not_called()

    @override_settings(GATEKEEPER_RECAPTCHA_SECRET="")
    def test_without_a_secret_nothing_is_checked(self):
        with patch("aegis.services.recaptcha.requests.post") as posted:
            self.assertEqual(self._login(recaptcha=None).status_code, 200)
        posted.assert_not_called()


class RequestRateTests(TestCase):
    """Sign-in and session renewal have their own rates, not the shared anonymous one."""

    def setUp(self):
        cache.clear()
        caches["security"].clear()
        self.client = APIClient()
        for name in ("grower", "picker"):
            get_user_model().objects.create_user(
                username=name, email=f"{name}@example.com", password="Correct-horse-1"
            )

    def _rates(self, **rates):
        # DRF reads the rates once, into a dict that every throttle class shares.
        return patch.dict(SimpleRateThrottle.THROTTLE_RATES, rates)

    def _login(self, username="grower", ip="203.0.113.10"):
        return self.client.post(
            reverse("api_login"), {"username": username, "password": "Correct-horse-1"},
            format="json", REMOTE_ADDR=ip,
        )

    def _refresh(self, token, ip="203.0.113.10"):
        return self.client.post(reverse("token_refresh"), {"refresh": token}, format="json", REMOTE_ADDR=ip)

    def test_default_rates(self):
        rates = settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]
        self.assertEqual(rates["login"], "60/minute")
        self.assertEqual(rates["token_refresh"], "120/hour")
        self.assertEqual(rates["token_refresh_invalid"], "300/hour")
        self.assertEqual(rates["register"], "10/hour")

    def test_renewals_do_not_use_up_sign_ins(self):
        with self._rates(anon="2/hour", login="3/minute", token_refresh="100/hour"):
            refresh = self._login().json()["refresh"]
            for _ in range(10):
                self.assertEqual(self._refresh(refresh).status_code, 200)
            self.assertEqual(self._login().status_code, 200)

    def test_token_checks_are_not_limited_as_anonymous_requests(self):
        # Pest and Disease, Irrigation and Reporting check every request's token here, each from one address.
        access = self._login().json()["access"]
        with self._rates(anon="2/hour"):
            for _ in range(5):
                response = self.client.post(
                    reverse("validate_token"), {"token": access, "token_type": "access"},
                    format="json", REMOTE_ADDR="10.0.0.9",
                )
                self.assertEqual(response.status_code, 200)

    def test_sign_ins_are_limited_per_address(self):
        with self._rates(login="2/minute"):
            self.assertEqual(self._login().status_code, 200)
            self.assertEqual(self._login("picker").status_code, 200)
            refused = self._login()
            self.assertEqual(refused.status_code, 429)
            self.assertIn("Retry-After", refused)
            self.assertEqual(self._login(ip="203.0.113.20").status_code, 200)

    def test_renewals_are_counted_per_account_not_per_address(self):
        with self._rates(token_refresh="3/hour"):
            grower = self._login().json()["refresh"]
            picker = self._login("picker").json()["refresh"]
            for _ in range(3):
                self.assertEqual(self._refresh(grower).status_code, 200)
            self.assertEqual(self._refresh(grower).status_code, 429)
            self.assertEqual(self._refresh(grower, ip="198.51.100.7").status_code, 429)
            # Someone else behind the same address still renews.
            self.assertEqual(self._refresh(picker).status_code, 200)

    def test_tokens_that_are_not_genuine_are_counted_per_address(self):
        with self._rates(token_refresh_invalid="2/hour", token_refresh="100/hour"):
            grower = self._login().json()["refresh"]
            forged = grower[:-4] + ("AAAA" if not grower.endswith("AAAA") else "BBBB")
            self.assertEqual(self._refresh(forged).status_code, 401)
            self.assertEqual(self._refresh("not-a-token").status_code, 401)
            self.assertEqual(self._refresh("not-a-token").status_code, 429)
            self.assertEqual(self._refresh("not-a-token", ip="203.0.113.20").status_code, 401)
            # A genuine token from that address is counted against its account instead.
            self.assertEqual(self._refresh(grower).status_code, 200)

    def test_an_access_token_is_not_taken_for_a_refresh_token(self):
        with self._rates(token_refresh_invalid="1/hour", token_refresh="100/hour"):
            access = self._login().json()["access"]
            self.assertEqual(self._refresh(access).status_code, 401)
            self.assertEqual(self._refresh(access).status_code, 429)


@override_settings(GATEKEEPER_DEMO_SIGN_IN_NAMES=("demo", "demo@example.com"), GATEKEEPER_TRUSTED_PROXY_COUNT=1)
class DemoRequestRateTests(TestCase):
    """Requests made with the shared demo account are counted per client address, so one busy
    script cannot use up the allowance of everyone else the account was given to."""

    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.demo = get_user_model().objects.create_user(
            username="demo", email="demo@example.com", password="Public-demo-1", is_read_only=True
        )
        self.grower = get_user_model().objects.create_user(
            username="grower", email="grower@example.com", password="Correct-horse-1"
        )

    def _rates(self, **rates):
        # DRF reads the rates once, into a dict that every throttle class shares.
        return patch.dict(SimpleRateThrottle.THROTTLE_RATES, rates)

    def _allowed(self, user, ip):
        request = self.factory.get("/api/parcels/", HTTP_X_FORWARDED_FOR=ip)
        request.user = user
        return UserOrDemoRateThrottle().allow_request(request, None)

    def test_the_demo_account_is_counted_per_address(self):
        with self._rates(user="100/hour", demo_user="2/hour"):
            self.assertTrue(self._allowed(self.demo, "203.0.113.10"))
            self.assertTrue(self._allowed(self.demo, "203.0.113.10"))
            self.assertFalse(self._allowed(self.demo, "203.0.113.10"))
            # Everyone else with the demo account still gets in.
            self.assertTrue(self._allowed(self.demo, "203.0.113.20"))

    def test_other_accounts_are_still_counted_per_account(self):
        with self._rates(user="2/hour", demo_user="100/hour"):
            self.assertTrue(self._allowed(self.grower, "203.0.113.10"))
            self.assertTrue(self._allowed(self.grower, "203.0.113.20"))
            self.assertFalse(self._allowed(self.grower, "203.0.113.30"))

    def test_without_the_setting_the_demo_account_is_counted_per_account(self):
        with self._rates(user="2/hour", demo_user=None):
            self.assertTrue(self._allowed(self.demo, "203.0.113.10"))
            self.assertTrue(self._allowed(self.demo, "203.0.113.20"))
            self.assertFalse(self._allowed(self.demo, "203.0.113.30"))

    def test_a_named_account_that_can_change_data_is_counted_per_account(self):
        self.demo.is_read_only = False
        self.demo.save(update_fields=["is_read_only"])
        with self._rates(user="2/hour", demo_user="100/hour"):
            self.assertTrue(self._allowed(self.demo, "203.0.113.10"))
            self.assertTrue(self._allowed(self.demo, "203.0.113.20"))
            self.assertFalse(self._allowed(self.demo, "203.0.113.30"))

    @override_settings(GATEKEEPER_DEMO_SIGN_IN_NAMES=(), GATEKEEPER_DEMO_ACCOUNT="demo")
    def test_the_account_of_the_passwordless_endpoint_counts_as_the_demo(self):
        # FMIS names the account only this way: its password is unusable, so there is nothing to publish.
        with self._rates(user="100/hour", demo_user="2/hour"):
            self.assertTrue(self._allowed(self.demo, "203.0.113.10"))
            self.assertTrue(self._allowed(self.demo, "203.0.113.10"))
            self.assertFalse(self._allowed(self.demo, "203.0.113.10"))
            self.assertTrue(self._allowed(self.demo, "203.0.113.20"))

    @override_settings(GATEKEEPER_DEMO_SIGN_IN_NAMES=(), GATEKEEPER_DEMO_ACCOUNT="demo")
    def test_that_account_is_not_exempt_from_the_sign_in_lockout(self):
        # The request rate knows the account by GATEKEEPER_DEMO_ACCOUNT; the lockout exemption, which
        # exists only for a published password, must not widen with it.
        self.assertFalse(is_demo_sign_in_name("demo"))

    def test_the_default_is_unset(self):
        self.assertEqual(settings.GATEKEEPER_DEMO_USER_RATE, "")
        self.assertIsNone(settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["demo_user"])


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
    def _limits(self, options):
        return {k: v for k, v in options.items() if not k.startswith("trusted_proxy")}

    def test_defaults(self):
        self.assertEqual(
            self._limits(waitress_options({})),
            {"threads": 16, "channel_timeout": 60, "outbuf_high_watermark": 64 * 1024 * 1024},
        )

    def test_values_from_the_environment(self):
        options = waitress_options({
            "GATEKEEPER_SERVER_THREADS": "24",
            "GATEKEEPER_CHANNEL_TIMEOUT_SECONDS": "90",
            "GATEKEEPER_OUTPUT_BUFFER_MB": "32",
        })
        self.assertEqual(
            self._limits(options),
            {"threads": 24, "channel_timeout": 90, "outbuf_high_watermark": 32 * 1024 * 1024},
        )

    def test_the_proxy_in_front_is_trusted_for_the_client_address(self):
        options = waitress_options({})
        self.assertEqual(options["trusted_proxy"], "*")
        self.assertEqual(options["trusted_proxy_count"], 1)
        self.assertEqual(options["trusted_proxy_headers"], {"x-forwarded-for", "x-forwarded-proto"})
        self.assertEqual(waitress_options({"GATEKEEPER_TRUSTED_PROXY_COUNT": "2"})["trusted_proxy_count"], 2)
        self.assertEqual(waitress_options({"GATEKEEPER_TRUSTED_PROXY": "10.0.0.9"})["trusted_proxy"], "10.0.0.9")

    def test_without_a_proxy_in_front_no_header_is_believed(self):
        options = waitress_options({"GATEKEEPER_TRUSTED_PROXY_COUNT": "0"})
        self.assertNotIn("trusted_proxy", options)
        self.assertNotIn("trusted_proxy_headers", options)

    def test_unusable_values_fall_back_or_stay_positive(self):
        options = waitress_options({"GATEKEEPER_SERVER_THREADS": "lots", "GATEKEEPER_CHANNEL_TIMEOUT_SECONDS": "0"})
        self.assertEqual(options["threads"], 16)
        self.assertEqual(options["channel_timeout"], 1)


class ClientAddressThroughTheProxyTests(SimpleTestCase):
    """What a real waitress server does with X-Forwarded-For, which is what the counts depend on.

    Without trusted_proxy, waitress throws the header away (clear_untrusted_proxy_headers), and every
    request then looks like it comes from the proxy: one shared count for the whole internet.
    """

    def _address_seen_by_the_app(self, options):
        import socket
        import threading
        import urllib.request
        from waitress import serve

        seen = {}

        def app(environ, start_response):
            seen["remote_addr"] = environ.get("REMOTE_ADDR")
            seen["forwarded"] = environ.get("HTTP_X_FORWARDED_FOR")
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]

        with socket.socket() as probe:  # a free port, chosen by the operating system
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = threading.Thread(
            target=serve, args=(app,), kwargs=dict(host="127.0.0.1", port=port, **options), daemon=True
        )
        server.start()
        request = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"X-Forwarded-For": "203.0.113.9"})
        for _ in range(50):  # the server needs a moment to listen
            try:
                urllib.request.urlopen(request, timeout=5).read()
                break
            except OSError:
                time.sleep(0.1)
        return seen

    def test_the_client_address_arrives_through_the_proxy(self):
        seen = self._address_seen_by_the_app(waitress_options({}))
        self.assertEqual(seen.get("remote_addr"), "203.0.113.9")
        self.assertEqual(seen.get("forwarded"), "203.0.113.9")
        self.assertEqual(get_client_ip(Mock(META={
            "REMOTE_ADDR": seen["remote_addr"], "HTTP_X_FORWARDED_FOR": seen["forwarded"]
        })), "203.0.113.9")

    def test_without_a_proxy_the_header_is_not_believed(self):
        seen = self._address_seen_by_the_app(waitress_options({"GATEKEEPER_TRUSTED_PROXY_COUNT": "0"}))
        self.assertEqual(seen.get("remote_addr"), "127.0.0.1")
        self.assertIsNone(seen.get("forwarded"))
