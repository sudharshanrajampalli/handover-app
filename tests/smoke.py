"""End-to-end check of the ServiceNow -> Confluence sync against fake servers (no real accounts needed).
Run from the repo root:  python -m tests.smoke
"""
import os
import threading
import time
from datetime import date

import uvicorn

os.environ.update(
    CONF_URL="http://127.0.0.1:8099/wiki", CONF_EMAIL="a@b.c", CONF_TOKEN="x",
    CONF_SPACE="T", CONF_PARENT_ID="1",
    SN_URL="http://127.0.0.1:8098", SN_USER="sync.user", SN_PASS="test-pass", SN_GROUP="App Support",
    SYNC_API_KEY="test-key", SHIFT_TZ="Asia/Kolkata",
)
os.environ.pop("SN_MOCK", None)

from tests import fake_confluence as fc            # noqa: E402
from tests import fake_servicenow as fsn           # noqa: E402

for appl, port in ((fc.app, 8099), (fsn.app, 8098)):
    threading.Thread(target=lambda a=appl, p=port: uvicorn.run(a, port=p, log_level="error"), daemon=True).start()
time.sleep(1.5)

from fastapi.testclient import TestClient          # noqa: E402
from app import confluence as cf, servicenow as sn, sync  # noqa: E402
from app.main import app                           # noqa: E402

c = TestClient(app)
KEY = {"X-API-Key": "test-key"}
DAY = "2026-12-16"


def ok(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        raise SystemExit(1)


def inc(num, pri, desc, ci, who, state="In Progress", rca="", fix="", active=True):
    return {"number": num, "priority": pri, "state": state, "short_description": desc, "cmdb_ci": ci,
            "assigned_to": who, "close_code": rca, "close_notes": fix, "active": active}


def saved(shift):
    data = cf.load_day(date.fromisoformat(DAY))
    return {r["incident"]: r for r in (data["shifts"][shift] or [])}


# ---- shift windows
s, e = sync.shift_window(date(2026, 12, 16), "Night")
ok("night shift ends next morning", (s.day, s.hour, e.day, e.hour) == (16, 22, 17, 6))
s, e = sync.shift_window(date(2026, 12, 16), "Morning")
ok("morning shift 06-14 IST", (s.hour, e.hour, str(s.utcoffset())) == (6, 14, "5:30:00"))

# ---- ServiceNow data for the Morning shift
fsn.INCIDENTS[:] = [
    inc("INC0010101", "1 - Critical", "Portal login timeouts", "Member Portal", "Soma"),
    inc("INC0010102", "2 - High", "Claims API slow", "Claims API", "Ravi Kumar"),
    inc("INC0010103", "3 - Moderate", "Disk 88 percent", "", ""),
    inc("INC0010104", "3 - Moderate", "Batch late", "Batch Scheduler", "Soma", state="Resolved",
        rca="Upstream file late", fix="Re-ran batch", active=False),
    inc("INC0010105", "4 - Low", "Grafana panel empty", "Grafana", "Anita Rao", state="Resolved", active=False),
]

ok("index page served", c.get("/").status_code == 200)
ok("sync without API key -> 401", c.post(f"/sync/{DAY}/Morning").status_code == 401)
ok("bad shift name -> 422", c.post(f"/sync/{DAY}/Evening", headers=KEY).status_code == 422)

r = c.post(f"/sync/{DAY}/Morning", headers=KEY)
ok("first sync succeeds", r.status_code == 200)
j = r.json()
ok("5 incidents pulled and added", j["pulled"] == 5 and len(j["added"]) == 5)
ok("page url returned", j["page_url"].startswith("http://127.0.0.1:8099/wiki/spaces/"))
rows = saved("Morning")
ok("resolved with notes -> resolved row", rows["INC0010104"]["state"] == "resolved"
   and rows["INC0010104"]["root_cause"] == "Upstream file late")
ok("resolved without notes -> open + flagged", rows["INC0010105"]["state"] == "open"
   and sync.FLAG in rows["INC0010105"]["status"] and "INC0010105" in j["flagged"])
ok("blank CI / assignee filled", rows["INC0010103"]["ci"] == sync.NO_CI
   and rows["INC0010103"]["assignee"] == sync.NO_ASSIGNEE)
ok("ServiceNow state stored", rows["INC0010101"]["sn_state"] == fsn.INCIDENTS[0]["state"]
   and rows["INC0010105"]["sn_state"] == "Resolved")
ok("no internal fields stored", all("snow_resolved" not in r for r in rows.values()))
pid = next(iter(fc.PAGES))
ok("page body has the table", "INC0010101" in fc.PAGES[pid]["body"] and "RESOLVED" in fc.PAGES[pid]["body"])
ok("page shows State column", "<th>State</th>" in fc.PAGES[pid]["body"]
   and f"<td>{fsn.INCIDENTS[0]['state']}</td>" in fc.PAGES[pid]["body"])
ok("incident labels set", {"handover-day", "inc0010101"} <= fc.LABELS[pid])
q = [x[0] for x in fsn.CALLS]
ok("group filter and resolved-window query sent", any("assignment_group.name=App Support" in x for x in q)
   and any("resolved_atBETWEENjavascript:gs.dateGenerate(" in x for x in q))

# ---- people edit the shift in the app (rows must pass the app's validation)
edited = []
for r in rows.values():
    r = dict(r)
    if r["incident"] == "INC0010101":
        r["next_action"] = "Check IdP logs with vendor"
    edited.append(r)
edited.append({"priority": "P3", "incident": "CHG0040001", "ci": "Firewall", "status": "Rule change tonight",
               "next_action": "Watch alerts", "assignee": "Soma", "state": "open", "root_cause": "", "fix": ""})
ok("app save of synced rows passes validation", c.put(f"/shift/{DAY}/Morning", json={"rows": edited}).status_code == 200)
ok("app save keeps ServiceNow state", saved("Morning")["INC0010102"]["sn_state"] == fsn.INCIDENTS[1]["state"])

# ---- ServiceNow changes, second sync
fsn.INCIDENTS[0]["priority"] = "2 - High"
fsn.INCIDENTS[0]["short_description"] = "Portal login timeouts, vendor engaged"
fsn.INCIDENTS[1]["state"] = "On Hold"
fsn.INCIDENTS[4].update(close_code="Plugin incompatible", close_notes="Rolled back plugin")
fsn.INCIDENTS.append(inc("INC0010106", "2 - High", "VPN drops", "VPN", "Ravi Kumar"))

v_before = fc.PAGES[pid]["v"]
r = c.post(f"/sync/{DAY}/Morning/preview", json={"rows": edited})
ok("preview returns merged rows", r.status_code == 200 and r.json()["dry_run"] and len(r.json()["rows"]) == 7)
ok("preview saves nothing", fc.PAGES[pid]["v"] == v_before)

r = c.post(f"/sync/{DAY}/Morning", headers=KEY)
j = r.json()
rows = saved("Morning")
ok("second sync succeeds", r.status_code == 200)
ok("new incident added", j["added"] == ["INC0010106"] and "INC0010106" in rows)
ok("priority and status refreshed", rows["INC0010101"]["priority"] == "P2"
   and rows["INC0010101"]["status"] == "Portal login timeouts, vendor engaged")
ok("ServiceNow state refreshed", rows["INC0010102"]["sn_state"] == "On Hold")
ok("next action typed by a person kept", rows["INC0010101"]["next_action"] == "Check IdP logs with vendor")
ok("flagged row resolved once notes arrive", rows["INC0010105"]["state"] == "resolved"
   and sync.FLAG not in rows["INC0010105"]["status"] and j["resolved"] == ["INC0010105"])
ok("hand-typed row left alone", rows["CHG0040001"]["next_action"] == "Watch alerts")
ok("rows sorted by priority", [r["priority"] for r in cf.get_shift(date.fromisoformat(DAY), "Morning")["rows"]]
   == sorted(r["priority"] for r in rows.values()))

# ---- carry-over into the next shift
r = c.post(f"/sync/{DAY}/Afternoon", headers=KEY)
aft = saved("Afternoon")
ok("afternoon gets carried-over hand-typed row", "CHG0040001" in aft and aft["CHG0040001"]["next_action"] == "Watch alerts")
ok("morning untouched by afternoon sync", "CHG0040001" in saved("Morning"))

# ---- conflict: someone saves between our read and write -> re-read and retry
real_write, hits = cf._write, []


def racing_write(page_id, *a):
    if not hits:
        hits.append(1)
        val, ver = fc.PROPS[(page_id, "handover")]
        fc.PROPS[(page_id, "handover")] = (val, ver + 1)
    return real_write(page_id, *a)


cf._write = racing_write
r = c.post(f"/sync/{DAY}/Night", headers=KEY)
cf._write = real_write
ok("conflict retried and saved", r.status_code == 200 and hits and saved("Night"))

# ---- paging
sn.PAGE_SIZE = 2
fsn.CALLS.clear()
r = c.post(f"/sync/{DAY}/Night/preview")
ok("paging follows offsets", r.status_code == 200 and {o for _, o in fsn.CALLS} >= {0, 2, 4}
   and r.json()["pulled"] == 6)
sn.PAGE_SIZE = 200

# ---- errors
os.environ["SN_PASS"] = "wrong"
r = c.post(f"/sync/{DAY}/Night", headers=KEY)
ok("bad ServiceNow password -> clear 502", r.status_code == 502 and "ServiceNow rejected" in r.json()["detail"])
os.environ["SN_PASS"] = "test-pass"
os.environ["SN_URL"] = "http://127.0.0.1:1"
r = c.post(f"/sync/{DAY}/Night", headers=KEY)
ok("ServiceNow down -> clear 502", r.status_code == 502 and "ServiceNow" in r.json()["detail"])
os.environ["SN_URL"] = "http://127.0.0.1:8098"
del os.environ["SN_USER"]
r = c.post(f"/sync/{DAY}/Night", headers=KEY)
ok("missing ServiceNow settings -> 503", r.status_code == 503 and "SN_USER" in r.json()["detail"])
os.environ["SN_USER"] = "sync.user"

# ---- mock mode
os.environ["SN_MOCK"] = "1"
r = c.post("/sync/2026-12-17/Morning/preview", json={"rows": []})
ok("SN_MOCK=1 works without ServiceNow", r.status_code == 200 and r.json()["pulled"] == len(sn.MOCK_TICKETS))
del os.environ["SN_MOCK"]

print("ALL GOOD")
