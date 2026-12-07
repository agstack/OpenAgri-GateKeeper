"""Middleware that adds a missing trailing slash to request paths by redirecting."""

from django.shortcuts import redirect
from django.utils.deprecation import MiddlewareMixin


# Answered exactly as written. Container health checks call /healthz without a slash
# and count a redirect as success, so redirecting it meant the check never ran.
EXACT_PATHS = {'/healthz'}


class ForceAppendSlashMiddleware(MiddlewareMixin):
    """
    Redirects (301) a path without a trailing slash to the same path with one; the query string
    is not kept. Static and media files, paths whose last segment contains a dot and EXACT_PATHS
    are left as they are.
    """
    def process_request(self, request):
        """
        Redirect requests without a trailing slash to the same URL with a trailing slash.
        Avoids modifying static/media files and the paths in EXACT_PATHS.
        """
        if request.path.startswith(('/static/', '/media/')) or request.path in EXACT_PATHS:
            return None  # Don't modify static file requests or exact paths

        if not request.path.endswith('/') and '.' not in request.path.split('/')[-1]:
            return redirect(request.path + '/', permanent=True)  # Redirect with trailing slash

        return None
