"""Shared helpers for the SmartLock web app and the ESP32 cloud bridge."""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from urllib import error, request

DB = os.environ.get(
    "SMARTLOCK_DB",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "smartlock_v3.db"),
)
WINDOW = 30           # seconds; a box QR code is valid for the current and the previous window
UNLOCK_SECONDS = 8    # how long the lock stays open after a successful scan
DEVICE_KEY = os.environ.get("SMARTLOCK_DEVICE_KEY", "demo-device-key")
DEFAULT_FIREBASE_URL = "https://duet-25-imt-default-rtdb.asia-southeast1.firebasedatabase.app"
DEFAULT_PORTAL_URL = "https://smart-locking-system.streamlit.app/portal"

FIVE_BOXES = [
    (1, "GUL-1", "Gulshan Hub", "free"),
    (2, "GUL-2", "Gulshan Hub", "free"),
    (3, "CLI-1", "Clifton Hub", "free"),
    (4, "CLI-2", "Clifton Hub", "free"),
    (5, "DHA-1", "DHA Hub", "free"),
]


def _firebase_url() -> str:
    url = os.environ.get("FIREBASE_DB_URL", "").strip()
    if not url:
        try:
            import streamlit as st
            url = str(st.secrets.get("FIREBASE_DB_URL", "")).strip()
        except Exception:
            url = ""
    return (url or DEFAULT_FIREBASE_URL).rstrip("/")


def _fb_request(path: str, method: str = "GET", payload: dict | None = None):
    base = _firebase_url()
    if not base:
        return None
    clean_path = path.lstrip("/")
    url = f"{base}/{clean_path}.json"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = request.Request(url, data=data, method=method)
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw and raw != "null" else None
    except (error.URLError, TimeoutError, ValueError):
        return None


def _con():
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def _has_column(con, table: str, col: str) -> bool:
    return col in [r["name"] for r in con.execute(f"PRAGMA table_info({table})")]


def _has_table(con, table: str) -> bool:
    row = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def ensure_schema():
    con = _con()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        if _has_column(con, "boxes", "id"):
            for col, ddl in (
                ("unlock_until", "REAL DEFAULT 0"),
                ("last_seen", "REAL DEFAULT 0"),
                ("locked", "INTEGER DEFAULT 1"),
            ):
                if not _has_column(con, "boxes", col):
                    con.execute(f"ALTER TABLE boxes ADD COLUMN {col} {ddl}")

            has_code = _has_column(con, "boxes", "code")
            has_label = _has_column(con, "boxes", "label")
            conds = ["id > 5"]
            if has_code:
                conds.append("code = 'GUL-3'")
            if has_label:
                conds.append("label = 'GUL-3'")
            where_clause = " OR ".join(conds)

            extra = con.execute(f"SELECT COUNT(*) AS cnt FROM boxes WHERE {where_clause}").fetchone()
            if extra and extra["cnt"] > 0:
                con.commit()
                con.close()
                set_five_boxes(remove_extra=True)
                return
        con.commit()
    finally:
        con.close()


def get_setting(key, default=None):
    con = _con()
    try:
        r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default
    except sqlite3.OperationalError:
        return default
    finally:
        con.close()


def set_setting(key, value):
    ensure_schema()
    con = _con()
    try:
        con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, value))
        con.commit()
    finally:
        con.close()


def _secret():
    s = get_setting("box_secret")
    if not s:
        ensure_schema()
        con = _con()
        try:
            con.execute(
                "INSERT OR IGNORE INTO settings(key,value) VALUES('box_secret',?)",
                (secrets.token_hex(16),),
            )
            con.commit()
        finally:
            con.close()
        s = get_setting("box_secret")
    return s


def base_url():
    saved = get_setting("base_url")
    if saved:
        return saved.rstrip("/")
    env_url = os.environ.get("SMARTLOCK_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    try:
        import streamlit as st
        sec_url = str(st.secrets.get("SMARTLOCK_URL", "")).strip()
        if sec_url:
            return sec_url.rstrip("/")
    except Exception:
        pass
    return DEFAULT_PORTAL_URL


def code_for(box_id, t=None):
    w = int((t or time.time()) // WINDOW)
    return hmac.new(_secret().encode(), f"{box_id}:{w}".encode(), hashlib.sha256).hexdigest()[:8].upper()


def valid_code(box_id, code):
    now = time.time()
    return any(
        hmac.compare_digest(str(code).upper(), code_for(box_id, now - k * WINDOW))
        for k in (0, 1)
    )


def request_unlock(box_id, duration: int = 15):
    ensure_schema()
    until = time.time() + max(1, int(duration))
    con = _con()
    try:
        if _has_column(con, "boxes", "locked"):
            con.execute("UPDATE boxes SET unlock_until=?, locked=0 WHERE id=?", (until, box_id))
        else:
            con.execute("UPDATE boxes SET unlock_until=? WHERE id=?", (until, box_id))
        con.commit()
    finally:
        con.close()

    _fb_request(
        f"boxes/box_{int(box_id)}",
        method="PATCH",
        payload={
            "unlock_until": until,
            "command": "UNLOCK",
            "locked": False,
            "updated_at": int(time.time()),
        },
    )


def request_lock(box_id):
    ensure_schema()
    con = _con()
    try:
        if _has_column(con, "boxes", "locked"):
            con.execute("UPDATE boxes SET unlock_until=0, locked=1 WHERE id=?", (box_id,))
        else:
            con.execute("UPDATE boxes SET unlock_until=0 WHERE id=?", (box_id,))
        con.commit()
    finally:
        con.close()

    _fb_request(
        f"boxes/box_{int(box_id)}",
        method="PATCH",
        payload={
            "unlock_until": 0,
            "command": "LOCK",
            "locked": True,
            "updated_at": int(time.time()),
        },
    )


def sync_box_heartbeat(box_id):
    """Pull latest heartbeat and door state from Firebase into local DB."""
    ensure_schema()
    data = _fb_request(f"boxes/box_{int(box_id)}", method="GET")
    if not isinstance(data, dict):
        return None
    last_seen = float(data.get("last_seen") or 0)
    if last_seen > 1_700_000_000:
        con = _con()
        try:
            con.execute("UPDATE boxes SET last_seen=? WHERE id=?", (last_seen, box_id))
            con.commit()
        finally:
            con.close()
    return data


def consume_unlock(box_id):
    """True once per pending unlock request."""
    ensure_schema()
    con = _con()
    try:
        cur = con.execute(
            "UPDATE boxes SET unlock_until=0 WHERE id=? AND unlock_until>?",
            (box_id, time.time()),
        )
        con.commit()
        return cur.rowcount == 1
    finally:
        con.close()


def touch(box_id):
    ensure_schema()
    now = time.time()
    con = _con()
    try:
        con.execute("UPDATE boxes SET last_seen=? WHERE id=?", (now, box_id))
        con.commit()
    finally:
        con.close()
    _fb_request(
        f"boxes/box_{int(box_id)}",
        method="PATCH",
        payload={"last_seen": int(now)},
    )


def oled_view(box_id):
    """What the box screen should show right now (None if the box does not exist)."""
    con = _con()
    try:
        b = con.execute("SELECT * FROM boxes WHERE id=?", (box_id,)).fetchone()
        o = (
            con.execute(
                "SELECT status FROM orders WHERE box_id=? AND status IN ('Out for delivery','In box') ORDER BY id LIMIT 1",
                (box_id,),
            ).fetchone()
            if b
            else None
        )
    finally:
        con.close()

    if not b:
        return None
    if b["status"] == "blocked":
        return {"mode": "text", "text": "OUT OF SERVICE"}
    if o:
        code = code_for(box_id)
        drop = o["status"] == "Out for delivery"
        return {
            "mode": "qr",
            "action": "DROP" if drop else "PICK",
            "text": "RIDER: SCAN TO DROP" if drop else "SCAN TO COLLECT",
            "payload": f"{base_url()}?box={box_id}&c={code}",
            "code": code,
            "expires_in": WINDOW - int(time.time()) % WINDOW,
        }
    return {
        "mode": "text",
        "text": {"free": "AVAILABLE", "reserved": "RESERVED", "occupied": "IN USE"}.get(
            b["status"], b["status"].upper()
        ),
    }


def _get_location_id(con, hub_name: str):
    if not _has_table(con, "locations") or not _has_column(con, "locations", "id") or not _has_column(con, "locations", "name"):
        return None
    row = con.execute("SELECT id FROM locations WHERE name=?", (hub_name,)).fetchone()
    if row:
        return row["id"]
    con.execute("INSERT INTO locations(name) VALUES(?)", (hub_name,))
    row = con.execute("SELECT id FROM locations WHERE name=?", (hub_name,)).fetchone()
    return row["id"] if row else None


def set_five_boxes(remove_extra=True):
    con = _con()
    try:
        has_hub = _has_column(con, "boxes", "hub")
        has_code = _has_column(con, "boxes", "code")
        has_label = _has_column(con, "boxes", "label")
        has_loc_id = _has_column(con, "boxes", "location_id")
        has_status = _has_column(con, "boxes", "status")
        has_unlock = _has_column(con, "boxes", "unlock_until")
        has_seen = _has_column(con, "boxes", "last_seen")
        has_locked = _has_column(con, "boxes", "locked")

        for bid, code, hub, status in FIVE_BOXES:
            loc_id = _get_location_id(con, hub) if has_loc_id else None
            existing = con.execute("SELECT id FROM boxes WHERE id=?", (bid,)).fetchone()

            if existing:
                updates = []
                params = []
                if has_code:
                    updates.append("code=?")
                    params.append(code)
                if has_label:
                    updates.append("label=?")
                    params.append(code)
                if has_hub:
                    updates.append("hub=?")
                    params.append(hub)
                if has_loc_id and loc_id is not None:
                    updates.append("location_id=?")
                    params.append(loc_id)
                if updates:
                    params.append(bid)
                    con.execute(f"UPDATE boxes SET {', '.join(updates)} WHERE id=?", params)
            else:
                cols = ["id"]
                vals = [bid]
                if has_code:
                    cols.append("code")
                    vals.append(code)
                if has_label:
                    cols.append("label")
                    vals.append(code)
                if has_hub:
                    cols.append("hub")
                    vals.append(hub)
                if has_loc_id and loc_id is not None:
                    cols.append("location_id")
                    vals.append(loc_id)
                if has_status:
                    cols.append("status")
                    vals.append(status)
                if has_unlock:
                    cols.append("unlock_until")
                    vals.append(0)
                if has_seen:
                    cols.append("last_seen")
                    vals.append(0)
                if has_locked:
                    cols.append("locked")
                    vals.append(1)

                placeholders = ", ".join(["?"] * len(cols))
                con.execute(
                    f"INSERT INTO boxes({', '.join(cols)}) VALUES({placeholders})",
                    vals,
                )

        if remove_extra:
            con.execute("DELETE FROM boxes WHERE id > 5")
            if has_code:
                con.execute("DELETE FROM boxes WHERE code = 'GUL-3'")
            if has_label:
                con.execute("DELETE FROM boxes WHERE label = 'GUL-3'")
        con.commit()
    finally:
        con.close()
