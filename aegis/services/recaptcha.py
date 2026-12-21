"""reCAPTCHA v3 on the API sign-in, for an installation whose sign-in page is open to the world.

Off unless GATEKEEPER_RECAPTCHA_SECRET is set, which is every installation that does not want it.
"""
import logging

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

VERIFY_URL = "https://www.google.com/recaptcha/api/siteverify"
# The dashboard asks Google for a token with this action; a token made for another page is refused.
ACTION = "login"


def refusal(token, client_ip=None):
    """Why this token is not good enough, or None when it is (and when reCAPTCHA is off).

    Google being unreachable counts as good enough: a sign-in page nobody can use because Google is
    down is worse than one guarded by the lockout and the request rates alone.
    """
    secret = (getattr(settings, "GATEKEEPER_RECAPTCHA_SECRET", "") or "").strip()
    if not secret:
        return None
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
