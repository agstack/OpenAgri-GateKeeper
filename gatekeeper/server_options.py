"""Settings for the waitress server that runs GateKeeper, read from the environment."""

import os

MEGABYTE = 1024 * 1024


def _positive_int(environ, name, default):
    try:
        return max(1, int(environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _count(environ, name, default):
    """Like _positive_int but 0 is allowed, for counting the proxies in front."""
    try:
        return max(0, int(environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def waitress_options(environ=os.environ):
    """
    GateKeeper mostly waits on the services it forwards to, so it needs more threads than waitress's
    default of 4, and a slow or vanished browser must not hold one of them for long. With the
    defaults, a few stalled large downloads were enough to occupy every thread, so that nothing else
    (not even the health check) was answered for minutes.

    The proxy in front is trusted for the client's address as well: see below.
    """
    options = {
        "threads": _positive_int(environ, "GATEKEEPER_SERVER_THREADS", 16),
        # Connections that send or receive nothing for this long are closed (waitress default: 120 s).
        "channel_timeout": _positive_int(environ, "GATEKEEPER_CHANNEL_TIMEOUT_SECONDS", 60),
        # How much of an answer may wait for a slow browser before the thread pauses for it
        # (waitress default: 16 MB). Above 1 MB waitress keeps it in a temporary file, not in memory.
        "outbuf_high_watermark": _positive_int(environ, "GATEKEEPER_OUTPUT_BUFFER_MB", 64) * MEGABYTE,
    }
    # Who the request came from. waitress throws every X-Forwarded-* header away unless it is told
    # which proxy to trust (clear_untrusted_proxy_headers is on by default), so without this GateKeeper
    # sees the reverse proxy's own address for everyone: the sign-in lockout, the sign-in, registration
    # and demo rates then share one count for the whole internet, which both hides an attacker among
    # everyone else and lets them use up a limit meant for one address. X-Forwarded-Proto is trusted
    # with it, which is what SECURE_PROXY_SSL_HEADER in the settings already expects.
    proxies = _count(environ, "GATEKEEPER_TRUSTED_PROXY_COUNT", 1)
    if proxies:
        options.update({
            # The address the proxy connects from; "*" is any peer, which is right where GateKeeper
            # publishes no port and only the proxy and the services next to it can reach it. Name the
            # proxy here where that is not so.
            "trusted_proxy": (environ.get("GATEKEEPER_TRUSTED_PROXY") or "*").strip(),
            "trusted_proxy_count": proxies,
            "trusted_proxy_headers": {"x-forwarded-for", "x-forwarded-proto"},
        })
    return options
