"""
Sign-up and sign-in input checks: the password rules at registration, usernames and emails that
collide with each other, request bodies that are not JSON objects, and one answer for every failed
sign-in whether or not the account exists.
"""
from unittest.mock import patch

from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.hashers import make_password
from django.core.cache import cache, caches
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from aegis.models import Tenant


class _AccountTestCase(TestCase):
    def setUp(self):
        cache.clear()
        caches["security"].clear()
        self.client = APIClient()

    def _register(self, **data):
        cache.clear()  # registrations per address are rate limited
        data.setdefault("confirm_password", data.get("password", ""))
        return self.client.post(reverse("api_register"), data, format="json")

    def _login(self, username, password):
        return self.client.post(
            reverse("api_login"), {"username": username, "password": password}, format="json"
        )

    def _signed_in_as(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return AccessToken(response.json()["access"])["username"]


@override_settings(GATEKEEPER_PROVISION_SAMPLE_FARM_ON_REGISTRATION=False)
class RegistrationPasswordRuleTests(_AccountTestCase):
    def _assert_refused(self, response, fragment):
        self.assertEqual(response.status_code, 400, response.content)
        messages = response.json()["errors"]["password"]
        self.assertTrue(any(fragment in message for message in messages), messages)
        self.assertFalse(get_user_model().objects.exists())
        self.assertFalse(Tenant.objects.filter(code__startswith="sip-temp-").exists())

    def test_only_digits_is_refused(self):
        response = self._register(username="grower", email="grower@example.com", password="12345678")
        self._assert_refused(response, "entirely numeric")

    def test_common_password_is_refused(self):
        response = self._register(username="grower", email="grower@example.com", password="password")
        self._assert_refused(response, "too common")

    def test_too_short_is_refused(self):
        response = self._register(username="grower", email="grower@example.com", password="Ab1-xyz")
        self._assert_refused(response, "too short")

    def test_password_like_the_username_is_refused(self):
        response = self._register(username="samepass1", email="grower@example.com", password="samepass1")
        self._assert_refused(response, "too similar to the username")

    def test_password_like_the_email_is_refused(self):
        response = self._register(
            username="grower", email="greenfields@example.com", password="greenfields"
        )
        self._assert_refused(response, "too similar to the email")

    def test_password_like_the_name_is_refused(self):
        response = self._register(
            username="grower", email="grower@example.com", password="Konstantinos",
            first_name="Konstantinos",
        )
        self._assert_refused(response, "too similar to the first name")

    def test_web_registration_page_shows_the_password_rule(self):
        response = self.client.post(reverse("register"), {
            "username": "grower",
            "email": "grower@example.com",
            "password": "12345678",
            "password_confirm": "12345678",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This password is entirely numeric.")
        self.assertFalse(get_user_model().objects.exists())

    def test_normal_sign_up_then_sign_in_by_username_or_email(self):
        response = self._register(
            username="olive-grower", email="olive.grower@example.com", password="Correct-horse-battery-1",
            first_name="Maria", last_name="Papadopoulou",
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self._signed_in_as(self._login("olive-grower", "Correct-horse-battery-1")), "olive-grower")
        self.assertEqual(
            self._signed_in_as(self._login("Olive.Grower@Example.com", "Correct-horse-battery-1")), "olive-grower"
        )

    def test_existing_weak_password_still_signs_in(self):
        # Only registration checks the rules; accounts made before keep working.
        get_user_model().objects.create_user(username="old-timer", email="old@example.com", password="12345678")

        self.assertEqual(self._signed_in_as(self._login("old-timer", "12345678")), "old-timer")


@override_settings(GATEKEEPER_PROVISION_SAMPLE_FARM_ON_REGISTRATION=False)
class RegistrationNameCollisionTests(_AccountTestCase):
    def setUp(self):
        super().setUp()
        # An older account whose username is an email address that isn't its own email.
        get_user_model().objects.create_user(
            username="bob@farm.gr", email="bob@gmail.com", password="Victim-pass-1"
        )

    def test_email_equal_to_someones_username_is_refused(self):
        response = self._register(
            username="newcomer", email="Bob@Farm.gr", password="Newcomer-pass-1"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["errors"], {"email": ["This email is already registered."]})
        self.assertEqual(self._signed_in_as(self._login("bob@farm.gr", "Victim-pass-1")), "bob@farm.gr")

    def test_username_equal_to_someones_email_is_refused(self):
        response = self._register(
            username="BOB@gmail.com", email="newcomer@example.com", password="Newcomer-pass-1"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["errors"], {"username": ["A user with that username already exists."]}
        )
        self.assertEqual(self._signed_in_as(self._login("bob@gmail.com", "Victim-pass-1")), "bob@farm.gr")

    def test_username_differing_only_in_letter_case_is_refused(self):
        response = self._register(
            username="BOB@FARM.GR", email="newcomer@example.com", password="Newcomer-pass-1"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["errors"], {"username": ["A user with that username already exists."]}
        )

    def test_own_email_as_username_is_still_allowed(self):
        response = self._register(
            username="carol@example.com", email="carol@example.com", password="Newcomer-pass-1"
        )

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            self._signed_in_as(self._login("carol@example.com", "Newcomer-pass-1")), "carol@example.com"
        )


class SignInAccountChoiceTests(_AccountTestCase):
    def setUp(self):
        super().setUp()
        user_model = get_user_model()
        # The clash registration now refuses, made directly as it may already exist in the database.
        self.owner = user_model.objects.create_user(
            username="bob@farm.gr", email="bob@gmail.com", password="Owner-pass-1"
        )
        self.other = user_model.objects.create_user(
            username="robert", email="bob@farm.gr", password="Other-pass-1"
        )

    def test_email_shaped_username_signs_in_despite_a_matching_email(self):
        self.assertEqual(self._signed_in_as(self._login("bob@farm.gr", "Owner-pass-1")), "bob@farm.gr")
        self.assertEqual(self._signed_in_as(self._login("BOB@FARM.GR", "Owner-pass-1")), "bob@farm.gr")
        self.assertEqual(self._signed_in_as(self._login("bob@gmail.com", "Owner-pass-1")), "bob@farm.gr")

    def test_the_other_person_signs_in_with_their_username(self):
        self.assertEqual(self._signed_in_as(self._login("robert", "Other-pass-1")), "robert")
        # Their email names the other account's username, and the username wins.
        self.assertEqual(self._login("bob@farm.gr", "Other-pass-1").status_code, 401)

    def test_django_admin_sign_in_picks_the_same_account(self):
        self.assertEqual(authenticate(username="bob@farm.gr", password="Owner-pass-1"), self.owner)
        self.assertEqual(authenticate(username="robert", password="Other-pass-1"), self.other)
        self.assertIsNone(authenticate(username="bob@farm.gr", password="Other-pass-1"))

    def test_inactive_or_deleted_accounts_cannot_sign_in(self):
        get_user_model().objects.filter(pk=self.other.pk).update(status=0)
        self.assertEqual(self._login("robert", "Other-pass-1").status_code, 401)
        get_user_model().objects.filter(pk=self.owner.pk).update(is_active=False)
        self.assertEqual(self._login("bob@farm.gr", "Owner-pass-1").status_code, 401)


class SignInFailureAnswerTests(_AccountTestCase):
    def setUp(self):
        super().setUp()
        get_user_model().objects.create_user(
            username="farmer", email="farmer@example.com", password="Correct-horse-1"
        )

    def test_unknown_account_and_wrong_password_get_the_same_answer(self):
        unknown = self._login("nobody", "Correct-horse-1")
        wrong_password = self._login("farmer", "Wrong-horse-1")
        unknown_email = self._login("nobody@example.com", "Correct-horse-1")

        self.assertEqual(unknown.status_code, 401)
        self.assertEqual(wrong_password.status_code, unknown.status_code)
        self.assertEqual(unknown_email.status_code, unknown.status_code)
        self.assertEqual(wrong_password.json(), unknown.json())
        self.assertEqual(unknown_email.json(), unknown.json())
        self.assertEqual(
            unknown.json(), {"detail": "No active account found with the given credentials"}
        )

    def test_disabled_account_gets_the_same_answer(self):
        get_user_model().objects.filter(username="farmer").update(is_active=False)
        disabled = self._login("farmer", "Correct-horse-1")

        self.assertEqual(disabled.status_code, 401)
        self.assertEqual(disabled.json(), self._login("nobody", "Correct-horse-1").json())

    def test_unknown_account_still_hashes_the_password(self):
        # Refusing an unknown name without hashing would answer measurably faster than a wrong password.
        with patch("django.contrib.auth.base_user.make_password", wraps=make_password) as hashed:
            self.assertEqual(self._login("nobody", "Correct-horse-1").status_code, 401)
        hashed.assert_called_once_with("Correct-horse-1")

    @override_settings(LOGIN_THROTTLE_ATTEMPTS=3)
    def test_failures_for_an_unknown_account_count_towards_the_lockout(self):
        for _ in range(3):
            self.assertEqual(self._login("nobody", "Correct-horse-1").status_code, 401)
        self.assertEqual(self._login("nobody", "Correct-horse-1").status_code, 429)

    @override_settings(LOGIN_THROTTLE_ATTEMPTS=3)
    def test_failures_for_a_known_account_count_towards_the_lockout(self):
        for _ in range(3):
            self.assertEqual(self._login("farmer", "Wrong-horse-1").status_code, 401)
        self.assertEqual(self._login("farmer", "Correct-horse-1").status_code, 429)


class NonObjectBodyTests(_AccountTestCase):
    BODIES = ["[1, 2]", '"text"', "null", "42"]

    def setUp(self):
        super().setUp()
        get_user_model().objects.create_user(
            username="12345", email="numbers@example.com", password="Correct-horse-1"
        )

    def test_each_endpoint_answers_400_with_a_message(self):
        for name in ("api_login", "api_register", "api_logout", "validate_token"):
            for body in self.BODIES:
                with self.subTest(endpoint=name, body=body):
                    cache.clear()
                    response = self.client.post(reverse(name), body, content_type="application/json")
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json()["detail"], "The request body must be a JSON object.")

    def test_username_that_is_not_text_is_a_400_and_never_signs_in(self):
        for username in (12345, ["12345"], {"name": "12345"}, True):
            with self.subTest(username=username):
                response = self.client.post(
                    reverse("api_login"), {"username": username, "password": "Correct-horse-1"}, format="json"
                )
                self.assertEqual(response.status_code, 400)
                self.assertNotIn("access", response.json())

    def test_form_posts_still_sign_in(self):
        # The web sign-in page posts form data rather than JSON.
        response = self.client.post(
            reverse("api_login"), {"username": "12345", "password": "Correct-horse-1"}
        )

        self.assertEqual(self._signed_in_as(response), "12345")


class TokenCheckAfterSignOutTests(_AccountTestCase):
    """/api/validate_token/ gives the services the same answer as GateKeeper's own endpoints after a sign-out."""

    def setUp(self):
        super().setUp()
        get_user_model().objects.create_user(username="leaver", email="leaver@example.com", password="Correct-horse-1")

    def _check(self, token):
        return self.client.post(reverse("validate_token"), {"token": token, "token_type": "access"}, format="json")

    def test_a_signed_out_access_token_is_no_longer_valid(self):
        tokens = self._login("leaver", "Correct-horse-1").json()
        self.assertEqual(self._check(tokens["access"]).status_code, 200)

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        signed_out = self.client.post(reverse("api_logout"), {"refresh": tokens["refresh"]}, format="json")
        self.assertEqual(signed_out.status_code, 200, signed_out.content)
        self.client.credentials()

        self.assertEqual(self._check(tokens["access"]).status_code, 400)
