import os
import re
import secrets
from datetime import date
from pathlib import Path
from typing import Literal

import requests
from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, field_validator, model_validator

from app.confluence import (SHIFTS, Conflict, get_shift, save_shift,
                            search_handovers, search_incidents, get_handover)
from app.servicenow import ServiceNowError, pull_incidents
from app.sync import run_sync

app = FastAPI(title="Handover App")
STATIC = Path(__file__).parent / "static"


class Row(BaseModel):
    priority: Literal["P1", "P2", "P3", "P4"]
    incident: str
    ci: str = ""
    status: str
    next_action: str = ""
    assignee: str = ""
    sn_state: str = ""          # state in ServiceNow (New, In Progress, On Hold...), set by sync
    state: Literal["open", "resolved"] = "open"
    root_cause: str = ""
    fix: str = ""

    @field_validator("incident")
    @classmethod
    def check_incident(cls, v):
        v = v.strip().upper()
        if not re.fullmatch(r"[A-Z]{3,4}\d{5,10}", v):
            raise ValueError("Incident number should look like INC0012345")
        return v

    @model_validator(mode="after")
    def check_rest(self):
        if not self.ci.strip():
            raise ValueError("Configuration item (service name) is required")
        if not self.assignee.strip():
            raise ValueError("Assigned To is required")
        if self.state == "resolved" and not (self.root_cause.strip() and self.fix.strip()):
            raise ValueError("Root cause and fix are required when resolving")
        return self

class ShiftIn(BaseModel):
    rows: list[Row]

    @model_validator(mode="after")
    def no_duplicates(self):
        nums = [r.incident for r in self.rows]
        if len(nums) != len(set(nums)):
            raise ValueError("Same incident number appears twice in this shift")
        return self


def _day(s):
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise HTTPException(422, "Date must be YYYY-MM-DD")


def _shift(s):
    if s not in SHIFTS:
        raise HTTPException(422, f"Shift must be one of {SHIFTS}")
    return s


def _sn_errors(fn, *a, **kw):
    """Turn ServiceNow / Confluence failures into clear HTTP errors."""
    try:
        return fn(*a, **kw)
    except ServiceNowError as e:
        raise HTTPException(503, str(e))
    except Conflict:
        raise HTTPException(409, "Someone else saved at the same time, try again")
    except ValueError as e:
        raise HTTPException(422, str(e))
    except requests.HTTPError as e:
        resp = e.response
        code = resp.status_code if resp is not None else "?"
        who = "ServiceNow" if resp is not None and "/api/now/" in resp.url else "Confluence"
        if code in (401, 403):
            raise HTTPException(502, f"{who} rejected the login or permissions ({code}). Check the credentials.")
        raise HTTPException(502, f"{who} returned {code}")
    except requests.RequestException as e:
        url = getattr(e.request, "url", "") or ""
        who = "ServiceNow" if "/api/now/" in url else "Confluence"
        raise HTTPException(502, f"Could not reach {who}")


def require_api_key(x_api_key: str = Header("", alias="X-API-Key")):
    """/sync writes to Confluence, so it needs the SYNC_API_KEY secret in an X-API-Key header."""
    expected = os.environ.get("SYNC_API_KEY", "")
    if not expected:
        raise HTTPException(503, "SYNC_API_KEY is not set on the server, so saving sync is disabled")
    if not secrets.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(401, "Missing or wrong X-API-Key")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/shift/{day}/{shift}")
def read_shift(day: str, shift: str):
    return _sn_errors(get_shift, _day(day), _shift(shift))


@app.get("/pull")
def pull():
    """Active ServiceNow incidents only (kept for compatibility; the UI now uses /sync?dry_run=true)."""
    return _sn_errors(pull_incidents)


@app.post("/sync/{day}/{shift}/preview")
def sync_preview(day: str, shift: str, rows: list[dict] | None = Body(None, embed=True)):
    """Dry run: pull ServiceNow and merge, nothing is saved.
    Send {"rows": [...]} to merge into the rows being edited in the browser;
    without a body it merges into what is saved in Confluence."""
    return _sn_errors(run_sync, _day(day), _shift(shift), dry_run=True, base_rows=rows)


@app.post("/sync/{day}/{shift}", dependencies=[Depends(require_api_key)])
def sync(day: str, shift: str, dry_run: bool = False):
    """Pull the shift's incidents from ServiceNow and save them to the day's Confluence page."""
    return _sn_errors(run_sync, _day(day), _shift(shift), dry_run=dry_run)


@app.put("/shift/{day}/{shift}")
def write_shift(day: str, shift: str, body: ShiftIn):
    _sn_errors(save_shift, _day(day), _shift(shift), [r.model_dump() for r in body.rows])
    return {"ok": True}


@app.get("/handover")
def search(q: str | None = None, label: str | None = None):
    return _sn_errors(search_handovers, q=q, label=label)


@app.get("/handover/{page_id}")
def read(page_id: str):
    if not re.fullmatch(r"\d{1,20}", page_id):
        raise HTTPException(422, "Bad page id")
    return _sn_errors(get_handover, page_id)


@app.get("/search")
def search_incident_rows(q: str):
    return _sn_errors(search_incidents, q)


@app.get("/health")
def health():
    return {"ok": True}
