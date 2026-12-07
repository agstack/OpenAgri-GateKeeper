"""
Farm Calendar scopes for the proxy: the farms and parcels a request or an answer refers to, the farms and parcels
an account may use for an action, whether a write stays within them, and the answer filtered to what the account
may view. Tenancy is checked against the cached farms and parcels (FarmCalendarResourceCache).
"""
import json
import uuid
from typing import Optional

import requests

from aegis.models import FarmCalendarResourceCache
from aegis.services.entitlement_service import resolve_service_entitlements_for_user
from aegis.services.farmcalendar import is_farmcalendar, normalize_service_key


def is_json_media_type(content_type: Optional[str]) -> bool:
    """Whether a Content-Type is JSON: application/json or any +json type (e.g. application/ld+json)."""
    if not content_type:
        return False
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def extract_uuidish(value) -> Optional[str]:
    """The id in a value: the last part of a URN, the @id or id of a reference object, or the first one in a list."""
    if value is None:
        return None
    if isinstance(value, dict):
        return extract_uuidish(value.get("@id") or value.get("id"))
    if isinstance(value, list):
        for item in value:
            extracted = extract_uuidish(item)
            if extracted:
                return extracted
        return None
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if ":" in candidate:
        candidate = candidate.split(":")[-1]
    return candidate or None


def _collect_scope_targets(item: object) -> tuple[set[str], set[str]]:
    farm_ids: set[str] = set()
    parcel_ids: set[str] = set()

    def _visit(value: object) -> None:
        if value is None:
            return
        if isinstance(value, list):
            for entry in value:
                _visit(entry)
            return
        if isinstance(value, dict):
            item_id = extract_uuidish(value.get("@id") or value.get("id"))
            item_type = normalize_service_key(value.get("@type") or value.get("resource_type"))
            if item_type == "farm" and item_id:
                farm_ids.add(item_id)
            elif item_type == "parcel" and item_id:
                parcel_ids.add(item_id)

            direct_farm = extract_uuidish(value.get("farm") or value.get("farm_id"))
            if direct_farm:
                farm_ids.add(direct_farm)

            for key in ("parcel", "farm_parcel", "agriParcel", "hasAgriParcel", "parcel_id"):
                candidate = value.get(key)
                if isinstance(candidate, list):
                    for entry in candidate:
                        extracted = extract_uuidish(entry)
                        if extracted:
                            parcel_ids.add(extracted)
                else:
                    extracted = extract_uuidish(candidate)
                    if extracted:
                        parcel_ids.add(extracted)

            for nested in value.values():
                _visit(nested)
            return

        extracted = extract_uuidish(value)
        if extracted:
            # Standalone scalars are ambiguous, so ignore them unless wrapped in a typed dict.
            return

    _visit(item)
    return farm_ids, parcel_ids


def targets_within_scope(
    farm_ids: set[str],
    parcel_ids: set[str],
    allowed_farms: set[str],
    allowed_parcels: set[str],
    parcel_to_farm: dict[str, Optional[str]],
    tenant_id: Optional[str],
    farm_tenants: dict[str, Optional[str]],
    parcel_tenants: dict[str, Optional[str]],
) -> bool:
    """Whether a write's farms and parcels are all allowed.

    Each must be in the account's tenant, and granted directly or (a parcel) through its farm.
    """
    if not farm_ids and not parcel_ids:
        return True

    for farm_id in farm_ids:
        if not _farm_within_tenant(farm_id, tenant_id, farm_tenants):
            return False
        if farm_id not in allowed_farms:
            return False

    for parcel_id in parcel_ids:
        if not _parcel_within_tenant(parcel_id, tenant_id, parcel_tenants, parcel_to_farm, farm_tenants):
            return False
        if parcel_id in allowed_parcels:
            continue
        parent_farm_id = parcel_to_farm.get(parcel_id)
        if not parent_farm_id or parent_farm_id not in allowed_farms:
            return False

    return True


def _decode_json_body(raw_body: bytes, content_type: str) -> Optional[object]:
    if not raw_body or not is_json_media_type(content_type):
        return None
    try:
        return json.loads(raw_body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def _fetch_upstream_json(upstream_url: str, headers: dict[str, str], params) -> Optional[object]:
    try:
        resp = requests.get(
            upstream_url,
            headers=headers,
            params=params,
            timeout=(10, 60),
        )
    except requests.RequestException:
        return None

    if resp.status_code != 200 or not is_json_media_type(resp.headers.get("Content-Type", "")):
        return None

    try:
        return resp.json()
    except ValueError:
        return None


def _existing_record_targets(record: object) -> tuple[set[str], set[str]]:
    """Farm/parcel IDs that own an existing FC record.

    A farm or parcel is owned by itself (its child parcels and crops are not being changed); any other record by the
    farms/parcels it refers to.
    """
    if isinstance(record, dict):
        record_type = normalize_service_key(record.get("@type") or record.get("resource_type"))
        record_id = extract_uuidish(record.get("@id") or record.get("id"))
        if record_id and record_type == "farm":
            return {record_id}, set()
        if record_id and record_type == "parcel":
            return set(), {record_id}
    return _collect_scope_targets(record)


def resolve_write_targets(
    method: str,
    upstream_url: str,
    headers: dict[str, str],
    raw_body: bytes,
    content_type: str,
) -> Optional[tuple[set[str], set[str]]]:
    """
    Farm/parcel IDs a write touches: everything the body refers to and, for
    PUT/PATCH/DELETE, the owners of the existing record. Returns None when the
    existing record cannot be read, so the caller can refuse the write.
    """
    farm_ids: set[str] = set()
    parcel_ids: set[str] = set()
    body_data = _decode_json_body(raw_body, content_type)
    if body_data is not None:
        farm_ids, parcel_ids = _collect_scope_targets(body_data)

    if method in {"PUT", "PATCH", "DELETE"}:
        # Read the record as plain JSON, ignoring the caller's query string so it
        # cannot switch the response to a format GK does not parse.
        existing = _fetch_upstream_json(upstream_url, headers, {"format": "json"})
        if existing is None:
            return None
        existing_farms, existing_parcels = _existing_record_targets(existing)
        farm_ids |= existing_farms
        parcel_ids |= existing_parcels

    return farm_ids, parcel_ids


def farmcalendar_entitlement(user):
    """The account's Farm Calendar entitlement (as /api/me/ returns it), or None."""
    for service in resolve_service_entitlements_for_user(user):
        if is_farmcalendar(service.get("code"), service.get("name")):
            return service
    return None


def scope_action_maps(fc_entitlement) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """
    Map each farm/parcel scope_id to the actions granted ON THAT specific scope,
    read from the entitlement's per-grant ``assignments``. This preserves the
    action<->scope binding that the flattened ``actions``/``scopes`` fields drop.
    """
    farm_actions: dict[str, set[str]] = {}
    parcel_actions: dict[str, set[str]] = {}
    for assignment in fc_entitlement.get("assignments", []) or []:
        scope_type = assignment.get("scope_type")
        scope_id = assignment.get("scope_id")
        actions = {a for a in (assignment.get("actions") or []) if isinstance(a, str) and a}
        if not scope_id or not actions:
            continue
        if scope_type == "farm":
            farm_actions.setdefault(str(scope_id), set()).update(actions)
        elif scope_type == "parcel":
            parcel_actions.setdefault(str(scope_id), set()).update(actions)
    return farm_actions, parcel_actions


def scopes_with_action(
    action: Optional[str],
    farm_actions: dict[str, set[str]],
    parcel_actions: dict[str, set[str]],
) -> tuple[set[str], set[str]]:
    """Return (farms, parcels) where the given action is granted on that scope."""
    if not action:
        return set(), set()
    farms = {scope_id for scope_id, actions in farm_actions.items() if action in actions}
    parcels = {scope_id for scope_id, actions in parcel_actions.items() if action in actions}
    return farms, parcels


def has_service_wide_action(fc_entitlement, action: Optional[str]) -> bool:
    """Whether an admin or tenant-admin role grants the action on the whole service, not only on some scopes."""
    if not action:
        return False

    roles = {
        role
        for role in (fc_entitlement.get("roles") or [])
        if isinstance(role, str)
    }
    actions = {
        item
        for item in (fc_entitlement.get("actions") or [])
        if isinstance(item, str)
    }
    return action in actions and bool(roles.intersection({"admin", "tenant_admin"}))


# Above this many ids, reading the whole active cache once is cheaper than a long IN list.
RESOURCE_MAP_MAX_IDS = 1000


def _as_uuids(ids) -> set[uuid.UUID]:
    """The ids that are UUIDs; anything else can't be in the FarmCalendar cache."""
    wanted: set[uuid.UUID] = set()
    for value in ids:
        try:
            wanted.add(uuid.UUID(str(value)))
        except (TypeError, ValueError):
            continue
    return wanted


def resource_maps(ids) -> tuple[dict[str, Optional[str]], dict[str, Optional[str]], dict[str, Optional[str]]]:
    """
    Read the FarmCalendar cache rows the scope checks need and return
    (parcel -> farm, farm -> tenant, parcel -> tenant): the active farms and parcels among ``ids``
    (the farm and parcel ids of an answer or a write) and the farms those parcels belong to.
    """
    parcel_to_farm: dict[str, Optional[str]] = {}
    farm_tenants: dict[str, Optional[str]] = {}
    parcel_tenants: dict[str, Optional[str]] = {}
    wanted = _as_uuids(ids)
    if not wanted:
        return parcel_to_farm, farm_tenants, parcel_tenants

    active = FarmCalendarResourceCache.objects.filter(status=1, resource_type__in=("farm", "parcel"))
    read_all = len(wanted) > RESOURCE_MAP_MAX_IDS

    def add_rows(rows) -> None:
        for resource_type, resource_id, farm_id, tenant_id in rows.values_list(
            "resource_type", "resource_id", "farm_id", "tenant_id"
        ):
            if resource_id is None:
                continue
            normalized_tenant = str(tenant_id) if tenant_id else None
            if resource_type == "farm":
                farm_tenants[str(resource_id)] = normalized_tenant
            elif resource_type == "parcel":
                parcel_to_farm[str(resource_id)] = str(farm_id) if farm_id else None
                parcel_tenants[str(resource_id)] = normalized_tenant

    add_rows(active if read_all else active.filter(resource_id__in=wanted))
    if not read_all:
        parent_farms = _as_uuids(farm for farm in parcel_to_farm.values() if farm and farm not in farm_tenants)
        if parent_farms:
            add_rows(active.filter(resource_type="farm", resource_id__in=parent_farms))
    return parcel_to_farm, farm_tenants, parcel_tenants


def _farm_within_tenant(farm_id: Optional[str], tenant_id: Optional[str], farm_tenants: dict[str, Optional[str]]) -> bool:
    if not tenant_id:
        return True
    if not farm_id:
        return False
    return farm_tenants.get(farm_id) == tenant_id


def _parcel_within_tenant(
    parcel_id: Optional[str],
    tenant_id: Optional[str],
    parcel_tenants: dict[str, Optional[str]],
    parcel_to_farm: dict[str, Optional[str]],
    farm_tenants: dict[str, Optional[str]],
) -> bool:
    if not tenant_id:
        return True
    if not parcel_id:
        return False
    if parcel_id in parcel_tenants:
        return parcel_tenants.get(parcel_id) == tenant_id
    parent_farm_id = parcel_to_farm.get(parcel_id)
    return _farm_within_tenant(parent_farm_id, tenant_id, farm_tenants)


def _farm_allowed(
    farm_id: Optional[str],
    allowed_farms: set[str],
    tenant_id: Optional[str],
    farm_tenants: dict[str, Optional[str]],
) -> bool:
    return bool(
        farm_id
        and farm_id in allowed_farms
        and _farm_within_tenant(farm_id, tenant_id, farm_tenants)
    )


def _parcel_allowed(
    parcel_id: Optional[str],
    allowed_parcels: set[str],
    allowed_farms: set[str],
    parcel_to_farm: dict[str, Optional[str]],
    tenant_id: Optional[str],
    farm_tenants: dict[str, Optional[str]],
    parcel_tenants: dict[str, Optional[str]],
) -> bool:
    if not parcel_id:
        return False
    if not _parcel_within_tenant(parcel_id, tenant_id, parcel_tenants, parcel_to_farm, farm_tenants):
        return False
    if parcel_id in allowed_parcels:
        return True
    parent_farm_id = parcel_to_farm.get(parcel_id)
    return bool(parent_farm_id and parent_farm_id in allowed_farms)


def _item_allowed_for_fc(
    item: dict,
    allowed_farms: set[str],
    allowed_parcels: set[str],
    parcel_to_farm: dict[str, Optional[str]],
    tenant_id: Optional[str],
    farm_tenants: dict[str, Optional[str]],
    parcel_tenants: dict[str, Optional[str]],
) -> bool:
    item_id = extract_uuidish(item.get("@id") or item.get("id"))
    item_type = normalize_service_key(item.get("@type") or item.get("resource_type"))

    if item_type == "farm" and item_id:
        return _farm_allowed(item_id, allowed_farms, tenant_id, farm_tenants)
    if item_type == "parcel" and item_id:
        return _parcel_allowed(item_id, allowed_parcels, allowed_farms, parcel_to_farm, tenant_id, farm_tenants, parcel_tenants)

    farm_ids, parcel_ids = _collect_scope_targets(item)

    if farm_ids or parcel_ids:
        return targets_within_scope(
            farm_ids,
            parcel_ids,
            allowed_farms,
            allowed_parcels,
            parcel_to_farm,
            tenant_id,
            farm_tenants,
            parcel_tenants,
        )

    # If a resource has no farm/parcel relationship fields, do not scope-filter it here.
    return item_type not in {"farm", "parcel"} and not any(
        key in item for key in ("farm", "parcel", "farm_parcel", "agriParcel", "hasAgriParcel", "parcel_id")
    )


def filter_payload(data, allowed_farms: set[str], allowed_parcels: set[str], tenant_id: Optional[str]) -> tuple[object, bool]:
    # Every farm and parcel id anywhere in the answer, so the maps cover each id the checks below look up.
    """Farm Calendar's answer with only what the account may view, and whether anything was taken out; a single record outside becomes {"detail": "Not found."}."""
    payload_farms, payload_parcels = _collect_scope_targets(data)
    parcel_to_farm, farm_tenants, parcel_tenants = resource_maps(payload_farms | payload_parcels)

    if isinstance(data, list):
        filtered = [
            item for item in data
            if not isinstance(item, dict) or _item_allowed_for_fc(item, allowed_farms, allowed_parcels, parcel_to_farm, tenant_id, farm_tenants, parcel_tenants)
        ]
        return filtered, len(filtered) != len(data)

    if isinstance(data, dict):
        if "@graph" in data and isinstance(data["@graph"], list):
            filtered_graph = [
                item for item in data["@graph"]
                if not isinstance(item, dict) or _item_allowed_for_fc(item, allowed_farms, allowed_parcels, parcel_to_farm, tenant_id, farm_tenants, parcel_tenants)
            ]
            changed = len(filtered_graph) != len(data["@graph"])
            filtered_payload = dict(data)
            filtered_payload["@graph"] = filtered_graph
            if "hydra:member" in filtered_payload and isinstance(filtered_payload["hydra:member"], list):
                filtered_payload["hydra:member"] = filtered_graph
            if "count" in filtered_payload and changed:
                filtered_payload["count"] = len(filtered_graph)
            if "hydra:totalItems" in filtered_payload and changed:
                filtered_payload["hydra:totalItems"] = len(filtered_graph)
            return filtered_payload, changed

        if "results" in data and isinstance(data["results"], list):
            filtered_results = [
                item for item in data["results"]
                if not isinstance(item, dict) or _item_allowed_for_fc(item, allowed_farms, allowed_parcels, parcel_to_farm, tenant_id, farm_tenants, parcel_tenants)
            ]
            changed = len(filtered_results) != len(data["results"])
            filtered_payload = dict(data)
            filtered_payload["results"] = filtered_results
            if "count" in filtered_payload and changed:
                filtered_payload["count"] = len(filtered_results)
            return filtered_payload, changed

        if _item_allowed_for_fc(data, allowed_farms, allowed_parcels, parcel_to_farm, tenant_id, farm_tenants, parcel_tenants):
            return data, False
        return {"detail": "Not found."}, True

    return data, False
