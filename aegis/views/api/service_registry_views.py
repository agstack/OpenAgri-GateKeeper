# aegis/views/api/service_registry_views.py
"""The service registry API (register, list and delete endpoints) and the proxy at /api/proxy/."""

import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

import requests

from django.conf import settings
from django.core.exceptions import RequestDataTooBig, ValidationError
from django.db import IntegrityError, DatabaseError
from django.http import JsonResponse, StreamingHttpResponse
from django.utils import timezone

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from aegis.models import RegisteredService
from aegis.permissions import IsPlatformSuperuser
from aegis.services.fc_catalog_sync import upsert_fc_cache_from_payload
from aegis.services.farmcalendar import is_farmcalendar
from aegis.services.fc_scope import (
    farmcalendar_entitlement, filter_payload, has_service_wide_action, is_json_media_type, resolve_write_targets,
    resource_maps, scope_action_maps, scopes_with_action, targets_within_scope,
)
from aegis.services.proxy_access import (
    ALLOWED_PROXY_METHODS, METHOD_ACTION_MAP, read_only_request_allowed, service_action_denial,
)
from aegis.services.upstream_security import UpstreamPolicyError, validate_allowed_upstream
from aegis.views.api.auth_views import NOT_A_JSON_OBJECT_MESSAGE

LOG = logging.getLogger(__name__)


def _upstream_error_detail(service_name: Optional[str], status_code: int) -> str:
    """Plain message for an upstream error whose body is not JSON (e.g. an HTML error page)."""
    if status_code >= 500:
        return f"The {service_name or 'requested'} service ran into a problem (HTTP {status_code}). Please try again later."
    return f"The {service_name or 'requested'} service could not handle this request (HTTP {status_code})."


_SECRET_FIELD_RE = re.compile(
    r'("(?:[^"]*(?:password|passwd|secret|token|refresh|access)[^"]*)"\s*:\s*)"[^"]*"',
    re.IGNORECASE,
)


class _UpstreamBody:
    """A service's answer, passed on to the browser piece by piece.

    When the answer is closed (once it is sent, or when the browser goes away) the connection to the service is closed
    too, so nothing keeps waiting on it. Django calls close() even if sending never started.
    """

    def __init__(self, resp, chunk_size=64 * 1024):
        self._resp = resp
        self._chunks = resp.iter_content(chunk_size=chunk_size)

    def __iter__(self):
        """The answer's chunks, as they arrive from the service."""
        return iter(self._chunks)

    def close(self):
        """Closes the connection to the service."""
        self._resp.close()


def _redact_preview(text: str) -> str:
    """Masks password- and token-like JSON fields in log previews."""
    return _SECRET_FIELD_RE.sub(r'\1"***"', text)


def _normalize_registered_endpoint(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Endpoint must be a string.")

    endpoint = value.strip()
    if not endpoint or endpoint.startswith(("/", "\\")):
        raise ValueError("Endpoint must be a relative path without a leading slash.")
    if len(endpoint) > 255:
        raise ValueError("Endpoint must not exceed 255 characters.")
    if any(character in endpoint for character in ("\\", "?", "#")):
        raise ValueError("Endpoint must not contain backslashes, query strings, or fragments.")

    segments = endpoint.strip("/").split("/")
    if any(not segment or segment in {".", ".."} for segment in segments):
        raise ValueError("Endpoint contains an invalid path segment.")
    if any(ord(character) < 32 or ord(character) == 127 for character in endpoint):
        raise ValueError("Endpoint must not contain control characters.")

    return endpoint.strip("/") + "/"


def _registration_from(data) -> tuple[Optional[dict], Optional[str]]:
    """The values of a service registration, checked, or why it is refused (answered with 400).

    Checks, in this order: base_url, service_name and endpoint given, as strings and not blank; methods a non-empty
    list of proxy methods; params a string; base_url an allowed upstream; endpoint a safe relative path; and
    service_name letters, digits and inner underscores, under 30 characters. Also builds the proxy service_url from
    the params that look like key=value.
    """
    missing_fields = [field for field in ("base_url", "service_name", "endpoint") if not data.get(field)]
    if missing_fields:
        return None, f"Missing required fields: {', '.join(missing_fields)}"

    raw_base_url, raw_service_name, raw_endpoint = data.get("base_url"), data.get("service_name"), data.get("endpoint")
    if not all(isinstance(value, str) for value in (raw_base_url, raw_service_name, raw_endpoint)):
        return None, "Base URL, service name, and endpoint must be strings."

    service_name = raw_service_name.strip()
    methods = data.get("methods", ["GET", "POST"])
    params = data.get("params", "")
    if not service_name or not raw_endpoint.strip():
        return None, "Service name and endpoint are required."

    if not isinstance(methods, list) or not methods or not all(isinstance(m, str) for m in methods):
        return None, "Methods must be a non-empty list of strings."
    methods = sorted({method.strip().upper() for method in methods if method.strip()})
    invalid_methods = sorted(set(methods) - ALLOWED_PROXY_METHODS)
    if not methods or invalid_methods:
        return None, f"Unsupported proxy methods: {', '.join(invalid_methods) or 'none provided'}."

    if not isinstance(params, str):
        return None, "Params should be a string representing query parameters."

    try:
        base_url = validate_allowed_upstream(raw_base_url)
    except UpstreamPolicyError as exc:
        return None, str(exc)
    try:
        endpoint = _normalize_registered_endpoint(raw_endpoint)
    except ValueError as exc:
        return None, str(exc)

    if not re.match(r"^[a-zA-Z0-9]([a-zA-Z0-9_]*[a-zA-Z0-9])?$", service_name) or len(service_name) >= 30:
        return None, ("Service name must only contain alphanumeric characters and underscores. "
                      "It cannot start or end with an underscore, and must be less than 30 characters long.")

    query_string = ""
    if params:
        params = params.strip()  # Remove unnecessary leading/trailing spaces
        key_value_pairs = [pair.strip() for pair in params.split('&') if '=' in pair]
        query_string = f"?{'&'.join(key_value_pairs)}" if key_value_pairs else ""
    service_url = f"http://127.0.0.1:8001/api/proxy/{service_name}/{endpoint}{query_string}"
    return {"base_url": base_url, "service_name": service_name, "endpoint": endpoint, "methods": methods,
            "params": params, "service_url": service_url}, None


class RegisterServiceAPIView(APIView):
    """POST /api/register_service/: registers a service endpoint for the proxy; platform admins only."""
    permission_classes = [IsPlatformSuperuser]

    def post(self, request):
        """Validates base_url (against the upstream allowlist), service_name, endpoint, methods and params.

        An active or inactive row with the same base URL and endpoint is updated, its methods merged (200); otherwise a
        new row is created (201).
        """
        if not isinstance(request.data, dict):  # a JSON list, string, number or null
            return JsonResponse({"error": NOT_A_JSON_OBJECT_MESSAGE}, status=status.HTTP_400_BAD_REQUEST)
        registration, error = _registration_from(request.data)
        if error:
            return JsonResponse({"error": error}, status=status.HTTP_400_BAD_REQUEST)
        base_url, service_name, endpoint = registration["base_url"], registration["service_name"], registration["endpoint"]
        methods, params, service_url = registration["methods"], registration["params"], registration["service_url"]

        try:
            # Check for existing services with the same base_url and endpoint
            existing_services = RegisteredService.objects.filter(
                base_url=base_url,
                status__in=[1, 0]  # Active or inactive services
            )

            # De-duplicate on the exact endpoint string only. Matching a
            # literal endpoint against another endpoint's {placeholder} here
            # would merge two genuinely different routes into one row (e.g.
            # 'openagri-report/irrigation-report/' clobbering the retrieval
            # route 'openagri-report/{report_id}/'), silently dropping the
            # other route from the registry.
            existing_service = next(
                (row for row in existing_services if endpoint.strip('/') == row.endpoint.strip('/')), None
            )
            if existing_service is not None:
                # Update the existing service with new data
                existing_service.base_url = base_url
                existing_service.service_name = service_name
                existing_service.endpoint = endpoint
                existing_service.methods = list(set(existing_service.methods).union(methods))  # Merge methods
                existing_service.params = params  # Update params
                existing_service.comments = request.data.get("comments", existing_service.comments)  # Update comments
                existing_service.service_url = service_url  # Update the service URL
                existing_service.save()

                return JsonResponse(
                    {"success": True, "message": "Service updated successfully.",
                     "service_id": existing_service.id},
                    status=status.HTTP_200_OK
                )

            # If no existing endpoint combination, create a new entry
            service = RegisteredService.objects.create(
                base_url=base_url,
                service_name=service_name,
                endpoint=endpoint,
                methods=methods,
                params=params,
                comments=request.data.get("comments", None),
                service_url=service_url
            )
            return JsonResponse(
                {"success": True, "message": "Service registered successfully", "service_id": service.id},
                status=status.HTTP_201_CREATED
            )

        except (IntegrityError, DatabaseError):
            LOG.exception("Service registry: database error")
            return JsonResponse(
                {"error": "A database error has occurred."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        except ValidationError as val_error:
            LOG.warning("Service registry: validation error: %s", val_error)
            return JsonResponse(
                {"error": "A validation error has occurred."},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception:
            LOG.exception("Service registry: unexpected error")
            return JsonResponse(
                {"error": "An unexpected error has occurred."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class ServiceDirectoryAPIView(APIView):
    """GET /api/service_directory/: lists the active registered endpoints; platform admins only."""
    permission_classes = [IsPlatformSuperuser]

    def get(self, request):
        """Lists active registered endpoints, optionally filtered by service_name, endpoint and method."""
        try:
            # Get query parameters for filtering
            service_name = request.query_params.get("service_name", "").strip() or None
            endpoint = request.query_params.get("endpoint", "").strip() or None
            method = request.query_params.get("method", "").strip() or None

            filters = {}
            if service_name:
                filters["service_name__icontains"] = service_name
            if endpoint:
                filters["endpoint__icontains"] = endpoint
            if method:
                filters["methods__icontains"] = method

            # Query the database with filters (active services only)
            services_query = RegisteredService.active_objects.filter(**filters)

            # Only fetch specific fields to optimise the query
            services = services_query.only(
                "base_url", "service_name", "endpoint", "methods", "params", "comments"
            ).values("base_url", "service_name", "endpoint", "methods", "params", "comments")

            return JsonResponse(list(services), safe=False, status=status.HTTP_200_OK)

        except DatabaseError:
            LOG.exception("Service registry: database error")
            return JsonResponse(
                {"error": "A database error has occurred."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        except Exception:
            LOG.exception("Service registry: unexpected error")
            return JsonResponse(
                {"error": "An unexpected error has occurred."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class DeleteServiceAPIView(APIView):
    """DELETE /api/delete_service/: removes a registered endpoint or one method; platform admins only."""
    permission_classes = [IsPlatformSuperuser]

    def delete(self, request):
        """Finds the endpoint by the base_url, service_name and endpoint query parameters.

        With ``method``, removes only that method; without it, soft-deletes the endpoint (status 2).
        """
        base_url = request.query_params.get("base_url")
        service_name = request.query_params.get("service_name")
        endpoint = request.query_params.get("endpoint")
        method = request.query_params.get("method")

        if not service_name or not endpoint or not base_url:
            return JsonResponse(
                {"error": "Base URL, service name, and endpoint are required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            service = RegisteredService.objects.filter(
                base_url=base_url, service_name=service_name, endpoint=endpoint, status__in=[1, 0]
            ).first()

            if not service:
                return JsonResponse(
                    {"error": "Service with this base URL, name, and endpoint does not exist or is already deleted."},
                    status=status.HTTP_404_NOT_FOUND
                )

            # If no method is provided, mark the service as deleted
            if not method:
                service.status = 2
                service.deleted_at = timezone.now()
                service.save()
                return JsonResponse(
                    {"success": True, "message": "Base URL, service and endpoint deleted successfully."},
                    status=status.HTTP_200_OK
                )

            # Check if the provided method exists for the service
            if method not in service.methods:
                return JsonResponse(
                    {"error": f"Method '{method}' does not exist for this endpoint."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Remove the method from the service
            updated_methods = [m for m in service.methods if m != method]
            service.methods = updated_methods
            service.save()

            return JsonResponse(
                {"success": True, "message": f"Method '{method}' removed from the service."},
                status=status.HTTP_200_OK
            )

        except DatabaseError:
            LOG.exception("Service registry: database error")
            return JsonResponse(
                {"error": "A database error has occurred."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        except Exception:
            LOG.exception("Service registry: unexpected error")
            return JsonResponse(
                {"error": "An unexpected error has occurred."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


def _endpoint_matches(stored_endpoint: str, incoming_endpoint: str) -> bool:
    """True if an incoming request path matches a stored endpoint.

    A stored endpoint containing ``{placeholders}`` matches any single path segment in that position; a plain endpoint
    must match exactly (ignoring slashes).
    """
    if '{' in stored_endpoint and '}' in stored_endpoint:
        safe_endpoint = re.escape(stored_endpoint)
        pattern = re.sub(r"\\\{[^\}]+\\\}", r"[^/]+", safe_endpoint)
        return re.fullmatch(pattern, incoming_endpoint) is not None
    return stored_endpoint.strip('/') == incoming_endpoint.strip('/')


def select_matching_service(services, incoming_endpoint: str, method: str):
    """Pick the registered service row that should handle a request.

    Preference order:
      1. Exact (non-templated) endpoint matches before templated ({id}) matches,
         so a literal path (e.g. '.../irrigation-report/') is never shadowed by a
         sibling template (e.g. '.../{report_id}/') that also matches it.
      2. Within each group, a row whose ``methods`` allow the request method, so
         overlapping literal/template registrations with different method sets
         each route correctly (OPTIONS is always allowed through for proxying).

    Returns ``(service_entry, endpoint_matched)``:
      * ``service_entry`` – the chosen row, or ``None``.
      * ``endpoint_matched`` – True if some row matched the path even when no row
        allowed the method, so the caller can distinguish 405 from 404.
    """
    literal_matches = []
    template_matches = []
    for service in services:
        stored = service.endpoint
        if not stored or not _endpoint_matches(stored, incoming_endpoint):
            continue
        if '{' in stored and '}' in stored:
            template_matches.append(service)
        else:
            literal_matches.append(service)

    endpoint_matched = bool(literal_matches or template_matches)
    for group in (literal_matches, template_matches):
        for service in group:
            if method == "OPTIONS" or method in (service.methods or []):
                return service, endpoint_matched
    return None, endpoint_matched


# Request headers never passed on: hop-by-hop headers, the body length, cookies, and forwarding metadata a client
# could forge (the proxy sets its own X-Forwarded-For, X-Forwarded-Proto and X-Request-ID).
_BLOCKED_FORWARD_HEADERS = frozenset({
    "host", "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
    "cookie", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
    "x-real-ip", "x-request-id",
})
# Answer headers not passed back: the answer is re-encoded and re-framed by Django.
_EXCLUDED_RESPONSE_HEADERS = frozenset({"content-encoding", "transfer-encoding", "connection"})
# Methods that may carry a body and change data upstream.
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _scrub_auth(header: Optional[str]) -> str:
    """Hide secrets in Authorization header in logs."""
    if not header:
        return "-"
    lowered = header.lower()
    if lowered.startswith("bearer "):
        return "Bearer ***"
    if lowered.startswith("basic "):
        return "Basic ***"
    return "***"


@dataclass
class _ProxyCall:
    """
    One request on its way through the proxy's steps: what a step finds out (the registered service, the upstream
    URL and request, the Farm Calendar entitlement and its scope maps) is kept here for the steps after it.
    """
    request: Any
    path: str
    corr_id: str
    method: str
    content_type: str
    client_ip: str
    service_entry: Optional[RegisteredService] = None
    endpoint: str = ""
    upstream_url: str = ""
    forward_headers: dict = field(default_factory=dict)
    raw_body: bytes = b""
    request_kwargs: dict = field(default_factory=dict)
    fc_entitlement: Optional[dict] = None
    farm_actions: dict = field(default_factory=dict)
    parcel_actions: dict = field(default_factory=dict)

    @classmethod
    def start(cls, request, path: str, corr_id: str) -> "_ProxyCall":
        """The call as it arrives: method, content type and client address read once."""
        return cls(
            request=request,
            path=path,
            corr_id=corr_id,
            method=request.method.upper(),
            content_type=(request.META.get("CONTENT_TYPE") or "").lower(),
            client_ip=request.META.get("REMOTE_ADDR") or "-",
        )

    @property
    def username(self) -> str:
        """The account's username, or '-' for the logs."""
        return getattr(self.request.user, "username", "-")

    @property
    def tenant_id(self) -> Optional[str]:
        """The account's tenant id as text, or None."""
        tenant_id = getattr(self.request.user, "tenant_id", None)
        return str(tenant_id) if tenant_id else None

    @property
    def for_farmcalendar(self) -> bool:
        """Whether the registered service is Farm Calendar."""
        return is_farmcalendar(self.service_entry.service_name)

    @property
    def scoped(self) -> bool:
        """A Farm Calendar entitlement limited to some farms or parcels, not an unrestricted one."""
        return bool(self.fc_entitlement) and not self.fc_entitlement.get("unrestricted")


def _refuse(call: _ProxyCall, reason: str, body: dict, details: str = "") -> JsonResponse:
    """Logs a refusal as GK PROXY DENY with its reason (and details) and answers 403 with body."""
    LOG.warning(
        "GK PROXY DENY method=%s svc=%s path=%s user=%s reason=%s%s corr=%s",
        call.method,
        call.service_entry.service_name,
        call.path,
        call.username,
        reason,
        details,
        call.corr_id,
    )
    return JsonResponse(body, status=403)


def _route(call: _ProxyCall) -> Optional[JsonResponse]:
    """Step 1: finds the registered endpoint for <service>/<endpoint>.

    400 for a path without both parts, 405 when the endpoint is registered but not for this method, 404 when nothing
    matches.
    """
    request, path = call.request, call.path
    LOG.debug("[GK][dispatch_request] incoming path=%s", path)

    path_parts = path.split('/')
    service_name = path_parts[0] if len(path_parts) > 0 else None
    endpoint = '/'.join(path_parts[1:]) if len(path_parts) > 1 else None

    LOG.debug("GK IN ↘ method=%s path=%s svc=%s ip=%s ct=%s cl=%s corr=%s",
              request.method, path, service_name, call.client_ip, call.content_type,
              request.META.get("CONTENT_LENGTH"), call.corr_id)

    if service_name:
        LOG.debug("[GK][dispatch_request] svc=%s endpoint=%s", service_name, endpoint)

    if not service_name or not endpoint:
        LOG.warning("[GK][dispatch_request] invalid path format -> 400 " "svc=%s endpoint=%s",
                    service_name, endpoint)
        return JsonResponse({'error': 'Invalid path format.'}, status=400)

    # "." and ".." match a {placeholder} segment, and the HTTP library resolves them before sending, so
    # "openagri-report/../" would reach the service as the parent path, registered or not.
    if any(part in (".", "..") for part in path_parts):
        LOG.warning("[GK][dispatch_request] dot segment in path -> 400 svc=%s endpoint=%s", service_name, endpoint)
        return JsonResponse({'error': 'Invalid path format.'}, status=400)

    # Prefer an exact endpoint match over a templated one, and pick a row
    # whose methods allow this request, so overlapping literal/template
    # registrations (e.g. '.../irrigation-report/' vs '.../{report_id}/')
    # each route correctly instead of depending on DB row order.
    services = RegisteredService.objects.filter(service_name=service_name, status=1)
    service_entry, endpoint_matched = select_matching_service(services, endpoint, request.method)

    if not service_entry:
        if endpoint_matched:
            # The path matched a registration, but none allowed this method.
            LOG.warning("GK ROUTE ✖ method-not-allowed method=%s svc=%s endpoint=%s corr=%s",
                        request.method, service_name, endpoint, call.corr_id)
            return JsonResponse({'error': f"Method {request.method} not allowed for this endpoint."}, status=405)
        LOG.warning("GK ROUTE ✖ no match svc=%s endpoint=%s corr=%s", service_name, endpoint, call.corr_id)
        return JsonResponse({'error': 'No service can provide this resource.'}, status=404)

    LOG.debug("[GK][dispatch_request] matched endpoint '%s'", service_entry.endpoint)
    call.service_entry, call.endpoint = service_entry, endpoint
    return None


def _access_refusal(call: _ProxyCall) -> Optional[JsonResponse]:
    """
    Step 2: a read-only account may only read; and for every mapped service but Farm Calendar (which has its own
    scope-aware check, step 4) the request's action must be in the account's entitlement, the same one /api/me/
    returns, so hidden buttons are backed by a refusal here.
    """
    request = call.request
    if getattr(request.user, "is_read_only", False) and not read_only_request_allowed(
        request.method, call.service_entry
    ):
        return _refuse(call, "read_only", {"error": "This account is read-only."})

    if call.method != "OPTIONS" and not call.for_farmcalendar:
        denial = service_action_denial(request.user, call.service_entry, request.method)
        if denial:
            return _refuse(call, "service_action", {"error": denial, "detail": denial})
    return None


def _resolve_placeholders(registered_endpoint: str, incoming_endpoint: str) -> str:
    """The registered endpoint with each {placeholder} segment replaced by the request's segment."""
    if '{' not in registered_endpoint or '}' not in registered_endpoint:
        return registered_endpoint
    return '/'.join(
        incoming if placeholder.startswith("{") and placeholder.endswith("}") else placeholder
        for placeholder, incoming in zip(registered_endpoint.split('/'), incoming_endpoint.split('/'))
    )


def _forward_headers(call: _ProxyCall) -> dict:
    """The request's headers without hop-by-hop and forgeable ones, plus the proxy's own forwarding metadata."""
    headers = {k: v for k, v in call.request.headers.items() if k.lower() not in _BLOCKED_FORWARD_HEADERS}
    # Rebuild forwarding metadata instead of trusting client-supplied values.
    headers["X-Forwarded-For"] = call.client_ip or "-"
    headers["X-Forwarded-Proto"] = call.request.scheme
    headers["X-Request-ID"] = call.corr_id
    return headers


def _log_body(call: _ProxyCall) -> None:
    """Debug log of the body: a redacted preview of JSON, the boundary of a multipart upload, otherwise its size."""
    raw_body, content_type = call.raw_body, call.content_type
    body_len = len(raw_body or b"")
    boundary = None
    match = re.search(r'boundary=([^;]+)', content_type or "")
    if match:
        boundary = match.group(1)

    # For JSON/text, preview first 300 chars; for others, just size/boundary
    if content_type.startswith("application/json"):
        preview = _redact_preview(raw_body.decode(errors="ignore")[:300])
        LOG.debug("GK BODY (json) len=%s preview=%r corr=%s", body_len, preview, call.corr_id)
    elif content_type.startswith("multipart/form-data"):
        LOG.debug("GK BODY (multipart) len=%s boundary=%s corr=%s", body_len, boundary, call.corr_id)
    else:
        LOG.debug("GK BODY (octet/other) len=%s ct=%s corr=%s", body_len, content_type, call.corr_id)


def _prepare_upstream(call: _ProxyCall) -> Optional[JsonResponse]:
    """Step 3: the upstream request.

    502 when the registered upstream isn't allowed; otherwise the URL (placeholders filled in from the path; the query
    string goes as params), the headers passed on, and the body read once as exact bytes (413 when it is over the upload
    limit) so multipart boundaries and files arrive unchanged.
    """
    service_entry = call.service_entry
    try:
        upstream_base_url = validate_allowed_upstream(service_entry.base_url)
    except UpstreamPolicyError as exc:
        LOG.error(
            "GK ROUTE rejected disallowed upstream svc=%s reason=%s corr=%s",
            service_entry.service_name,
            exc,
            call.corr_id,
        )
        return JsonResponse({"error": "The configured service upstream is not permitted."}, status=502)

    resolved_endpoint = _resolve_placeholders(service_entry.endpoint, call.endpoint)
    call.upstream_url = f"{upstream_base_url}{resolved_endpoint.lstrip('/')}"
    LOG.debug("GK ROUTE → upstream=%s svc=%s corr=%s", call.upstream_url, service_entry.service_name, call.corr_id)

    call.forward_headers = _forward_headers(call)
    LOG.debug("GK HEADERS → base=%s Auth=%s Content-Type=%s corr=%s",
              service_entry.base_url,
              _scrub_auth(call.request.headers.get("Authorization")),
              call.content_type, call.corr_id)

    try:
        call.raw_body = call.request.body
    except RequestDataTooBig:
        limit_mb = getattr(settings, "GATEKEEPER_MAX_UPLOAD_MB", 2.5)
        message = f"The upload is too large. The limit is {limit_mb:g} MB."
        LOG.warning("GK BODY too large svc=%s corr=%s", service_entry.service_name, call.corr_id)
        return JsonResponse({"error": message, "detail": message}, status=413)
    _log_body(call)

    call.request_kwargs = {
        "headers": call.forward_headers,
        "params": call.request.GET,  # keep query string
        "stream": True,  # stream response back
        "timeout": (settings.GATEKEEPER_UPSTREAM_CONNECT_TIMEOUT, settings.GATEKEEPER_UPSTREAM_READ_TIMEOUT),
    }
    if call.method in _WRITE_METHODS:
        # Always pass exact bytes to preserve multipart boundary & file payload
        call.request_kwargs["data"] = call.raw_body
    return None


def _granted_actions(call: _ProxyCall, required_action: Optional[str]) -> set:
    """The actions a scoped Farm Calendar entitlement grants on any farm or parcel, plus a service-wide one."""
    actions = set().union(*call.farm_actions.values(), *call.parcel_actions.values())
    if required_action and has_service_wide_action(call.fc_entitlement, required_action):
        actions.add(required_action)
    return actions


def _fc_write_refusal(call: _ProxyCall, required_action: Optional[str]) -> Optional[JsonResponse]:
    """
    A scoped Farm Calendar write must stay within the farms and parcels where its action is granted: every farm and
    parcel the body refers to and, for PUT/PATCH/DELETE, the owners of the existing record (403 when that record
    can't be read). Tenant admins are checked too; their scopes cover every farm and parcel of their own tenant.
    """
    write_targets = resolve_write_targets(
        method=call.method,
        upstream_url=call.upstream_url,
        headers=call.forward_headers,
        raw_body=call.raw_body,
        content_type=call.content_type,
    )
    if write_targets is None:
        return _refuse(call, "target_unverifiable", {"error": "The target record could not be verified."})

    target_farms, target_parcels = write_targets
    parcel_to_farm, farm_tenants, parcel_tenants = resource_maps(target_farms | target_parcels)
    # Bind the scope check to the required action: only scopes that grant THIS action count.
    action_farms, action_parcels = scopes_with_action(required_action, call.farm_actions, call.parcel_actions)
    if not targets_within_scope(
        target_farms,
        target_parcels,
        action_farms,
        action_parcels,
        parcel_to_farm,
        call.tenant_id,
        farm_tenants,
        parcel_tenants,
    ):
        return _refuse(
            call,
            "scope_action",
            {"error": "This target is outside your allowed FarmCalendar scope."},
            f" required={required_action} target_farms={sorted(target_farms)} target_parcels={sorted(target_parcels)}",
        )
    return None


def _fc_refusal(call: _ProxyCall) -> Optional[JsonResponse]:
    """Step 4, Farm Calendar except OPTIONS: the account needs a Farm Calendar entitlement (platform admins excepted).

    A scoped one must grant the request's action on some farm or parcel (or service-wide), and a write must stay within
    the scopes that grant it. The entitlement and its scope maps are kept for filtering the answer.
    """
    if call.method == "OPTIONS" or not call.for_farmcalendar:
        return None
    user = call.request.user
    call.fc_entitlement = farmcalendar_entitlement(user)
    if not call.fc_entitlement and not getattr(user, "is_superuser", False):
        return _refuse(call, "no_entitlement", {"error": "You do not have access to this FarmCalendar service."})
    if not call.scoped:
        return None

    call.farm_actions, call.parcel_actions = scope_action_maps(call.fc_entitlement)
    required_action = METHOD_ACTION_MAP.get(call.method)
    if required_action and required_action not in _granted_actions(call, required_action):
        return _refuse(
            call,
            "missing_action",
            {"error": f"Action '{required_action}' is not allowed for this service."},
            f" required={required_action}",
        )
    if call.method in _WRITE_METHODS:
        return _fc_write_refusal(call, required_action)
    return None


def _log_upstream_error(call: _ProxyCall, resp, content_type: str) -> None:
    """Warning with a preview of an upstream error answer when it is text or JSON."""
    try:
        if ("application/json" in content_type) or ("text/" in content_type):
            LOG.warning("UPSTREAM ERR preview corr=%s: %s", call.corr_id, resp.text[:1500])
        else:
            LOG.warning("UPSTREAM ERR non-text body corr=%s", call.corr_id)
    except Exception:
        LOG.warning("UPSTREAM ERR (no preview) corr=%s", call.corr_id)


def _log_proxied(call: _ProxyCall, status_code: int, outcome: str) -> None:
    """The one INFO line per proxied request: method, service, path, upstream, status, user and outcome."""
    LOG.info(
        "GK PROXY method=%s svc=%s path=%s upstream=%s status=%s user=%s %s corr=%s",
        call.method,
        call.service_entry.service_name,
        call.path,
        call.upstream_url,
        status_code,
        call.username,
        outcome,
        call.corr_id,
    )


def _fc_write_answer(call: _ProxyCall, resp, content_type: str) -> JsonResponse:
    """A successful Farm Calendar write: its farms and parcels are cached (with the writer's tenant when new)."""
    payload = resp.json()
    stamped_rows = upsert_fc_cache_from_payload(payload, tenant=getattr(call.request.user, "tenant", None))
    if stamped_rows:
        LOG.info(
            "GK FC CACHE stamped=%s user=%s tenant=%s corr=%s",
            stamped_rows,
            call.username,
            getattr(call.request.user, "tenant_id", None),
            call.corr_id,
        )
    return JsonResponse(payload, safe=not isinstance(payload, list), status=resp.status_code, content_type=content_type)


def _fc_filtered_answer(call: _ProxyCall, resp, content_type: str) -> JsonResponse:
    """A Farm Calendar read for a scoped account: only what it may 'view'; a single record outside becomes 404."""
    allowed_farms, allowed_parcels = scopes_with_action("view", call.farm_actions, call.parcel_actions)
    filtered_payload, changed = filter_payload(resp.json(), allowed_farms, allowed_parcels, call.tenant_id)
    scope_filter_summary = (
        f"scope_filter={'on' if changed else 'checked'} allowed_farms={len(allowed_farms)} "
        f"allowed_parcels={len(allowed_parcels)}"
    )
    not_found = isinstance(filtered_payload, dict) and filtered_payload.get("detail") == "Not found."
    status_code = 404 if not_found else resp.status_code
    _log_proxied(call, status_code, scope_filter_summary)
    return JsonResponse(
        filtered_payload,
        safe=not isinstance(filtered_payload, list),
        status=status_code,
        content_type=content_type,
    )


def _answer(call: _ProxyCall, resp):
    """Step 6: the answer to pass back.

    A successful Farm Calendar write as JSON (after caching), a Farm Calendar read filtered to a scoped account's farms
    and parcels, a plain message instead of an upstream error page that isn't JSON, and otherwise the upstream answer
    streamed as it arrives.
    """
    content_type = resp.headers.get("Content-Type", "")
    LOG.debug("GK OUT ↗ method=%s status=%s ct=%s cl=%s corr=%s",
              call.method, resp.status_code, content_type, resp.headers.get("Content-Length"), call.corr_id)
    if resp.status_code >= 400:
        _log_upstream_error(call, resp, content_type)

    fc_json = call.for_farmcalendar and is_json_media_type(content_type)
    if fc_json and call.method in {"POST", "PUT", "PATCH"} and 200 <= resp.status_code < 300:
        return _fc_write_answer(call, resp, content_type)
    if fc_json and call.method == "GET" and resp.status_code == 200 and call.scoped:
        return _fc_filtered_answer(call, resp, content_type)

    if resp.status_code >= 400 and not is_json_media_type(content_type):
        # Never pass an upstream HTML or debug error page through to clients.
        message = _upstream_error_detail(call.service_entry.service_name, resp.status_code)
        resp.close()
        _log_proxied(call, resp.status_code, "non_json_error_replaced")
        return JsonResponse({"detail": message, "error": message}, status=resp.status_code)

    streamed = StreamingHttpResponse(_UpstreamBody(resp), status=resp.status_code)
    for k, v in resp.headers.items():
        if k.lower() not in _EXCLUDED_RESPONSE_HEADERS:
            streamed[k] = v
    _log_proxied(call, resp.status_code, "scope_filter=off")
    return streamed


class NewReverseProxyAPIView(APIView):
    """/api/proxy/<service>/<path>: forwards a request to the registered service and returns its answer.

    Any signed-in account may call it; the caller's rights are checked before the request is forwarded.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = []

    # The checks before a request is forwarded, in order; the first refusal is the answer.
    STEPS = (_route, _access_refusal, _prepare_upstream, _fc_refusal)

    def dispatch(self, request, *args, **kwargs):
        """Adds a trailing slash to the proxied path, if missing, before the usual dispatch."""
        # Check if the path ends with a slash; if not, redirect to the normalized path
        path = kwargs.get('path', '')
        LOG.debug("[GK][dispatch] method=%s raw_path=%s", request.method, path)

        # normalise for ALL methods, including OPTIONS
        if path and not path.endswith("/"):
            kwargs["path"] = f"{path}/"
            LOG.debug("[GK][dispatch] normalised path -> %s", kwargs["path"])

        return super().dispatch(request, *args, **kwargs)

    def dispatch_request(self, request, path):
        """Matches the path to a registered endpoint and forwards the request.

        Refuses read-only writes, actions missing from the entitlement and Farm Calendar writes outside the caller's
        scopes; filters Farm Calendar GET answers to the farms and parcels the caller may view.
        """
        LOG.debug("[GK][dispatch_request] method=%s path=%s", request.method, path)
        # -------- Correlation id, set first so every error handler below can log it --------
        corr_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())

        try:
            return self._forward(_ProxyCall.start(request, path, corr_id))

        except requests.Timeout:
            # No answer within GATEKEEPER_UPSTREAM_*_TIMEOUT: say so instead of a generic error.
            message = "The service took too long to answer. Please try again."
            LOG.warning("GK PROXY TIMEOUT path=%s corr=%s", path, corr_id)
            return JsonResponse({"detail": message, "error": message}, status=status.HTTP_504_GATEWAY_TIMEOUT)

        except requests.ConnectionError:
            message = "The service could not be reached. Please try again later."
            LOG.warning("GK PROXY UNREACHABLE path=%s corr=%s", path, corr_id)
            return JsonResponse({"detail": message, "error": message}, status=status.HTTP_502_BAD_GATEWAY)

        except Exception as e:
            LOG.error("GK FATAL corr=%s error=%s", corr_id, str(e), exc_info=True)
            return JsonResponse(
                {'error': "An internal server error occurred. Please try again later."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    def _forward(self, call: _ProxyCall):
        """Runs the checks in STEPS, calls the upstream (step 5) and passes its answer back (step 6)."""
        for step in self.STEPS:
            refusal = step(call)
            if refusal is not None:
                return refusal

        LOG.debug("[GK][dispatch_request] calling upstream method=%s url=%s headers=%s",
                  call.method, call.upstream_url, list(call.forward_headers.keys()))
        resp = requests.request(call.method, call.upstream_url, **call.request_kwargs)
        LOG.debug("[GK][dispatch_request] upstream responded status=%s", resp.status_code)
        return _answer(call, resp)

    def get(self, request, path):
        """Forwards a GET request; see dispatch_request."""
        return self.dispatch_request(request, path)

    def post(self, request, path):
        """Forwards a POST request; see dispatch_request."""
        return self.dispatch_request(request, path)

    def put(self, request, path):
        """Forwards a PUT request; see dispatch_request."""
        return self.dispatch_request(request, path)

    def delete(self, request, path):
        """Forwards a DELETE request; see dispatch_request."""
        return self.dispatch_request(request, path)

    def patch(self, request, path):
        """Forwards a PATCH request; see dispatch_request."""
        return self.dispatch_request(request, path)

    def options(self, request, *args, **kwargs):
        """Forward OPTIONS like other methods instead of letting DRF auto-generate it."""
        path = kwargs.get("path", "")
        LOG.debug("[GK][options] forwarding OPTIONS for path=%s", path)
        return self.dispatch_request(request, path)
