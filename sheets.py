import gspread
from oauth2client.service_account import ServiceAccountCredentials

def connect_to_sheets():
    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    creds = ServiceAccountCredentials.from_json_keyfile_name("credentials.json", scope)
    client = gspread.authorize(creds)
    return client

def get_worksheet(sheet_name):
    client = connect_to_sheets()
    spreadsheet = client.open_by_key("1chfepet7Jxo-Zd-_G29penxsYsdmgvd9XnbptgBlw48")
    return spreadsheet.worksheet(sheet_name)


def save_rsvp(phone, game_id, status):
    sheet = get_worksheet("RSVP")
    rows = sheet.get_all_records()

    # Check if this phone/game combo already exists
    for i, row in enumerate(rows, start=2):  # start=2 to account for header row
        if str(row["User Phone"]) == str(phone) and row["Game ID"] == game_id:
            # Update existing row
            sheet.update_cell(i, 3, status)  # column C is RSVP Status
            return

    # If not found, append a new row
    sheet.append_row([phone, game_id, status])
