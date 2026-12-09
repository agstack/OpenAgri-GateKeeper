"""Settings for the waitress server that runs GateKeeper, read from the environment."""

import os

MEGABYTE = 1024 * 1024


def _positive_int(environ, name, default):
    try:
        return max(1, int(environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def waitress_options(environ=os.environ):
    """
    GateKeeper mostly waits on the services it forwards to, so it needs more threads than waitress's
    default of 4, and a slow or vanished browser must not hold one of them for long. With the
    defaults, a few stalled large downloads were enough to occupy every thread, so that nothing else
    (not even the health check) was answered for minutes.
    """
    return {
        "threads": _positive_int(environ, "GATEKEEPER_SERVER_THREADS", 16),
        # Connections that send or receive nothing for this long are closed (waitress default: 120 s).
        "channel_timeout": _positive_int(environ, "GATEKEEPER_CHANNEL_TIMEOUT_SECONDS", 60),
        # How much of an answer may wait for a slow browser before the thread pauses for it
        # (waitress default: 16 MB). Above 1 MB waitress keeps it in a temporary file, not in memory.
        "outbuf_high_watermark": _positive_int(environ, "GATEKEEPER_OUTPUT_BUFFER_MB", 64) * MEGABYTE,
    }
