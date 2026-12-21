"""ServiceNow client for the handover app (read only).

Pulls two sets of incidents for a shift:
  1. every active incident for the assignment group
  2. incidents resolved or closed during the shift window
and maps them to handover rows.

Settings (Codespaces secrets / environment variables):
  SN_URL       https://devXXXXX.service-now.com   (no trailing slash needed)
  SN_USER      integration user (read-only roles are enough)
  SN_PASS      its password
  SN_GROUP     optional, assignment group name to filter on
  SN_TZ        time zone set on the SN_USER profile in ServiceNow (default UTC).
               Date filters are written in that zone, so it must match.
  SN_RCA_FIELD field used as root cause (default close_code, e.g. u_root_cause on many instances)
  SN_FIX_FIELD field used as fix        (default close_notes)
  SN_MOCK=1    use the sample tickets below, no ServiceNow call
"""
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

PAGE_SIZE = 200
MAX_ROWS = 1000
TIMEOUT = 20
RESOLVED_STATES = {"resolved", "closed"}

# Sample tickets in the same shape ServiceNow's Table API returns (display values on)
MOCK_TICKETS = [
    {"number": "INC0010101", "priority": "1 - Critical", "state": "In Progress",
     "short_description": "Members unable to log in to the portal, authentication timeouts",
     "cmdb_ci": "Member Portal", "assigned_to": "Soma", "close_code": "", "close_notes": ""},
    {"number": "INC0010102", "priority": "2 - High", "state": "In Progress",
     "short_description": "Claims API response time above 5 seconds",
     "cmdb_ci": "Claims API", "assigned_to": "Ravi Kumar", "close_code": "", "close_notes": ""},
    {"number": "INC0010103", "priority": "3 - Moderate", "state": "On Hold",
     "short_description": "Disk usage at 88 percent on reporting server",
     "cmdb_ci": "Reporting DB", "assigned_to": "Anita Rao", "close_code": "", "close_notes": ""},
    {"number": "INC0010104", "priority": "3 - Moderate", "state": "Resolved",
     "short_description": "Nightly batch job finished late, downstream feeds delayed",
     "cmdb_ci": "Batch Scheduler", "assigned_to": "Soma",
     "close_code": "Upstream file arrived 2 hours late",
     "close_notes": "Re-ran the batch manually and notified downstream teams"},
    {"number": "INC0010105", "priority": "4 - Low", "state": "Resolved",
     "short_description": "Grafana dashboard panel showing no data after upgrade",
     "cmdb_ci": "Grafana", "assigned_to": "", "close_code": "", "close_notes": ""},
]


class ServiceNowError(RuntimeError):
    """Configuration or response problem, shown to the user as a 503."""


def _zone(var, default):
    name = os.environ.get(var, default).strip() or default
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise ServiceNowError(f"Unknown time zone in {var}: {name} (on Windows, install the tzdata package)")


def _cfg():
    missing = [k for k in ("SN_URL", "SN_USER", "SN_PASS") if not os.environ.get(k, "").strip()]
    if missing:
        raise ServiceNowError("ServiceNow settings are not set: " + ", ".join(missing))
    url = os.environ["SN_URL"].strip().rstrip("/")
    return url, (os.environ["SN_USER"].strip(), os.environ["SN_PASS"].strip())


def _rca_field():
    return os.environ.get("SN_RCA_FIELD", "close_code").strip() or "close_code"


def _fix_field():
    return os.environ.get("SN_FIX_FIELD", "close_notes").strip() or "close_notes"


def _sn_time(dt):
    """Aware datetime -> gs.dateGenerate() call in the integration user's time zone."""
    local = dt.astimezone(_zone("SN_TZ", "UTC"))
    return f"javascript:gs.dateGenerate('{local:%Y-%m-%d}','{local:%H:%M:%S}')"


def _get(url, auth, params):
    """GET with one retry on network errors and 5xx (a waking dev instance often 502s once)."""
    for attempt in (1, 2):
        try:
            r = requests.get(url, params=params, auth=auth, timeout=TIMEOUT,
                             headers={"Accept": "application/json"})
            if r.status_code >= 500 and attempt == 1:
                time.sleep(2)
                continue
            r.raise_for_status()
            return r
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 2:
                raise
            time.sleep(2)


def _query(table_url, auth, query, fields):
    """All records for an encoded query, following pages until fewer than PAGE_SIZE come back."""
    out, offset = [], 0
    while offset < MAX_ROWS:
        r = _get(table_url, auth, {
            "sysparm_query": query,
            "sysparm_fields": fields,
            "sysparm_display_value": "true",
            "sysparm_exclude_reference_link": "true",
            "sysparm_limit": PAGE_SIZE,
            "sysparm_offset": offset,
        })
        try:
            batch = r.json()["result"]
        except (ValueError, KeyError):
            raise ServiceNowError("ServiceNow did not return JSON. The instance may be hibernating, "
                                  "open it in a browser to wake it up")
        out.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
    return out


def fetch_incidents(start=None, end=None):
    """Raw incidents: all active ones, plus those resolved between start and end (if given)."""
    if os.environ.get("SN_MOCK") == "1":
        return [dict(t) for t in MOCK_TICKETS]

    url, auth = _cfg()
    table = f"{url}/api/now/table/incident"
    fields = ",".join(["number", "priority", "state", "short_description", "cmdb_ci",
                       "assigned_to", "resolved_at", _rca_field(), _fix_field()])
    group = os.environ.get("SN_GROUP", "").strip()
    gq = f"^assignment_group.name={group}" if group else ""

    found = {t["number"]: t for t in _query(table, auth, f"active=true{gq}^ORDERBYpriority", fields)}
    if start and end:
        q = (f"stateIN6,7{gq}^resolved_atBETWEEN{_sn_time(start)}@{_sn_time(end)}"
             "^ORDERBYpriority")
        for t in _query(table, auth, q, fields):
            found[t["number"]] = t
    return list(found.values())


def _priority(p):
    return {"1": "P1", "2": "P2", "3": "P3"}.get((p or "3")[:1], "P4")


def _s(v):
    if isinstance(v, dict):        # reference fields if display_value comes back as an object
        v = v.get("display_value", "")
    return v.strip() if isinstance(v, str) else ""


def to_row(t):
    """One ServiceNow incident -> handover row (plus a 'snow_resolved' hint used by the merge)."""
    resolved = _s(t.get("state")).lower() in RESOLVED_STATES
    return {
        "priority": _priority(_s(t.get("priority"))),
        "incident": _s(t.get("number")).upper(),
        "ci": _s(t.get("cmdb_ci")),
        "status": _s(t.get("short_description")),
        "next_action": "",
        "assignee": _s(t.get("assigned_to")),
        "sn_state": _s(t.get("state")),      # New, In Progress, On Hold, Resolved...
        "state": "open",
        "root_cause": _s(t.get(_rca_field())) if resolved else "",
        "fix": _s(t.get(_fix_field())) if resolved else "",
        "snow_resolved": resolved,
    }


def pull_incidents(start=None, end=None):
    return [to_row(t) for t in fetch_incidents(start, end) if _s(t.get("number"))]
