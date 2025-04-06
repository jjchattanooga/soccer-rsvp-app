from flask import Flask, render_template, request, redirect, g
from sheets import get_worksheet
from datetime import datetime, timedelta

app = Flask(__name__)


def get_all_sheets():
    # Check if we've already cached the data in Flask's "g" context for this request
    if not hasattr(g, 'sheets_data'):
        g.sheets_data = {
            "users": get_worksheet("Users").get_all_records(),
            "memberships": get_worksheet("Memberships").get_all_records(),
            "games": get_worksheet("Games").get_all_records(),
            "rsvps": get_worksheet("RSVP").get_all_records(),
        }
    return g.sheets_data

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

        g["ParsedDate"] = game_date  # ✅ for sorting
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

    # ✅ Sort games by soonest date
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
            standby_position = standby_order.index(str(phone)) + 1 if phone in standby_order else "?"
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

    rsvp_sheet = get_worksheet("RSVP")
    rsvps = rsvp_sheet.get_all_records()
    games = get_worksheet("Games").get_all_records()

    # Find the game to get available space (using the "Space" column)
    game = next((g for g in games if g["Game ID"] == game_id), None)
    max_space = int(game.get("Space", 0)) if game else 0

    # Reload rsvps list to decide what status to set.
    # First, check if the user already has an RSVP entry.
    updated = False
    for idx, row in enumerate(rsvps):
        if str(row["Phone"]) == phone and row["Game ID"] == game_id:
            # Update the row with the new desired status.
            # However, if they want "In", check current count:
            if desired_status == "In":
                current_in = [r for r in rsvps if r["Game ID"] == game_id and r["Status"] == "In"]
                if len(current_in) >= max_space:
                    # Game is full—set as Standby instead.
                    status = "Standby"
                else:
                    status = "In"
            else:
                status = desired_status

            rsvp_sheet.update_cell(idx+2, 3, status)
            updated = True
            break

    # If no existing entry, append new row:
    if not updated:
        if desired_status == "In":
            current_in = [r for r in rsvps if r["Game ID"] == game_id and r["Status"] == "In"]
            if len(current_in) >= max_space:
                status = "Standby"
            else:
                status = "In"
        else:
            status = desired_status
        rsvp_sheet.append_row([phone, game_id, status])

    # Refresh the rsvps after update.
    rsvps = rsvp_sheet.get_all_records()

    # Auto-upgrade the waitlist:
    if desired_status == "Out":
        current_in = [r for r in rsvps if r["Game ID"] == game_id and r["Status"] == "In"]
        standby_players = [r for r in rsvps if r["Game ID"] == game_id and r["Status"] == "Standby"]
        if standby_players and len(current_in) < max_space:
            # Promote the first standby in order.
            first_standby = standby_players[0]
            idx = next(i for i, r in enumerate(rsvps) if r["Phone"] == first_standby["Phone"] and r["Game ID"] == game_id)
            rsvp_sheet.update_cell(idx+2, 3, "In")

    return redirect(f"/{phone}")


if __name__ == "__main__":
    app.run(debug=True)

