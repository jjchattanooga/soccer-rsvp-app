import os
import threading
import time
from datetime import datetime, timedelta
from random import randint
from typing import List, Dict
from zoneinfo import ZoneInfo

from flask import Flask, request, redirect, render_template, url_for

from sheets import (
    shared_cache,
    CACHE_TTL,
    get_all_sheets_snapshot,
    merge_pending_over_snapshot,
    enqueue_rsvp,
    flush_pending_rsvps,
    per_game_lock,
    VALID_STATUSES,
)

TZ = ZoneInfo("America/New_York")

app = Flask(__name__)
print("app.py loaded: build signature A1")

# --------------------------------------------
# Debug helpers (optional but handy)
# --------------------------------------------
@app.get("/__queue")
def __queue():
    """Quick peek at current pending queue length."""
    return {"pending": len(shared_cache.get("pending_rsvps", []))}


# --------------------------------------------
# Cache refresh (READS) — keep a warm snapshot
# --------------------------------------------
def refresh_snapshot(force: bool = False) -> dict:
    now = time.time()
    if force or ("last_refresh" not in shared_cache) or (now - shared_cache["last_refresh"] > CACHE_TTL):
        print("🔄 Refreshing Sheets snapshot…")
        shared_cache.update(get_all_sheets_snapshot())
        shared_cache["last_refresh"] = now

        # Build phone→name index for O(1) lookups
        shared_cache["phone_index"] = _build_phone_index(shared_cache["users"])
        print(f"📞 Built phone index with {len(shared_cache['phone_index'])} entries")
    return {
        "users": shared_cache["users"],
        "memberships": shared_cache["memberships"],
        "games": shared_cache["games"],
        "rsvps": shared_cache["rsvps"],
    }
#Google API connection tests

@app.get("/__gs/info")
def gs_info():
    """Read-only health: shows service account email, sheet title, worksheet names, and a sample cell."""
    try:
        import json, gspread, os
        from google.oauth2.service_account import Credentials

        # Locate credentials
        cred_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "credentials.json")
        exists = os.path.exists(cred_path)

        # Try to load client_email (without exposing private key)
        client_email = None
        if exists:
            with open(cred_path, "r") as f:
                data = json.load(f)
                client_email = data.get("client_email")

        # Build creds + client
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_file(cred_path, scopes=scopes)
        gc = gspread.authorize(creds)

        # Open sheet by key
        key = os.environ.get("SPREADSHEET_KEY")
        sh = gc.open_by_key(key)

        # Gather info
        wss = sh.worksheets()
        ws_titles = [ws.title for ws in wss]

        # Try to read a small thing (A1 from Users, Games, RSVP if present)
        sample = {}
        for name in ("Users", "Games", "RSVP"):
            try:
                ws = sh.worksheet(name)
                sample[name] = ws.acell("A1").value
            except Exception as e:
                sample[name] = f"(no {name} or read failed: {e})"

        return {
            "cred_path": cred_path,
            "cred_exists": exists,
            "client_email": client_email,
            "sheet_key": key,
            "sheet_title": sh.title,
            "worksheets": ws_titles,
            "samples": sample,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500


@app.post("/__gs/write_test")
def gs_write_test():
    """Write test (protected): appends a heartbeat row to RSVP. Requires X-App-Secret header."""
    import os, time
    secret = request.headers.get("X-App-Secret")
    if secret != os.environ.get("APP_SECRET"):
        return {"ok": False, "error": "Unauthorized"}, 401
    try:
        import gspread
        from google.oauth2.service_account import Credentials

        cred_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "credentials.json")
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_file(cred_path, scopes=scopes)
        gc = gspread.authorize(creds)

        key = os.environ.get("SPREADSHEET_KEY")
        sh = gc.open_by_key(key)

        try:
            ws = sh.worksheet("RSVP")
        except Exception:
            # create a DebugRSVP sheet if RSVP doesn't exist
            try:
                ws = sh.add_worksheet(title="DebugRSVP", rows=200, cols=10)
            except Exception:
                ws = sh.worksheet("DebugRSVP")

        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        ws.append_row(["HEALTH", "TEST", "OK", ts], value_input_option="RAW")
        return {"ok": True, "wrote": ["HEALTH", "TEST", "OK", ts], "worksheet": ws.title}
    except Exception as e:
        return {"ok": False, "error": str(e)}, 500


# --------------------------------------------
# Helpers
# --------------------------------------------
def format_game_day_label(mmddyyyy: str) -> str:
    try:
        m, d, y = map(int, mmddyyyy.split("/"))
        game_date = datetime(y, m, d, tzinfo=TZ).date()
    except Exception:
        return mmddyyyy
    today = datetime.now(TZ).date()
    delta = (game_date - today).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Tomorrow"
    # some platforms don't support %-d
    try:
        return game_date.strftime("%A %b %-d")
    except Exception:
        return game_date.strftime("%A %b %d")


def _date_parts(mmddyyyy: str):
    try:
        m, d, y = map(int, mmddyyyy.split("/"))
        dt = datetime(y, m, d, tzinfo=TZ)
        month_str = dt.strftime("%b").upper()
        day_num = dt.strftime("%d").lstrip("0")
        day_label = dt.strftime("%A")
        return month_str, day_num, day_label
    except Exception:
        return "", "", ""


def _digits(s) -> str:
    return "".join(ch for ch in str(s or "") if ch.isdigit())


def _build_phone_index(users: List[Dict]) -> Dict[str, str]:
    """Build a phone→name index for O(1) lookups. Returns dict keyed by last 10 digits."""
    index = {}
    for u in users:
        uphone_raw = u.get("User Phone") or u.get("Phone") or u.get("Phone Number") or ""
        up = _digits(uphone_raw)
        up_last10 = up[-10:] if len(up) >= 10 else up

        if not up:
            continue

        # Extract display name
        name = (u.get("Name") or "").strip()
        if not name:
            first = (u.get("First") or u.get("First Name") or "").strip()
            last = (u.get("Last") or u.get("Last Name") or "").strip()
            if first or last:
                name = f"{first} {last}".strip()
        if not name:
            name = (u.get("Nickname") or u.get("Display Name") or "").strip()

        if name:
            # Store both full number and last 10 for matching flexibility
            if up:
                index[up] = name
            if up_last10:
                index[up_last10] = name

    return index


def _name_from_users(phone: str, users: List[Dict]) -> str:
    """Find a display name by phone using cached index (O(1) lookup)."""
    # Try to use cached phone index first
    phone_index = shared_cache.get("phone_index", {})
    if phone_index:
        want = _digits(phone)
        want_last10 = want[-10:] if len(want) >= 10 else want

        # Try full number first, then last 10
        if want and want in phone_index:
            return phone_index[want]
        if want_last10 and want_last10 in phone_index:
            return phone_index[want_last10]

    # Fallback to linear search if index not available (shouldn't happen in practice)
    want = _digits(phone)
    want_last10 = want[-10:] if len(want) >= 10 else want

    for u in users:
        uphone_raw = u.get("User Phone") or u.get("Phone") or u.get("Phone Number") or ""
        up = _digits(uphone_raw)
        up_last10 = up[-10:] if len(up) >= 10 else up

        if up and (up == want or up_last10 == want_last10):
            name = (u.get("Name") or "").strip()
            if name:
                return name
            first = (u.get("First") or u.get("First Name") or "").strip()
            last = (u.get("Last") or u.get("Last Name") or "").strip()
            if first or last:
                return f"{first} {last}".strip()
            name = (u.get("Nickname") or u.get("Display Name") or "").strip()
            if name:
                return name
    return ""


# --------------------------------------------
# Routes
# --------------------------------------------
@app.get("/")
def index():
    snap = refresh_snapshot()
    return {
        "users": len(snap["users"]),
        "memberships": len(snap["memberships"]),
        "games": len(snap["games"]),
        "rsvps_snapshot": len(snap["rsvps"]),
        "pending_rsvps": len(shared_cache.get("pending_rsvps", [])),
        "last_refresh": shared_cache.get("last_refresh"),
    }


@app.post("/rsvp")
def rsvp():
    phone = str(request.form.get("phone", "")).strip()
    game_id = str(request.form.get("game_id", "")).strip()
    desired_status = (request.form.get("status") or request.form.get("rsvp") or "").strip().title()

    if desired_status not in VALID_STATUSES:
        return {"ok": False, "error": f"Invalid status. Allowed: {sorted(VALID_STATUSES)}"}, 400
    if not phone or not game_id:
        return {"ok": False, "error": "Missing phone or game_id"}, 400

    with per_game_lock(game_id):
        enqueue_rsvp(phone=phone, game_id=game_id, status=desired_status)

    # honor 'next' anchor if provided (keep it on-site)
    next_url = request.form.get("next", "")
    if next_url.startswith("/"):
        return redirect(next_url)

    # fallback: return to games page anchored to the same card
    return redirect(url_for("games_page", phone=phone) + f"#game-{game_id}")


@app.post("/admin/flush")
def admin_flush():
    secret = request.headers.get("X-App-Secret")
    if secret != os.environ.get("APP_SECRET"):
        return {"ok": False, "error": "Unauthorized"}, 401
    flushed = flush_pending_rsvps()
    return {"ok": True, "flushed": flushed}


@app.get("/games")
def games_page():
    phone = (request.args.get("phone") or "").strip()
    snap = refresh_snapshot()

    # Merge pending so the page reflects instant changes
    merged = merge_pending_over_snapshot(snap["rsvps"], shared_cache.get("pending_rsvps", []))

    # Per-game RSVP counts
    counts = {}
    for r in merged:
        gid = str(r.get("Game ID", ""))
        status = (r.get("Status") or "").title()
        if gid not in counts:
            counts[gid] = {"In": 0, "Maybe": 0, "Out": 0, "Standby": 0}
        if status in counts[gid]:
            counts[gid][status] += 1

    # User status per game (if a phone is provided)
    status_by_game = {}
    if phone:
        for r in merged:
            if _digits(r.get("User Phone"))[-10:] == _digits(phone)[-10:]:
                status_by_game[str(r.get("Game ID"))] = (r.get("Status") or "").title()

    # Build the games list for the template
    games = []
    for g in snap["games"]:
        gid = str(g.get("Game ID", ""))
        date_str = str(g.get("Date", ""))
        month_str, day_num, day_label = _date_parts(date_str)
        where = g.get("Where") or g.get("Field") or ""
        title = g.get("Title") or g.get("Game") or "Soccer"
        start = g.get("Start") or g.get("Time") or ""
        finish = g.get("Finish") or ""
        max_space = g.get("Space") or g.get("MaxSpace") or g.get("Max") or g.get("Capacity") or ""

        # UserStatus: show "Waitlist" wording if they're Standby; include position if we can infer it
        user_status_raw = status_by_game.get(gid, "")
        user_status = user_status_raw
        if phone and user_status_raw == "Standby":
            standby_list = [
                _digits(r.get("User Phone"))[-10:]
                for r in merged
                if str(r.get("Game ID")) == gid and (r.get("Status") or "").title() == "Standby"
            ]
            me = _digits(phone)[-10:]
            pos = None
            try:
                pos = standby_list.index(me) + 1 if me in standby_list else None
            except ValueError:
                pos = None
            user_status = f"Waitlist #{pos}" if pos else "Waitlist"

        games.append({
            "MonthStr": month_str,
            "DayNum": day_num,
            "Where": where,
            "Title": title,
            "DayLabel": day_label,
            "Start": start,
            "Finish": finish,
            "Game ID": gid,
            "RSVPIn": counts.get(gid, {}).get("In", 0),
            "RSVPMaybe": counts.get(gid, {}).get("Maybe", 0),
            "RSVPOut": counts.get(gid, {}).get("Out", 0),
            "MaxSpace": max_space,
            "UserStatus": user_status,
        })

    disp_name = (request.args.get("name") or "").strip()
    if not disp_name and phone:
        disp_name = _name_from_users(phone, snap["users"]) or ""

    return render_template(
        "games.html",
        games=games,
        phone=phone,
        name=disp_name,
        pending=len(shared_cache.get("pending_rsvps", [])),
    )


# Accept /<phone> at the root (only phone-like strings), redirect to /games?phone=<phone>
from werkzeug.routing import BaseConverter
class RegexConverter(BaseConverter):
    def __init__(self, map, *items):
        super().__init__(map)
        self.regex = items[0]
app.url_map.converters['re'] = RegexConverter

@app.get('/<re("[-+0-9()\\s]{3,20}"):phone>')
def root_phone_redirect(phone: str):
    return redirect(url_for("games_page", phone=phone), code=302)

# Keep supporting /games/<phone> but redirect to the canonical form
@app.get("/games/<phone>")
def games_page_path(phone: str):
    return redirect(url_for("games_page", phone=phone), code=302)

# Handle trailing slash on /games/
@app.get("/games/")
def games_page_trailing():
    return redirect(url_for("games_page", **request.args), code=302)


# --------------------------------------------
# Adaptive Background flusher — single leader
# --------------------------------------------
_scheduler_started = False
_scheduler_lock = threading.Lock()

def _start_scheduler_once():
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return
        # Run only once per process; in debug, Werkzeug reloads the child with this flag
        if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not app.debug:
            if os.environ.get("SCHEDULER_LEADER", "1") == "1":
                try:
                    from apscheduler.schedulers.background import BackgroundScheduler
                    import atexit

                    sched = BackgroundScheduler()

                    def flush_job():
                        try:
                            qlen = len(shared_cache.get("pending_rsvps", []))
                            bs = 64 if qlen < 50 else 128 if qlen < 200 else 256
                            n = flush_pending_rsvps(max_batch_size=bs)
                            print(f"🧰 flush_job ran: wrote={n}, qlen_before={qlen}")
                        except Exception as e:
                            print("⚠️ Flush error:", e)
                        finally:
                            reschedule()

                    def refresh_job():
                        try:
                            refresh_snapshot(force=True)
                        except Exception as e:
                            print("⚠️ Snapshot refresh error:", e)

                    def reschedule():
                        qlen = len(shared_cache.get("pending_rsvps", []))
                        if qlen > 200:
                            delay = randint(3, 5)
                        elif qlen > 0:
                            delay = randint(8, 12)
                        else:
                            delay = randint(15, 25)
                        run_at = datetime.now(TZ) + timedelta(seconds=delay)
                        sched.add_job(flush_job, "date", run_date=run_at)

                    # Kick off first run
                    reschedule()
                    # Keep the snapshot fresh
                    sched.add_job(
                        refresh_job,
                        "interval",
                        seconds=max(30, CACHE_TTL),
                        jitter=5,
                        max_instances=1,
                    )
                    sched.start()
                    atexit.register(lambda: sched.shutdown(wait=False))
                    _scheduler_started = True
                    print("✅ Scheduler started")
                except Exception as e:
                    print("⚠️ Scheduler not started:", e)


# IMPORTANT: kick the scheduler AFTER its function is defined (Flask 3.x & Gunicorn friendly)
# IMPORTANT: kick the scheduler AFTER its function is defined (Flask 3.x & Gunicorn friendly)
try:
    _start_scheduler_once()
    print("🔔 scheduler tail-kick invoked")
except Exception as e:
    print("⚠️ Scheduler init error:", e)



if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=bool(os.environ.get("FLASK_DEBUG")))
