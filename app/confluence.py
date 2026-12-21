import os, re, html, requests
from datetime import date, timedelta

from concurrent.futures import ThreadPoolExecutor

# ---------- config (Codespaces secrets) ----------
MODE = os.environ.get("CONF_AUTH_MODE", "cloud").strip().lower()   # "cloud" or "datacenter"
_need = ["CONF_URL", "CONF_TOKEN", "CONF_SPACE", "CONF_PARENT_ID"] + (["CONF_EMAIL"] if MODE == "cloud" else [])
_missing = [k for k in _need if not os.environ.get(k, "").strip()]
if _missing:
    raise RuntimeError("Missing environment variables: " + ", ".join(_missing) +
                       ". Set them as Codespaces secrets and restart the Codespace.")

BASE = os.environ["CONF_URL"].strip().rstrip("/")   # Cloud: https://name.atlassian.net/wiki  Data Center: no /wiki
SPACE = os.environ["CONF_SPACE"].strip()
PARENT = os.environ["CONF_PARENT_ID"].strip()
TIMEOUT = 20


class _Session(requests.Session):
    def request(self, *a, **kw):
        kw.setdefault("timeout", TIMEOUT)
        return super().request(*a, **kw)


# ---------- auth: the only place that differs between Cloud and Data Center ----------
S = _Session()
S.headers["Accept"] = "application/json"
if MODE == "datacenter":
    S.headers["Authorization"] = "Bearer " + os.environ["CONF_TOKEN"].strip()    # Personal Access Token
else:
    S.auth = (os.environ["CONF_EMAIL"].strip(), os.environ["CONF_TOKEN"].strip())  # email + API token

PROP = "handover"
SHIFTS = ["Morning", "Afternoon", "Night"]
TITLE_FMT = "%B %d %Y"   # "November 30 2026" -> change to match your page titles


class Conflict(Exception):
    pass


def _title(day):
    return day.strftime(TITLE_FMT)


def _label(s):
    return re.sub(r"[^a-z0-9_-]", "-", s.lower()).strip("-")


def _cell(s):
    return html.escape(s or "").replace("\n", "<br/>")


def _plain(storage_html, n=300):
    text = re.sub(r"<[^>]+>", " ", storage_html)
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    return text[:n]


def _empty(day):
    return {"date": day.isoformat(), "shifts": {s: None for s in SHIFTS}}


def _sorted(rows):
    return sorted(rows, key=lambda r: r["priority"])


def _state(r):
    """Resolved in the app wins, then the ServiceNow state, else Open (hand-typed rows)."""
    if r.get("state") == "resolved":
        return "Resolved"
    return r.get("sn_state") or "Open"


def _render(data):
    parts = ["<p><em>Managed by the handover app. Please edit through the app, "
             "manual changes here will be overwritten.</em></p>"]
    for s in SHIFTS:
        rows = data["shifts"].get(s)
        parts.append(f"<h2>{s}</h2>")
        if not rows:
            parts.append("<p>No entries yet.</p>")
            continue
        parts.append("<table><tbody><tr><th>Priority</th><th>Incident Number</th><th>State</th>"
                     "<th>Configuration Item</th><th>Current Status</th>"
                     "<th>Next Action</th><th>Assigned To</th></tr>")
        for r in rows:
            status = _cell(r["status"])
            if r["state"] == "resolved":
                status += (f"<br/><strong>RESOLVED.</strong> "
                           f"<strong>Root cause:</strong> {_cell(r['root_cause'])}<br/>"
                           f"<strong>Fix:</strong> {_cell(r['fix'])}")
            parts.append(f"<tr><td>{_cell(r['priority'])}</td><td>{_cell(r['incident'])}</td><td>{_cell(_state(r))}</td>"
                         f"<td>{_cell(r.get('ci'))}</td><td>{status}</td>"
                         f"<td>{_cell(r['next_action'])}</td><td>{_cell(r.get('assignee'))}</td></tr>")
        parts.append("</tbody></table>")
    return "".join(parts)



def _find_page(day):
    r = S.get(f"{BASE}/rest/api/content",
                     params={"spaceKey": SPACE, "title": _title(day),
                             "type": "page", "expand": "version"})
    r.raise_for_status()
    res = r.json()["results"]
    return res[0] if res else None


def _create_page(day):
    payload = {
        "type": "page",
        "title": _title(day),
        "space": {"key": SPACE},
        "ancestors": [{"id": PARENT}],
        "body": {"storage": {"value": _render(_empty(day)), "representation": "storage"}},
    }
    r = S.post(f"{BASE}/rest/api/content", json=payload)
    r.raise_for_status()
    return r.json()


def _get_data(page_id):
    """Returns (data, property_version). (None, 0) if the page has no data yet."""
    r = S.get(f"{BASE}/rest/api/content/{page_id}/property/{PROP}")
    if r.status_code == 404:
        return None, 0
    r.raise_for_status()
    j = r.json()
    return j["value"], j["version"]["number"]


def _write(page_id, title, page_version, data, prop_version):
    if prop_version == 0:
        r = S.post(f"{BASE}/rest/api/content/{page_id}/property",
                          json={"key": PROP, "value": data})
    else:
        r = S.put(f"{BASE}/rest/api/content/{page_id}/property/{PROP}",
                         json={"key": PROP, "value": data,
                               "version": {"number": prop_version + 1}})
    if r.status_code == 409:
        raise Conflict()
    r.raise_for_status()

    body = {
        "id": page_id,
        "type": "page",
        "title": title,
        "version": {"number": page_version + 1},
        "body": {"storage": {"value": _render(data), "representation": "storage"}},
    }
    r = S.put(f"{BASE}/rest/api/content/{page_id}", json=body)
    if r.status_code == 409:
        raise Conflict()
    r.raise_for_status()


def _add_labels(page_id, rows):
    names = {"handover-day"} | {_label(r["incident"]) for r in rows}
    labels = [{"prefix": "global", "name": n} for n in names if n]
    S.post(f"{BASE}/rest/api/content/{page_id}/label", json=labels)



def load_day(day):
    page = _find_page(day)
    if not page:
        return None
    data, _ = _get_data(page["id"])
    return data


def _carry_over(day, shift):
    """Open rows from the most recent saved shift before this one (looks back up to 7 days)."""
    d, i = day, SHIFTS.index(shift)
    cache = {}
    for _ in range(7 * len(SHIFTS)):
        i -= 1
        if i < 0:
            i = len(SHIFTS) - 1
            d -= timedelta(days=1)
        if d not in cache:
            cache[d] = load_day(d)
        data = cache[d]
        rows = data["shifts"].get(SHIFTS[i]) if data else None
        if rows is not None:
            return [r for r in rows if r["state"] != "resolved"]
    return []


def get_shift(day, shift):
    data = load_day(day)
    rows = data["shifts"].get(shift) if data else None
    if rows is not None:
        return {"rows": _sorted(rows), "carried": False}
    return {"rows": _sorted(_carry_over(day, shift)), "carried": True}


def page_url(page):
    return BASE + page.get("_links", {}).get("webui", "")


def update_shift(day, shift, change):
    """Read the shift, apply change(current_rows, carried) -> new_rows, write it back.
    The read and write happen inside one retry loop, so a save from the app between
    our read and our write is never lost: we re-read and re-apply on a conflict.
    current_rows is the saved shift, or the carry-over from the previous shift if it
    was never saved. Returns (new_rows, page_url)."""
    for _ in range(3):   # retry on version conflicts
        page = _find_page(day) or _create_page(day)
        data, prop_version = _get_data(page["id"])
        if data is None:
            data = _empty(day)
        current = data["shifts"].get(shift)
        carried = current is None
        if carried:
            current = _carry_over(day, shift)
        rows = _sorted(change([dict(r) for r in current], carried))
        data["shifts"][shift] = rows
        try:
            _write(page["id"], page["title"], page["version"]["number"], data, prop_version)
        except Conflict:
            continue
        _add_labels(page["id"], rows)
        return rows, page_url(page)
    raise Conflict()


def save_shift(day, shift, rows):
    return update_shift(day, shift, lambda _cur, _carried: rows)



def search_handovers(q=None, label=None, limit=10):
    clauses = [f"ancestor = {PARENT}", "type = page"]
    if label:
        clauses.append(f'label = "{_label(label)}"')
    if q:
        safe = q.replace("\\", "\\\\").replace('"', '\\"')
        clauses.append(f'text ~ "{safe}"')
    cql = " and ".join(clauses) + " order by created desc"

    r = S.get(f"{BASE}/rest/api/content/search",
                     params={"cql": cql, "limit": limit, "expand": "body.storage"})
    r.raise_for_status()
    return [
        {"id": p["id"], "title": p["title"],
         "url": BASE + p["_links"]["webui"],
         "preview": _plain(p["body"]["storage"]["value"])}
        for p in r.json()["results"]
    ]


def get_handover(page_id):
    r = S.get(f"{BASE}/rest/api/content/{page_id}",
                     params={"expand": "body.storage,metadata.labels"})
    r.raise_for_status()
    return r.json()

def search_incidents(term, max_pages=60):
    """Search day pages, then return the matching incident rows, newest first."""
    term = term.strip()
    words = [w.lower() for w in term.split()]
    if not words:
        return []

    clauses = [f"ancestor = {PARENT}", "type = page", 'label = "handover-day"']
    if re.fullmatch(r"[A-Za-z]{3,4}\d{5,10}", term):
        clauses.append(f'label = "{_label(term)}"')
    else:
        longest = re.sub(r"[^\w-]", " ", max(words, key=len)).strip()
        if not longest:
            return []
        clauses.append(f'text ~ "{longest}*"')
    cql = " and ".join(clauses) + " order by created desc"

    r = S.get(f"{BASE}/rest/api/content/search",
                     params={"cql": cql, "limit": max_pages})
    r.raise_for_status()
    pages = r.json()["results"]

    def fetch(p):
        data, _ = _get_data(p["id"])
        return p, data

    with ThreadPoolExecutor(max_workers=5) as ex:
        loaded = list(ex.map(fetch, pages))

    out = []
    for p, data in loaded:
        if not data:
            continue
        entries = {}   # incident -> its entries across shifts, in shift order
        for s in SHIFTS:
            for row in data["shifts"].get(s) or []:
                entries.setdefault(row["incident"], []).append((s, row))
        for history in entries.values():
            hay = " ".join(
                str(row.get(k, "")) for _, row in history for k in
                ("incident", "ci", "status", "next_action", "assignee", "root_cause", "fix")
            ).lower()
            if not all(w in hay for w in words):
                continue
            s, row = history[-1]          # show the latest entry of that day
            row = dict(row)
            for k in ("ci", "assignee"):  # fill blanks from earlier entries
                if not row.get(k):
                    row[k] = next((r.get(k) for _, r in reversed(history) if r.get(k)), "")
            out.append({"day": data["date"], "shift": s,
                        "url": BASE + p["_links"]["webui"], **row})

    out.sort(key=lambda x: (x["day"], SHIFTS.index(x["shift"])), reverse=True)
    
    return out