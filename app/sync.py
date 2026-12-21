"""ServiceNow -> Confluence shift sync.

run_sync(day, shift) pulls the shift's incidents from ServiceNow, merges them into the
shift's rows and saves the result to that day's Confluence page in one step.

Merge rules (one row per incident number):
  * New incident from ServiceNow             -> row added
  * Incident already in the shift            -> ServiceNow-owned fields refreshed
                                                (priority, CI, status, assignee);
                                                next action and notes typed by people are kept
  * Resolved in ServiceNow with root cause
    and fix filled                           -> row marked resolved
  * Resolved in ServiceNow but root cause or
    fix empty                                -> row stays open and is flagged so someone adds them
  * Rows typed by hand (not in ServiceNow)   -> left as they are
  * Rows already resolved in the app         -> never reopened

Settings:
  SHIFT_TZ     time zone the shifts are defined in (default Asia/Kolkata)
  SHIFT_HOURS  e.g. "Morning=06-14,Afternoon=14-22,Night=22-06" (default). A shift whose end hour
               is not after its start hour ends the next day.
"""
import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import confluence as cf
from app import servicenow as sn

SN_OWNED = ("priority", "ci", "status", "assignee", "sn_state")
FLAG = "[Resolved in ServiceNow: add root cause and fix, then mark resolved]"
NO_CI = "(no CI in ServiceNow)"
NO_ASSIGNEE = "(unassigned)"


def _zone(var, default):
    name = os.environ.get(var, default).strip() or default
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise ValueError(f"Unknown time zone in {var}: {name} (on Windows, install the tzdata package)")


def _hours():
    raw = os.environ.get("SHIFT_HOURS", "Morning=06-14,Afternoon=14-22,Night=22-06")
    out = {}
    for part in raw.split(","):
        name, _, span = part.partition("=")
        a, _, b = span.partition("-")
        out[name.strip()] = (int(a), int(b))
    missing = [s for s in cf.SHIFTS if s not in out]
    if missing:
        raise ValueError("SHIFT_HOURS is missing: " + ", ".join(missing))
    return out


def shift_window(day, shift):
    """(start, end) as aware datetimes. Night 22-06 on Dec 16 = Dec 16 22:00 -> Dec 17 06:00."""
    tz = _zone("SHIFT_TZ", "Asia/Kolkata")
    a, b = _hours()[shift]
    start = datetime.combine(day, time(a % 24), tz)
    end = datetime.combine(day, time(b % 24), tz)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def _clean(pulled):
    """Fill fields the app requires, so the rows pass validation when someone edits them later."""
    r = {k: v for k, v in pulled.items() if k != "snow_resolved"}
    r["ci"] = r["ci"] or NO_CI
    r["assignee"] = r["assignee"] or NO_ASSIGNEE
    r["status"] = r["status"] or "(no description in ServiceNow)"
    return r


def _apply_resolution(row, pulled, stats):
    """Mark resolved when ServiceNow has both root cause and fix, otherwise flag it."""
    if row.get("state") == "resolved":
        return
    rca = row.get("root_cause", "").strip() or pulled["root_cause"]
    fix = row.get("fix", "").strip() or pulled["fix"]
    if rca and fix:
        row.update(state="resolved", root_cause=rca, fix=fix)
        row["status"] = row["status"].replace(" " + FLAG, "")
        stats["resolved"].append(row["incident"])
    else:
        row.update(root_cause=rca, fix=fix)
        if FLAG not in row["status"]:
            row["status"] = f"{row['status']} {FLAG}"
        stats["flagged"].append(row["incident"])


def merge(current, pulled):
    """Merge ServiceNow rows into the shift's current rows. Returns (rows, stats)."""
    stats = {"added": [], "updated": [], "resolved": [], "flagged": [], "unchanged": []}
    rows = [dict(r) for r in current]
    by_num = {str(r.get("incident", "")).strip().upper(): r for r in rows}

    for p in pulled:
        num = p["incident"]
        clean = _clean(p)
        row = by_num.get(num)
        if row is None:
            if p["snow_resolved"]:
                _apply_resolution(clean, p, stats)
            rows.append(clean)
            by_num[num] = clean
            stats["added"].append(num)
            continue

        before = dict(row)
        if row.get("state") != "resolved":
            for k in SN_OWNED:
                if p[k]:
                    row[k] = p[k]
            if p["snow_resolved"]:
                _apply_resolution(row, p, stats)
        if row != before and num not in stats["resolved"]:
            stats["updated"].append(num)
        elif row == before:
            stats["unchanged"].append(num)
    return rows, stats


def run_sync(day, shift, dry_run=False, base_rows=None):
    """Pull ServiceNow, merge and (unless dry_run) save to Confluence.

    dry_run with base_rows merges into the rows the browser is currently editing, so the
    "Pull from ServiceNow" button never throws away unsaved edits.
    """
    start, end = shift_window(day, shift)
    pulled = sn.pull_incidents(start, end)
    result = {"shift": shift, "day": day.isoformat(),
              "window": {"start": start.isoformat(), "end": end.isoformat()},
              "pulled": len(pulled), "dry_run": dry_run}

    if dry_run:
        if base_rows is None:
            base_rows = cf.get_shift(day, shift)["rows"]
        rows, stats = merge(base_rows, pulled)
        return {**result, **stats, "rows": cf._sorted(rows), "page_url": None}

    holder = {}

    def change(current, _carried):
        rows, holder["stats"] = merge(current, pulled)
        return rows

    rows, url = cf.update_shift(day, shift, change)
    return {**result, **holder["stats"], "rows": rows, "page_url": url}
