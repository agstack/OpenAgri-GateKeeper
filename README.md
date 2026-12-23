# GateKeeper
🇪🇺
*"This service was created in the context of OpenAgri project (https://horizon-openagri.eu/). OpenAgri has received funding from the EU’s Horizon Europe research and innovation programme under Grant Agreement no. 101134083."*

GateKeeper (GK) is the central authentication, authorization, and service-proxy component for shared OpenAgri deployments.

It is responsible for:

- authenticating users and issuing JWT tokens
- returning the caller's tenant and service entitlements
- enforcing tenant- and scope-aware access for downstream services
- mirroring FarmCalendar farms and parcels into GK cache for RBAC assignment
- providing a Django admin for platform admins and tenant admins

## Services In Scope

GK is used in front of:

- Farm Calendar (`FC`)
- Irrigation Management (`IRM`)
- Weather Data (`WD`)
- Pest and Disease Management (`PDM`)
- Reporting (`RP`)

## Current Authorization Model

GK now uses a tenant-scoped RBAC model.

Core objects:

- `Tenant`
- `User Master`
- `Service`
- `Permission`
- `Service Role`
- `Role Grant`
- `FarmCalendar Resource Cache`

Access is modeled as:

- permissions belong to service roles
- service roles are tenant-scoped
- role grants assign a role to a user on a farm or parcel scope

Admin types:

- `platform_admin`
  - Django `is_superuser=True`
  - unrestricted across all tenants
- `tenant_admin`
  - `is_tenant_admin=True`
  - tenant-scoped admin access inside GK
- normal tenant user
  - tenant-bound, non-admin user
- read-only user
  - `is_read_only=True` (cannot be combined with tenant admin, staff or platform admin)
  - sees every FarmCalendar farm and parcel in their tenant, and every other service, with the `view` action only
  - the proxy refuses their `PUT`, `PATCH` and `DELETE` requests, and `POST` requests outside `GK_READ_ONLY_POST_ALLOWLIST`
  - intended for shared demo and evaluation accounts

## Main API Surface

GK exposes:

- `POST /api/login/`
- `POST /api/demo-login/` — a session on the public demo account without a password, for a sign-in page's "demo" button (answers `404` where `GATEKEEPER_DEMO_ACCOUNT` is unset, which is every installation without a public demo; body ignored)
- `POST /api/logout/`
- `POST /api/register/` (refused with `403` when `GK_ALLOW_REGISTRATION=false`)
- `POST /api/token/refresh/`
- `POST /api/validate_token/`
- `GET /api/me/` (also `installation.mapbox_token`: the Mapbox public token saved under the dashboard's Settings, Installation, or `null`)
- `GET|PATCH /api/installation-settings/` (platform admins only): whether an OpenWeatherMap API key and a Mapbox public token are saved and their last four characters, never the values; `PATCH` with `openweathermap_api_key` and/or `mapbox_token` saves them (`""` removes one). The OpenWeatherMap key is stored encrypted with a key derived from `DJANGO_SECRET_KEY` (if that changes, saved keys need saving again)
- `GET /api/installation-versions/?dashboard=<commit>` (platform admins only): which commit each part of this installation runs (the GateKeeper its own `OPENAGRI_COMMIT`, each registered service what it reports at its internal `<base URL>version`, the dashboard what it sends) and whether the latest successful image build on GitHub (`GK_UPDATE_SOURCE`) is newer with different files: `up_to_date`, `update_available` (with the number of commits) or `unknown` (with the reason). Read-only: updating stays on the server
- `GET /api/installation-settings/service-keys/` (the services' account only, see `SERVICE_ACCOUNT_USERNAME`): the saved OpenWeatherMap key, for the weather service; `""` when none is saved, and the weather service then uses its own setting
- `GET /api/whoami/`
- `GET /api/farmcalendar-scopes/`
- `GET /api/farmcalendar-catalog/`
- `POST /api/register_service/` (platform admins only)
- `GET /api/service_directory/` (platform admins only)
- `DELETE /api/delete_service/` (platform admins only; `base_url`, `service_name`, `endpoint` and optional `method` as query parameters)
- `GET|POST|PUT|PATCH|DELETE /api/proxy/<path>`
- `GET /healthz` (no trailing slash; `{"status": "ready"}` when the database answers, otherwise `500`)

See:

- [API.md](API.md)

## Management Commands

### Create one tenant admin

```bash
python manage.py create_tenant_admin sip06 sip06_admin sip06_admin@example.com 'replace-me'
```

### Bootstrap many tenant admins from CSV

```bash
python manage.py bootstrap_tenant_admins --csv /path/to/tenant_admins.csv
```

Dry run:

```bash
python manage.py bootstrap_tenant_admins --csv /path/to/tenant_admins.csv --dry-run
```

### Sync FarmCalendar catalog into GK cache

```bash
python manage.py sync_farmcalendar_catalog
```

Watch mode:

```bash
python manage.py sync_farmcalendar_catalog --watch --interval 30
```

## Important Environment Variables

Database and runtime:

- `DATABASE_URL` — used instead of the `DB_*` values below when set. Only the MySQL driver (`mysqlclient`) is installed, so use `mysql://USER:PASSWORD@HOST:PORT/NAME`
- `DB_USER`, `DB_PASS`, `DB_HOST`, `DB_PORT`, `DB_NAME` — MySQL connection, used when `DATABASE_URL` is not set
- `APP_HOST` / `APP_PORT` — address and port the waitress server listens on (default `0.0.0.0` / `8001`)
- `DJANGO_SECRET_KEY` — required; GK does not start without it
- `DJANGO_DEBUG` (default `false`)
- `DJANGO_STATIC_ROOT` (default `assets/` in the project folder)
- `DJANGO_MEDIA_ROOT` — where uploaded files are kept (default `media/` in the project folder)
- `EXTRA_ALLOWED_HOSTS` — comma-separated host names GK answers to besides `localhost`, `127.0.0.1` and `[::1]`. Entries written as a base domain (`.example.com` or `example.com`) also make `https://` origins of that domain and its subdomains trusted for CSRF and allowed for CORS on `/api/`

At every start `initial_setup` also makes sure the five services (FC, PDM, WD, IRM, RP), their four actions and the roles viewer, moderator and admin exist; platform admins' rights are derived from them.

Superuser bootstrap (`initial_setup` creates this superuser when no user with that username exists):

- `SUPERUSER_USERNAME`
- `SUPERUSER_EMAIL`
- `SUPERUSER_PASSWORD`

Optional second account for the services (`initial_setup` creates it when both are set and no user with that username exists; the other services then register their endpoints with it instead of a person's account):

- `SERVICE_ACCOUNT_USERNAME`
- `SERVICE_ACCOUNT_PASSWORD`
- `SERVICE_ACCOUNT_EMAIL` (optional; default `<username>@service.invalid`, since e-mail addresses are unique per account)

Version check (the dashboard's notice for platform admins that a newer version is available):

- `OPENAGRI_COMMIT` — the commit the image was built from; the image build sets it (build argument), there is nothing to configure
- `GK_CHECK_FOR_UPDATES` — `false` stops the GateKeeper from asking GitHub (at most every 6 hours, without credentials) for the latest builds; versions are still shown (default: on)
- `GK_UPDATE_SOURCE` — the GitHub organisation whose images this installation runs (default: `openagri-eu`, used by the installer and the Bootstrap files)

`SERVICE_ACCOUNT_USERNAME` (default `openagri_services`) is also the one account that may read the keys saved under the dashboard's Settings, Installation (`/api/installation-settings/service-keys/`). Set it to the account the weather service signs in with.

JWT:

- `JWT_SIGNING_KEY` — required; GK does not start without it
- `JWT_ALG` (default `HS256`)
- `JWT_ACCESS_TOKEN_MINUTES` (default 60)
- `JWT_REFRESH_TOKEN_DAYS` (default 30)
- `JWT_ROTATE_REFRESH_TOKENS` — `true` makes every refresh return a new refresh token and blacklist the old one (default `false`). Turn it on only where the User Dashboard version that keeps rotated refresh tokens is deployed; older dashboards ignore the new token and sign people out after their first refresh.

Sign-in lockout and client address:

- `LOGIN_THROTTLE_ATTEMPTS` — failed sign-ins allowed per username *and* client address before a lockout (default 5)
- `LOGIN_THROTTLE_IDENTIFIER_ATTEMPTS` — per username from any address (default 20), so one person cannot easily lock out another
- `LOGIN_THROTTLE_IP_ATTEMPTS` — per client address over all usernames (default 50), against trying one password on many accounts
- `LOGIN_THROTTLE_WINDOW_SECONDS` — counting window and lockout length (default 600)
- `GATEKEEPER_DEMO_SIGN_IN_NAMES` — sign-in names whose password is published, for instance a demo account shown on a public sign-in page, separated by commas (default: none). Failures with such a name are counted per client address only, not per name or account: nobody has to guess a password that is printed on the page, so counting them per name could only serve to lock the account out for everyone it was given to. A name is exempt only while it belongs to an account that exists and is read-only and is neither a platform admin, a staff user nor a tenant admin. List both the username and the e-mail of that account, so neither name can be locked out.
- `GATEKEEPER_TRUSTED_PROXY_COUNT` — reverse proxies in front of GK that append to `X-Forwarded-For` (default 1, e.g. Traefik alone; use 2 for Traefik plus nginx, 0 when GK is reached directly). The client address is read that many entries from the right; anything further left is written by the client and is not trusted. Also used by the request throttles. With 1 or more, the server is told to accept `X-Forwarded-For` and `X-Forwarded-Proto` from the proxy: waitress throws every `X-Forwarded-*` header away unless it is told whom to trust, and GateKeeper would then see the proxy's own address for everyone, making every limit counted per client address one shared count for the whole internet. With 0, no such header is believed and the address of whoever connected is used.
- `GATEKEEPER_TRUSTED_PROXY` — the address the proxy connects from (default `*`, any). `*` is right where GK publishes no port and only the proxy and the services beside it can reach it, which is how the Installer sets it up; name the proxy's address where GK can be reached from elsewhere, so nobody else can claim an address by sending the header themselves.

A username and the email of the same account share one budget: failures are also counted per account, with the same two limits as a username. When the account's budget is used up under its other name, the attempt is refused like a wrong password (the password is not checked) rather than with a `429`, so the lockout never shows that two names belong to one account, or that it exists.

Lockout counts are kept in a table of their own (`aegis_sign_in_failure`), each changed by one database update, so parallel failures are all counted, every GK process sees the same counts, and they survive restarts.

Requests and registration:

- `GATEKEEPER_MAX_UPLOAD_MB` — largest request body GK accepts and forwards (default 10). Larger requests get a JSON `413`. The User Dashboard checks the same limit before uploading (`MAX_UPLOAD_MB` in its `src/utils/formValidation.ts`); keep the two equal.
- `GATEKEEPER_UPSTREAM_CONNECT_TIMEOUT` / `GATEKEEPER_UPSTREAM_READ_TIMEOUT` — how long the proxy waits for a service, in seconds: to connect (default 5), and between two pieces of its answer (default 120; not for the whole answer, so long downloads still finish). A service that takes longer gets the browser a `504`. Raise the read timeout if a service legitimately stays silent longer, e.g. while generating a large report.
- `GATEKEEPER_SERVER_THREADS` — requests GK handles at the same time (default 16; waitress's own default is 4). GK mostly waits on the services it forwards to, so a handful of slow requests must not occupy every thread. Each thread may hold one database connection.
- `GATEKEEPER_CHANNEL_TIMEOUT_SECONDS` — a connection that sends or receives nothing for this long is closed (default 60).
- `GATEKEEPER_OUTPUT_BUFFER_MB` — how much of an answer may wait for a slow browser before the thread pauses for it (default 64). Above 1 MB waitress keeps it in a temporary file, not in memory, so large lists no longer tie up a thread while a phone downloads them.
- `GATEKEEPER_REGISTRATION_RATE` — new accounts per client address through `/api/register/` (default `10/hour`)
- `GATEKEEPER_LOGIN_RATE` — sign-in requests per client address through `/api/login/` (default `60/minute`). Counted apart from other requests, so session renewals cannot use up sign-ins; wrong passwords are limited by the lockout above.
- `GATEKEEPER_DEMO_ACCOUNT` — the account a passwordless demo sign-in (`POST /api/demo-login/`) hands out: its username or e-mail (default: none, and then the route answers `404`). For a public demo: a password printed on a sign-in page can be read by anyone who opens it, so with this there is none to print, and the page needs no credentials in its code. The account must exist, be active, be read-only, and be neither a platform admin, a staff user nor a tenant admin; otherwise the endpoint answers `503` and the log says why, so a wrong name here cannot hand out an account that may change data. With it set, the account's password can be made unusable, and `GATEKEEPER_DEMO_SIGN_IN_NAMES` is then no longer needed.
- `GATEKEEPER_DEMO_LOGIN_RATE` — demo sign-ins per client address (default `20/hour`), counting refused ones. One visitor clicks once or twice; this is what stops a bot taking sessions without end.
- `GATEKEEPER_RECAPTCHA_SECRET` — the reCAPTCHA **v3** secret key that goes with the site key the User Dashboard shows (`VITE_RECAPTCHA_SITE_KEY`); default: none, and nothing is checked. With it set, `/api/login/` sends each sign-in's token to Google before the password is looked at and refuses a `400` if Google does not vouch for it. Only for sign-ins that came through the reverse proxy: the services next to GateKeeper sign in at every start, over the internal network and without a browser, so they are never asked (they are recognised by the absence of `X-Forwarded-For`, which the proxy always adds; with `GATEKEEPER_TRUSTED_PROXY_COUNT` at 0 nobody is exempt this way). being refused this way is **not** counted towards the lockout, or it would be a cheap way to lock an account out. A token made for another page is refused (the action has to be `login`). If Google cannot be reached, the sign-in goes through: a page nobody can use is worse than one guarded by the lockout and the rates alone. The dashboard's key alone would stop nobody, since a bot posts here without opening the page.
- `GATEKEEPER_RECAPTCHA_MIN_SCORE` — the score Google must give (default `0.5`, its own suggestion; 0.0 is certainly a bot, 1.0 certainly a person). Only used when the secret is set.
- `GATEKEEPER_DEMO_REFRESH_DAYS` — how long a demo session can be renewed for (default 1 day, against the usual `JWT_REFRESH_TOKEN_DAYS`). Each sign-in leaves a refresh token behind, so a demo's are kept short; the access token keeps `JWT_ACCESS_TOKEN_MINUTES`.
- `GATEKEEPER_TOKEN_REFRESH_RATE` — session renewals through `/api/token/refresh/` per account, read from the refresh token (default `120/hour`), so people behind one address (an event, an office) don't use up each other's renewals
- `GATEKEEPER_INVALID_TOKEN_REFRESH_RATE` — renewals whose refresh token is not genuine (malformed, expired, signed with another key), per client address (default `300/hour`)
- `GATEKEEPER_USER_RATE` — requests per signed-in account over all services and the proxy (default `10000/day`). Everyone on a shared account (reviewers, an event) counts towards the same total, so raise it where one is handed out.
- `GATEKEEPER_DEMO_USER_RATE` — the same, but for the demo account (named in `GATEKEEPER_DEMO_ACCOUNT` or `GATEKEEPER_DEMO_SIGN_IN_NAMES`, and still read-only and no kind of administrator), counted **per client address** instead of per account (default empty: counted per account like any other). Set it where a demo account is published: everyone given it shares one account, so without this a single busy script uses up the allowance of every reviewer with it. The address is read the same way as the lockout's (`GATEKEEPER_TRUSTED_PROXY_COUNT`).
- `GK_OPERATOR_MESSAGE` — a short message from the operator (maintenance, say) that `/api/me` returns as `notice`; the User Dashboard shows it in its notices to everyone signed in (default: none)
- `GK_SESSION_HOURS` — how long a sign-in to GateKeeper's own pages (the admin) lasts (default `8`). The User Dashboard and the services use tokens and are not affected.
- `GK_DASHBOARD_URL` — the User Dashboard's address, e.g. `https://openagri.example.org/` (default: none). GateKeeper's error page ("Something went wrong") then offers a "Go to OpenAgri" button. The "page not found" page has no links. API calls (paths under `/api/`) get JSON instead: `{"detail": "Not found."}` or `{"detail": "Server error."}`.
- `GK_ALLOW_REGISTRATION` — whether people can create their own account (default `true`). Set it to `false` where accounts are handed out: GateKeeper's register page then sends people to sign in, `api/register/` answers 403, and the sign-in page has no Register link.
- `GATEKEEPER_SERVICE_CODE_MAP` — JSON object mapping registered service names to entitlement service codes, used by the proxy's per-service action check (default `{"weather_data": "WD", "irrigation": "IRM", "pdm": "PDM", "reporting": "RP"}`)
- `GATEKEEPER_CORS_ALLOW_CREDENTIALS` — credentialed CORS (default `true`). The User Dashboard uses bearer tokens and does not need it.

Proxy upstream policy:

- `GK_ALLOWED_UPSTREAMS` — comma-separated exact service origins, including ports and trailing slashes. `register_service` and the proxy refuse any base URL not listed here (empty: all are refused)
- `GK_ALLOW_PRIVATE_UPSTREAMS` — explicitly permit allowlisted private/Docker-network addresses (default `false`)
- `GK_ALLOW_HTTP_UPSTREAMS` — explicitly permit allowlisted plain-HTTP origins (default `false`)
- `GK_READ_ONLY_POST_ALLOWLIST` — comma-separated `<service name>:<registered endpoint>` routes that read-only users may still `POST` to (calculations and report generation). Defaults to the PDM fuzzy-risk calculations, weather history and reporting routes; see `gatekeeper/settings.py`

Temporary registration provisioning:

- `GK_PROVISION_SAMPLE_FARM_ON_REGISTRATION` — create one sample farm and parcel for each new temporary tenant. Off by default: new accounts start without a farm
- `GK_FARM_PROVISION_TIMEOUT_SECONDS` — connect/read timeout for each FarmCalendar request (default 10)

The sample data is selected from 100 synthetic profiles in
`aegis/data/temporary_farm_profiles.json`. Creation is best-effort: registration
is retained if FarmCalendar is temporarily unavailable.

FarmCalendar / proxy integration:

- `FARM_CALENDAR_API` — Farm Calendar's API, used by the catalog sync and farm provisioning (default `http://127.0.0.1:8002/api/`)
- `FARM_CALENDAR_POST_AUTH` — where Farm Calendar's pages take a signed-in person after the GateKeeper sign-in (default `http://127.0.0.1:8002/post_auth/`)
- `IRM_API`, `IRM_POST_AUTH` — the same two addresses for the Irrigation service's own pages, where it runs with them (defaults `http://127.0.0.1:5173/api/` and `http://127.0.0.1:5173/post_auth/`)
- `INTERNAL_GK_URL`

FC catalog sync credentials:

- `FC_SYNC_USERNAME`
- `FC_SYNC_PASSWORD`

Fallback sync credentials if dedicated sync credentials are not set:

- `GATEKEEPER_SUPERUSER_USERNAME`
- `GATEKEEPER_SUPERUSER_PASSWORD`
- `SUPERUSER_USERNAME`
- `SUPERUSER_PASSWORD`

## Running Locally

Copy `.env.sample` to `.env` (the compose file reads `.env`) and configure the required values first: the database, `DJANGO_SECRET_KEY`, `JWT_SIGNING_KEY` and the superuser variables.

Then run:

```bash
docker compose up -d
```

The compose file joins the external Docker network `openagri_oa_network`, which must exist first. The MySQL setup in `mysql_docker/` creates it (its `.env.sample` sets `COMPOSE_PROJECT_NAME=openagri`); otherwise run `docker network create openagri_oa_network`. That MySQL is reachable from the GK container as `mysql:3306` and from the host as `127.0.0.1:3312`.

On every start the container runs `python manage.py initial_setup` (migrations, the `security` cache table, `collectstatic`, superuser) and then serves GK with waitress (`run_waitress.py`).

Access:

- site login: `http://localhost:8001/login/`
- Django admin: `http://localhost:8001/admin/`

## Running Tests

```bash
python manage.py test aegis
```

Django creates a separate test database, so the database user needs the right to create one. Without it, run the tests on SQLite instead:

```bash
DATABASE_URL=sqlite:////tmp/gk_test.sqlite3 python manage.py test aegis
```

`DJANGO_SECRET_KEY` and `JWT_SIGNING_KEY` must be set; settings also read `.env` from the project folder.

GitHub runs `ruff check .`, checks that every model change has its migration (`makemigrations --check`) and runs these tests (on SQLite) on every push to `main` and on every pull request, see `.github/workflows/tests.yml`. The rules ruff checks are in `ruff.toml`; to check locally, install `ruff==0.15.6` and run `ruff check .`.

## Production Notes

GK is configured to serve static files with WhiteNoise when `DEBUG=False`.

Required deployment behavior:

1. set `DJANGO_DEBUG=False`
2. set `DJANGO_STATIC_ROOT` consistently
3. run `collectstatic` (the container's `initial_setup` does this on every start)
4. proxy traffic through Traefik or another reverse proxy
5. add the public host name(s) to `EXTRA_ALLOWED_HOSTS` and set `GATEKEEPER_TRUSTED_PROXY_COUNT` to match your proxies

If you use a persisted static volume, make sure stale collected assets do not prevent fresh `collectstatic` runs after image updates.

### What the proxy enforces

- Read-only accounts may only read (`GET`, `HEAD`, `OPTIONS`, plus the `POST` routes in `GK_READ_ONLY_POST_ALLOWLIST`).
- FarmCalendar requests are checked against the user's farm and parcel scopes and actions.
- Every other service in `GATEKEEPER_SERVICE_CODE_MAP` whose code exists in the entitlement table (ServiceMaster) is checked against the user's entitlement for that service, the same one `/api/me/` returns: `GET` needs `view`, `POST` `add` (or `view` for read-only `POST` routes), `PUT`/`PATCH` `edit`, `DELETE` `delete`. A service that is not in the map, or not in the entitlement table, is not checked this way.
- Error responses from a service that are not JSON (e.g. an HTML error page) are replaced by `{"detail": "..."}` with the same status, so service debug pages never reach clients.

A demo account shown to the public (e.g. on a sign-in page) must be marked read-only (`is_read_only`).

## Admin Behavior

Tenant admins use the same GK admin panel but only see tenant-local data.

Tenant admins can:

- create users inside their own tenant
- create tenant-local service roles
- create role grants for tenant users

Tenant admins cannot:

- create superusers
- see global platform configuration
- see or modify another tenant's data

## Further Documentation

- [API.md](API.md)
- [GK_DASHBOARD_AUTHZ_GUIDE.md](docs/GK_DASHBOARD_AUTHZ_GUIDE.md)
- [GK_PROXY_PENETRATION_TESTING.md](docs/GK_PROXY_PENETRATION_TESTING.md)
- [SECURITY.md](SECURITY.md): how to report a vulnerability
- [CONTRIBUTING.md](CONTRIBUTING.md): how to set up, check and propose a change

# License

This project is distributed under the Apache License 2.0. See the `LICENSE` file for details.
