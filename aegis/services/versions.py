"""Which version each part of this installation runs, and whether a newer one is available (read-only).

Each OpenAgri image carries the commit it was built from (OPENAGRI_COMMIT, set at build time). The GateKeeper knows
its own; the services report theirs at GET <base URL>version (asked here at their registered internal address);
the User Dashboard sends its own with the request. "Newer" means: the latest successful image build of the
component's repository on GitHub (GATEKEEPER_UPDATE_SOURCE, openagri-eu by default, whose images the installer and
the Bootstrap files install) comes from a later commit whose files differ. A merge commit with the same files is not
newer. GitHub is asked at most every 6 hours (GATEKEEPER_UPDATE_CHECK switches it off) and without credentials.

The links shown go to the AgStack copy of each repository, which keeps the code for the long term. AgStack's
repositories and openagri-eu's form one fork network on GitHub, so a commit that so far is only at openagri-eu (built
and running) opens there too.

Nothing here changes the installation: updating stays on the server (the installer's `update`).
"""
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import requests
from django.conf import settings
from django.core.cache import cache

from aegis.models import RegisteredService

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
CODE_HOME = "https://github.com/agstack"   # where the repository links point (see above)
BUILD_WORKFLOW = "docker-image.yml"   # "Docker Multi-Platform Builds" in every OpenAgri repository
LATEST_SECONDS = 6 * 60 * 60          # how long GitHub's answer is kept
FAILED_SECONDS = 60 * 60              # after GitHub couldn't answer, ask again after this
RUNNING_SECONDS = 10 * 60             # how long a service's reported version is kept
TIMEOUT = 5
COMMIT = re.compile(r"[0-9a-f]{7,40}")

# The parts of an installation, in the order shown: key, name, GitHub repository, registry service name.
COMPONENTS = [
    ("gatekeeper", "GateKeeper", "OpenAgri-gatekeeper", None),
    ("dashboard", "User Dashboard", "OpenAgri-UserDashboard", None),
    ("farmcalendar", "Farm Calendar", "OpenAgri-FarmCalendar", "farmcalendar"),
    ("weather", "Weather", "OpenAgri-WeatherService", "weather_data"),
    ("pdm", "Pest and disease", "OpenAgri-PestAndDiseaseManagement", "pdm"),
    ("irrigation", "Irrigation", "OpenAgri-IrrigationManagement", "irrigation"),
    ("reporting", "Reporting", "OpenAgri-ReportingService", "reporting"),
]


def clean_commit(value):
    """A commit id (7 to 40 hexadecimal characters, lower case), or '' for anything else."""
    value = str(value or "").strip().lower()
    return value if COMMIT.fullmatch(value) else ""


def _github(path):
    response = requests.get(
        f"{GITHUB_API}{path}", timeout=TIMEOUT,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "OpenAgri-GateKeeper"},
    )
    response.raise_for_status()
    return response.json()


def _latest_key(repository):
    return f"versions:latest:{settings.GATEKEEPER_UPDATE_SOURCE}:{repository}"


def latest_build(repository):
    """{'commit', 'date'} of the latest successful image build on main, or None when GitHub can't say."""
    key = _latest_key(repository)
    cached = cache.get(key)
    if cached is not None:
        return cached or None
    try:
        runs = _github(f"/repos/{settings.GATEKEEPER_UPDATE_SOURCE}/{repository}/actions/workflows/{BUILD_WORKFLOW}"
                       "/runs?branch=main&status=success&per_page=1")["workflow_runs"]
        found = {"commit": clean_commit(runs[0]["head_sha"]), "date": runs[0].get("updated_at")} if runs else {}
    except Exception as error:   # any failure of an outside service means "couldn't ask", never an error page
        logger.info("Could not ask GitHub for the latest build of %s (%s).", repository, type(error).__name__)
        cache.set(key, {}, FAILED_SECONDS)
        return None
    cache.set(key, found, LATEST_SECONDS if found else FAILED_SECONDS)
    return found or None


def changes_between(repository, running, latest):
    """How the latest build compares with the running commit: ('newer', commits), ('same', 0), ('unpublished', 0)
    or ('unknown', 0).

    'same' also when the latest commit has the same files (a merge commit). 'unpublished' when the running commit
    is the newer of the two (deployed before its published build finished). 'unknown' when GitHub doesn't know the
    running commit (a local build).
    """
    if running == latest or latest.startswith(running) or running.startswith(latest):
        return "same", 0
    key = f"versions:compare:{settings.GATEKEEPER_UPDATE_SOURCE}:{repository}:{running}:{latest}"
    cached = cache.get(key)
    if cached is not None:
        return tuple(cached)
    try:
        result = _github(f"/repos/{settings.GATEKEEPER_UPDATE_SOURCE}/{repository}/compare/{running}...{latest}")
        status, ahead = result.get("status"), int(result.get("ahead_by") or 0)
        if status == "identical" or (status == "ahead" and not result.get("files")):
            answer = ("same", 0)
        elif status == "ahead":
            answer = ("newer", ahead)
        elif status in ("behind", "diverged"):
            answer = ("unpublished", 0)
        else:
            answer = ("unknown", 0)
    except requests.HTTPError:
        answer = ("unknown", 0)     # 404: the running commit isn't on GitHub (a local build)
    except Exception as error:   # any other failure: unknown for now, asked again next time
        logger.info("Could not compare versions of %s on GitHub (%s).", repository, type(error).__name__)
        return "unknown", 0
    cache.set(key, list(answer), LATEST_SECONDS)   # commits don't change; the timeout only bounds memory
    return answer


def service_commit(base_url):
    """The commit a service reports at <base URL>version ('' when it doesn't: an older image, or not answering)."""
    key = f"versions:running:{base_url}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    try:
        response = requests.get(f"{base_url.rstrip('/')}/version", timeout=TIMEOUT)
        commit = clean_commit(response.json().get("commit")) if response.status_code == 200 else ""
    except Exception:   # not answering, not JSON, an older image: no version known
        commit = ""
    cache.set(key, commit, RUNNING_SECONDS)
    return commit


def installed_services():
    """Registry service name -> base URL, for the services registered (running) in this installation."""
    urls = {}
    for name, base_url in RegisteredService.objects.filter(status=1).values_list("service_name", "base_url"):
        urls.setdefault(name, base_url)
    return urls


def _component(key, name, repository, running, check):
    part = {
        "key": key, "name": name,
        "repository": f"{CODE_HOME}/{repository}",
        "running": running, "latest": None, "latest_date": None, "state": "unknown", "commits_behind": 0,
        "reason": "",
    }
    if not running:
        part["reason"] = "Its version isn't known: it was built before versions were recorded."
    elif not check:
        part["reason"] = "Checking for newer versions is switched off (GK_CHECK_FOR_UPDATES)."
    else:
        latest = latest_build(repository)
        if not latest or not latest.get("commit"):
            part["reason"] = "GitHub couldn't be asked; the next check is within the hour."
        else:
            part["latest"], part["latest_date"] = latest["commit"], latest.get("date")
            state, behind = changes_between(repository, running, latest["commit"])
            if state == "same":
                part["state"] = "up_to_date"
            elif state == "newer":
                part["state"], part["commits_behind"] = "update_available", behind
            elif state == "unpublished":
                part["reason"] = "It runs a newer version than the latest published build, which follows within minutes."
                # A build of it is probably under way: ask GitHub again soon instead of in 6 hours.
                cache.touch(_latest_key(repository), RUNNING_SECONDS)
            else:
                part["reason"] = "It runs a version that isn't among the published builds (built locally)."
    return part


def installation_versions(dashboard_commit=""):
    """Every part of the installation, the commit it runs and whether a newer build is available.

    The services and GitHub are asked side by side, so one that doesn't answer costs at most one timeout.
    """
    services = installed_services()
    check = settings.GATEKEEPER_UPDATE_CHECK
    wanted = [c for c in COMPONENTS if not c[3] or c[3] in services]

    def build(component):
        key, name, repository, service = component
        if key == "gatekeeper":
            running = clean_commit(settings.OPENAGRI_COMMIT)
        elif key == "dashboard":
            running = clean_commit(dashboard_commit)
        else:
            running = service_commit(services[service])
        return _component(key, name, repository, running, check)

    with ThreadPoolExecutor(max_workers=len(wanted) or 1) as pool:
        parts = list(pool.map(build, wanted))
    return {
        "check_enabled": check,
        "source": settings.GATEKEEPER_UPDATE_SOURCE,
        "update_available": any(p["state"] == "update_available" for p in parts),
        "components": parts,
    }
