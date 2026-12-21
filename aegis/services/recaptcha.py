"""reCAPTCHA v3 on the API sign-in, for an installation whose sign-in page is open to the world.

Off unless GATEKEEPER_RECAPTCHA_SECRET is set, which is every installation that does not want it. It guards the
sign-in page, so it is asked of the people who come through the reverse proxy and not of the services next to
GateKeeper, which sign in at every start and can never show a token (they went down for it on 21 December 2026).
"""
import logging

import requests
from django.conf import settings

from aegis.throttles import get_client_ip

logger = logging.getLogger(__name__)

VERIFY_URL = "https://www.google.com/recaptcha/api/siteverify"
# The dashboard asks Google for a token with this action; a token made for another page is refused.
ACTION = "login"


def from_inside(request):
    """True when the request did not come through the reverse proxy: one part of the installation calling
    another, which has no browser and so no token.

    Everything from outside passes the proxy, which adds X-Forwarded-For; the services reach GateKeeper
    directly over the internal network and add nothing. Where no proxy is in front
    (GATEKEEPER_TRUSTED_PROXY_COUNT = 0) that mark means nothing, so nobody is let through this way.
    """
    if int(getattr(settings, "GATEKEEPER_TRUSTED_PROXY_COUNT", 1)) < 1:
        return False
    return not (request.META.get("HTTP_X_FORWARDED_FOR") or "").strip()


def refusal(request):
    """Why this sign-in's token is not good enough, or None when it is (and when reCAPTCHA is off, or the
    caller is a service inside the installation).

    Google being unreachable counts as good enough: a sign-in page nobody can use because Google is
    down is worse than one guarded by the lockout and the request rates alone.
    """
    secret = (getattr(settings, "GATEKEEPER_RECAPTCHA_SECRET", "") or "").strip()
    if not secret or from_inside(request):
        return None
    token = request.data.get("recaptcha")
    client_ip = get_client_ip(request)
    if not isinstance(token, str) or not token.strip():
        return "no token"
    data = {"secret": secret, "response": token.strip()}
    if client_ip:
        data["remoteip"] = client_ip
    try:
        answer = requests.post(VERIFY_URL, data=data, timeout=5).json()
    except (requests.RequestException, ValueError) as problem:
        logger.warning("reCAPTCHA could not be checked, letting the sign-in through: %s", problem)
        return None
    if not answer.get("success"):
        return "refused: " + ", ".join(answer.get("error-codes") or ["no reason given"])
    if answer.get("action") != ACTION:
        return f"token for another action: {answer.get('action')!r}"
    try:
        score = float(answer.get("score"))
    except (TypeError, ValueError):
        return "no score (a reCAPTCHA v3 key is needed)"
    least = float(getattr(settings, "GATEKEEPER_RECAPTCHA_MIN_SCORE", 0.5))
    return None if score >= least else f"score {score} below {least}"
