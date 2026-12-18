"""Course insights: joins ERP course details with Kronos grade-distribution stats."""
import json
from pathlib import Path
from typing import Any

from kgp_mcp.adapters.kronos_adapter import KronosAdapter, normalize_record
from kgp_mcp.infrastructure import course_store

CAVEAT = (
    "Grade data is historical and often self-reported (MetaKGP Kronos / KGP Grades). "
    "It may not correspond to the current professor, syllabus or grading policy - "
    "treat it as a rough guide, not a prediction."
)


def _erp_details(code: str, store_path: Path | None, erp_json_path: Path | None) -> tuple[dict[str, Any] | None, str]:
    """ERP details from the SQLite course store, falling back to the raw ERP timetable JSON."""
    row = course_store.get_course(code, store_path)
    if row:
        return row, "course_store.db (ERP)"
    path = erp_json_path or course_store.ERP_JSON_PATH
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        matches = [i for i in data.get("department_timetables", []) if str(i.get("subject_code", "")).upper() == code]
        if matches:
            return course_store.erp_items_to_courses(matches[:1])[0], "erp_timetable_data.json (ERP)"
    return None, ""


def _stats(grades: dict[str, int]) -> dict[str, Any]:
    total = sum(grades.values())
    if not total:
        return {"total_students": 0}
    pct = {k: round(100 * v / total, 1) for k, v in grades.items()}
    return {
        "total_students": total,
        "percentages": pct,
        "pass_rate": round(100 * (total - grades.get("F", 0)) / total, 1),
        "ex_a_share": round(100 * (grades.get("EX", 0) + grades.get("A", 0)) / total, 1),
        "mode_grade": max(grades, key=lambda k: grades[k]),
    }


async def get_course_insights(
    course_code: str,
    kronos_path: Path | None = None,
    store_path: Path | None = None,
    erp_json_path: Path | None = None,
) -> dict[str, Any]:
    """Join ERP details (professor, credits, slots) with grade stats; always includes data_source + caveat."""
    code = str(course_code or "").strip().upper()
    if not code:
        return {"ok": False, "error": "course_code is required (e.g. 'CS21003')."}

    erp, erp_source = _erp_details(code, store_path, erp_json_path)
    raw = await KronosAdapter(kronos_path).fetch()
    records = [r for r in (normalize_record(x) for x in raw) if r and r["course_code"] == code]

    if not erp and not records:
        return {"ok": False, "course_code": code, "error": f"No ERP or grade data found for {code}.", "caveat": CAVEAT}

    current_prof = (erp or {}).get("professor", "")
    history = []
    for r in sorted(records, key=lambda x: x["semester"], reverse=True):
        prof_then = r["professor"]
        same = bool(current_prof and prof_then and any(
            p.strip().lower() in current_prof.lower() for p in prof_then.split(",") if p.strip()
        ))
        history.append({
            "semester": r["semester"], "professor": prof_then, "grades": r["grades"],
            "stats": _stats(r["grades"]), "data_source": r["data_source"],
            "last_updated": r["last_updated"], "same_professor_as_current": same,
        })

    pooled = {k: sum(h["grades"][k] for h in history) for k in ("EX", "A", "B", "C", "D", "P", "F")} if history else {}
    return {
        "ok": True,
        "course_code": code,
        "erp": erp,
        "erp_source": erp_source or None,
        "grade_history": history,
        "pooled_stats": _stats(pooled) if pooled else None,
        "data_source": sorted({h["data_source"] for h in history}) or None,
        "caveat": CAVEAT,
        "warnings": ([] if erp else ["No ERP course details found; showing grade data only."])
                    + ([] if history else ["No grade-distribution data found for this course."]),
    }
