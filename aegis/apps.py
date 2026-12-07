# aegis/apps.py
"""Django app configuration for aegis."""

from django.apps import AppConfig


class AegisConfig(AppConfig):
    """Configuration of the aegis app, GateKeeper's main Django app."""
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'aegis'
    verbose_name = 'Aegis'

    def ready(self):
        """
        Registers the signal handlers and unregisters some models from the Django admin site:
        custom permissions, the token blacklists, request logs and SimpleJWT's outstanding tokens.
        """
        import aegis.signals  # noqa: F401  (registers the signal handlers)
        from django.contrib import admin

        from aegis.models import BlacklistedAccess, BlacklistedRefresh, CustomPermissions, RequestLog

        try:
            from rest_framework_simplejwt.token_blacklist.models import OutstandingToken
        except Exception:
            OutstandingToken = None

        for model in (CustomPermissions, BlacklistedAccess, BlacklistedRefresh, RequestLog, OutstandingToken):
            if model is None:
                continue
            try:
                admin.site.unregister(model)
            except admin.sites.NotRegistered:
                pass
