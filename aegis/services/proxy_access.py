"""
Which proxied requests an account may make on a service: the read-only rule (safe methods, and POST only to
routes that just read) and the service action the request needs from the account's entitlement. Farm Calendar has
its own farm- and parcel-aware rules in aegis.services.fc_scope.
"""
from typing import Optional

from django.conf import settings

from aegis.models import ServiceMaster
from aegis.services.entitlement_service import resolve_service_entitlements_for_user
from aegis.services.farmcalendar import normalize_service_key

METHOD_ACTION_MAP = {
    "GET": "view",
    "HEAD": "view",
    "OPTIONS": "view",
    "POST": "add",
    "PUT": "edit",
    "PATCH": "edit",
    "DELETE": "delete",
}
ALLOWED_PROXY_METHODS = frozenset(METHOD_ACTION_MAP)
READ_ONLY_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _is_read_only_post_route(service_entry) -> bool:
    """POST routes that only read (e.g. a forecast or a report), listed in GATEKEEPER_READ_ONLY_POST_ALLOWLIST."""
    route = f"{service_entry.service_name}:{(service_entry.endpoint or '').strip('/')}"
    allowed_routes = set()
    for item in getattr(settings, "GATEKEEPER_READ_ONLY_POST_ALLOWLIST", ()):
        service_name, _, endpoint = item.partition(":")
        allowed_routes.add(f"{service_name.strip()}:{endpoint.strip().strip('/')}")
    return route in allowed_routes


def read_only_request_allowed(method: str, service_entry) -> bool:
    """Read-only users may use safe methods, and POST only to the routes in GATEKEEPER_READ_ONLY_POST_ALLOWLIST."""
    method = (method or "").upper()
    if method in READ_ONLY_SAFE_METHODS:
        return True
    if method != "POST":
        return False
    return _is_read_only_post_route(service_entry)


def _service_code_for(service_name: Optional[str]) -> Optional[str]:
    """Entitlement code of a registered (non-FarmCalendar) service, from GATEKEEPER_SERVICE_CODE_MAP."""
    mapping = {
        normalize_service_key(name): code
        for name, code in (getattr(settings, "GATEKEEPER_SERVICE_CODE_MAP", {}) or {}).items()
    }
    return mapping.get(normalize_service_key(service_name))


def service_action_denial(user, service_entry, method: str) -> Optional[str]:
    """Why this request is not allowed by the user's entitlement for the service, or None.

    Applies to services listed in GATEKEEPER_SERVICE_CODE_MAP whose code exists in the entitlement table; others are
    left as before. FarmCalendar has its own scope-aware check.
    """
    if getattr(user, "is_superuser", False):
        return None
    code = _service_code_for(service_entry.service_name)
    if not code or not ServiceMaster.objects.filter(service_code__iexact=code).exists():
        return None
    method = (method or "").upper()
    # POST routes that only read count as viewing.
    if method == "POST" and _is_read_only_post_route(service_entry):
        required_action = "view"
    else:
        required_action = METHOD_ACTION_MAP.get(method, "view")
    entitlement = next(
        (
            service for service in resolve_service_entitlements_for_user(user)
            if normalize_service_key(service.get("code")) == normalize_service_key(code)
        ),
        None,
    )
    if entitlement is None:
        return "You do not have access to this service."
    if required_action not in set(entitlement.get("actions") or []):
        return f"Action '{required_action}' is not allowed for this service."
    return None
