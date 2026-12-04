import sqlite3
import os
from datetime import datetime, timedelta, date

DB_PATH = os.path.join(os.path.dirname(__file__), "bot_data.db")

DEFAULT_SETTINGS = {
    "free_gen_limit": "3",
    "prem_gen_limit": "15",
    "free_fix_limit": "20",
    "prem_fix_limit": "-1",   # -1 means Unlimited
    "maintenance_mode": "0"   # 0 = Off, 1 = On
}


def get_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        is_premium INTEGER DEFAULT 0,
        premium_expires_at TIMESTAMP,
        daily_generations INTEGER DEFAULT 0,
        daily_fixes INTEGER DEFAULT 0,
        last_active_date TEXT,
        warned_expiry INTEGER DEFAULT 0,
        platform_mode TEXT DEFAULT 'bb',
        is_banned INTEGER DEFAULT 0,
        ban_reason TEXT
    )
    """)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """)
    conn.commit()

    # Safely migrate existing databases with new columns
    migrations = [
        "ALTER TABLE users ADD COLUMN platform_mode TEXT DEFAULT 'bb'",
        "ALTER TABLE users ADD COLUMN daily_fixes INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN is_banned INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN ban_reason TEXT"
    ]
    for sql in migrations:
        try:
            cursor.execute(sql)
            conn.commit()
        except Exception:
            pass

    # Seed default settings if missing
    for k, v in DEFAULT_SETTINGS.items():
        cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()


# ---------- SETTINGS HELPERS ----------

def get_setting(key: str, default: str = "") -> str:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cursor.fetchone()
    conn.close()
    if row is not None and row["value"] is not None:
        return row["value"]
    return DEFAULT_SETTINGS.get(key, default)


def set_setting(key: str, value: str):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value))
    )
    conn.commit()
    conn.close()


def get_limits_config() -> dict:
    """Return integer daily limits (-1 means unlimited)."""
    def _to_int(key: str, fallback: int) -> int:
        try:
            return int(get_setting(key, str(fallback)))
        except ValueError:
            return fallback

    return {
        "free_gen": _to_int("free_gen_limit", 3),
        "prem_gen": _to_int("prem_gen_limit", 15),
        "free_fix": _to_int("free_fix_limit", 20),
        "prem_fix": _to_int("prem_fix_limit", -1),
        "maintenance_mode": get_setting("maintenance_mode", "0") == "1"
    }


# ---------- USER MANAGEMENT ----------

def get_or_create_user(user_id: int, username: str = None, first_name: str = None):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    today_str = str(date.today())

    if not row:
        cursor.execute("""
        INSERT INTO users (
            user_id, username, first_name, is_premium, daily_generations, daily_fixes,
            last_active_date, warned_expiry, platform_mode, is_banned, ban_reason
        )
        VALUES (?, ?, ?, 0, 0, 0, ?, 0, 'bb', 0, NULL)
        """, (user_id, username, first_name, today_str))
        conn.commit()
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
    else:
        updates = []
        params = []
        if row["last_active_date"] != today_str:
            updates.extend(["daily_generations = 0", "daily_fixes = 0", "last_active_date = ?"])
            params.append(today_str)
        if username is not None and row["username"] != username:
            updates.append("username = ?")
            params.append(username)
        if first_name is not None and row["first_name"] != first_name:
            updates.append("first_name = ?")
            params.append(first_name)

        if updates:
            params.append(user_id)
            cursor.execute(f"UPDATE users SET {', '.join(updates)} WHERE user_id = ?", tuple(params))
            conn.commit()
            cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = cursor.fetchone()

    # Check premium expiration
    if row["is_premium"] and row["premium_expires_at"]:
        try:
            exp = datetime.fromisoformat(row["premium_expires_at"])
            if datetime.now() > exp:
                cursor.execute("""
                UPDATE users SET is_premium = 0, premium_expires_at = NULL, warned_expiry = 0
                WHERE user_id = ?
                """, (user_id,))
                conn.commit()
                cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
                row = cursor.fetchone()
        except Exception:
            pass

    conn.close()
    return dict(row)


def get_user_by_identifier(identifier: str):
    """Find user by numeric user_id or @username."""
    conn = get_connection()
    cursor = conn.cursor()
    ident = identifier.strip()
    if ident.lstrip("-").isdigit():
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (int(ident),))
    else:
        uname = ident.lstrip("@").lower()
        cursor.execute("SELECT * FROM users WHERE LOWER(username) = ?", (uname,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def set_user_platform(user_id: int, mode: str):
    """Sets user platform mode: 'bb' (Bots.Business) or 'tbc' (TelebotCreator)"""
    mode = mode.lower()
    if mode not in ['bb', 'tbc']:
        mode = 'bb'
    get_or_create_user(user_id)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET platform_mode = ? WHERE user_id = ?", (mode, user_id))
    conn.commit()
    conn.close()


def get_user_platform(user_id: int) -> str:
    user = get_or_create_user(user_id)
    return user.get("platform_mode", "bb") or "bb"


def check_daily_limit(user_id: int, request_type: str = "gen", is_admin: bool = False) -> tuple[bool, int, int, bool]:
    """
    Returns (allowed, used_today, total_limit, is_premium).
    request_type: 'gen' (new code generation) or 'fix' (code debugging/fixing).
    total_limit == -1 means Unlimited.
    """
    user = get_or_create_user(user_id)
    is_premium = bool(user["is_premium"]) or is_admin

    if is_admin:
        used = (user.get("daily_fixes") or 0) if request_type == "fix" else (user.get("daily_generations") or 0)
        return (True, used, -1, True)

    limits = get_limits_config()
    if request_type == "fix":
        limit = limits["prem_fix"] if is_premium else limits["free_fix"]
        used = user.get("daily_fixes") or 0
    else:
        limit = limits["prem_gen"] if is_premium else limits["free_gen"]
        used = user.get("daily_generations") or 0

    if limit < 0:
        return (True, used, -1, is_premium)

    return (used < limit, used, limit, is_premium)


def increment_daily_count(user_id: int, request_type: str = "gen"):
    conn = get_connection()
    cursor = conn.cursor()
    col = "daily_fixes" if request_type == "fix" else "daily_generations"
    cursor.execute(f"UPDATE users SET {col} = COALESCE({col}, 0) + 1 WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


def reset_user_daily_quota(user_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET daily_generations = 0, daily_fixes = 0 WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


# ---------- PREMIUM MANAGEMENT ----------

def add_premium(user_id: int, days: int = 7) -> str:
    get_or_create_user(user_id)
    conn = get_connection()
    cursor = conn.cursor()
    exp_time = datetime.now() + timedelta(days=days)
    exp_str = exp_time.isoformat()
    cursor.execute("""
    UPDATE users SET is_premium = 1, premium_expires_at = ?, warned_expiry = 0
    WHERE user_id = ?
    """, (exp_str, user_id))
    conn.commit()
    conn.close()
    return exp_str


def remove_premium(user_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
    UPDATE users SET is_premium = 0, premium_expires_at = NULL, warned_expiry = 0
    WHERE user_id = ?
    """, (user_id,))
    conn.commit()
    conn.close()


def get_premium_users() -> list:
    """Return active (non-expired) premium users."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE is_premium = 1 ORDER BY premium_expires_at ASC")
    rows = cursor.fetchall()
    active = []
    now = datetime.now()
    for r in rows:
        u = dict(r)
        if u["premium_expires_at"]:
            try:
                exp = datetime.fromisoformat(u["premium_expires_at"])
                if now > exp:
                    cursor.execute(
                        "UPDATE users SET is_premium = 0, premium_expires_at = NULL, warned_expiry = 0 WHERE user_id = ?",
                        (u["user_id"],)
                    )
                    conn.commit()
                    continue
            except Exception:
                pass
        active.append(u)
    conn.close()
    return active


def get_expiring_premium_users() -> list:
    conn = get_connection()
    cursor = conn.cursor()
    now = datetime.now()
    two_days_later = now + timedelta(days=2)
    cursor.execute("""
    SELECT * FROM users 
    WHERE is_premium = 1 
      AND premium_expires_at IS NOT NULL 
      AND warned_expiry = 0
    """)
    rows = cursor.fetchall()
    expiring = []
    for r in rows:
        try:
            exp = datetime.fromisoformat(r["premium_expires_at"])
            if now < exp <= two_days_later:
                expiring.append(dict(r))
        except Exception:
            pass
    conn.close()
    return expiring


def mark_expiry_warned(user_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET warned_expiry = 1 WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


# ---------- BAN MANAGEMENT ----------

def ban_user(user_id: int, reason: str = "Violated bot rules"):
    get_or_create_user(user_id)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET is_banned = 1, ban_reason = ? WHERE user_id = ?", (reason, user_id))
    conn.commit()
    conn.close()


def unban_user(user_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET is_banned = 0, ban_reason = NULL WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()


def is_user_banned(user_id: int) -> tuple[bool, str]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT is_banned, ban_reason FROM users WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    conn.close()
    if row and row["is_banned"]:
        return (True, row["ban_reason"] or "Violated bot rules")
    return (False, "")


def get_banned_users() -> list:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE is_banned = 1")
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows


# ---------- STATS & BROADCAST ----------

def get_all_users(limit: int = None, offset: int = 0, include_banned: bool = True) -> list:
    conn = get_connection()
    cursor = conn.cursor()
    where = "" if include_banned else "WHERE COALESCE(is_banned, 0) = 0"
    if limit is not None:
        cursor.execute(f"SELECT * FROM users {where} ORDER BY last_active_date DESC, user_id DESC LIMIT ? OFFSET ?", (limit, offset))
    else:
        cursor.execute(f"SELECT * FROM users {where}")
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows


def get_stats() -> dict:
    conn = get_connection()
    cursor = conn.cursor()
    today_str = str(date.today())

    cursor.execute("SELECT COUNT(*) as total FROM users")
    total = cursor.fetchone()["total"]

    cursor.execute("SELECT COUNT(*) as prem FROM users WHERE is_premium = 1")
    prem = cursor.fetchone()["prem"]

    cursor.execute("SELECT COUNT(*) as banned FROM users WHERE COALESCE(is_banned, 0) = 1")
    banned = cursor.fetchone()["banned"]

    cursor.execute("SELECT COUNT(*) as active_today, COALESCE(SUM(daily_generations), 0) as gens_today, COALESCE(SUM(daily_fixes), 0) as fixes_today FROM users WHERE last_active_date = ?", (today_str,))
    today_row = cursor.fetchone()

    cursor.execute("SELECT COUNT(*) as bb_count FROM users WHERE COALESCE(platform_mode, 'bb') = 'bb'")
    bb_count = cursor.fetchone()["bb_count"]

    cursor.execute("SELECT COUNT(*) as tbc_count FROM users WHERE platform_mode = 'tbc'")
    tbc_count = cursor.fetchone()["tbc_count"]

    conn.close()
    return {
        "total_users": total,
        "premium_users": prem,
        "banned_users": banned,
        "active_today": today_row["active_today"],
        "gens_today": today_row["gens_today"],
        "fixes_today": today_row["fixes_today"],
        "bb_users": bb_count,
        "tbc_users": tbc_count,
    }


# Initialize table on import
init_db()
