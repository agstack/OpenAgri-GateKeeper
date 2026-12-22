# aegis/serializers.py
"""Serializer for API sign-in, which issues the JWT access and refresh tokens."""

from typing import cast, TYPE_CHECKING

from django.contrib.auth.models import update_last_login
from django.core.cache import cache
from django.utils import timezone

from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import RefreshToken

from aegis.auth_backends import check_sign_in, find_sign_in_account, sign_in_accounts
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
        """The refresh token, with the username, names and uuid added.

        Not the user's service entitlements: nothing reads them from the token (the dashboard asks
        /api/me/, the proxy resolves them per request), and they grow with every farm and parcel until
        the Authorization header is too large for the servers to accept.
        """
        user = cast("DefaultAuthUserExtend", user)

        token = super().get_token(user)
        token["username"] = user.username
        token["first_name"] = user.first_name
        token["last_name"] = user.last_name
        token["uuid"] = str(getattr(user, "uuid", ""))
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
        return issue_token_pair(self.user)


def issue_token_pair(user, refresh_lifetime=None):
    """A new access and refresh token for `user`, as the API sign-in returns them.

    `refresh_lifetime` (a timedelta) shortens the refresh token, for a session that should not live as
    long as an ordinary one, e.g. a demo sign-in. The outstanding-token record is moved with it, so
    `flushexpiredtokens` still clears it at the right time.
    """
    flush_expired_tokens_once_a_day()
    # Note: get_token actually returns a RefreshToken; we cast to satisfy PyCharm.
    refresh = cast(RefreshToken, CustomTokenObtainPairSerializer.get_token(user))
    if refresh_lifetime is not None:
        jti = str(refresh["jti"])
        refresh.set_exp(lifetime=refresh_lifetime)
        _move_outstanding_token(jti, refresh["exp"])
    access = refresh.access_token  # AccessToken instance

    # Tag access with the refresh's JTI so we can revoke all access minted from this refresh
    access["rjti"] = str(refresh["jti"])

    # Return strings as usual
    return {
        "success": True,
        "access": str(access),
        "refresh": str(refresh),
    }


EXPIRED_TOKENS_FLUSHED_KEY = "aegis:expired_tokens_flushed"


def flush_expired_tokens_once_a_day():
    """Deletes the records of refresh tokens that have expired, with their sign-out entries, at most once a day.

    SimpleJWT keeps a row per refresh token issued and its `flushexpiredtokens` command is never run here,
    so the two tables only grew. Called from the sign-in, which is the moment the rows are written.
    """
    if not cache.add(EXPIRED_TOKENS_FLUSHED_KEY, 1, timeout=24 * 3600):
        return
    try:
        from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
    except ImportError:  # pragma: no cover - the app is installed in every supported setup
        return
    OutstandingToken.objects.filter(expires_at__lte=timezone.now()).delete()


def _move_outstanding_token(jti, expires_at_epoch):
    """Give the saved copy of a refresh token the expiry the token itself now has.

    SimpleJWT writes the record when the token is made, with the lifetime from the settings; a token
    shortened afterwards would otherwise be listed as expiring a month later and kept that long.
    Does nothing where the token-blacklist app is not installed.
    """
    try:
        from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
        from rest_framework_simplejwt.utils import datetime_from_epoch
    except ImportError:  # pragma: no cover - the app is installed in every supported setup
        return
    OutstandingToken.objects.filter(jti=jti).update(expires_at=datetime_from_epoch(expires_at_epoch))
