# utils/validators.py
"""Checks for email addresses, usernames and passwords."""

import re

from django.contrib.auth.password_validation import validate_password as django_validate_password
from django.core.exceptions import ValidationError


ALLOWED_NAME_REGEX = r"^[a-zA-Z0-9\-_.,()\[\]{}@#&]*$"


def validate_email(email: str) -> str:
    """Raises ValidationError unless the address looks like name@domain.tld; else returns it."""
    email_regex = r"(^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$)"
    if not re.match(email_regex, email):
        raise ValidationError("Invalid email format")
    return email

def validate_username(username: str) -> str:
    """Raises ValidationError if the username is under three characters long; else returns it."""
    if len(username) < 3:
        raise ValidationError("Username must be at least 3 characters long")
    return username

def validate_password(password: str, user=None) -> str:
    """The checks in AUTH_PASSWORD_VALIDATORS (settings.py); pass the user so the password can be
    compared with their username, name and email."""
    django_validate_password(password, user=user)
    return password
