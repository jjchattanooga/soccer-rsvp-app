from flask import Flask, render_template, request, redirect
from sheets import shared_cache, get_all_sheets, get_worksheet, CACHE_TTL
from datetime import datetime, timedelta
import time

app = Flask(__name__)

# Use the module-level shared_cache (global) instead of g.sheets_data
def get_all_sheets(force_refresh=False):
    now = time.time()
    # Check if our global cache is stale or missing
    if force_refresh or ("last_refresh" not in shared_cache) or (now - shared_cache["last_refresh"] > CACHE_TTL):
        time.sleep(1)  # optional: slow down if needed
        shared_cache["users"] = get_worksheet("Users").get_all_records()
        shared_cache["memberships"] = get_worksheet("Memberships").get_all_records()
        shared_cache["games"] = get_worksheet("Games").get_all_records()
        shared_cache["rsvps"] = get_worksheet("RSVP").get_all_records()
        shared_cache["last_refresh"] = now
    return {
        "users": shared_cache["users"],
        "memberships": shared_cache["memberships"],
        "games": shared_cache["games"],
        "rsvps": shared_cache["rsvps"],
    }

def get_name_for_phone(users, phone):
    for user in users:
        if str(user["Phone"]) == str(phone):
            return user.get("Name", phone)
    return phone

def get_leagues_for_phone(memberships, phone):
    phone = str(phone)
    return [
        row["League ID"]
        for row in memberships
        if str(row["User Phone"]) == phone and str(row["Approved?"]).strip().lower() == "true"
    ]

def format_game_day_label(game_date):
    today = datetime.today().date()
    day_diff = (game_date.date() - today).days

    if day_diff == 0:
        return "Today"
    elif day_diff == 1:
        return "Tomorrow"
    elif 1 < day_diff < 7:
        return f"This {game_date.strftime('%A')}"
    elif 7 <= day_diff < 14:
        return f"Next {game_date.strftime('%A')}"
    else:
        return game_date.strftime('%A')

def get_games_for_leagues(games, rsvps, league_ids):
    filtered_games = []
    for g in games:
        if not g.get("Date") or g["League ID"] not in league_ids:
            continue
        g["Where"] = g.get("Where", "")
        status = g.get("Status", "").lower()
        if status not in ["taking rsvp", "taking reserves"]:
            continue
        try:
            game_date = datetime.strptime(g["Date"], "%m/%d/%Y")
        except:
            continue
        g["ParsedDate"] = game_date  # for sorting
        game_id = g["Game ID"]
        game_rsvps = [r for r in rsvps if r["Game ID"] == game_id]
        g["RSVPIn"] = sum(1 for r in game_rsvps if r["Status"] == "In")
        g["RSVPMaybe"] = sum(1 for r in game_rsvps if r["Status"] == "Maybe")
        g["RSVPOut"] = sum(1 for r in game_rsvps if r["Status"] == "Out")
        g["MaxSpace"] = int(g.get("Space", 0))
        g["DayLabel"] = format_game_day_label(game_date)
        g["MonthStr"] = game_date.strftime("%b").upper()
        g["DayNum"] = game_date.strftime("%d")
        filtered_games.append(g)
    filtered_games.sort(key=lambda g: g["ParsedDate"])
    return filtered_games

def get_user_rsvps(rsvps, phone):
    phone = str(phone)
    return {
        row["Game ID"]: row["Status"]
        for row in rsvps
        if str(row.get("Phone") or row.get("User Phone", "")) == phone
    }

@app.route("/<phone>")
def dashboard(phone):
    phone = str(phone)
    sheets = get_all_sheets()
    name = get_name_for_phone(sheets["users"], phone)
    leagues = get_leagues_for_phone(sheets["memberships"], phone)
    games = get_games_for_leagues(sheets["games"], sheets["rsvps"], leagues)
    user_rsvps = get_user_rsvps(sheets["rsvps"], phone)
    for g in games:
        game_id = g["Game ID"]
        current_in = [r for r in sheets["rsvps"] if r["Game ID"] == game_id and r["Status"] == "In"]
        standby_players = [r for r in sheets["rsvps"] if r["Game ID"] == game_id and r["Status"] == "Standby"]
        user_status = user_rsvps.get(game_id, "No Response")
        if user_status == "Standby":
            standby_order = [str(r["Phone"]) for r in standby_players]
            standby_position = standby_order.index(str(phone)) + 1 if str(phone) in standby_order else "?"
            g["UserStatus"] = f"Waitlist #{standby_position}"
        else:
            g["UserStatus"] = user_status
        g["RSVPCount"] = len(current_in)
    return render_template("games.html", games=games, phone=phone, name=name)

@app.route("/rsvp", methods=["POST"])
def rsvp():
    phone = request.form["phone"]
    game_id = request.form["game_id"]
    desired_status = request.form["rsvp"]
    timestamp = time.time()

    # Log the action to the pending queue in the global cache
    shared_cache.setdefault("pending_rsvps", []).append({
        "phone": phone,
        "game_id": game_id,
        "status": desired_status,
        "timestamp": timestamp,
    })

    # Ensure our cached rsvps and games are loaded; if not, force a refresh.
    if shared_cache.get("rsvps") is None or shared_cache.get("games") is None:
        sheets_data = get_all_sheets(force_refresh=True)
        shared_cache["rsvps"] = sheets_data["rsvps"]
        shared_cache["games"] = sheets_data["games"]

    # *** NEW CODE: Resolve waitlist immediately ***
    # If the desired status is "In", check if the game is already full in the cache.
    if desired_status == "In":
        game = next((g for g in shared_cache["games"] if g["Game ID"] == game_id), None)
        max_space = int(game.get("Space", 0)) if game else 0
        current_in = [r for r in shared_cache["rsvps"] if r["Game ID"] == game_id and r["Status"] == "In"]
        if len(current_in) >= max_space:
            # The game is full; mark as Standby immediately.
            status = "Standby"
        else:
            status = "In"
    else:
        status = desired_status

    # Update the in-memory "rsvps" cache immediately for UI feedback.
    existing = next((r for r in shared_cache["rsvps"] if r["Phone"] == phone and r["Game ID"] == game_id), None)
    if existing:
        existing["Status"] = status
    else:
        shared_cache["rsvps"].append({
            "Phone": phone,
            "Game ID": game_id,
            "Status": status
        })

    return redirect(f"/{phone}")

@app.route("/sync")
def flush_to_sheets():
    rsvp_sheet = get_worksheet("RSVP")
    # Ensure cache for rsvps and games is loaded
    if shared_cache.get("rsvps") is None or shared_cache.get("games") is None:
        sheets_data = get_all_sheets(force_refresh=True)
        shared_cache["rsvps"] = sheets_data["rsvps"]
        shared_cache["games"] = sheets_data["games"]

    # Sort pending RSVPs by timestamp for fairness
    pending = shared_cache.get("pending_rsvps", [])
    pending.sort(key=lambda x: x["timestamp"])

    # Load current full RSVP list from cache
    all_rsvps = shared_cache["rsvps"]

    # Process each pending RSVP update
    for update in pending:
        phone = update["phone"]
        game_id = update["game_id"]
        new_status = update["status"]

        # Check current 'In' count and available space for the game.
        current_in = [r for r in all_rsvps if r["Game ID"] == game_id and r["Status"] == "In"]
        game = next((g for g in shared_cache["games"] if g["Game ID"] == game_id), None)
        max_space = int(game.get("Space", 0)) if game else 0

        # If trying to RSVP "In" and game is full, mark as "Standby"
        if new_status == "In" and len(current_in) >= max_space:
            new_status = "Standby"

        # Update Google Sheet: find the row for this phone and game.
        existing_row = next((i for i, r in enumerate(all_rsvps)
                             if r["Phone"] == phone and r["Game ID"] == game_id), None)
        if existing_row is not None:
            rsvp_sheet.update_cell(existing_row + 2, 3, new_status)
        else:
            rsvp_sheet.append_row([phone, game_id, new_status])
    print(f"✅ Synced {len(pending)} RSVP updates to Google Sheets.")

    # Clear the pending queue and refresh the global cache
    shared_cache["pending_rsvps"] = []
    get_all_sheets(force_refresh=True)
    return "Synced"

if __name__ == "__main__":
    app.run(debug=True)
