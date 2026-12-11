"""Installation settings saved from the dashboard (Settings, Installation): the weather service's OpenWeatherMap
API key and a Mapbox public token for satellite pictures.

People never get a saved key back: the dashboard sees whether one is saved and its last four characters. The
OpenWeatherMap key is stored encrypted and only the services' account (GATEKEEPER_SERVICE_ACCOUNT) reads it, for
the weather service. Nothing saved here means the services keep using the keys in their own settings.
"""
import logging
import re

from django.conf import settings
from rest_framework import status
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from aegis.models import InstallationSettings
from aegis.permissions import IsPlatformSuperuser
from aegis.services.versions import installation_versions
from aegis.utils.secret_box import seal, unseal

logger = logging.getLogger(__name__)

# What each setting accepts, and what to say otherwise.
FIELDS = {
    "openweathermap_api_key": (
        re.compile(r"[A-Za-z0-9]{16,64}"),
        "An OpenWeatherMap API key is 16 to 64 letters and digits (usually 32).",
    ),
    "mapbox_token": (
        re.compile(r"pk\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
        "Use a Mapbox public token: it starts with pk. (secret tokens, sk., must never reach a browser).",
    ),
}

NO_STORE = {"Cache-Control": "no-store"}


def _shown(value):
    """Whether a value is saved and its last four characters (none for a value too short to hide the rest)."""
    return {"saved": bool(value), "ends_with": value[-4:] if len(value) >= 12 else ""}


def settings_status(row):
    """What the dashboard may know about the saved settings: never the values themselves."""
    key = unseal(row.openweathermap_api_key) if row else ""
    saved_anything = bool(row and (row.openweathermap_api_key or row.mapbox_token))
    return {
        "openweathermap_api_key": {
            **_shown(key),
            # Saved, but DJANGO_SECRET_KEY has changed since, so it can't be decrypted: it needs saving again.
            "unreadable": bool(row and row.openweathermap_api_key and not key),
        },
        "mapbox_token": _shown(row.mapbox_token if row else ""),
        "updated_at": row.updated_at.isoformat() if saved_anything else None,
        "updated_by": row.updated_by.username if saved_anything and row.updated_by else None,
    }


class InstallationSettingsAPIView(APIView):
    """GET /api/installation-settings/: what is saved (platform admins).

    PATCH with {"openweathermap_api_key": "..."} and/or {"mapbox_token": "pk...."} saves them; "" removes one
    (the service then uses the key in its own settings, if any). Answers as GET.
    """
    permission_classes = [IsPlatformSuperuser]

    def get(self, request):
        """The saved settings' status."""
        return Response(settings_status(InstallationSettings.current()), headers=NO_STORE)

    def patch(self, request):
        """Saves or removes the settings given; checks them all before saving any."""
        data = request.data if isinstance(request.data, dict) else {}
        if not data or set(data) - set(FIELDS):
            return Response(
                {"error": "Send openweathermap_api_key and/or mapbox_token (an empty value removes one)."},
                status=status.HTTP_400_BAD_REQUEST, headers=NO_STORE,
            )
        cleaned = {}
        for name, value in data.items():
            if value is None:
                value = ""
            if not isinstance(value, str):
                return Response({"error": "Values must be text.", "field": name},
                                status=status.HTTP_400_BAD_REQUEST, headers=NO_STORE)
            value = value.strip()
            pattern, message = FIELDS[name]
            if value and not pattern.fullmatch(value):
                return Response({"error": message, "field": name},
                                status=status.HTTP_400_BAD_REQUEST, headers=NO_STORE)
            cleaned[name] = value

        row = InstallationSettings.for_update()
        if "openweathermap_api_key" in cleaned:
            row.openweathermap_api_key = seal(cleaned["openweathermap_api_key"])
        if "mapbox_token" in cleaned:
            row.mapbox_token = cleaned["mapbox_token"]
        row.updated_by = request.user
        row.save()
        # Which settings changed and by whom; never the values.
        logger.info(
            "Installation settings changed by %s: %s", request.user.username,
            ", ".join(f"{name} {'saved' if value else 'removed'}" for name, value in cleaned.items()),
        )
        return Response(settings_status(row), headers=NO_STORE)


class IsServiceAccount(BasePermission):
    """The OpenAgri services' account only (GATEKEEPER_SERVICE_ACCOUNT, an active superuser)."""

    message = "Only the OpenAgri services' account may read the service keys."

    def has_permission(self, request, view):
        """True for the active superuser whose username is the configured services' account."""
        return bool(
            IsPlatformSuperuser().has_permission(request, view)
            and request.user.username == settings.GATEKEEPER_SERVICE_ACCOUNT
        )


class ServiceKeysAPIView(APIView):
    """GET /api/installation-settings/service-keys/: the keys the services use (the services' account only).

    {"openweathermap_api_key": ""} when none is saved: the weather service then uses the key in its own settings.
    """
    permission_classes = [IsServiceAccount]

    def get(self, request):
        """The saved OpenWeatherMap key, decrypted ('' when none)."""
        row = InstallationSettings.current()
        return Response({"openweathermap_api_key": unseal(row.openweathermap_api_key) if row else ""},
                        headers=NO_STORE)


class InstallationVersionsAPIView(APIView):
    """GET /api/installation-versions/?dashboard=<commit>: the version each part of this installation runs and
    whether a newer build is available (platform admins; read-only, nothing is changed). See aegis.services.versions.
    """
    permission_classes = [IsPlatformSuperuser]

    def get(self, request):
        """The installed parts, their commits and states ("up_to_date", "update_available" or "unknown")."""
        return Response(installation_versions(request.query_params.get("dashboard", "")), headers=NO_STORE)
