# sheets.py  — consolidated, header-normalized, batch-safe Google Sheets helpers

from __future__ import annotations

import os
import time
import threading
from typing import Dict, List, Tuple, Optional

# External deps (already in your project)
# pip install gspread oauth2client
try:
    import gspread
    from oauth2client.service_account import ServiceAccountCredentials
except Exception as e:
    raise RuntimeError(
        "Missing Google Sheets deps. Add to requirements.txt: gspread, oauth2client"
    ) from e


# ============================================================
# Configuration
# ============================================================

# Service account credentials file (Render: Secret File named 'credentials.json')
CREDENTIALS_FILE = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "credentials.json")

# Spreadsheet identifier — prefer explicit key; fall back to URL
SPREADSHEET_KEY = os.environ.get("SPREADSHEET_KEY") or os.environ.get("SHEET_KEY")
SPREADSHEET_URL = os.environ.get("SPREADSHEET_URL")

# Cache TTL for read snapshot (seconds)
CACHE_TTL = int(os.environ.get("CACHE_TTL", "60"))

# Canonical in-memory headers
USER_PHONE_H = "User Phone"
GAME_ID_H = "Game ID"
STATUS_H = "Status"

# Valid statuses used by the app
VALID_STATUSES = {"In", "Out", "Maybe", "Standby"}


# ============================================================
# Shared cache + locks
# ============================================================

shared_cache: Dict = {
    # Filled by get_all_sheets_snapshot():
    # "users": List[dict], "memberships": List[dict], "games": List[dict], "rsvps": List[dict],
    # "last_refresh": float
    "pending_rsvps": [],  # List[dict] of canonical rows with optional ts for ordering
}

# Per-game locks avoid concurrent enqueue/flush races for the same game
_per_game_locks: Dict[str, threading.Lock] = {}
_per_game_locks_guard = threading.Lock()


def per_game_lock(game_id: str) -> threading.Lock:
    gid = str(game_id)
    with _per_game_locks_guard:
        if gid not in _per_game_locks:
            _per_game_locks[gid] = threading.Lock()
        return _per_game_locks[gid]


# ============================================================
# Google client + worksheet access
# ============================================================

_gclient = None
_gsheet = None
_glock = threading.Lock()


def _client():
    global _gclient
    if _gclient is None:
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = ServiceAccountCredentials.from_json_keyfile_name(CREDENTIALS_FILE, scopes)
        _gclient = gspread.authorize(creds)
    return _gclient


def _sheet():
    """Return the gspread Spreadsheet object (singleton)."""
    global _gsheet
    if _gsheet is not None:
        return _gsheet

    c = _client()
    if SPREADSHEET_KEY:
        _gsheet = c.open_by_key(SPREADSHEET_KEY)
    elif SPREADSHEET_URL:
        _gsheet = c.open_by_url(SPREADSHEET_URL)
    else:
        raise RuntimeError("Set SPREADSHEET_KEY or SPREADSHEET_URL in environment.")
    return _gsheet


def get_worksheet(name: str):
    """Return a gspread Worksheet by tab name."""
    return _sheet().worksheet(name)


# ============================================================
# Helpers: headers, normalization, A1 utils
# ============================================================

def _digits(s: str) -> str:
    return "".join(ch for ch in str(s or "") if ch.isdigit())


def _header_map(ws) -> Dict[str, int]:
    """Map header name -> 1-based column index for a Worksheet."""
    headers = ws.row_values(1) or []
    return {h.strip(): i + 1 for i, h in enumerate(headers) if isinstance(h, str) and h.strip()}


def rowcol_to_a1(row: int, col: int) -> str:
    """Convert (row, col) 1-based to A1 notation."""
    s = ""
    c = col
    while c:
        c, rem = divmod(c - 1, 26)
        s = chr(65 + rem) + s
    return f"{s}{row}"


def _normalize_row_keys(row: Dict) -> Dict:
    """Normalize a row to canonical keys we use everywhere in-memory.

    Accepts:
      Phone headers: 'User Phone' | 'Phone' | 'Phone Number'
      Game headers:  'Game ID' | 'GameID' | 'Game Id' | 'ID' | 'Game'
      Status:        'Status' | 'RSVP' | 'Response' (title-cased)
    """
    phone = row.get(USER_PHONE_H) or row.get("Phone") or row.get("Phone Number")
    gid = (
        row.get(GAME_ID_H)
        or row.get("GameID")
        or row.get("Game Id")
        or row.get("ID")
        or row.get("Game")
    )
    status = row.get(STATUS_H) or row.get("RSVP") or row.get("Response")

    return {
        USER_PHONE_H: str(phone or ""),
        GAME_ID_H: str(gid or ""),
        STATUS_H: str(status or "").title(),
    }


def _normalize_all(rows: List[Dict]) -> List[Dict]:
    return [_normalize_row_keys(r) for r in rows]


# ============================================================
# Snapshot reads
# ============================================================

def _safe_records(ws) -> List[Dict]:
    """get_all_records with a small guard: always returns list[dict]."""
    try:
        return ws.get_all_records() or []
    except Exception:
        # Fallback: empty if the tab is missing or temporarily not readable
        return []


def get_all_sheets_snapshot() -> Dict[str, List[Dict]]:
    """Read Users, Memberships, Games, and RSVP into memory (normalized where needed)."""
    ws_users = get_worksheet("Users")
    ws_memberships = get_worksheet("Memberships")
    ws_games = get_worksheet("Games")
    ws_rsvp = get_worksheet("RSVP")

    users = _safe_records(ws_users)
    memberships = _safe_records(ws_memberships)
    games = _safe_records(ws_games)
    rsvps_raw = _safe_records(ws_rsvp)

    # Normalize RSVP keys (so downstream always sees canonical keys)
    rsvps = _normalize_all(rsvps_raw)

    # Basic hygiene for users: ensure Phone exists as str
    for u in users:
        if "Phone" in u and u["Phone"] is None:
            u["Phone"] = ""

    return {
        "users": users,
        "memberships": memberships,
        "games": games,
        "rsvps": rsvps,
    }


# ============================================================
# Pending queue + merging
# ============================================================

def enqueue_rsvp(phone: str, game_id: str, status: str, ts: Optional[float] = None) -> None:
    """Add/override an RSVP in the in-memory queue (canonical keys)."""
    row = {
        USER_PHONE_H: str(phone),
        GAME_ID_H: str(game_id),
        STATUS_H: str(status).title(),
        "ts": ts or time.time(),
    }
    shared_cache.setdefault("pending_rsvps", []).append(row)


def merge_pending_over_snapshot(snapshot_rsvps: List[Dict], pending: List[Dict]) -> List[Dict]:
    """
    Return snapshot with pending changes applied on top.
    - If (phone, game) exists in pending, it overrides the snapshot value.
    - If (phone, game) only exists in pending, include it as a new row.
    """
    # Index snapshot by key
    key = lambda r: (str(r.get(USER_PHONE_H) or r.get("Phone")), str(r.get(GAME_ID_H) or r.get("Game ID")))
    out_map: Dict[Tuple[str, str], Dict] = {}

    for r in snapshot_rsvps:
        out_map[key(r)] = {
            USER_PHONE_H: str(r.get(USER_PHONE_H) or r.get("Phone") or ""),
            GAME_ID_H: str(r.get(GAME_ID_H) or r.get("Game ID") or ""),
            STATUS_H: str(r.get(STATUS_H) or r.get("RSVP") or r.get("Response") or "").title(),
        }

    # Apply pending (newest last wins)
    for p in sorted(pending or [], key=lambda r: r.get("ts", 0)):
        ph = str(p.get(USER_PHONE_H) or p.get("Phone") or "")
        gid = str(p.get(GAME_ID_H) or p.get("Game ID") or "")
        st = str(p.get(STATUS_H) or p.get("RSVP") or p.get("Response") or "").title()
        out_map[(ph, gid)] = {USER_PHONE_H: ph, GAME_ID_H: gid, STATUS_H: st}

    return list(out_map.values())


# ============================================================
# Flush (batch write to Google Sheets)
# ============================================================

def _ensure_client_alive():
    """If credentials expired or client reset is needed, this forces a refresh."""
    # Accessing the sheet will raise if credentials are invalid
    _sheet()


def flush_pending_rsvps(max_batch_size: int = 128) -> int:
    """
    Flush up to max_batch_size RSVP records from shared_cache['pending_rsvps'].
    Strategy:
      1) Read existing RSVP sheet rows (once).
      2) For each pending row (in order):
         - If (phone, game) exists -> stage an UPDATE (one cell write for Status).
         - Else -> stage an APPEND (header-aligned, 3 cells under proper columns).
      3) Execute in as few API calls as possible (one batch_update for updates + appends).
    Returns the number of pending rows consumed (whether update or append).
    """
    q = shared_cache.get("pending_rsvps", [])
    if not q:
        return 0

    # Take a slice to avoid holding the whole queue too long
    batch = q[:max_batch_size]

    # Prepare worksheets and existing data
    ws = get_worksheet("RSVP")
    existing = ws.get_all_records() or []  # list of dicts using sheet headers
    hmap = _header_map(ws)

    # Map existing rows -> (phone, game) -> row index (1-based, including header)
    index: Dict[Tuple[str, str], int] = {}
    for i, row in enumerate(existing, start=2):  # header is row 1
        ph = str(row.get("User Phone") or row.get("Phone") or row.get("Phone Number") or "")
        gid = str(row.get("Game ID") or row.get("GameID") or row.get("Game Id") or row.get("ID") or row.get("Game") or "")
        index[(ph, gid)] = i

    # Resolve column numbers for header-aligned writes
    col_phone = hmap.get("User Phone") or hmap.get("Phone") or hmap.get("Phone Number")
    col_gid   = hmap.get("Game ID") or hmap.get("GameID") or hmap.get("Game Id") or hmap.get("ID") or hmap.get("Game")
    col_stat  = hmap.get("Status") or hmap.get("RSVP") or hmap.get("Response")

    if not (col_phone and col_gid and col_stat):
        raise RuntimeError("RSVP sheet must have columns for phone, game id, and status")

    # Split into updates vs appends
    updates_body: List[Dict] = []
    appends_vals: List[Tuple[str, str, str]] = []  # (phone, gid, status)

    for p in batch:
        ph = str(p.get(USER_PHONE_H) or p.get("Phone") or p.get("Phone Number") or "")
        gid = str(p.get(GAME_ID_H) or p.get("Game ID") or p.get("GameID") or p.get("ID") or p.get("Game") or "")
        st  = str(p.get(STATUS_H) or p.get("RSVP") or p.get("Response") or "").title()

        if (ph, gid) in index:
            # Stage an update of the Status cell
            row_i = index[(ph, gid)]
            updates_body.append({
                "range": rowcol_to_a1(row_i, col_stat),
                "values": [[st]],
            })
        else:
            # Stage an append; we'll place under correct columns via header-aligned cells
            appends_vals.append((ph, gid, st))

    # Execute updates (if any)
    if updates_body:
        ws.batch_update(updates_body, value_input_option="USER_ENTERED")

    # Header-aligned appends (if any)
    if appends_vals:
        # Find the next empty row index (header + existing + prior appends)
        next_row = len(existing) + 2
        body: List[Dict] = []
        for offset, (ph, gid, st) in enumerate(appends_vals):
            r = next_row + offset
            body.append({"range": rowcol_to_a1(r, col_phone), "values": [[ph]]})
            body.append({"range": rowcol_to_a1(r, col_gid),   "values": [[gid]]})
            body.append({"range": rowcol_to_a1(r, col_stat),  "values": [[st]]})
        ws.batch_update(body, value_input_option="USER_ENTERED")

    # Pop consumed items from the queue
    del q[:len(batch)]
    return len(batch)
