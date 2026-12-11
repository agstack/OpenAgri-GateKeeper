"""View helpers shared by the project's URL configuration: the "page not found" and "server error" answers."""

import logging

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.template.loader import render_to_string

LOG = logging.getLogger(__name__)


def _wants_json(request):
    """API calls get JSON: paths under /api/, and clients that ask for JSON rather than a web page."""
    accept = request.headers.get("Accept", "")
    return request.path.startswith("/api/") or ("application/json" in accept and "text/html" not in accept)


def _dashboard_url():
    """The User Dashboard's address (GK_DASHBOARD_URL) if it is an http(s) address; otherwise none."""
    url = getattr(settings, "GATEKEEPER_DASHBOARD_URL", "") or ""
    return url if url.startswith(("https://", "http://")) else ""


def _error_page(template, status, fallback):
    """The OpenAgri-styled page; plain text if the page itself can't be built (it must never fail in turn)."""
    try:
        body = render_to_string(template, {"dashboard_url": _dashboard_url(), "status": status})
        return HttpResponse(body, status=status)
    except Exception:  # noqa: BLE001 - an error page must answer whatever went wrong
        LOG.exception("The %s page could not be built; answering in plain text", status)
        return HttpResponse(fallback, status=status, content_type="text/plain; charset=utf-8")


def custom_page_not_found_view(request, exception):
    """404 handler: JSON for API calls, the OpenAgri "page not found" page for people."""
    if _wants_json(request):
        return JsonResponse({"detail": "Not found."}, status=404)
    return _error_page("errors/404.html", 404, "Page not found.")


def custom_server_error_view(request):
    """500 handler: JSON for API calls, the OpenAgri "something went wrong" page for people. Shows no details."""
    if _wants_json(request):
        return JsonResponse({"detail": "Server error."}, status=500)
    return _error_page("errors/500.html", 500, "Something went wrong. Please try again in a moment.")
