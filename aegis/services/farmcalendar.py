"""How GateKeeper recognises the Farm Calendar service, kept in one place."""

from typing import Optional

from django.db.models import Q

from aegis.models import ServiceMaster

# Service codes and names that mean Farm Calendar, compared trimmed and in lower case.
FARMCALENDAR_KEYS = frozenset({"fc", "farmcalendar", "farm calendar"})


def normalize_service_key(value: Optional[str]) -> str:
    """A service code, name or type trimmed and in lower case, for comparing."""
    return (value or "").strip().lower()


def is_farmcalendar(*codes_or_names: Optional[str]) -> bool:
    """Whether any of the given service codes or names is Farm Calendar's."""
    return any(normalize_service_key(value) in FARMCALENDAR_KEYS for value in codes_or_names)


def fc_service_queryset(base_qs=None):
    """Filter a ServiceMaster queryset (default: all rows) down to Farm Calendar."""
    if base_qs is None:
        base_qs = ServiceMaster.objects.all()
    return base_qs.filter(
        Q(service_code__iexact="FC")
        | Q(service_code__iexact="farmcalendar")
        | Q(service_name__iexact="Farm Calendar")
        | Q(service_name__iexact="FarmCalendar")
    )
