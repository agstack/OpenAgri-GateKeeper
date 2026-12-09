# aegis/serializers.py
"""Serializer for API sign-in, which issues the JWT access and refresh tokens."""

from typing import cast, TYPE_CHECKING

from django.contrib.auth.models import update_last_login

from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import RefreshToken

from aegis.auth_backends import check_sign_in, find_sign_in_account, sign_in_accounts
from aegis.services.entitlement_service import resolve_service_entitlements_for_user
from aegis.throttles import account_sign_in_paused

if TYPE_CHECKING:
    from aegis.models import DefaultAuthUserExtend


class _TextField(serializers.CharField):
    """A CharField that refuses numbers instead of turning them into text.

    The sign-in lockout counts failures per username only when the username is text, so a number must not reach the
    password check.
    """

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    """API sign-in with a username or email and a password; returns a new access and refresh token."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields[self.username_field] = _TextField(write_only=True)

    @classmethod
    def get_token(cls, user):
        """The refresh token, with the username, names, uuid and the user's service access added."""
        user = cast("DefaultAuthUserExtend", user)

        token = super().get_token(user)
        token["username"] = user.username
        token["first_name"] = user.first_name
        token["last_name"] = user.last_name
        token["uuid"] = str(getattr(user, "uuid", ""))
        token["service_access"] = resolve_service_entitlements_for_user(user)
        return token

    def validate(self, attrs):
        """Checks the name and password; any failure, a paused account included, gets the same refusal.

        Returns success and a new token pair; the access token carries its refresh token's JTI (rjti).
        """
        # Can be either the username or the email.
        login_identifier = attrs.get(self.username_field) or ""
        account = find_sign_in_account(login_identifier, sign_in_accounts())
        request = self.context.get("request")
        if request is not None and account_sign_in_paused(request, login_identifier, account):
            # The account has used up its attempts, possibly under its other name (username or
            # email). Refused like a wrong password without checking the password: a 429 here would
            # show that the two names belong to one account. See aegis/throttles.py.
            account = None
        user = check_sign_in(account, attrs.get("password"))
        if user is None or not api_settings.USER_AUTHENTICATION_RULE(user):
            # One message and status for an unknown account, a disabled one and a wrong password,
            # so a failed sign-in does not reveal whether the account exists.
            raise AuthenticationFailed(self.error_messages["no_active_account"], "no_active_account")

        self.user = user
        if api_settings.UPDATE_LAST_LOGIN:
            update_last_login(None, user)

        # Mint a fresh pair so we can safely add rjti and avoid re-parsing strings
        # Note: get_token actually returns a RefreshToken; we cast to satisfy PyCharm.
        refresh = cast(RefreshToken, self.get_token(self.user))
        access = refresh.access_token  # AccessToken instance

        # Tag access with the refresh's JTI so we can revoke all access minted from this refresh
        access["rjti"] = str(refresh["jti"])

        # Return strings as usual
        return {
            "success": True,
            "access": str(access),
            "refresh": str(refresh),
        }
