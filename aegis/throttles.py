"""
Sign-in lockout.

Failed sign-ins are counted in three ways, each over LOGIN_THROTTLE_WINDOW_SECONDS:
- per username and client address: the normal lockout (LOGIN_THROTTLE_ATTEMPTS, default 5);
- per username from any address: stops guessing one account from many addresses, with a higher
  limit (LOGIN_THROTTLE_IDENTIFIER_ATTEMPTS, default 20) so one person can't easily lock out another;
- per client address over all usernames: stops trying one password on many accounts
  (LOGIN_THROTTLE_IP_ATTEMPTS, default 50).

Counts live in the 'security' cache (a database table), so they are shared by every GateKeeper
process and survive restarts. The client address comes from X-Forwarded-For, read
GATEKEEPER_TRUSTED_PROXY_COUNT entries from the right, because entries further left are
written by the client and can be anything.
"""
import hashlib
import time

from django.conf import settings
from django.core.cache import InvalidCacheBackendError, cache as default_cache, caches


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
    ip = get_client_ip(request)
    keys = {"ip": _cache_key("ip", ip)}
    normalized = _normalize_identifier(identifier)
    if normalized:
        keys["identifier"] = _cache_key("identifier", normalized)
        keys["pair"] = _cache_key("pair", f"{normalized}|{ip}")
    return keys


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


def register_login_failure(request, identifier=""):
    for key in _keys(request, identifier).values():
        _bump(key)


def clear_login_failures(request, identifier=""):
    """After a successful sign-in, forget this account's failures. The per-address count stays,
    so signing in to one's own account cannot be used to reset a password-spraying count."""
    keys = _keys(request, identifier)
    for kind in ("pair", "identifier"):
        if kind in keys:
            _cache().delete(keys[kind])
