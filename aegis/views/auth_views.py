# views/auth_views.py
"""Sign-in and registration web pages, and the whoami API view."""

import logging

import requests

from django.contrib import messages
from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import HttpResponseRedirect
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic.edit import FormView

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from urllib.parse import urlencode, urlparse, urlunparse, parse_qs

from aegis.forms import UserLoginForm, UserRegistrationForm
from aegis.services.auth_services import REGISTRATION_CLOSED_MESSAGE, register_user
from aegis.throttles import check_login_allowed, clear_login_failures, register_login_failure

LOG = logging.getLogger(__name__)


def token_destination(next_value):
    """Where a sign-in may hand on the tokens: only a configured service's post_auth page.

    ``next`` is a service's name (FarmCalendar, IrrigationManagement) or exactly its configured post_auth address.
    Anything else gets no tokens, so a crafted sign-in link can't send them to another website.
    """
    services = getattr(settings, "AVAILABLE_SERVICES", {}) or {}
    if next_value in services:
        return services[next_value].get("post_auth") or None
    configured = {service.get("post_auth") for service in services.values() if service.get("post_auth")}
    return next_value if next_value in configured else None


@method_decorator(never_cache, name='dispatch')
class LoginView(FormView):
    """Sign-in page at /login/: signs in through GateKeeper's /api/login/ and hands the tokens on."""
    template_name = "auth/login.html"
    form_class = UserLoginForm
    success_url = reverse_lazy('home')

    def get_context_data(self, **kwargs):
        """Adds ``next`` and whether registration is open to the template context."""
        context = super().get_context_data(**kwargs)
        context["next"] = self.request.GET.get("next", "") or self.request.POST.get("next", "")
        context["registration_allowed"] = settings.GATEKEEPER_ALLOW_REGISTRATION
        return context

    def get(self, request, *args, **kwargs):
        """Shows an empty sign-in form."""
        form = self.form_class()
        context = self.get_context_data(form=form)
        return self.render_to_response(context)

    def post(self, request, *args, **kwargs):
        """Signs in and redirects to ``next`` with access_token and refresh_token added to its query string.

        ``next`` must name a configured service (see token_destination); without one, or with any other address, it
        only redirects to the home page and hands no tokens on. Failures and lockouts show the form with an error.
        """
        next_url = request.POST.get("next") or request.GET.get("next", "")
        destination = token_destination(next_url) if next_url else None

        if not destination:
            if next_url:
                LOG.warning("Sign-in form: ignored a next address that is not a configured service")
            return HttpResponseRedirect(self.success_url)

        form = self.form_class(request.POST)

        if form.is_valid():
            username = form.cleaned_data["username"]
            password = form.cleaned_data["password"]

            allowed, retry_after = check_login_allowed(request, identifier=username)
            if not allowed:
                form.add_error(None, f"Too many login attempts. Try again in {retry_after} seconds.")
                return self.render_to_response(self.get_context_data(form=form))

            login_url = f"{settings.INTERNAL_GK_URL}api/login/"

            try:
                response = requests.post(
                    login_url,
                    data={"username": username, "password": password},
                    timeout=(settings.GATEKEEPER_UPSTREAM_CONNECT_TIMEOUT, settings.GATEKEEPER_UPSTREAM_READ_TIMEOUT),
                )
            except requests.RequestException:
                LOG.exception("Sign-in form: could not reach the GateKeeper API at %s", login_url)
                form.add_error(None, "Sign-in is not available right now. Please try again in a moment.")
                return self.render_to_response(self.get_context_data(form=form))

            if response.status_code == status.HTTP_200_OK:
                data = response.json()
                access_token = data["access"]
                refresh_token = data["refresh"]
                clear_login_failures(request, identifier=username)

                # The service's post_auth address, with the tokens added to its query string
                url_parts = list(urlparse(destination))
                query = parse_qs(url_parts[4])  # Parse the existing query string

                query["access_token"] = access_token
                query["refresh_token"] = refresh_token
                url_parts[4] = urlencode(query, doseq=True)

                # Final redirect URL with tokens
                redirect_url = urlunparse(url_parts)

                return HttpResponseRedirect(redirect_url)

            else:
                if response.status_code in {status.HTTP_400_BAD_REQUEST, status.HTTP_401_UNAUTHORIZED, status.HTTP_429_TOO_MANY_REQUESTS}:
                    register_login_failure(request, identifier=username)
                form.add_error(None, "Invalid credentials")

        return self.render_to_response(self.get_context_data(form=form))


@method_decorator(never_cache, name='dispatch')
class RegisterView(FormView):
    """Registration page at /register/: creates an account with its own temporary tenant (SIP)."""
    template_name = "auth/register.html"
    form_class = UserRegistrationForm
    success_url = reverse_lazy("login")

    def dispatch(self, request, *args, **kwargs):
        """Redirects to the sign-in page with a notice when GATEKEEPER_ALLOW_REGISTRATION is off."""
        # Where accounts are handed out, the page sends people back to sign in.
        if not settings.GATEKEEPER_ALLOW_REGISTRATION:
            messages.info(request, REGISTRATION_CLOSED_MESSAGE)
            return HttpResponseRedirect(reverse_lazy("login"))
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        """Adds ``next`` to the template context."""
        context = super().get_context_data(**kwargs)
        context["next"] = self.request.GET.get("next", "") or self.request.POST.get("next", "")
        return context

    def form_valid(self, form):
        """Registers the account (see register_user) and redirects to the sign-in page, passing ``next`` on.

        Shows the form again if registration fails; warns if the sample farm could not be created.
        """
        try:
            registration = register_user(
                username=form.cleaned_data["username"],
                email=form.cleaned_data["email"],
                password=form.cleaned_data["password"],
                first_name=form.cleaned_data["first_name"],
                last_name=form.cleaned_data["last_name"],
            )
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
            return self.form_invalid(form)

        farm_provisioning = registration["farm_provisioning"]
        if not farm_provisioning.get("success") and not farm_provisioning.get("skipped"):
            messages.warning(
                self.request,
                "Your account was created, but the sample farm could not be created automatically.",
            )

        messages.success(
            self.request,
            "Registration complete. Your private temporary SIP has been created. Please sign in.",
        )
        next_url = self.request.POST.get("next", "")
        if next_url:
            return HttpResponseRedirect(f"{self.success_url}?{urlencode({'next': next_url})}")
        return super().form_valid(form)


class WhoAmIView(APIView):
    """GET /api/whoami/: the caller's account as text (e-mail and first name); any signed-in account."""
    permission_classes = [IsAuthenticated]
    def get(self, request):
        """Returns ``{"user": <account as text>}``."""
        return Response({"user": str(request.user)}, status=200)
