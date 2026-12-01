"""Command-line interface for the Priority Attendance Agent."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from src.parser import parse_attendance_text, summarize_records
from src.priority_automator import AutomatorConfig, PriorityAutomator


def main() -> None:
    parser = argparse.ArgumentParser(description="Update Priority ERP attendance from a report file.")
    parser.add_argument("--file", "-f", required=True, help="Path to attendance report (TXT/CSV/TSV).")
    parser.add_argument("--cdp-url", default="http://localhost:9222", help="Chrome CDP endpoint URL.")
    parser.add_argument(
        "--priority-url",
        default="https://priority.aman.co.il",
        help="Substring to match the open Priority tab.",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Run live against Chrome CDP (default is dry-run).",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Reset mode: rewrite every reportable day from the report, even rows that already match.",
    )
    args = parser.parse_args()

    raw_text = Path(args.file).read_text(encoding="utf-8")
    records = parse_attendance_text(raw_text)
    summary = summarize_records(records)

    config = AutomatorConfig(
        cdp_url=args.cdp_url,
        priority_url_substring=args.priority_url,
        dry_run=not args.execute,
        overwrite_all=args.overwrite,
    )
    automator = PriorityAutomator(config)
    execution = automator.run(records)

    print(json.dumps({"summary": summary, "execution": execution}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
