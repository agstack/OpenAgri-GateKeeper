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

A name whose password is published (GATEKEEPER_DEMO_SIGN_IN_NAMES, a demo account on a public
sign-in page) keeps only the per-address count: nobody has to guess a password that is on the page,
so counting failures per name could only serve to lock the account out for everyone it was given to.
See is_demo_sign_in_name for the conditions.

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
from django.db.models import F
from django.core.cache import InvalidCacheBackendError, cache as default_cache, caches
from rest_framework.exceptions import ParseError
from rest_framework.throttling import SimpleRateThrottle, UserRateThrottle
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings as jwt_settings
from rest_framework_simplejwt.tokens import UntypedToken

from aegis.auth_backends import find_sign_in_account, sign_in_accounts
from aegis.models import SignInFailure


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


# Passed as `account` when the caller has not looked the account up: it is then looked up here.
_LOOK_UP = object()


def _demo_names():
    """The sign-in names whose password is published, from GATEKEEPER_DEMO_SIGN_IN_NAMES."""
    return {
        _normalize_identifier(name)
        for name in getattr(settings, "GATEKEEPER_DEMO_SIGN_IN_NAMES", ())
        if _normalize_identifier(name)
    }


def _demo_account_names():
    """Every name the demo account may be known by: the one the passwordless demo endpoint hands out
    (GATEKEEPER_DEMO_ACCOUNT) as well as any whose password is published. The lockout above uses only
    the published ones, because that exemption exists for a password anyone can read; the request rate
    below uses both, because a shared account is shared however people were let into it.
    """
    names = _demo_names()
    account = _normalize_identifier(getattr(settings, "GATEKEEPER_DEMO_ACCOUNT", "") or "")
    if account:
        names.add(account)
    return names


def _account_is_demo(account, names=None):
    """True when `account` is one of `names` (GATEKEEPER_DEMO_SIGN_IN_NAMES by default), by either of its own names,
    and may be exempt: it has to be read-only and neither a platform admin, a staff user nor a tenant
    admin. An account that can change something, or see another tenant's data, keeps the full lockout
    however it is named in the setting.
    """
    if account is None:
        return False
    own_names = {
        _normalize_identifier(getattr(account, "username", "")),
        _normalize_identifier(getattr(account, "email", "")),
    }
    if not own_names & (_demo_names() if names is None else names):
        return False
    if not getattr(account, "is_read_only", False):
        return False
    return not (
        getattr(account, "is_superuser", False)
        or getattr(account, "is_staff", False)
        or getattr(account, "is_tenant_admin", False)
    )


def is_demo_sign_in_name(identifier, account=_LOOK_UP):
    """True when failures with this name are counted per client address only.

    Where the account is already known, it decides, so the account's counts are left alone whichever
    of its names was typed. Where it is not, only a name in the setting is looked up: a query for
    every sign-in would be wasted on names that cannot be the one on the page. A demo account whose
    e-mail is not in the setting can therefore still have that e-mail locked out for a window, which
    leaves the published name working; list both names to avoid even that.
    """
    normalized = _normalize_identifier(identifier)
    if not normalized:
        return False
    if account is _LOOK_UP:
        if normalized not in _demo_names():
            return False
        account = find_sign_in_account(identifier, sign_in_accounts())
    return _account_is_demo(account)


def _keys(request, identifier):
    """The counts that refuse with a 429: per name and address, per name, per address.

    A name whose password is published keeps the per-address count only (see is_demo_sign_in_name), so
    wrong passwords from one address are still limited while the account stays usable from others.
    """
    ip = get_client_ip(request)
    keys = {"ip": _cache_key("ip", ip)}
    normalized = _normalize_identifier(identifier)
    if normalized and not is_demo_sign_in_name(identifier):
        keys["identifier"] = _cache_key("identifier", normalized)
        keys["pair"] = _cache_key("pair", f"{normalized}|{ip}")
    return keys


def _account_keys(request, identifier, account=_LOOK_UP):
    """The counts that refuse silently, keyed like _keys but on the account the name signs in to
    (or on the name, when it matches no account). Same limits: 'pair' and 'identifier'."""
    normalized = _normalize_identifier(identifier)
    if not normalized:
        return {}
    if account is _LOOK_UP:
        account = find_sign_in_account(identifier, sign_in_accounts())
    if is_demo_sign_in_name(identifier, account):
        return {}
    subject = f"account:{account.pk}" if account is not None else f"name:{normalized}"
    ip = get_client_ip(request)
    return {
        "identifier": _cache_key("account", subject),
        "pair": _cache_key("account_pair", f"{subject}|{ip}"),
    }


def _read(key):
    """(count, when the window ends) for a key; (0, None) without failures in the current window."""
    row = SignInFailure.objects.filter(key=key).values_list("count", "until").first()
    if row is None or row[1] <= time.time():
        return 0, None
    return row[0], row[1]


def _bump(key):
    """Counts one failure. The window starts at the first failure and is not extended by later ones.

    One UPDATE the database carries out on its own, so sixteen threads counting the same name at once
    cannot lose each other's failures (a read, add one, write back could). An ended window is started
    again by the same failure.
    """
    now = time.time()
    window_until = now + _window_seconds()
    row, created = SignInFailure.objects.get_or_create(key=key, defaults={"count": 1, "until": window_until})
    if created:
        _forget_old_counts(now)
        return 1
    rows = SignInFailure.objects.filter(pk=row.pk)
    if not rows.filter(until__gt=now).update(count=F("count") + 1):
        rows.update(count=1, until=window_until)
    return rows.values_list("count", flat=True).first() or 1


def _forget_old_counts(now):
    """Drops the rows whose window ended more than a day ago, at most once a day (a new row is the occasion)."""
    if default_cache.add("gk:login_throttle:cleaned", 1, timeout=24 * 3600):
        SignInFailure.objects.filter(until__lt=now - 24 * 3600).delete()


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
    forgotten = [keys[kind] for kind in ("pair", "identifier") if kind in keys]
    forgotten += list(_account_keys(request, identifier).values())
    SignInFailure.objects.filter(key__in=forgotten).delete()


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


class UserOrDemoRateThrottle(UserRateThrottle):
    """Requests per account (GATEKEEPER_USER_RATE), except the demo account's: per client address.

    Everyone who presses "Enter as a reviewer" signs in as the same account, so counting that
    account's requests per account puts all of them in one budget: a single busy script would use
    up the allowance of every reviewer it was given to, the same problem the lockout has above.
    Where GATEKEEPER_DEMO_USER_RATE is set, the demo account's requests are counted per address
    with that rate instead. The account is the one named in GATEKEEPER_DEMO_ACCOUNT or in
    GATEKEEPER_DEMO_SIGN_IN_NAMES, and it still has to be read-only and no kind of administrator.
    Unset, this behaves exactly like DRF's UserRateThrottle.
    """

    demo_scope = "demo_user"

    def _is_demo(self, request):
        rate = self.THROTTLE_RATES.get(self.demo_scope)
        user = getattr(request, "user", None)
        return bool(
            rate
            and user is not None
            and getattr(user, "is_authenticated", False)
            and _account_is_demo(user, _demo_account_names())
        )

    def allow_request(self, request, view):
        """The demo account counts under its own scope and rate; everyone else is untouched."""
        if self._is_demo(request):
            self.scope = self.demo_scope
            self.rate = self.THROTTLE_RATES[self.demo_scope]
            self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request, view)

    def get_cache_key(self, request, view):
        """Keyed on the client address for the demo account, on the account id for anyone else."""
        if self.scope == self.demo_scope:
            return self.cache_format % {"scope": self.scope, "ident": get_client_ip(request)}
        return super().get_cache_key(request, view)


class TokenRefreshInvalidThrottle(SimpleRateThrottle):
    """Renewals whose refresh token is not genuine, per client address (GATEKEEPER_INVALID_TOKEN_REFRESH_RATE)."""

    scope = "token_refresh_invalid"

    def get_cache_key(self, request, view):
        """Keyed on the client address when the refresh token is not genuine, else None."""
        if refresh_token_user_id(request) is not None:
            return None
        return self.cache_format % {"scope": self.scope, "ident": get_client_ip(request)}
