import os
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from random import randint
from collections import defaultdict
from typing import List, Dict
from flask import Flask, request, redirect, render_template, url_for
from werkzeug.routing import BaseConverter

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

# ---------------------------------------------------------------------
# App + timezone
# ---------------------------------------------------------------------
TZ = ZoneInfo("America/New_York")
app = Flask(__name__)

try:
    _start_scheduler_once()
except Exception as e:
    print("⚠️ Scheduler init error (ignored during import):", e)

# ---------------------------------------------------------------------
# Regex route converter (for root /<phone> URLs)
# ---------------------------------------------------------------------
class RegexConverter(BaseConverter):
    def __init__(self, map, *items):
        super().__init__(map)
        self.regex = items[0]

app.url_map.converters["re"] = RegexConverter

# ---------------------------------------------------------------------
# Snapshot cache (READS) — keep a warm snapshot and reuse it
# ---------------------------------------------------------------------
def refresh_snapshot(force: bool = False) -> dict:
    now = time.time()
    if force or ("last_refresh" not in shared_cache) or (now - shared_cache["last_refresh"] > CACHE_TTL):
        print("🔄 Refreshing Sheets snapshot…")
        shared_cache.update(get_all_sheets_snapshot())
        shared_cache["last_refresh"] = now
    return {
        "users": shared_cache["users"],
        "memberships": shared_cache["memberships"],
        "games": shared_cache["games"],
        "rsvps": shared_cache["rsvps"],
    }

# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------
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
    try:
        return game_date.strftime("%A %b %-d")
    except Exception:
        return game_date.strftime("%A %b %d")

def _date_parts(mmddyyyy: str):
    try:
        m, d, y = map(int, mmddyyyy.split("/"))
        dt = datetime(y, m, d, tzinfo=TZ)
        return dt.strftime("%b").upper(), dt.strftime("%d").lstrip("0"), dt.strftime("%A")
    except Exception:
        return "", "", ""

def _digits(s) -> str:
    return "".join(ch for ch in str(s or "") if ch.isdigit())

def _name_from_users(phone: str, users: List[Dict]) -> str:
    """Find a display name in Users by matching phone; ignore punctuation and optional +1."""
    want = _digits(phone)
    want_last10 = want[-10:] if len(want) >= 10 else want

    for u in users:
        uphone_raw = u.get("User Phone") or u.get("Phone") or u.get("Phone Number") or ""
        up = _digits(uphone_raw)
        up_last10 = up[-10:] if len(up) >= 10 else up

        if up and (up == want or up_last10 == want_last10):
            # Prefer single Name, then First/Last, then Nickname/Display Name
            name = (u.get("Name") or "").strip()
            if name:
                return name
            first = (u.get("First") or u.get("First Name") or "").strip()
            last  = (u.get("Last")  or u.get("Last Name")  or "").strip()
            if first or last:
                return f"{first} {last}".strip()
            name = (u.get("Nickname") or u.get("Display Name") or "").strip()
            if name:
                return name
    return ""

def _gid_from_row(row: dict) -> str:
    """Return a game id from a row with many possible header spellings."""
    return str(
        row.get("Game ID")
        or row.get("GameID")
        or row.get("Game Id")
        or row.get("Game")
        or row.get("ID")
        or ""
    )

def _capacity_from_game(g: dict) -> str:
    """Return capacity from the Games sheet (your column is 'Space')."""
    return str(
        g.get("Space")            # ← your actual header
        or g.get("MaxSpace")
        or g.get("Max Slots")
        or g.get("Capacity")
        or g.get("Max")
        or g.get("Players")
        or ""
    )

# ---------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------
@app.get("/__queue")
def __queue():
    return {
        "pending": len(shared_cache.get("pending_rsvps", []))
    }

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

@app.get("/dashboard/<phone>")
def dashboard(phone: str):
    snap = refresh_snapshot()
    merged = merge_pending_over_snapshot(snap["rsvps"], shared_cache.get("pending_rsvps", []))
    my_rows = [r for r in merged if str(r.get("User Phone") or r.get("Phone")) == str(phone)]
    games_by_id = {str(g.get("Game ID")): g for g in snap["games"]}
    for r in my_rows:
        gid = _gid_from_row(r)
        game = games_by_id.get(gid, {})
        r["Game Label"] = format_game_day_label(str(game.get("Date", "")))
    return {"phone": phone, "rsvps": my_rows}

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

    # Honor anchor 'next' if provided (and keep it on-site)
    next_url = request.form.get("next", "")
    if next_url.startswith("/"):
        return redirect(next_url)

    # Fallback: default redirect, anchored to the same card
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

    # Merge pending over snapshot so the page reflects instant changes
    merged = merge_pending_over_snapshot(snap["rsvps"], shared_cache.get("pending_rsvps", []))

    # Per-game RSVP counts
    counts = defaultdict(lambda: {"In": 0, "Maybe": 0, "Out": 0, "Standby": 0})
    for r in merged:
        gid = _gid_from_row(r)
        status = (r.get("Status") or "").title()
        if status in counts[gid]:
            counts[gid][status] += 1

    # User status per game (if a phone is provided)
    status_by_game = {}
    if phone:
        for r in merged:
            if str(r.get("User Phone") or r.get("Phone")) == phone:
                status_by_game[_gid_from_row(r)] = (r.get("Status") or "").title()

    # Build the games list with the exact keys your template expects
    games = []
    for g in snap["games"]:
        gid = str(g.get("Game ID", ""))
        date_str = str(g.get("Date", ""))
        month_str, day_num, day_label = _date_parts(date_str)
        where = g.get("Where") or g.get("Field") or ""
        title = g.get("Title") or g.get("Game") or "Soccer"
        start = g.get("Start") or g.get("Time") or ""
        finish = g.get("Finish") or ""
        max_space = _capacity_from_game(g)

        # UserStatus: show "Waitlist" wording if they're Standby; include position if we can infer it
        user_status_raw = status_by_game.get(gid, "")
        user_status = user_status_raw
        if phone and user_status_raw == "Standby":
            standby_list = [
                str(r.get("User Phone") or r.get("Phone"))
                for r in merged
                if _gid_from_row(r) == gid and (r.get("Status") or "").title() == "Standby"
            ]
            pos = None
            try:
                if phone in standby_list:
                    pos = standby_list.index(phone) + 1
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
            "RSVPIn": counts[gid]["In"],
            "RSVPMaybe": counts[gid]["Maybe"],
            "RSVPOut": counts[gid]["Out"],
            "MaxSpace": max_space,
            "UserStatus": user_status,
        })

    # Compute display name (auto from Users if not provided)
    disp_name = (request.args.get("name") or "").strip()
    if not disp_name and phone:
        disp_name = _name_from_users(phone, snap["users"]) or phone

    return render_template(
        "games.html",
        games=games,
        phone=phone,
        name=disp_name,
        pending=len(shared_cache.get("pending_rsvps", [])),
    )

# Accept /<phone> at the root (only phone-like strings), redirect to /games?phone=<phone>
@app.get('/<re("[-+0-9()\\s]{3,20}"):phone>')
def root_phone_redirect(phone: str):
    return redirect(url_for("games_page", phone=phone), code=302)

# Keep supporting /games/<phone> and /games/ (redirect to canonical form)
@app.get("/games/<phone>")
def games_page_path(phone: str):
    return redirect(url_for("games_page", phone=phone), code=302)

@app.get("/games/")
def games_page_trailing():
    return redirect(url_for("games_page", **request.args), code=302)

# ---------------------------------------------------------------------
# Adaptive Background flusher — single leader only
# ---------------------------------------------------------------------
_scheduler_started = False
_scheduler_lock = threading.Lock()

def _start_scheduler_once():
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return
        # Start only once (avoid the Flask reloader double-start)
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
                            if n:
                                print(f"✅ Flushed {n} pending RSVP(s), queue was {qlen}")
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
                    sched.add_job(refresh_job, "interval", seconds=max(30, CACHE_TTL), jitter=5, max_instances=1)
                    sched.start()
                    atexit.register(lambda: sched.shutdown(wait=False))
                    _scheduler_started = True
                except Exception as e:
                    print("⚠️ Scheduler not started:", e)

if __name__ == "__main__":
    _start_scheduler_once()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=bool(os.environ.get("FLASK_DEBUG")))
