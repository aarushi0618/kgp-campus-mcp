"""ERP course store with SQLite FTS5 search (data/course_store.db).

Stores ERP course details: code, title, department, credits, L-T-P, professor,
semester, timetable slots and room. FTS5 provides fast ranked search.
"""
import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

from kgp_mcp.infrastructure.database import DATA_DIR, ROOT_DIR

logger = logging.getLogger(__name__)

DB_PATH = DATA_DIR / "course_store.db"
ERP_JSON_PATH = ROOT_DIR / "data" / "erp_timetable_data.json"

_COLUMNS = (
    "course_code", "title", "department", "credits", "ltp",
    "professor", "semester", "timetable_slots", "room",
)


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def init_store(db_path: Path | None = None) -> None:
    """Create the course table and its FTS5 index (idempotent)."""
    with _connect(db_path) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS erp_courses (
                course_code TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                department TEXT,
                credits TEXT,
                ltp TEXT,
                professor TEXT,
                semester TEXT,
                timetable_slots TEXT,
                room TEXT
            )
        """)
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS erp_courses_fts USING fts5(
                course_code, title, professor, department,
                content='erp_courses', content_rowid='rowid'
            )
        """)
        conn.commit()


def upsert_courses(courses: list[dict[str, Any]], db_path: Path | None = None) -> int:
    """Insert or replace courses and rebuild the FTS5 index. Returns the number stored."""
    init_store(db_path)
    count = 0
    with _connect(db_path) as conn:
        for c in courses:
            code = str(c.get("course_code") or "").strip().upper()
            title = str(c.get("title") or "").strip()
            if not code or not title:
                continue
            conn.execute(
                f"INSERT OR REPLACE INTO erp_courses ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})",
                (
                    code, title,
                    str(c.get("department") or code[:2]).strip(),
                    str(c.get("credits") or "").strip(),
                    str(c.get("ltp") or "").strip(),
                    str(c.get("professor") or "").strip(),
                    str(c.get("semester") or "").strip(),
                    str(c.get("timetable_slots") or "").strip(),
                    str(c.get("room") or "").strip(),
                ),
            )
            count += 1
        conn.execute("INSERT INTO erp_courses_fts(erp_courses_fts) VALUES('rebuild')")
        conn.commit()
    return count


def load_from_erp_json(json_path: Path | None = None, db_path: Path | None = None) -> int:
    """Import data/erp_timetable_data.json (output of Scripts/erp_full_sync.py) into the store."""
    path = json_path or ERP_JSON_PATH
    if not path.exists():
        return 0
    data = json.loads(path.read_text(encoding="utf-8"))
    return upsert_courses(erp_items_to_courses(data.get("department_timetables", [])), db_path)


def erp_items_to_courses(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map raw ERP timetable items to the course-store schema."""
    return [
        {
            "course_code": it.get("subject_code"),
            "title": str(it.get("subject_name") or "").title(),
            "department": it.get("department"),
            "credits": it.get("credits"),
            "ltp": it.get("ltp"),
            "professor": it.get("professors"),
            "semester": it.get("semester"),
            "timetable_slots": it.get("slot"),
            "room": it.get("room"),
        }
        for it in items
    ]


def get_course(course_code: str, db_path: Path | None = None) -> dict[str, Any] | None:
    """Fetch a course by exact code; returns None if the store/course is missing."""
    path = db_path or DB_PATH
    if not path.exists():
        return None
    init_store(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM erp_courses WHERE course_code = ?", (course_code.strip().upper(),)
        ).fetchone()
    return dict(row) if row else None


def _fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9]+", query)
    return " ".join(f'"{t}"*' for t in tokens)


def search_courses_fts(query: str, limit: int = 20, db_path: Path | None = None) -> list[dict[str, Any]]:
    """Ranked FTS5 prefix search over code, title, professor and department."""
    path = db_path or DB_PATH
    match = _fts_query(query)
    if not match or not path.exists():
        return []
    init_store(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT c.* FROM erp_courses_fts f
            JOIN erp_courses c ON c.rowid = f.rowid
            WHERE erp_courses_fts MATCH ?
            ORDER BY rank LIMIT ?
            """,
            (match, limit),
        ).fetchall()
    return [dict(r) for r in rows]
