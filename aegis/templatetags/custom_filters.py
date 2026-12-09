# aegis/templatetags/custom_filters.py
"""Template filters of the aegis app."""

from django import template


register = template.Library()

@register.filter
def remove_chars(value):
    """Removes every hyphen and space from the string."""
    return value.replace("-", "").replace(" ", "")

