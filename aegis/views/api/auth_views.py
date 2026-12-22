# aegis/views/api/auth_views.py
"""Sign-in, token, registration and account-rights API views (/api/login/, /api/me/ and others)."""

import logging

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache

from rest_framework import exceptions as drf_exceptions, status, permissions
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from datetime import datetime, timezone

from aegis.forms import UserRegistrationForm
from aegis.models import BlacklistedRefresh, BlacklistedAccess, FarmCalendarResourceCache, InstallationSettings
from aegis.auth_backends import find_sign_in_account, sign_in_accounts
from aegis.authentication import JWTAuthenticationWithDenylist
from aegis.serializers import CustomTokenObtainPairSerializer, issue_token_pair
from aegis.services.auth_services import REGISTRATION_CLOSED_MESSAGE, register_user
from aegis.services.entitlement_service import resolve_service_entitlements_for_user, only_installed
from aegis.services.farmcalendar import is_farmcalendar
from aegis.services.recaptcha import refusal as recaptcha_refusal
from aegis.throttles import (
    TokenRefreshAccountThrottle, TokenRefreshInvalidThrottle, check_login_allowed, clear_login_failures,
    get_client_ip, register_login_failure,
)
from datetime import timedelta as _timedelta

logger = logging.getLogger(__name__)


NOT_A_JSON_OBJECT_MESSAGE = "The request body must be a JSON object."
RECAPTCHA_MESSAGE = ("The sign-in could not be checked. Reload the page and try again, and allow www.google.com if your browser blocks it.")


def _not_a_json_object(request):
    """A 400 answer when the body is not an object (a JSON list, string, number or null), else None.

    Form posts arrive as a QueryDict, which is a dict too.
    """
    if isinstance(request.data, dict):
        return None
    return Response(
        {"success": False, "detail": NOT_A_JSON_OBJECT_MESSAGE, "error": NOT_A_JSON_OBJECT_MESSAGE},
        status=status.HTTP_400_BAD_REQUEST,
    )


@method_decorator(never_cache, name='dispatch')
class LoginAPIView(TokenObtainPairView):
    """POST /api/login/: signs in with username or e-mail and password and returns JWT access and refresh tokens.

    Open to anyone, with a rate limit per client address and a lockout after repeated failures.
    """
    serializer_class = CustomTokenObtainPairSerializer
    # Sign-in requests per client address (GATEKEEPER_LOGIN_RATE), counted apart from other requests
    # so session renewals can't use them up. Wrong passwords are limited by the lockout below.
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    def post(self, request, *args, **kwargs):
        """Answers 429 with Retry-After while the sign-in is locked out, otherwise issues the tokens.

        Counts failed attempts towards the lockout and clears them after a successful sign-in.
        """
        refused = _not_a_json_object(request)
        if refused is not None:
            return refused
        # A username that isn't text is refused by the serializer before any password check.
        username = request.data.get("username")
        identifier = username.strip() if isinstance(username, str) else ""
        allowed, retry_after = check_login_allowed(request, identifier=identifier)
        if not allowed:
            message = f"Too many login attempts. Try again in {retry_after} seconds."
            response = Response(
                {"detail": message, "error": message},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
            response["Retry-After"] = str(retry_after)
            return response

        # Where reCAPTCHA is on, a sign-in that cannot show it is a person stops here, before the
        # password is looked at. Not counted as a failed sign-in: that would be a cheap way to lock
        # an account out without ever guessing at it.
        refused_by_recaptcha = recaptcha_refusal(request)
        if refused_by_recaptcha is not None:
            logger.info("Sign-in stopped by reCAPTCHA from %s: %s", get_client_ip(request), refused_by_recaptcha)
            return Response(
                {"success": False, "detail": RECAPTCHA_MESSAGE, "error": RECAPTCHA_MESSAGE},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            response = super().post(request, *args, **kwargs)
        except (drf_exceptions.AuthenticationFailed, drf_exceptions.ValidationError, InvalidToken):
            # SimpleJWT raises (instead of returning a 401) for a wrong password, so the
            # failure has to be counted here or the lockout would never trigger.
            register_login_failure(request, identifier=identifier)
            raise
        if response.status_code == status.HTTP_200_OK:
            clear_login_failures(request, identifier=identifier)
        elif response.status_code in {status.HTTP_400_BAD_REQUEST, status.HTTP_401_UNAUTHORIZED}:
            register_login_failure(request, identifier=identifier)
        return response


DEMO_UNAVAILABLE_MESSAGE = "The demo account is not available."


def demo_account_refusal(account):
    """Why this account may not be handed out by the demo sign-in, or None when it may.

    An account that can change something, or that administers anything, is never handed out, however
    GATEKEEPER_DEMO_ACCOUNT names it: the whole point is that anyone at all may use it.
    """
    if account is None:
        return "no account of that name"
    if not getattr(account, "is_active", False) or getattr(account, "status", 1) != 1:
        return "the account is not active"
    if not getattr(account, "is_read_only", False):
        return "the account is not read-only"
    if getattr(account, "is_superuser", False) or getattr(account, "is_staff", False):
        return "the account is a platform admin or staff user"
    if getattr(account, "is_tenant_admin", False):
        return "the account is a tenant admin"
    return None


@method_decorator(never_cache, name='dispatch')
class DemoLoginAPIView(APIView):
    """POST /api/demo-login/: a session on the demo account, without a password.

    For a public demo that is meant for everyone: a password printed on a sign-in page can be read by
    anyone who opens the page, so there is none to print. Open to anyone, with a rate limit per client
    address, and the session can be renewed for GATEKEEPER_DEMO_REFRESH_DAYS rather than the usual month.

    Where GATEKEEPER_DEMO_ACCOUNT is unset — every installation that has no public demo — the route
    answers 404, as if it did not exist.
    """
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "demo_login"

    def post(self, request, *args, **kwargs):
        name = (getattr(settings, "GATEKEEPER_DEMO_ACCOUNT", "") or "").strip()
        if not name:
            raise drf_exceptions.NotFound()
        account = find_sign_in_account(name, sign_in_accounts())
        refusal = demo_account_refusal(account)
        if refusal is not None:
            # A setting that names the wrong account: say nothing about it to the caller, everything to
            # the operator.
            logger.warning("Demo sign-in refused: %s (GATEKEEPER_DEMO_ACCOUNT=%r)", refusal, name)
            return Response(
                {"success": False, "detail": DEMO_UNAVAILABLE_MESSAGE, "error": DEMO_UNAVAILABLE_MESSAGE},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        days = max(1, int(getattr(settings, "GATEKEEPER_DEMO_REFRESH_DAYS", 1)))
        tokens = issue_token_pair(account, refresh_lifetime=_timedelta(days=days))
        # Not update_last_login: every sign-in would write to the one account's row. The log line is the
        # record of who came in and when.
        logger.info("Demo sign-in as %s from %s", account.username, get_client_ip(request))
        return Response(tokens, status=status.HTTP_200_OK)


@method_decorator(never_cache, name='dispatch')
class TokenRefreshAPIView(TokenRefreshView):
    """
    SimpleJWT's refresh, with its own request rates instead of the shared anonymous one: per account
    (GATEKEEPER_TOKEN_REFRESH_RATE), read from the refresh token, so people behind one address don't
    use up each other's renewals; tokens that aren't genuine per client address
    (GATEKEEPER_INVALID_TOKEN_REFRESH_RATE). See aegis/throttles.py.
    """
    throttle_classes = [TokenRefreshAccountThrottle, TokenRefreshInvalidThrottle]


@method_decorator(never_cache, name='dispatch')
class RegisterAPIView(APIView):
    """POST /api/register/: creates an account with its own temporary tenant (SIP).

    Open to anyone while GATEKEEPER_ALLOW_REGISTRATION is on, with a rate limit per client address.
    """
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    # New accounts per client address (GATEKEEPER_REGISTRATION_RATE, default 10/hour).
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "register"

    def post(self, request):
        """Registers the account and answers 201 with its id, tenant code and the sample farm result.

        Accepts the dashboard's field names (firstName, lastName, confirm_password); without a password confirmation the
        password is used. Answers 403 when registration is closed, 400 on invalid data.
        """
        if not settings.GATEKEEPER_ALLOW_REGISTRATION:
            return Response(
                {"success": False, "errors": {"__all__": [REGISTRATION_CLOSED_MESSAGE]}},
                status=status.HTTP_403_FORBIDDEN,
            )
        refused = _not_a_json_object(request)
        if refused is not None:
            return refused
        registration_data = request.data.copy()
        field_aliases = {
            "first_name": "firstName",
            "last_name": "lastName",
            "password_confirm": "confirm_password",
        }
        for gatekeeper_field, dashboard_field in field_aliases.items():
            if gatekeeper_field not in registration_data and dashboard_field in registration_data:
                registration_data[gatekeeper_field] = registration_data[dashboard_field]

        if "password_confirm" not in registration_data and "password" in registration_data:
            registration_data["password_confirm"] = registration_data["password"]

        form = UserRegistrationForm(registration_data)
        if not form.is_valid():
            return Response(
                {"success": False, "errors": form.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            registration = register_user(
                username=form.cleaned_data["username"],
                email=form.cleaned_data["email"],
                password=form.cleaned_data["password"],
                first_name=form.cleaned_data["first_name"],
                last_name=form.cleaned_data["last_name"],
            )
        except ValidationError as exc:
            return Response(
                {"success": False, "error": "; ".join(exc.messages)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {
                "success": True,
                "message": "User registered successfully. Please log in.",
                "user_id": str(registration["user_id"]),
                "tenant_code": registration["tenant_code"],
                "farm_provisioning": registration["farm_provisioning"],
            },
            status=status.HTTP_201_CREATED,
        )


@method_decorator(never_cache, name='dispatch')
class LogoutAPIView(APIView):
    """POST /api/logout/: signs out by blacklisting the caller's tokens; open to anyone."""
    permission_classes = [AllowAny]

    def post(self, request):
        """Blacklists the bearer access token, if valid, and the refresh token given as ``refresh`` (required).

        Recording the refresh token's jti also rejects every access token issued from it.
        """
        auth = request.headers.get("Authorization", "")

        if auth.startswith("Bearer "):
            raw_access = auth.split(" ", 1)[1].strip()
            try:
                at = AccessToken(raw_access)  # verifies signature & token_type=access
                BlacklistedAccess.objects.update_or_create(
                    jti=str(at["jti"]),
                    defaults={"expires_at": datetime.fromtimestamp(at["exp"], tz=timezone.utc)},
                )
                logger.info("Logout: blacklisted ACCESS jti=%s exp=%s", at["jti"], at["exp"])
            except Exception as e:
                logger.warning("Logout: failed to parse access token from Authorization header: %s", e)
        else:
            logger.info("Logout: no Authorization Bearer header; skipping access JTI blacklist")

        refused = _not_a_json_object(request)
        if refused is not None:
            return refused
        refresh_token = request.data.get("refresh")

        if not refresh_token:
            return Response({"error": "Refresh token is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            rt = RefreshToken(refresh_token)  # parse & validate refresh
            rjti = str(rt["jti"])
            exp = datetime.fromtimestamp(rt["exp"], tz=timezone.utc)

            # 1) Persist rjti so all access tokens minted from this refresh are rejected
            BlacklistedRefresh.objects.update_or_create(
                rjti=rjti,
                defaults={"expires_at": exp},
            )

            # 2) Also blacklist the refresh for future refresh attempts
            rt.blacklist()  # requires 'rest_framework_simplejwt.token_blacklist' in INSTALLED_APPS+migrations

            return Response({"success": "Logged out successfully"}, status=status.HTTP_200_OK)
        except TokenError:
            return Response({"error": "Invalid or expired token"}, status=status.HTTP_400_BAD_REQUEST)
        except Exception:
            logger.exception("Logout: could not blacklist the refresh token")
            return Response({"error": "Invalid or expired token"}, status=status.HTTP_400_BAD_REQUEST)


class TokenValidationAPIView(APIView):
    """POST /api/validate_token/: says whether an access or refresh token is valid; open to anyone.

    An access token signed out at /api/logout/ is not valid, as GateKeeper's own endpoints already say. Not
    rate-limited: Pest and Disease, Irrigation and Reporting check every request's token here, each from one
    address, and the shared anonymous rate (100 an hour) would refuse them on a busy afternoon.
    """
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = []

    def post(self, request):
        """
        Checks ``token`` as the ``token_type`` given (access by default) and answers 200 with the seconds
        left, or 400 when it is missing, invalid or expired.
        """
        refused = _not_a_json_object(request)
        if refused is not None:
            return refused
        token_type = request.data.get("token_type", "access")
        token = request.data.get("token")

        if not token:
            return Response({"error": "Token is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            if token_type == "access":
                token_instance = JWTAuthenticationWithDenylist().get_validated_token(token)
            elif token_type == "refresh":
                token_instance = RefreshToken(token)
            else:
                return Response({"error": "Invalid token type. Must be 'access' or 'refresh'."},
                                status=status.HTTP_400_BAD_REQUEST)

            # Get expiration time
            expiration_time = token_instance["exp"]

        except (TokenError, InvalidToken) as e:
            # Check if the error is due to an expired token
            if "token is expired" in str(e).lower():
                return Response({"error": f"{token_type.capitalize()} token has expired"},
                                status=status.HTTP_400_BAD_REQUEST)
            else:
                return Response({"error": f"Invalid {token_type} token"},
                                status=status.HTTP_400_BAD_REQUEST)

        # Calculate remaining time (in seconds)
        current_time = datetime.now(timezone.utc)
        remaining_time = expiration_time - current_time.timestamp()

        if remaining_time > 0:
            return Response({
                "success": True,
                "remaining_time_in_seconds": remaining_time
            }, status=status.HTTP_200_OK)
        else:
            return Response({
                "error": "Token has already expired"
            }, status=status.HTTP_400_BAD_REQUEST)


class MeAPIView(APIView):
    """GET /api/me/  -> returns the authenticated user's profile and service permissions.

    Requires: Authorization: Bearer <access_token>
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        """Returns the account, its tenant and flags, its rights on installed services and the operator notice."""
        u = request.user

        # Basic identity payload
        groups = list(u.groups.values_list("name", flat=True))
        user_payload = {
            "uuid": str(getattr(u, "uuid", "")),
            "username": u.username,
            "email": u.email,
            "first_name": u.first_name,
            "last_name": u.last_name,
            "groups": groups,
            "tenant_id": str(u.tenant_id) if getattr(u, "tenant_id", None) else None,
            "tenant_code": getattr(getattr(u, "tenant", None), "code", None),
            "tenant_name": getattr(getattr(u, "tenant", None), "name", None),
            "is_platform_admin": bool(getattr(u, "is_superuser", False)),
            "is_tenant_admin": bool(getattr(u, "is_tenant_admin", False)),
            "is_read_only": bool(getattr(u, "is_read_only", False)),
        }

        # Only the services that run in this installation: the dashboard builds its menu from this list.
        services_payload = only_installed(resolve_service_entitlements_for_user(u))

        # Saved under the dashboard's Settings, Installation. The Mapbox token is public by nature (every map
        # request carries it); the OpenWeatherMap key is never sent here.
        installation = InstallationSettings.current()

        return Response({
            "user": user_payload,
            "services": services_payload,
            "notice": settings.GATEKEEPER_OPERATOR_MESSAGE or None,
            "installation": {"mapbox_token": (installation.mapbox_token if installation else "") or None},
        }, status=status.HTTP_200_OK)


class FarmCalendarScopeAPIView(APIView):
    """GET /api/farmcalendar-scopes/ Returns a UI-friendly flattened entitlement block for FarmCalendar."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        """Returns the caller's Farm Calendar roles, actions, assignments and farm/parcel scopes with counts."""
        services_payload = resolve_service_entitlements_for_user(request.user)
        fc_payload = next((s for s in services_payload if is_farmcalendar(s.get("code"), s.get("name"))), None)

        if fc_payload is None:
            fc_payload = {
                "code": "FC",
                "name": "FarmCalendar",
                "roles": [],
                "actions": [],
                "scopes": {},
                "assignments": [],
                "unrestricted": False,
            }

        scopes = fc_payload.get("scopes", {}) or {}
        farm_ids = scopes.get("farm", []) if isinstance(scopes.get("farm", []), list) else []
        parcel_ids = scopes.get("parcel", []) if isinstance(scopes.get("parcel", []), list) else []

        return Response({
            "service": {
                "code": fc_payload.get("code", "FC"),
                "name": fc_payload.get("name", "FarmCalendar"),
            },
            "tenant": {
                "id": str(request.user.tenant_id) if getattr(request.user, "tenant_id", None) else None,
                "code": getattr(getattr(request.user, "tenant", None), "code", None),
                "name": getattr(getattr(request.user, "tenant", None), "name", None),
            },
            "roles": fc_payload.get("roles", []),
            "actions": fc_payload.get("actions", []),
            "assignments": fc_payload.get("assignments", []),
            "unrestricted": bool(fc_payload.get("unrestricted", False)),
            "scopes": {
                "farm": farm_ids,
                "parcel": parcel_ids,
            },
            "summary": {
                "farm_count": len(farm_ids),
                "parcel_count": len(parcel_ids),
            },
        }, status=status.HTTP_200_OK)


class FarmCalendarCatalogAPIView(APIView):
    """GET /api/farmcalendar-catalog/ Returns cached Farm and FarmParcel data synced from FC."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        """Lists the active cached farms and parcels.

        An account with a tenant sees only that tenant's, unless it is a platform admin.
        """
        tenant_filter = {}
        if not getattr(request.user, "is_superuser", False) and getattr(request.user, "tenant_id", None):
            tenant_filter["tenant_id"] = request.user.tenant_id

        farms_qs = FarmCalendarResourceCache.objects.filter(
            status=1, resource_type="farm", **tenant_filter
        ).order_by("name", "resource_id")
        parcels_qs = FarmCalendarResourceCache.objects.filter(
            status=1, resource_type="parcel", **tenant_filter
        ).order_by("name", "resource_id")

        farms = [{
            "id": str(row.resource_id),
            "name": row.name or "",
            "payload": row.payload,
            "synced_at": row.synced_at.isoformat() if row.synced_at else None,
        } for row in farms_qs]

        parcels = [{
            "id": str(row.resource_id),
            "name": row.name or "",
            "farm_id": str(row.farm_id) if row.farm_id else None,
            "payload": row.payload,
            "synced_at": row.synced_at.isoformat() if row.synced_at else None,
        } for row in parcels_qs]

        return Response({
            "summary": {
                "farm_count": len(farms),
                "parcel_count": len(parcels),
            },
            "farms": farms,
            "parcels": parcels,
        }, status=status.HTTP_200_OK)
