"""Personalized Student ERP Timetable Sync Daemon (Shadow Sync Pipeline)."""
import importlib.util
from pathlib import Path

# Load Scripts/erp_shadow_sync.py (case-safe for Linux/macOS and Windows)
_root = Path(__file__).resolve().parent
_script_path = _root / "Scripts" / "erp_shadow_sync.py"
if not _script_path.exists():
    _script_path = _root / "scripts" / "erp_shadow_sync.py"

_spec = importlib.util.spec_from_file_location("kgp_erp_shadow_sync", _script_path)
if _spec is None or _spec.loader is None:
    raise ImportError(f"Could not load erp_shadow_sync module from {_script_path}")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

main = _mod.main
run_sync = _mod.run_sync
parse_visual_grid = _mod.parse_visual_grid
fetch_student_timetable_html = _mod.fetch_student_timetable_html

__all__ = ["main", "run_sync", "parse_visual_grid", "fetch_student_timetable_html"]

if __name__ == "__main__":
    main()
