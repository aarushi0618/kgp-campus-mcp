"""Tests for database chronological sorting and ERP shadow sync parsing."""
import importlib
from pathlib import Path

import kgp_mcp.infrastructure.database as db_mod


def test_parse_time_to_minutes():
    assert db_mod.parse_time_to_minutes("08:00 AM") == 480
    assert db_mod.parse_time_to_minutes("12:00 PM") == 720
    assert db_mod.parse_time_to_minutes("12:30 AM") == 30
    assert db_mod.parse_time_to_minutes("03:00 PM") == 900
    assert db_mod.parse_time_to_minutes("14:30") == 870
    assert db_mod.parse_time_to_minutes("") is None


def test_database_chronological_sort_12h(tmp_path: Path, monkeypatch):
    """Afternoon classes (03:00 PM) must sort after morning classes (08:00 AM)."""
    test_db = tmp_path / "campus_cache.db"
    monkeypatch.setattr(db_mod, "DB_PATH", test_db)
    monkeypatch.setattr(db_mod, "DATA_DIR", tmp_path)

    db_mod.insert_classes_sync(
        "25CH10099",
        [
            {
                "course_code": "CS21203",
                "course_name": "Algorithms - I",
                "day_of_week": "Monday",
                "start_time": "03:00 PM",
                "end_time": "03:55 PM",
                "location": "NC323",
            },
            {
                "course_code": "CH21202",
                "course_name": "Mass Transfer I",
                "day_of_week": "Monday",
                "start_time": "12:00 PM",
                "end_time": "12:55 PM",
                "location": "NR124",
            },
            {
                "course_code": "MA20205",
                "course_name": "Probability",
                "day_of_week": "Monday",
                "start_time": "08:00 AM",
                "end_time": "08:55 AM",
                "location": "NR222",
            },
        ],
    )

    rows = db_mod.get_classes_sync("25CH10099", target_day="Monday")
    assert [r["start_time"] for r in rows] == ["08:00", "12:00", "15:00"]


def test_erp_shadow_sync_parity_and_grid():
    """parse_visual_grid should respect ODD/EVEN room split and multi-slot colspan."""
    sync_mod = importlib.import_module("erp_shadow_sync")
    scripts_mod = importlib.import_module("Scripts.erp_shadow_sync")

    assert scripts_mod.get_user_parity("25CH10025") == "ODD"
    assert scripts_mod.get_user_parity("25CH10024") == "EVEN"
    assert callable(sync_mod.parse_visual_grid)

    html = """
    <table border="1">
      <tr>
        <th>Day Name</th>
        <th>8:00 AM-8:55 AM</th>
        <th>3:00 PM-3:55 PM</th>
        <th>4:00 PM-4:55 PM</th>
      </tr>
      <tr>
        <td>MON</td>
        <td>MA20205<br>NR221<br>MA20205<br>NR222</td>
        <td colspan="2">CH21291<br>LAB1</td>
      </tr>
    </table>
    """
    odd_classes = scripts_mod.parse_visual_grid(html, user_id="25CH10025")
    even_classes = scripts_mod.parse_visual_grid(html, user_id="25CH10024")

    assert [c["start_time"] for c in odd_classes] == ["08:00 AM", "03:00 PM"]
    assert odd_classes[0]["location"] == "NR221"
    assert even_classes[0]["location"] == "NR222"
    assert odd_classes[1]["end_time"] == "04:55 PM"
