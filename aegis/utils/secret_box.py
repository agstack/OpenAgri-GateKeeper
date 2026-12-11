"""Encryption of secrets kept in the database (the installation settings' API keys).

The key is derived from DJANGO_SECRET_KEY, so a copy of the database (a backup, say) doesn't reveal them. If
DJANGO_SECRET_KEY changes, saved secrets can no longer be read: unseal() then gives "" and they need saving again.
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


def _fernet():
    digest = hashlib.sha256(b"openagri-installation-settings:" + settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def seal(value):
    """The encrypted form of value ('' stays '')."""
    return _fernet().encrypt(value.encode()).decode() if value else ""


def unseal(value):
    """The plain value, or '' when nothing is saved or it can't be decrypted (DJANGO_SECRET_KEY changed)."""
    if not value:
        return ""
    try:
        return _fernet().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError):
        return ""
