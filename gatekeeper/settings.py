# gatekeeper/settings.py
"""Django settings for GateKeeper, read from environment variables (and a .env file, if present)."""

import dj_database_url
import json
import os
import re

from datetime import timedelta
from dotenv import load_dotenv
from pathlib import Path
from urllib.parse import urlparse

from django.contrib.messages import constants as messages
from django.utils.csp import CSP

from .env_helpers import get_env_var

load_dotenv()


def _env_flag(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = get_env_var('DJANGO_SECRET_KEY')

JWT_SIGNING_KEY = get_env_var('JWT_SIGNING_KEY')
JWT_ALG = os.environ.get('JWT_ALG', "HS256")
JWT_ACCESS_TOKEN_MINUTES = int(os.getenv("JWT_ACCESS_TOKEN_MINUTES", "60"))
JWT_REFRESH_TOKEN_DAYS = int(os.getenv("JWT_REFRESH_TOKEN_DAYS", "30"))
LOGIN_THROTTLE_ATTEMPTS = int(os.getenv("LOGIN_THROTTLE_ATTEMPTS", "5"))
LOGIN_THROTTLE_WINDOW_SECONDS = int(os.getenv("LOGIN_THROTTLE_WINDOW_SECONDS", "600"))
# Failed sign-ins are counted per username and address (LOGIN_THROTTLE_ATTEMPTS, the normal
# lockout), per username from any address, and per address over all usernames (password
# spraying). The wider limits are higher so one person cannot easily lock out another.
LOGIN_THROTTLE_IDENTIFIER_ATTEMPTS = int(os.getenv("LOGIN_THROTTLE_IDENTIFIER_ATTEMPTS", "20"))
LOGIN_THROTTLE_IP_ATTEMPTS = int(os.getenv("LOGIN_THROTTLE_IP_ATTEMPTS", "50"))
# Sign-in names whose password is published, e.g. a demo account shown on a public sign-in page:
# usernames or e-mail addresses, separated by commas. Failures with such a name are counted only per
# client address, not per name or account, so a flood of wrong passwords cannot lock the account out
# for everyone it was given to. Guessing a published password gains nothing, so there the lockout
# could only serve to deny the account. A name here is exempt only while it belongs to an account
# that exists and is read-only and is neither a platform admin, a staff user nor a tenant admin;
# every other name is counted as usual. See aegis/throttles.py.
GATEKEEPER_DEMO_SIGN_IN_NAMES = tuple(
    value.strip()
    for value in os.getenv("GATEKEEPER_DEMO_SIGN_IN_NAMES", "").split(",")
    if value.strip()
)
# The account a passwordless demo sign-in (POST /api/demo-login/) signs in as: its username or e-mail.
# Unset, the endpoint answers 404 and nothing can use it, which is how every installation without a
# public demo runs. A public demo whose password is printed on its sign-in page can be read by anyone,
# so this gives a demo visitor a session without there being a password at all. The account must exist,
# be active, be read-only, and be neither a platform admin, a staff user nor a tenant admin; otherwise
# the endpoint refuses and writes why in the log, so a wrong name here cannot hand out an account that
# may change data. See aegis/views/api/auth_views.py.
GATEKEEPER_DEMO_ACCOUNT = os.getenv("GATEKEEPER_DEMO_ACCOUNT", "").strip()
# reCAPTCHA v3 on the API sign-in: the secret key that goes with the site key the User Dashboard
# shows (VITE_RECAPTCHA_SITE_KEY). Unset, nothing is checked and sign-in is as it was, which is how
# every installation that does not want Google in its sign-in page runs. The dashboard's key alone
# would stop nobody: a bot posts to /api/login/ and never opens the page.
GATEKEEPER_RECAPTCHA_SECRET = os.getenv("GATEKEEPER_RECAPTCHA_SECRET", "").strip()
# Google scores each visitor from 0.0 (a bot) to 1.0 (a person); below this the sign-in is refused
# without the password being looked at. 0.5 is Google's own suggestion.
GATEKEEPER_RECAPTCHA_MIN_SCORE = float(os.getenv("GATEKEEPER_RECAPTCHA_MIN_SCORE", "0.5"))
# Demo sign-ins per client address, refused ones included. Low on purpose: a visitor clicks once or
# twice, while a bot would otherwise take sessions without end.
GATEKEEPER_DEMO_LOGIN_RATE = os.getenv("GATEKEEPER_DEMO_LOGIN_RATE", "20/hour")
# How long a demo session can be renewed for, in days (the access token keeps JWT_ACCESS_TOKEN_MINUTES).
# Short, because every demo sign-in leaves a refresh token behind and nobody looking around needs a month.
GATEKEEPER_DEMO_REFRESH_DAYS = max(1, int(os.getenv("GATEKEEPER_DEMO_REFRESH_DAYS", "1")))
# How many reverse proxies in front of GateKeeper add to X-Forwarded-For (1 for Traefik alone).
# The client address is read that many entries from the right; entries further left are written
# by the client and never trusted. 0 uses the socket address. Also used by DRF's throttles.
GATEKEEPER_TRUSTED_PROXY_COUNT = max(0, int(os.getenv("GATEKEEPER_TRUSTED_PROXY_COUNT", "1")))
# Refresh-token rotation: each refresh returns a new refresh token and blacklists the old one.
# Turn on only where the dashboard version that keeps rotated refresh tokens is deployed;
# older dashboards ignore the new token and would be signed out after their first refresh.
JWT_ROTATE_REFRESH_TOKENS = _env_flag("JWT_ROTATE_REFRESH_TOKENS")
# Largest request body GateKeeper accepts (and so forwards to a service), in megabytes.
# Larger uploads get a JSON 413 answer. The User Dashboard checks the same limit (MAX_UPLOAD_MB).
GATEKEEPER_MAX_UPLOAD_MB = float(os.getenv("GATEKEEPER_MAX_UPLOAD_MB", "10"))
DATA_UPLOAD_MAX_MEMORY_SIZE = int(GATEKEEPER_MAX_UPLOAD_MB * 1024 * 1024)
# How long the proxy waits for a service, in seconds: to connect, and between two pieces of its
# answer (not for the whole answer, so long downloads still finish). The services run next to
# GateKeeper, so one that can't accept a connection within a few seconds is down.
GATEKEEPER_UPSTREAM_CONNECT_TIMEOUT = max(1.0, float(os.getenv("GATEKEEPER_UPSTREAM_CONNECT_TIMEOUT", "5")))
GATEKEEPER_UPSTREAM_READ_TIMEOUT = max(1.0, float(os.getenv("GATEKEEPER_UPSTREAM_READ_TIMEOUT", "120")))
# Registered service name (as in /api/proxy/<name>/...) -> service code in the entitlement
# table (ServiceMaster). The proxy checks each request's action (view/add/edit/delete) against
# the user's entitlement for that code. Services not listed here, or whose code is not in the
# entitlement table, are not checked this way. FarmCalendar has its own, scope-aware check.
GATEKEEPER_SERVICE_CODE_MAP = {
    "weather_data": "WD",
    "irrigation": "IRM",
    "pdm": "PDM",
    "reporting": "RP",
}
if os.getenv("GATEKEEPER_SERVICE_CODE_MAP"):
    GATEKEEPER_SERVICE_CODE_MAP = json.loads(os.environ["GATEKEEPER_SERVICE_CODE_MAP"])
# New account registrations allowed per client address. Every attempt counts, refused ones too.
GATEKEEPER_REGISTRATION_RATE = os.getenv("GATEKEEPER_REGISTRATION_RATE", "10/hour")
# Request rates for signing in and renewing a session, as "<number>/<second|minute|hour|day>".
# Each has its own count instead of the shared anonymous rate (100/hour per address), under which
# session renewals used up sign-ins and people behind one address (an event, an office) locked
# each other out. See aegis/throttles.py.
# - Sign-in requests (api/login/) per client address. Wrong passwords are also limited by the
#   lockout above (LOGIN_THROTTLE_*), so this only has to stop floods.
GATEKEEPER_LOGIN_RATE = os.getenv("GATEKEEPER_LOGIN_RATE", "60/minute")
# - Session renewals (api/token/refresh/) per account, read from the refresh token, wherever they
#   come from. The dashboard renews about once per access-token lifetime (JWT_ACCESS_TOKEN_MINUTES),
#   once for all its tabs; the rate leaves room for several devices or people on a shared account.
GATEKEEPER_TOKEN_REFRESH_RATE = os.getenv("GATEKEEPER_TOKEN_REFRESH_RATE", "120/hour")
# - Session renewals whose refresh token is not genuine (malformed, expired, signed with another
#   key), per client address. Those people have to sign in again anyway.
GATEKEEPER_INVALID_TOKEN_REFRESH_RATE = os.getenv("GATEKEEPER_INVALID_TOKEN_REFRESH_RATE", "300/hour")
# - Requests per signed-in account, over all services and the proxy. Every person on a shared
#   account (reviewers, an event) counts towards the same total, so raise it where one is handed out.
GATEKEEPER_USER_RATE = os.getenv("GATEKEEPER_USER_RATE", "10000/day")
# Requests of the demo account (GATEKEEPER_DEMO_SIGN_IN_NAMES) per client address instead of per
# account, because everyone given that account shares one budget otherwise. Empty: counted per
# account like any other account, which is DRF's own behaviour.
GATEKEEPER_DEMO_USER_RATE = os.getenv("GATEKEEPER_DEMO_USER_RATE", "")
GATEKEEPER_ALLOWED_UPSTREAMS = tuple(
    value.strip()
    for value in os.getenv("GK_ALLOWED_UPSTREAMS", "").split(",")
    if value.strip()
)
GATEKEEPER_ALLOW_PRIVATE_UPSTREAMS = _env_flag("GK_ALLOW_PRIVATE_UPSTREAMS")
GATEKEEPER_ALLOW_HTTP_UPSTREAMS = _env_flag("GK_ALLOW_HTTP_UPSTREAMS")
# On unless switched off. Off where accounts are handed out rather than made by people themselves:
# the register page and api/register/ then refuse, and the sign-in page has no "Register" link.
GATEKEEPER_ALLOW_REGISTRATION = _env_flag("GK_ALLOW_REGISTRATION", default=True)
# A short message from the person running the installation (maintenance, say), shown to everyone signed in.
GATEKEEPER_OPERATOR_MESSAGE = os.getenv("GK_OPERATOR_MESSAGE", "").strip()
# Where people use OpenAgri (the User Dashboard), linked from GateKeeper's error page ("Go to OpenAgri").
# Without it that page has only "Try again". The "page not found" page has no links.
GATEKEEPER_DASHBOARD_URL = os.getenv("GK_DASHBOARD_URL", "").strip()
# The account the OpenAgri services sign in with (SERVICE_ACCOUNT_USERNAME, as for initial_setup). Only it may read
# the keys saved under the dashboard's Settings, Installation (api/installation-settings/service-keys/), e.g. the
# weather service's OpenWeatherMap key.
GATEKEEPER_SERVICE_ACCOUNT = os.getenv("SERVICE_ACCOUNT_USERNAME", "").strip() or "openagri_services"
# The commit this GateKeeper image was built from (set at build time), for the dashboard's version check.
OPENAGRI_COMMIT = os.getenv("OPENAGRI_COMMIT", "").strip()
# Whether the GateKeeper asks GitHub (at most every 6 hours, without credentials) for the latest builds, so platform
# admins see when a newer version is available. Off: versions are still shown, nothing is compared.
GATEKEEPER_UPDATE_CHECK = _env_flag("GK_CHECK_FOR_UPDATES", default=True)
# The GitHub organisation whose images this installation runs (the installer and the Bootstrap files use openagri-eu).
GATEKEEPER_UPDATE_SOURCE = os.getenv("GK_UPDATE_SOURCE", "").strip() or "openagri-eu"
# Off unless switched on (for an event, say): new accounts start without a farm.
GATEKEEPER_PROVISION_SAMPLE_FARM_ON_REGISTRATION = _env_flag(
    "GK_PROVISION_SAMPLE_FARM_ON_REGISTRATION",
)
GATEKEEPER_FARM_PROVISION_TIMEOUT_SECONDS = max(
    1,
    int(os.getenv("GK_FARM_PROVISION_TIMEOUT_SECONDS", "10")),
)
# Proxy routes a read-only user may still POST to, as
# "<registered service name>:<registered endpoint>". They only calculate or
# generate reports and do not change stored data. Every other POST, PUT, PATCH
# and DELETE through the proxy is refused for read-only users.
_DEFAULT_READ_ONLY_POST_ALLOWLIST = (
    "pdm:api/v1/fuzzy-risk/calculate/",
    "pdm:api/v1/fuzzy-risk/forecast/",
    "pdm:api/v1/fuzzy-risk/fc/forecast/",
    # The same risk for a past period, from recorded weather; stores nothing.
    "pdm:api/v1/fuzzy-risk/fc/historical/",
    "weather_data:api/v1/history/hourly/",
    "weather_data:api/v1/history/daily/",
    "reporting:api/v1/openagri-report/irrigation-report/",
    "reporting:api/v1/openagri-report/compost-report/",
    "reporting:api/v1/openagri-report/animal-report/",
    "reporting:api/v1/openagri-report/fertilization-report/",
    "reporting:api/v1/openagri-report/pesticides-report/",
    "reporting:api/v1/openagri-report/standalone-observation-report/",
    "reporting:api/v1/openagri-report/field-notebook/",
)
GATEKEEPER_READ_ONLY_POST_ALLOWLIST = tuple(
    value.strip()
    for value in os.getenv(
        "GK_READ_ONLY_POST_ALLOWLIST", ",".join(_DEFAULT_READ_ONLY_POST_ALLOWLIST)
    ).split(",")
    if value.strip()
)

# geting from env var from now, but in the future this infos should
# come with the service registration post request
AVAILABLE_SERVICES = {
    'FarmCalendar':
    {
        'api': os.getenv('FARM_CALENDAR_API', 'http://127.0.0.1:8002/api/'),
        'post_auth': os.getenv('FARM_CALENDAR_POST_AUTH', 'http://127.0.0.1:8002/post_auth/')
    },
    'IrrigationManagement':
    {
        'api': os.getenv('IRM_API', 'http://127.0.0.1:5173/api/'),
        'post_auth': os.getenv('IRM_POST_AUTH', 'http://127.0.0.1:5173/post_auth/')
    }
}

INTERNAL_GK_URL = os.getenv('INTERNAL_GK_URL', 'http://gatekeeper:8001/')

# Default DEBUG to False
DEBUG = _env_flag('DJANGO_DEBUG')

ALLOWED_HOSTS = ['localhost', '127.0.0.1', '[::1]']
# Extra host names, comma-separated; read once here and used for the CSRF origins below too.
_extra_hosts = [host.strip() for host in os.environ.get('EXTRA_ALLOWED_HOSTS', '').split(',') if host.strip()]
ALLOWED_HOSTS.extend(_extra_hosts)

ALLOWED_HOSTS = list(dict.fromkeys(ALLOWED_HOSTS))

def generate_csrf_trusted_origins(base_domains):
    """
    CSRF trusted origins for the given domains: local hosts over http and https, and over http on ports
    8001-8006; other domains over https, with their subdomains. Duplicates are dropped.
    """
    origins = []
    dev_ports = ["8001", "8002", "8003", "8004", "8005", "8006"]
    for base in base_domains:
        base = base.strip()
        if not base:
            continue

        # Normalise '.example.com' -> 'example.com'
        if base.startswith('.'):
            base = base[1:]

        if base in ("localhost", "127.0.0.1", "[::1]"):
            # Local dev: accept http/https and common ports
            origins.append(f"http://{base}")
            origins.append(f"https://{base}")
            origins.extend(f"http://{base}:{port}" for port in dev_ports)
        else:
            # Public base: allow exact and wildcard subdomains
            origins.append(f"https://{base}")
            origins.append(f"https://*.{base}")

    # De-duplicate while keeping order
    seen = set()
    deduped = []
    for o in origins:
        if o not in seen:
            seen.add(o)
            deduped.append(o)
    return deduped


BASE_DOMAINS = ["localhost", "127.0.0.1", "[::1]"]
for h in _extra_hosts:
    if h.startswith("."):
        BASE_DOMAINS.append(h.lstrip("."))  # ".example.com" -> "example.com"
    elif h.count(".") == 1 and not h.startswith("."):
        BASE_DOMAINS.append(h)  # treat bare base as a base

BASE_DOMAINS = list(dict.fromkeys(BASE_DOMAINS))

# CSRF: build once, from BASE_DOMAINS (includes wildcard for subdomains)
CSRF_TRUSTED_ORIGINS = generate_csrf_trusted_origins(BASE_DOMAINS)

# Behind Traefik at proxy: trust forwarded scheme/host for CSRF/redirects
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True

# Secure cookies
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_SECURE = not DEBUG
# GateKeeper's own web sessions (its admin pages) end after this many hours. The User Dashboard and the services use
# tokens, not these sessions.
SESSION_COOKIE_AGE = int(os.getenv("GK_SESSION_HOURS", "8")) * 3600

# Content-Security-Policy for GateKeeper's own pages (sign-in, admin, error pages): scripts only from GateKeeper
# itself, so script injected into a page can't run; no framing by other sites. Styles may be inline (the admin and the
# error pages use them). Sign-in forms may hand on to the services' configured post_auth addresses.
_POST_AUTH_ORIGINS = sorted({
    f"{address.scheme}://{address.netloc}"
    for address in (urlparse(service.get("post_auth", "")) for service in AVAILABLE_SERVICES.values())
    if address.scheme in ("http", "https") and address.netloc
})
SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF],
    "style-src": [CSP.SELF, CSP.UNSAFE_INLINE],
    "img-src": [CSP.SELF, "data:"],
    "font-src": [CSP.SELF, "data:"],
    "connect-src": [CSP.SELF],
    "object-src": [CSP.NONE],
    "base-uri": [CSP.SELF],
    "frame-ancestors": [CSP.NONE],
    "form-action": [CSP.SELF, *_POST_AUTH_ORIGINS],
}

# Scope CORS to API paths
CORS_URLS_REGEX = r"^/api/.*$"

# CORS: allow base domain and any subdomain for each BASE_DOMAIN; plus localhost
CORS_ALLOWED_ORIGIN_REGEXES = []
for base in BASE_DOMAINS:
    d = base.lstrip(".").strip()
    if not d:
        continue

    if d in ("localhost", "127.0.0.1", "[::1]"):
        # Local dev, http/https with optional port
        CORS_ALLOWED_ORIGIN_REGEXES.extend([
            r"^http://localhost(?::\d+)?$",
            r"^http://127\.0\.0\.1(?::\d+)?$",
            r"^https://localhost(?::\d+)?$",
            r"^https://127\.0\.0\.1(?::\d+)?$",
        ])
    else:
        # Allow base and any depth of subdomains over https
        CORS_ALLOWED_ORIGIN_REGEXES.append(
            rf"^https://([a-z0-9-]+\.)*{re.escape(d)}$"
        )

# De-duplicate (preserve order)
CORS_ALLOWED_ORIGIN_REGEXES = list(dict.fromkeys(CORS_ALLOWED_ORIGIN_REGEXES))

# The dashboard sends bearer tokens, not cookies, so it does not need credentialed CORS.
# Kept on by default for other clients; set GATEKEEPER_CORS_ALLOW_CREDENTIALS=false if none need it.
CORS_ALLOW_CREDENTIALS = _env_flag("GATEKEEPER_CORS_ALLOW_CREDENTIALS", True)

CORS_ALLOW_HEADERS = ["authorization", "content-type", "x-csrftoken"]
CORS_ALLOW_METHODS = ["GET", "POST", "OPTIONS", "PUT", "PATCH", "DELETE"]

APPEND_SLASH = True

# Application definition
DEFAULT_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
]

LOCAL_APPS = [
    "aegis.apps.AegisConfig",
]

THIRD_PARTY_APPS = [
    "crispy_forms",
    "crispy_bootstrap4",
    'django.contrib.sites',
    'rest_framework',
    'drf_yasg',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders'
]

INSTALLED_APPS = DEFAULT_APPS + LOCAL_APPS + THIRD_PARTY_APPS

AUTHENTICATION_BACKENDS = (
    'aegis.auth_backends.EmailOrUsernameModelBackend',
)


SITE_ID = 1

CRISPY_ALLOWED_TEMPLATE_PACKS = "bootstrap4"
CRISPY_TEMPLATE_PACK = "bootstrap4"

LOGIN_URL = "login/"
LOGIN_REDIRECT_URL = '/'  # Redirect to the home page after login
LOGOUT_REDIRECT_URL = 'login'  # Redirect to the login page after logging out


MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.csp.ContentSecurityPolicyMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    "whitenoise.middleware.WhiteNoiseMiddleware",
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'gatekeeper.custom_middleware.ForceAppendSlashMiddleware.ForceAppendSlashMiddleware',
]

ROOT_URLCONF = 'gatekeeper.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        "DIRS": [os.path.join(BASE_DIR, "templates")],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
            # Keep template debugging aligned with Django's global debug mode.
            "debug": DEBUG,
        },
    },
]

WSGI_APPLICATION = 'gatekeeper.wsgi.application'


# Database
# https://docs.djangoproject.com/en/4.2/ref/settings/#databases
DATABASES = {
    'default': dj_database_url.config(
        default=(
            f'mysql://{os.getenv("DB_USER")}:{os.getenv("DB_PASS")}@'
            f'{os.getenv("DB_HOST")}:{os.getenv("DB_PORT")}/{os.getenv("DB_NAME")}'
        )
    )
}


# Password validation
# https://docs.djangoproject.com/en/4.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# MESSAGE_TAGS setting maps Django's built-in message levels to CSS classes used by the front-end framework
# (e.g., Bootstrap).
# This allows messages from Django's messaging framework to be styled appropriately in the web interface.
MESSAGE_TAGS = {
    messages.DEBUG: "alert-info",
    messages.INFO: "alert-info",
    messages.SUCCESS: "alert-success",
    messages.WARNING: "alert-warning",
    messages.ERROR: "alert-danger",
}


# Internationalization
# https://docs.djangoproject.com/en/4.2/topics/i18n/

LANGUAGE_CODE = 'en-gb'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True

# STATIC_URL is the URL to use when referring to static files (like CSS, JavaScript, and images) in templates.
STATIC_URL = "/assets/"

# This setting defines the list of directories where Django will look for additional static files, in addition to
# each app's static folder.
STATICFILES_DIRS = [os.path.join(BASE_DIR, "static")]

# STATIC_ROOT is the directory where these static files will be collected when you run collectstatic.
STATIC_ROOT = Path(os.getenv("DJANGO_STATIC_ROOT") or BASE_DIR / "assets")

# Keep uploaded media on an explicit URL prefix. In particular, never allow
# Django's development media helper to create a catch-all route at "/".
MEDIA_URL = "/media/"
MEDIA_ROOT = Path(os.getenv("DJANGO_MEDIA_ROOT") or BASE_DIR / "media")

# STATICFILES_STORAGE was removed in modern Django versions. Configure the
# WhiteNoise backend through STORAGES so static files are compressed and
# served by the application when DEBUG is disabled.
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedStaticFilesStorage",
    },
}

AUTH_EXEMPT_PATHS = ["/assets/"]

# Default primary key field type
# https://docs.djangoproject.com/en/4.2/ref/settings/#default-auto-field
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Custom user model replacing the default Django user model.
AUTH_USER_MODEL = 'aegis.DefaultAuthUserExtend'

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=JWT_ACCESS_TOKEN_MINUTES),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=JWT_REFRESH_TOKEN_DAYS),
    'ROTATE_REFRESH_TOKENS': JWT_ROTATE_REFRESH_TOKENS,
    'BLACKLIST_AFTER_ROTATION': JWT_ROTATE_REFRESH_TOKENS,
    'UPDATE_LAST_LOGIN': True,

    'ALGORITHM': JWT_ALG,
    'SIGNING_KEY': JWT_SIGNING_KEY,
    'VERIFYING_KEY': None,
    'AUDIENCE': None,
    'ISSUER': None,
    'JWK_URL': None,
    'LEEWAY': 0,

    'AUTH_HEADER_TYPES': ('Bearer',),
    'AUTH_HEADER_NAME': 'HTTP_AUTHORIZATION',
    'USER_ID_FIELD': 'uuid',
    'USER_ID_CLAIM': 'user_id',
    'USER_AUTHENTICATION_RULE': 'rest_framework_simplejwt.authentication.default_user_authentication_rule',
}

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'aegis.authentication.JWTAuthenticationWithDenylist',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_THROTTLE_CLASSES': [
        'aegis.throttles.UserOrDemoRateThrottle',
        'rest_framework.throttling.AnonRateThrottle'
    ],
    'DEFAULT_THROTTLE_RATES': {
        'user': GATEKEEPER_USER_RATE,
        'demo_user': GATEKEEPER_DEMO_USER_RATE or None,
        'anon': '100/hour',
        'register': GATEKEEPER_REGISTRATION_RATE,
        'login': GATEKEEPER_LOGIN_RATE,
        'demo_login': GATEKEEPER_DEMO_LOGIN_RATE,
        'token_refresh': GATEKEEPER_TOKEN_REFRESH_RATE,
        'token_refresh_invalid': GATEKEEPER_INVALID_TOKEN_REFRESH_RATE,
    },
    # Read the client address the same way as the sign-in lockout (see GATEKEEPER_TRUSTED_PROXY_COUNT).
    'NUM_PROXIES': GATEKEEPER_TRUSTED_PROXY_COUNT,
}

# 'default' stays in memory: DRF's request throttles use it on every call. Sign-in lockout
# counts use 'security', a database table, so they survive restarts and are shared by every
# GateKeeper process and replica. The table is created by `manage.py createcachetable`.
CACHES = {
    'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'},
    'security': {
        'BACKEND': 'django.core.cache.backends.db.DatabaseCache',
        'LOCATION': 'gatekeeper_security_cache',
    },
}

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'level': 'DEBUG',
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'django.server': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'django.db.backends': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'aegis': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}

GATEKEEPER_URL = os.getenv('GATEKEEPER_URL')
