"""Normalize a public Kronos / KGP Grades export into data/kronos_grades.json.

Usage:
    python Scripts/load_kronos.py --input path/to/export.csv|json
    python Scripts/load_kronos.py --url https://<public-dataset>.json   (public datasets only)

The output is read by kgp_mcp.adapters.kronos_adapter.KronosAdapter.
"""
import argparse
import csv
import io
import json
import sys
import urllib.request
from pathlib import Path

from kgp_mcp.adapters.kronos_adapter import DEFAULT_DATA_PATH, load_records, normalize_record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="Local .json or .csv export")
    parser.add_argument("--url", help="URL of a public .json or .csv dataset")
    parser.add_argument("--output", type=Path, default=DEFAULT_DATA_PATH)
    args = parser.parse_args()

    if args.url:
        with urllib.request.urlopen(args.url, timeout=30) as resp:  # noqa: S310 - user-supplied public URL
            body = resp.read().decode("utf-8")
        raw = list(csv.DictReader(io.StringIO(body))) if args.url.lower().endswith(".csv") else json.loads(body)
        if isinstance(raw, dict):
            raw = raw.get("records") or raw.get("courses") or []
    elif args.input:
        raw = load_records(args.input)
    else:
        parser.error("provide --input or --url")

    records = [r for r in (normalize_record(x) for x in raw) if r]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(records, indent=2), encoding="utf-8")
    print(f"Wrote {len(records)} grade records to {args.output}")
    return 0 if records else 1


if __name__ == "__main__":
    sys.exit(main())
