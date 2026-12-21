"""Tiny stand-in for the ServiceNow Table API (incident table only)."""
import base64
import json

from fastapi import FastAPI, Request, Response

app = FastAPI()
USER, PASS = "sync.user", "test-pass"
INCIDENTS = []      # tests fill this; each dict has the display-value fields plus "active"
CALLS = []          # (query, offset) of every call, for assertions


def J(obj, code=200):
    return Response(json.dumps(obj), code, media_type="application/json")


@app.get("/api/now/table/incident")
def incident(request: Request, sysparm_query: str = "", sysparm_limit: int = 10, sysparm_offset: int = 0):
    auth = request.headers.get("authorization", "")
    if auth != "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode():
        return J({"error": {"message": "User Not Authenticated"}}, 401)
    CALLS.append((sysparm_query, sysparm_offset))
    if sysparm_query.startswith("active=true"):
        rows = [i for i in INCIDENTS if i["active"]]
    else:   # resolved-in-window query; the fake ignores the dates
        rows = [i for i in INCIDENTS if not i["active"]]
    page = rows[sysparm_offset:sysparm_offset + sysparm_limit]
    return J({"result": [{k: v for k, v in i.items() if k != "active"} for i in page]})
