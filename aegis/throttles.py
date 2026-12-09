"""Sign-in lockout, and the request rates of the sign-in and session-renewal endpoints.

Failed sign-ins are counted in five ways, each over LOGIN_THROTTLE_WINDOW_SECONDS:
- per sign-in name (username or email, as typed) and client address: the normal lockout
  (LOGIN_THROTTLE_ATTEMPTS, default 5);
- per sign-in name from any address: stops guessing one account from many addresses, with a higher
  limit (LOGIN_THROTTLE_IDENTIFIER_ATTEMPTS, default 20) so one person can't easily lock out another;
- per client address over all names: stops trying one password on many accounts
  (LOGIN_THROTTLE_IP_ATTEMPTS, default 50);
- per account and client address, and per account from any address, with the same two limits as a
  name. The name is looked up (find_sign_in_account), so an account's username and email share one
  budget instead of each having their own. A name that matches no account is counted under the
  name, so every attempt costs the same work whether or not the account exists.

Reaching one of the first three limits refuses with a 429 that says when to try again. Reaching an
account limit does not: the attempt is refused exactly like a wrong password, without checking the
password, and counted like one, so that name runs into its own 429 after the usual number of tries.
A 429 there would show that two names belong to one account, and so that the account exists; this
way the answers for a name depend only on what was tried with that name. The price: someone who
locked themselves out with their username and then tries their email is told the password is wrong
until the window ends.

Counts live in the 'security' cache (a database table), so they are shared by every GateKeeper
process and survive restarts. The client address comes from X-Forwarded-For, read
GATEKEEPER_TRUSTED_PROXY_COUNT entries from the right, because entries further left are
written by the client and can be anything.

Request rates (DRF throttles, counted in the 'default' cache; see REST_FRAMEWORK in settings):
- sign-in (api/login/): GATEKEEPER_LOGIN_RATE per client address, the 'login' scope;
- session renewal (api/token/refresh/): GATEKEEPER_TOKEN_REFRESH_RATE per account, read from the
  refresh token, so people behind one address (an event, an office) don't use up each other's
  renewals; a token that isn't genuine is counted per client address instead
  (GATEKEEPER_INVALID_TOKEN_REFRESH_RATE).
"""
import hashlib
import time

from django.conf import settings
from django.core.cache import InvalidCacheBackendError, cache as default_cache, caches
from rest_framework.exceptions import ParseError
from rest_framework.throttling import SimpleRateThrottle
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings as jwt_settings
from rest_framework_simplejwt.tokens import UntypedToken

from aegis.auth_backends import find_sign_in_account, sign_in_accounts


def _cache():
    try:
        return caches["security"]
    except InvalidCacheBackendError:
        return default_cache


def _window_seconds():
    return max(60, int(getattr(settings, "LOGIN_THROTTLE_WINDOW_SECONDS", 600)))


def _limits():
    pair = max(1, int(getattr(settings, "LOGIN_THROTTLE_ATTEMPTS", 5)))
    return {
        "pair": pair,
        "identifier": max(pair, int(getattr(settings, "LOGIN_THROTTLE_IDENTIFIER_ATTEMPTS", 20))),
        "ip": max(pair, int(getattr(settings, "LOGIN_THROTTLE_IP_ATTEMPTS", 50))),
    }


def _cache_key(kind, value):
    digest = hashlib.sha256((value or "").encode("utf-8")).hexdigest()
    return f"gk:login_throttle:{kind}:{digest}"


def get_client_ip(request):
    """The client's address, as seen by the first proxy we trust."""
    remote_addr = (request.META.get("REMOTE_ADDR") or "").strip() or "unknown"
    trusted = max(0, int(getattr(settings, "GATEKEEPER_TRUSTED_PROXY_COUNT", 1)))
    forwarded = [
        part.strip()
        for part in (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",")
        if part.strip()
    ]
    if trusted == 0 or not forwarded:
        return remote_addr
    # Each trusted proxy appends the address it received the request from, so the client is
    # `trusted` entries from the right. With fewer entries, take the leftmost one there is.
    return forwarded[-min(trusted, len(forwarded))]


def _normalize_identifier(identifier):
    return (identifier or "").strip().lower()


def _keys(request, identifier):
    """The counts that refuse with a 429: per name and address, per name, per address."""
    ip = get_client_ip(request)
    keys = {"ip": _cache_key("ip", ip)}
    normalized = _normalize_identifier(identifier)
    if normalized:
        keys["identifier"] = _cache_key("identifier", normalized)
        keys["pair"] = _cache_key("pair", f"{normalized}|{ip}")
    return keys


# Passed as `account` when the caller has not looked the account up: it is then looked up here.
_LOOK_UP = object()


def _account_keys(request, identifier, account=_LOOK_UP):
    """The counts that refuse silently, keyed like _keys but on the account the name signs in to
    (or on the name, when it matches no account). Same limits: 'pair' and 'identifier'."""
    normalized = _normalize_identifier(identifier)
    if not normalized:
        return {}
    if account is _LOOK_UP:
        account = find_sign_in_account(identifier, sign_in_accounts())
    subject = f"account:{account.pk}" if account is not None else f"name:{normalized}"
    ip = get_client_ip(request)
    return {
        "identifier": _cache_key("account", subject),
        "pair": _cache_key("account_pair", f"{subject}|{ip}"),
    }


def _read(key):
    payload = _cache().get(key)
    if not isinstance(payload, dict):
        return 0, None
    return int(payload.get("count", 0)), payload.get("expires")


def _bump(key):
    """Counts one failure. The window starts at the first failure and is not extended by later ones."""
    count, expires = _read(key)
    now = time.time()
    if not expires or expires <= now:
        count, expires = 0, now + _window_seconds()
    count += 1
    _cache().set(key, {"count": count, "expires": expires}, timeout=max(1, int(expires - now)))
    return count


def _retry_after_seconds(key):
    _, expires = _read(key)
    if not expires:
        return _window_seconds()
    return max(1, int(expires - time.time()))


def check_login_allowed(request, identifier=""):
    """(allowed, retry_after_seconds): refused while any of the three counts is at its limit."""
    limits = _limits()
    for kind, key in _keys(request, identifier).items():
        count, _ = _read(key)
        if count >= limits[kind]:
            return False, _retry_after_seconds(key)
    return True, None


def account_sign_in_paused(request, identifier, account):
    """True while the account `identifier` resolved to (`account`, None when there is none) is at one of its limits.

    The caller then refuses the sign-in as if the password were wrong, without checking it. Reads the same counts
    whether or not the account exists.
    """
    limits = _limits()
    for kind, key in _account_keys(request, identifier, account).items():
        count, _ = _read(key)
        if count >= limits[kind]:
            return True
    return False


def register_login_failure(request, identifier=""):
    """Counts one failed sign-in under the name, the client address and the account it signs in to."""
    for key in _keys(request, identifier).values():
        _bump(key)
    for key in _account_keys(request, identifier).values():
        _bump(key)


def clear_login_failures(request, identifier=""):
    """After a successful sign-in, forget this name's and this account's failures.

    The per-address count stays, so signing in to one's own account cannot be used to reset a password-spraying count.
    """
    keys = _keys(request, identifier)
    for kind in ("pair", "identifier"):
        if kind in keys:
            _cache().delete(keys[kind])
    for key in _account_keys(request, identifier).values():
        _cache().delete(key)


# Request rates ---------------------------------------------------------------------------------

def refresh_token_user_id(request):
    """
    The account id in the refresh token posted to api/token/refresh/, when the token is genuine (signed
    with GateKeeper's key, not expired, a refresh token), else None. Only the signature and claims
    are checked here, not the blacklist (no database query); the refresh itself checks the rest.
    Worked out once per request.
    """
    if hasattr(request, "_gk_refresh_user_id"):
        return request._gk_refresh_user_id
    user_id = None
    try:
        data = request.data
    except ParseError:
        data = None  # Unreadable body: counted per address; the view answers 400.
    raw = data.get("refresh") if isinstance(data, dict) else None
    if isinstance(raw, str) and raw:
        try:
            token = UntypedToken(raw)
        except TokenError:
            token = None
        if token is not None and token.get(jwt_settings.TOKEN_TYPE_CLAIM) == "refresh":
            claim = token.get(jwt_settings.USER_ID_CLAIM)
            user_id = str(claim) if claim not in (None, "") else None
    request._gk_refresh_user_id = user_id
    return user_id


class TokenRefreshAccountThrottle(SimpleRateThrottle):
    """Session renewals per account (GATEKEEPER_TOKEN_REFRESH_RATE), whatever address they come from."""

    scope = "token_refresh"

    def get_cache_key(self, request, view):
        """Keyed on the account id in a genuine refresh token, else None (not counted here)."""
        user_id = refresh_token_user_id(request)
        if user_id is None:
            return None  # Not a genuine token: TokenRefreshInvalidThrottle counts it.
        return self.cache_format % {"scope": self.scope, "ident": user_id}


class TokenRefreshInvalidThrottle(SimpleRateThrottle):
    """Renewals whose refresh token is not genuine, per client address (GATEKEEPER_INVALID_TOKEN_REFRESH_RATE)."""

    scope = "token_refresh_invalid"

    def get_cache_key(self, request, view):
        """Keyed on the client address when the refresh token is not genuine, else None."""
        if refresh_token_user_id(request) is not None:
            return None
        return self.cache_format % {"scope": self.scope, "ident": get_client_ip(request)}
