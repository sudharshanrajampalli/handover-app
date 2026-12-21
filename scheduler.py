"""Run the ServiceNow -> Confluence sync every day at 07:00, 15:00 and 23:00.

Each run syncs the shift that has just finished (default shifts, in SHIFT_TZ):
  07:00 -> Night of the previous day (22-06)
  15:00 -> Morning of today          (06-14)
  23:00 -> Afternoon of today        (14-22)

Run from the repo root:
  python scheduler.py               keep running, sync at each time
  python scheduler.py --once        sync the last finished shift now, then exit
                                    (use this from Windows Task Scheduler or cron)
  python scheduler.py --dry-run     same, but only show what would change, save nothing

Settings (read from .env or the environment):
  SYNC_TIMES   default "07:00,15:00,23:00", in the SHIFT_TZ time zone
  SHIFT_TZ     default Asia/Kolkata
  plus the CONF_* and SN_* settings the app already uses
"""
import argparse
import sys
import time as clock
from datetime import datetime, time, timedelta

from dotenv import load_dotenv

load_dotenv()  # before the app imports: app.confluence reads its settings on import

from app import confluence as cf  # noqa: E402
from app import sync               # noqa: E402


def _times():
    import os
    raw = os.environ.get("SYNC_TIMES", "07:00,15:00,23:00")
    out = []
    for part in raw.split(","):
        h, _, m = part.strip().partition(":")
        out.append(time(int(h), int(m or 0)))
    return sorted(out)


def _tz():
    return sync._zone("SHIFT_TZ", "Asia/Kolkata")


def last_finished_shift(now):
    """(day, shift) of the shift that ended most recently at or before now."""
    best = None
    for back in (0, 1, 2):
        day = (now - timedelta(days=back)).date()
        for shift in cf.SHIFTS:
            _, end = sync.shift_window(day, shift)
            if end <= now and (best is None or end > best[0]):
                best = (end, day, shift)
    return best[1], best[2]


def next_run(now):
    for add in (0, 1):
        day = (now + timedelta(days=add)).date()
        for t in _times():
            at = datetime.combine(day, t, now.tzinfo)
            if at > now:
                return at


def log(msg):
    print(f"[{datetime.now(_tz()):%Y-%m-%d %H:%M:%S %Z}] {msg}", flush=True)


def run_once(dry_run=False):
    day, shift = last_finished_shift(datetime.now(_tz()))
    log(f"Syncing {shift} shift of {day}{' (dry run, nothing saved)' if dry_run else ''}")
    try:
        r = sync.run_sync(day, shift, dry_run=dry_run)
    except Exception as e:  # keep the scheduler alive; the next run tries again
        log(f"FAILED: {type(e).__name__}: {e}")
        return False
    log(f"Pulled {r['pulled']} | added {len(r.get('added', []))} | updated {len(r.get('updated', []))} | "
        f"resolved {len(r.get('resolved', []))} | flagged {len(r.get('flagged', []))}")
    states = {}
    for row in r.get("rows", []):
        s = "Resolved" if row.get("state") == "resolved" else (row.get("sn_state") or "Open")
        states[s] = states.get(s, 0) + 1
    if states:
        log("By state: " + ", ".join(f"{k} {v}" for k, v in sorted(states.items())))
    if r.get("page_url"):
        log(f"Page: {r['page_url']}")
    return True


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--once", action="store_true", help="sync the last finished shift now and exit")
    p.add_argument("--dry-run", action="store_true", help="show what would change, save nothing")
    a = p.parse_args()

    if a.once:
        sys.exit(0 if run_once(a.dry_run) else 1)

    log("Scheduler started. Sync times: " + ", ".join(t.strftime("%H:%M") for t in _times())
        + f" ({_tz().key}). Press Ctrl+C to stop.")
    try:
        while True:
            at = next_run(datetime.now(_tz()))
            log(f"Next sync at {at:%Y-%m-%d %H:%M}")
            while datetime.now(_tz()) < at:  # short sleeps so a laptop waking up catches up
                clock.sleep(min(60, max(1, (at - datetime.now(_tz())).total_seconds())))
            run_once(a.dry_run)
    except KeyboardInterrupt:
        log("Stopped.")


if __name__ == "__main__":
    main()
