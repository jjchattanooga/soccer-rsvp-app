import time
import threading
from typing import Dict, List, Tuple

import gspread
from oauth2client.service_account import ServiceAccountCredentials
from gspread.utils import rowcol_to_a1

# ===============================================
# Configuration
# ===============================================

# Use your existing credentials filename and spreadsheet key
SCOPES = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
CREDENTIALS_FILE = "credentials.json"
SPREADSHEET_KEY = "1chfepet7Jxo-Zd-_G29penxsYsdmgvd9XnbptgBlw48"

# Canonical RSVP headers
USER_PHONE_H = "User Phone"
GAME_ID_H = "Game ID"
STATUS_H = "Status"
CANON_HEADERS = [USER_PHONE_H, GAME_ID_H, STATUS_H]
VALID_STATUSES = {"In", "Out", "Maybe", "Standby"}

# Cache control (read snapshot)
CACHE_TTL = 60  # seconds

# Shared in-memory cache and queue (single-process)
shared_cache: Dict[str, object] = {
    "users": [],
    "memberships": [],
    "games": [],
    "rsvps": [],
    "last_refresh": 0.0,
    "pending_rsvps": [],  # list of dicts: {User Phone, Game ID, Status, ts}
}

# Locks
_global_lock = threading.RLock()
_per_game_locks: Dict[str, threading.RLock] = {}


def per_game_lock(game_id: str) -> threading.RLock:
    with _global_lock:
        if game_id not in _per_game_locks:
            _per_game_locks[game_id] = threading.RLock()
        return _per_game_locks[game_id]


# ===============================================
# Google Sheets client helpers
# ===============================================

def connect_to_sheets():
    creds = ServiceAccountCredentials.from_json_keyfile_name(CREDENTIALS_FILE, SCOPES)
    client = gspread.authorize(creds)
    return client


def get_worksheet(sheet_name: str):
    client = connect_to_sheets()
    spreadsheet = client.open_by_key(SPREADSHEET_KEY)
    return spreadsheet.worksheet(sheet_name)


# ===============================================
# Snapshot reads (batched, cached)
# ===============================================

def get_all_sheets_snapshot() -> Dict[str, List[Dict]]:
    """Return a fresh snapshot of all relevant tabs as lists of dicts."""
    client = connect_to_sheets()
    sh = client.open_by_key(SPREADSHEET_KEY)
    users = sh.worksheet("Users").get_all_records()
    memberships = sh.worksheet("Memberships").get_all_records()
    games = sh.worksheet("Games").get_all_records()
    rsvps = sh.worksheet("RSVP").get_all_records()
    return {"users": users, "memberships": memberships, "games": games, "rsvps": rsvps}


# ===============================================
# Cache merge and queueing
# ===============================================

def _normalize_row_keys(row: Dict) -> Dict:
    # Accept legacy "Phone" header transparently
    phone = row.get(USER_PHONE_H) or row.get("Phone")
    return {USER_PHONE_H: str(phone) if phone is not None else "",
            GAME_ID_H: str(row.get(GAME_ID_H, "")),
            STATUS_H: str(row.get(STATUS_H, "")).title()}


def merge_pending_over_snapshot(snapshot_rows: List[Dict], pending: List[Dict]) -> List[Dict]:
    """Overlay pending writes on top of snapshot (by (phone, game_id))."""
    idx: Dict[Tuple[str, str], Dict] = {}
    for r in snapshot_rows:
        nr = _normalize_row_keys(r)
        idx[(nr[USER_PHONE_H], nr[GAME_ID_H])] = nr
    for p in sorted(pending, key=lambda x: x.get("ts", 0)):
        pn = _normalize_row_keys(p)
        idx[(pn[USER_PHONE_H], pn[GAME_ID_H])] = pn
    return list(idx.values())


def enqueue_rsvp(*, phone: str, game_id: str, status: str) -> None:
    if status not in VALID_STATUSES:
        raise ValueError("Invalid status")
    with _global_lock:
        shared_cache.setdefault("pending_rsvps", []).append({
            USER_PHONE_H: str(phone),
            GAME_ID_H: str(game_id),
            STATUS_H: str(status),
            "ts": time.time(),
        })


# ===============================================
# Batch flush (dramatically fewer API hits)
# ===============================================

def _header_index_map(ws) -> Dict[str, int]:
    header = ws.row_values(1)
    hmap = {name: (header.index(name) + 1) for name in header if name}
    if USER_PHONE_H not in hmap and "Phone" in hmap:
        hmap[USER_PHONE_H] = hmap["Phone"]
    return hmap


def flush_pending_rsvps(max_batch_size: int = 256) -> int:
    """Upsert pending RSVPs into the RSVP sheet using batch operations.
    Returns number of processed pending items."""
    with _global_lock:
        queue = shared_cache.get("pending_rsvps", [])
        if not queue:
            return 0
        to_process = queue[:max_batch_size]
        del queue[:max_batch_size]

    if not to_process:
        return 0

    ws = get_worksheet("RSVP")
    hmap = _header_index_map(ws)

    # Read existing rows once
    existing = ws.get_all_records()
    row_lookup: Dict[Tuple[str, str], int] = {}
    for i, row in enumerate(existing, start=2):  # account for header row
        nr = _normalize_row_keys(row)
        key = (nr[USER_PHONE_H], nr[GAME_ID_H])
        if key and key not in row_lookup:
            row_lookup[key] = i

    updates = []  # list of (row_i, col_j, value)
    appends = []  # list of [User Phone, Game ID, Status]

    for p in to_process:
        pn = _normalize_row_keys(p)
        key = (pn[USER_PHONE_H], pn[GAME_ID_H])
        if key in row_lookup:
            row_i = row_lookup[key]
            col_j = hmap.get(STATUS_H, 3)
            updates.append((row_i, col_j, pn[STATUS_H]))
        else:
            appends.append([pn[USER_PHONE_H], pn[GAME_ID_H], pn[STATUS_H]])

    # 1) Batch cell updates (coalesce into one batch)
    if updates:
        body = []
        for row_i, col_j, value in updates:
            rng = rowcol_to_a1(row_i, col_j)
            body.append({"range": rng, "values": [[value]]})
        ws.batch_update(body)

    # 2) Append new rows in one block write
    if appends:
        start_row = len(existing) + 2  # after header + existing rows
        start_col = 1
        end_row = start_row + len(appends) - 1
        end_col = start_col + len(CANON_HEADERS) - 1
        rng = f"A{start_row}:" + rowcol_to_a1(end_row, end_col)
        ws.update(rng, appends, value_input_option="USER_ENTERED")

    return len(to_process)


# Backward-compatible helper (if old code calls this)
def save_rsvp(phone: str, game_id: str, status: str) -> None:
    """Queue-only write; actual Sheets write happens in flush."""
    enqueue_rsvp(phone=phone, game_id=game_id, status=status)
