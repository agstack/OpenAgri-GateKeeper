# gatekeeper/env_helpers.py
"""Helpers for reading settings from environment variables."""

import os
from django.core.exceptions import ImproperlyConfigured


def get_env_var(var_name):
    """Returns the variable's value; raises ImproperlyConfigured when it is not set."""
    try:
        return os.environ[var_name]
    except KeyError:
        raise ImproperlyConfigured(f'"{var_name}" was not set as an env variable.')
