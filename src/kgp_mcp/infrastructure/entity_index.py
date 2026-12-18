"""SQLite FTS5 entity index and adapter health registry (data/entity_fts.db).

Provides:
1. Fast full-text ranked search across normalized CampusEntity records from all domains.
2. Persistent + live adapter health telemetry (status, source_type, last_fetch, counts, errors).
"""
import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kgp_mcp.infrastructure.database import DATA_DIR
from kgp_mcp.models.campus_entity import CampusEntity

logger = logging.getLogger(__name__)

DB_PATH = DATA_DIR / "entity_fts.db"


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def init_index(db_path: Path | None = None) -> None:
    """Create the FTS5 entity tables and adapter health table (idempotent)."""
    with _connect(db_path) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS indexed_entities (
                id TEXT PRIMARY KEY,
                domain TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                search_text TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_indexed_entities_domain ON indexed_entities (domain)")
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS indexed_entities_fts USING fts5(
                id UNINDEXED,
                domain UNINDEXED,
                title,
                description,
                search_text,
                content='indexed_entities',
                content_rowid='rowid'
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS adapter_health (
                adapter_name TEXT PRIMARY KEY,
                domain TEXT NOT NULL,
                status TEXT NOT NULL,
                source_type TEXT NOT NULL,
                last_fetch TEXT,
                entity_count INTEGER NOT NULL DEFAULT 0,
                last_error TEXT
            )
        """)
        conn.commit()


def _flatten_metadata(meta: dict[str, Any]) -> str:
    parts: list[str] = []
    for k, v in meta.items():
        if v is None:
            continue
        if isinstance(v, (list, tuple)):
            parts.append(" ".join(str(x) for x in v))
        elif isinstance(v, dict):
            parts.append(" ".join(f"{dk} {dv}" for dk, dv in v.items()))
        else:
            parts.append(str(v))
    return " ".join(parts)


def index_entities(
    domain: str,
    entities: list[CampusEntity],
    *,
    replace_domain: bool = True,
    db_path: Path | None = None,
) -> int:
    """Upsert CampusEntity records for a domain and refresh the FTS5 index."""
    init_index(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    real = [e for e in entities if e.id != "err"]
    with _connect(db_path) as conn:
        if replace_domain:
            conn.execute("DELETE FROM indexed_entities WHERE domain = ?", (domain,))
        for entity in real:
            search_text = _flatten_metadata(entity.metadata)
            conn.execute(
                """
                INSERT OR REPLACE INTO indexed_entities (
                    id, domain, entity_type, title, description, search_text, payload_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entity.id,
                    domain,
                    entity.entity_type,
                    entity.title,
                    entity.description or "",
                    search_text,
                    json.dumps(entity.model_dump(mode="json")),
                    now_iso,
                ),
            )
        conn.execute("INSERT INTO indexed_entities_fts(indexed_entities_fts) VALUES('rebuild')")
        conn.commit()
    return len(real)


def _fts_match_expr(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9]+", query)
    return " ".join(f'"{t}"*' for t in tokens)


def search_entities_fts(
    query: str,
    domain: str | None = None,
    limit: int = 20,
    db_path: Path | None = None,
) -> list[CampusEntity]:
    """Ranked FTS5 search over indexed CampusEntity records (optionally scoped to one domain)."""
    path = db_path or DB_PATH
    expr = _fts_match_expr(query)
    if not expr or not path.exists():
        return []
    init_index(db_path)
    with _connect(db_path) as conn:
        if domain:
            rows = conn.execute(
                """
                SELECT e.payload_json FROM indexed_entities_fts f
                JOIN indexed_entities e ON e.rowid = f.rowid
                WHERE indexed_entities_fts MATCH ? AND e.domain = ?
                ORDER BY bm25(indexed_entities_fts, 1.0, 1.0, 5.0, 2.0, 1.0)
                LIMIT ?
                """,
                (expr, domain, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT e.payload_json FROM indexed_entities_fts f
                JOIN indexed_entities e ON e.rowid = f.rowid
                WHERE indexed_entities_fts MATCH ?
                ORDER BY bm25(indexed_entities_fts, 1.0, 1.0, 5.0, 2.0, 1.0)
                LIMIT ?
                """,
                (expr, limit),
            ).fetchall()
    results: list[CampusEntity] = []
    for row in rows:
        try:
            results.append(CampusEntity(**json.loads(row["payload_json"])))
        except Exception as exc:
            logger.debug(f"Skipping corrupted FTS row: {exc}")
    return results


def rank_entities_with_fts(
    query: str,
    domain: str,
    entities: list[CampusEntity],
    limit: int = 20,
    db_path: Path | None = None,
) -> list[CampusEntity]:
    """Index the domain's entities in FTS5 and return them ordered by FTS5 relevance."""
    real = [e for e in entities if e.id != "err"]
    if not real:
        return []
    if not query or not query.strip():
        return real[:limit]
    try:
        index_entities(domain, real, replace_domain=True, db_path=db_path)
        ranked = search_entities_fts(query, domain=domain, limit=limit, db_path=db_path)
        if ranked:
            seen = {e.id for e in ranked}
            remainder = [e for e in real if e.id not in seen]
            return (ranked + remainder)[:limit]
    except Exception as exc:
        logger.debug(f"FTS5 ranking fallback for domain={domain}: {exc}")
    return real[:limit]


def record_adapter_health(
    adapter_name: str,
    domain: str,
    status: str,
    source_type: str,
    entity_count: int = 0,
    last_error: str | None = None,
    last_fetch: str | None = None,
    db_path: Path | None = None,
) -> None:
    """Persist the latest health snapshot for an adapter."""
    init_index(db_path)
    ts = last_fetch or datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO adapter_health (
                adapter_name, domain, status, source_type, last_fetch, entity_count, last_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (adapter_name, domain, status, source_type, ts, entity_count, last_error),
        )
        conn.commit()


def get_all_adapter_health(db_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return persisted adapter health records keyed by adapter_name."""
    path = db_path or DB_PATH
    if not path.exists():
        return {}
    init_index(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT adapter_name, domain, status, source_type, last_fetch, entity_count, last_error "
            "FROM adapter_health ORDER BY adapter_name ASC"
        ).fetchall()
    return {r["adapter_name"]: dict(r) for r in rows}
