# handover-app

Shift handover for the support team. One Confluence page per day, with a table each for the
Morning, Afternoon and Night shifts. Incidents are pulled from ServiceNow, and the app writes
the result straight to Confluence.

## What it does
- **Automated sync:** `POST /sync/{day}/{shift}` pulls the shift's incidents from ServiceNow, merges
  them into the shift and saves to the day's Confluence page in one call. It needs an `X-API-Key` header.
- **Pull button in the app:** "Pull from ServiceNow" uses the same merge rules as a preview,
  applied to what is on screen. Nothing is saved until you click Save.
- Open items carry over to the next shift, every incident number becomes a page label, and search works across days.

### Merge rules
| ServiceNow says | What happens to the row |
|---|---|
| New incident | Row added |
| Incident already in the shift | Priority, CI, status, assignee refreshed. Next action and notes typed by people are kept |
| Resolved, with root cause and fix | Row marked resolved |
| Resolved, root cause or fix empty | Row stays open, status gets `[Resolved in ServiceNow: add root cause and fix, then mark resolved]` |
| (incident typed by hand, not in ServiceNow) | Left alone |
| (row already resolved in the app) | Never reopened |

ServiceNow is asked for **all active incidents** for the group plus **incidents resolved during the shift window**.

## Settings (Codespaces secrets, never commit them)
GitHub > Settings > Codespaces > Secrets > give this repo access. Restart the Codespace after adding.

| Name | Value |
|---|---|
| `CONF_URL` | Cloud: `https://name.atlassian.net/wiki`. Data Center: base URL without `/wiki` |
| `CONF_EMAIL` | Atlassian email (Cloud only) |
| `CONF_TOKEN` | Cloud: API token. Data Center: Personal Access Token |
| `CONF_AUTH_MODE` | `cloud` (default) or `datacenter` |
| `CONF_SPACE` | Space key of the handover space |
| `CONF_PARENT_ID` | Page ID of the parent page the day pages go under |
| `SN_URL` | `https://devXXXXX.service-now.com` |
| `SN_USER` / `SN_PASS` | ServiceNow integration user (see below) |
| `SN_GROUP` | Optional. Assignment group name, e.g. `App Support` |
| `SN_TZ` | Time zone on the `SN_USER` profile in ServiceNow (default `UTC`). Must match, date filters use it |
| `SN_RCA_FIELD` | Field used as root cause (default `close_code`; many instances use `u_root_cause`) |
| `SN_FIX_FIELD` | Field used as fix (default `close_notes`) |
| `SHIFT_TZ` | Time zone the shifts are in (default `Asia/Kolkata`) |
| `SHIFT_HOURS` | Default `Morning=06-14,Afternoon=14-22,Night=22-06`. Night ends the next morning |
| `SYNC_API_KEY` | Long random string. Callers of `/sync` send it as `X-API-Key`. Make one with `python -c "import secrets;print(secrets.token_urlsafe(32))"` |
| `SN_MOCK` | `1` = use built-in sample tickets, no ServiceNow call |

### ServiceNow test user
1. On your test/PDI instance create a user (e.g. `handover.sync`) with **Web service access only** ticked.
2. Give it read-only access to incidents: role `itil` on a test instance, or `snc_read_only` + `itil` for read-only.
3. Set its time zone and put the same value in `SN_TZ`.
4. A PDI hibernates when unused. If the sync says "did not return JSON", open the instance in a browser to wake it.

Later, for production, swap basic auth for OAuth client credentials. Only `_cfg()`/`_get()` in `app/servicenow.py` change.

## Run
```
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Sync a shift on demand:
```
curl -X POST -H "X-API-Key: $SYNC_API_KEY" http://localhost:8000/sync/2026-12-16/Morning
# preview only, nothing saved:
curl -X POST -H "X-API-Key: $SYNC_API_KEY" "http://localhost:8000/sync/2026-12-16/Morning?dry_run=true"
```
The response lists what was `added`, `updated`, `resolved` and `flagged`, plus the `page_url`.

### Daily sync at 07:00, 15:00 and 23:00
`scheduler.py` syncs the shift that just ended: 07:00 the previous day's Night, 15:00 Morning, 23:00 Afternoon
(times in `SHIFT_TZ`; change them with `SYNC_TIMES`, e.g. `07:00,15:00,23:00`). It reads `.env` itself.
```
python scheduler.py             # keeps running, syncs at each time (Ctrl+C to stop)
python scheduler.py --once      # sync the last finished shift now and exit (for Task Scheduler / cron)
python scheduler.py --dry-run   # preview only, nothing saved
```
It only syncs while the machine is on and the command is running. A failed run is logged and the next run goes ahead.

## Test without ServiceNow or Confluence
```
python -m tests.smoke
```
This starts a fake Confluence and a fake ServiceNow and checks the whole flow: first sync, edits kept on re-sync,
resolve and flag rules, carry-over, version conflicts, paging, and error messages.

## Endpoints
| Method | Path | |
|---|---|---|
| POST | `/sync/{day}/{shift}` | Pull + merge + save to Confluence (API key) |
| POST | `/sync/{day}/{shift}/preview` | Pull + merge, nothing saved. Optional body `{"rows": [...]}` |
| GET | `/shift/{day}/{shift}` | Rows of a shift (or carry-over) |
| PUT | `/shift/{day}/{shift}` | Save rows from the app |
| GET | `/pull` | Raw active incidents (kept for compatibility) |
| GET | `/search?q=` | Search incident rows across days |
| GET | `/health` | Liveness check |

## Known limits
- The app UI has no login yet. Only `/sync` (which writes) is protected by the API key; the preview and the UI's Save are open
  to anyone who can reach the app, same as before.
- All Confluence edits appear under the token's account.
- Sync is on demand. To run it at each shift end, call `/sync` from a scheduler (GitHub Action cron, server cron).
