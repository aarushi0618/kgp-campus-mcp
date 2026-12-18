"""SQLite database layer for personalized campus data (campus_cache.db)."""
import re
import sqlite3
from pathlib import Path
from typing import Any

# database.py is located at src/kgp_mcp/infrastructure/database.py -> 4 parents to project root
ROOT_DIR = Path(__file__).resolve().parent.parent.parent.parent
DATA_DIR = ROOT_DIR / "data"
DB_PATH = DATA_DIR / "campus_cache.db"

DAY_ORDER = {
    "Monday": 1,
    "Tuesday": 2,
    "Wednesday": 3,
    "Thursday": 4,
    "Friday": 5,
    "Saturday": 6,
    "Sunday": 7,
}


def parse_time_to_minutes(time_str: str | None) -> int | None:
    """Convert '08:00 AM', '03:00 PM', or '14:30' to minutes since midnight."""
    if not time_str:
        return None
    s = str(time_str).strip().upper()
    m = re.search(r"(\d{1,2}):(\d{2})\s*([AP]M)?", s)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2))
    period = m.group(3)
    if period == "PM" and hour < 12:
        hour += 12
    elif period == "AM" and hour == 12:
        hour = 0
    return hour * 60 + minute


def normalize_time_24h(time_str: str | None) -> str:
    """Normalize '08:00 AM' / '3:05 PM' / '14:30' to zero-padded 24-hour 'HH:MM'.

    Returns the stripped input unchanged if it cannot be parsed.
    """
    mins = parse_time_to_minutes(time_str)
    if mins is None:
        return str(time_str or "").strip()
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _migrate_times_to_24h(db: sqlite3.Connection) -> None:
    """Idempotent, non-destructive migration of legacy 12-hour strings to 24-hour HH:MM."""
    rows = db.execute(
        "SELECT id, start_time, end_time FROM user_classes "
        "WHERE UPPER(start_time) LIKE '%M' OR UPPER(end_time) LIKE '%M'"
    ).fetchall()
    for row_id, start, end in rows:
        db.execute(
            "UPDATE user_classes SET start_time = ?, end_time = ? WHERE id = ?",
            (normalize_time_24h(start), normalize_time_24h(end), row_id),
        )


def init_db_sync() -> None:
    """Initialize campus_cache.db with user_classes table synchronously."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS user_classes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                course_code TEXT NOT NULL,
                course_name TEXT,
                day_of_week TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                location TEXT
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_user_classes_user ON user_classes (user_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_user_classes_day ON user_classes (user_id, day_of_week)")
        _migrate_times_to_24h(db)
        db.commit()


def insert_classes_sync(user_id: str, classes_list: list[dict[str, Any]]) -> None:
    """Clear existing classes for user_id and insert freshly synced classes synchronously."""
    init_db_sync()
    with sqlite3.connect(DB_PATH) as db:
        db.execute("DELETE FROM user_classes WHERE user_id = ?", (user_id,))
        for c in classes_list:
            db.execute("""
                INSERT INTO user_classes (
                    user_id, course_code, course_name, day_of_week, start_time, end_time, location
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                user_id,
                str(c.get("course_code") or "").strip().upper(),
                str(c.get("course_name") or "").strip(),
                str(c.get("day_of_week") or "").strip().capitalize(),
                normalize_time_24h(c.get("start_time")),
                normalize_time_24h(c.get("end_time")),
                str(c.get("location") or "Not specified").strip(),
            ))
        db.commit()


def get_classes_sync(user_id: str, target_day: str | None = None) -> list[dict[str, Any]]:
    """Retrieve scheduled classes for user_id synchronously, sorted chronologically."""
    if not DB_PATH.exists():
        return []

    init_db_sync()
    with sqlite3.connect(DB_PATH) as db:
        db.row_factory = sqlite3.Row
        if target_day:
            day_clean = target_day.strip().capitalize()
            cursor = db.execute("""
                SELECT id, user_id, course_code, course_name, day_of_week, start_time, end_time, location
                FROM user_classes
                WHERE user_id = ? AND day_of_week = ?
            """, (user_id, day_clean))
        else:
            cursor = db.execute("""
                SELECT id, user_id, course_code, course_name, day_of_week, start_time, end_time, location
                FROM user_classes
                WHERE user_id = ?
            """, (user_id,))
        rows = [dict(row) for row in cursor.fetchall()]

    def _sort_key(row: dict[str, Any]) -> tuple[int, int, str]:
        mins = parse_time_to_minutes(row.get("start_time"))
        return (
            DAY_ORDER.get(str(row.get("day_of_week") or ""), 8),
            mins if mins is not None else 9999,
            str(row.get("course_code") or ""),
        )

    rows.sort(key=_sort_key)
    return rows


async def init_db() -> None:
    """Initialize campus_cache.db with user_classes table."""
    init_db_sync()


async def insert_classes(user_id: str, classes_list: list[dict[str, Any]]) -> None:
    """Clear existing classes for user_id and insert freshly synced classes."""
    insert_classes_sync(user_id, classes_list)


async def get_classes(user_id: str, target_day: str | None = None) -> list[dict[str, Any]]:
    """Retrieve scheduled classes for user_id, optionally filtered by day_of_week."""
    return get_classes_sync(user_id, target_day)
