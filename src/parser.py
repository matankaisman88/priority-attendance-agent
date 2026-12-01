"""Attendance report parser and validator for Priority ERP automation.

Parses Hebrew attendance tables (tab/pipe/multi-space separated or CSV) into
structured day records while enforcing Priority business rules:
- Fridays ('ו') and Saturdays ('שבת') are NEVER reported as work days.
- Existing records are NEVER deleted (update-only).
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal

ActionType = Literal["report", "skip_weekend", "skip_empty"]

WEEKEND_DAYS = {"ו", "ו'", "שבת", "ש", "ש'"}
NON_WORK_STATUSES = {"פנוי", "שבת/חג", "שבת", "חג"}

# Canonical status mapping for Priority reporting
STATUS_ALIASES: dict[str, str] = {
    "רגיל": "רגיל",
    "ש.מתקן": "ש.מתקן",
    "עב-חוץ": "עב-חוץ",
    "עב-חוץ (לא מחושב)": "עב-חוץ (לא מחושב)",
    "עב-חוץ לא מחושב": "עב-חוץ (לא מחושב)",
    "חופש.ח": "חופש.ח",
    "חופש": "חופש",
    "מחלה": "מחלה",
    "מילואים": "מילואים",
    "פנוי": "פנוי",
    "שבת/חג": "שבת/חג",
}

DATE_RE = re.compile(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})$")
TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


@dataclass
class AttendanceRecord:
    """Normalized representation of a single calendar day in the attendance report."""

    date: str  # DD/MM/YYYY
    priority_date: str  # DD/MM/YY
    day_of_week: str
    entry_time: str | None  # HH:MM or None
    exit_time: str | None  # HH:MM or None
    status: str
    hours: str | None  # e.g. "9.00" or None
    action: ActionType
    skip_reason: str | None = None
    notes: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _clean_cell(value: str) -> str:
    cleaned = value.strip()
    if cleaned in {"—", "-", "–", ""}:
        return ""
    return cleaned


def _normalize_date(raw_date: str) -> tuple[str, str]:
    match = DATE_RE.match(raw_date.strip())
    if not match:
        raise ValueError(f"Invalid date format: {raw_date!r}")
    day, month, year = match.groups()
    if len(year) == 2:
        year_full = f"20{year}"
        year_short = year
    else:
        year_full = year
        year_short = year[-2:]
    # Validate calendar date
    datetime.strptime(f"{int(day):02d}/{int(month):02d}/{year_full}", "%d/%m/%Y")
    return f"{int(day):02d}/{int(month):02d}/{year_full}", f"{int(day):02d}/{int(month):02d}/{year_short}"


def _normalize_time(raw_time: str) -> str | None:
    cleaned = _clean_cell(raw_time)
    if not cleaned:
        return None
    match = TIME_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid time format: {raw_time!r}")
    hh, mm = int(match.group(1)), int(match.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Out-of-range time: {raw_time!r}")
    return f"{hh:02d}:{mm:02d}"


def _split_row(line: str) -> list[str]:
    if "\t" in line:
        return [c.strip() for c in line.split("\t")]
    if "|" in line:
        cells = [c.strip() for c in line.split("|")]
        if cells and cells[0] == "":
            cells = cells[1:]
        if cells and cells[-1] == "":
            cells = cells[:-1]
        return cells
    if "," in line and not re.search(r"\d,\d", line):
        return [c.strip() for c in next(csv.reader(io.StringIO(line)))]
    return [c.strip() for c in re.split(r"\s{2,}", line.strip())]


def _is_header_or_separator(cells: list[str]) -> bool:
    if not cells:
        return True
    first = cells[0].strip()
    if first in {"תאריך", "Date", "date"}:
        return True
    if all(re.fullmatch(r"[-:=|\s]+", c or "-") for c in cells):
        return True
    return False


HOURS_TOKEN_RE = re.compile(r"^(\d+(?:\.\d+)?\*?|[—\-–])$")


def _split_single_space_date_row(line: str) -> list[str]:
    """Fallback splitter for PDF/web-pasted BIT-TIME rows separated by single spaces."""
    parts = line.split()
    if not parts or not DATE_RE.match(parts[0]):
        return parts

    # Weekend/non-work rows like "6/11/26 ו פנוי" or "7/11/26 שבת שבת/חג"
    if len(parts) >= 2 and parts[1] in WEEKEND_DAYS:
        status = " ".join(parts[2:]) if len(parts) >= 3 else "פנוי"
        return [parts[0], parts[1], "", "", status]

    if len(parts) < 5:
        return parts

    # Workday row: date, day, entry, exit, [optional status...], [optional 1-2 hours columns]
    rest = parts[4:]
    hours_tokens: list[str] = []
    while rest and HOURS_TOKEN_RE.match(rest[-1]):
        hours_tokens.insert(0, rest.pop())

    status = " ".join(rest).strip() or "רגיל"
    hours = hours_tokens[0] if hours_tokens else ""
    return [parts[0], parts[1], parts[2], parts[3], status, hours]


def parse_attendance_text(raw_text: str) -> list[AttendanceRecord]:
    """Parse a raw attendance report into normalized AttendanceRecord objects.

    Supports tab-separated (Excel/table paste), pipe-separated (Markdown),
    CSV, or multi-space/single-space aligned text (e.g. BIT-TIME reports).
    Non-date header, title, page-number, and summary lines are skipped.
    """
    records: list[AttendanceRecord] = []
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue

        cells = _split_row(stripped)
        if _is_header_or_separator(cells):
            continue

        # Handle wrapped BIT-TIME hours line (e.g. "9.00 9.00" on the line after "עב-חוץ")
        tokens = stripped.split()
        if (
            records
            and records[-1].action == "report"
            and records[-1].hours is None
            and 1 <= len(tokens) <= 2
            and all(re.fullmatch(r"\d+(?:\.\d+)?\*?", t) for t in tokens)
        ):
            records[-1].hours = tokens[0].rstrip("*")
            continue

        # Skip report titles, page headers, employee metadata, and summary footers
        # (lines that do not begin with a calendar date).
        first_token = tokens[0]
        if not DATE_RE.match(cells[0].strip()) and not DATE_RE.match(first_token):
            continue

        if len(cells) < 5 and DATE_RE.match(first_token):
            cells = _split_single_space_date_row(stripped)

        if len(cells) < 5:
            raise ValueError(
                f"Line {line_no} has only {len(cells)} columns (expected at least 5: "
                f"date, day, entry, exit, status): {raw_line!r}"
            )

        raw_date = cells[0]
        day_of_week = cells[1].strip()
        raw_entry = cells[2]
        raw_exit = cells[3]
        raw_status = cells[4].strip()
        raw_hours = cells[5] if len(cells) > 5 else ""

        full_date, short_date = _normalize_date(raw_date)
        entry_time = _normalize_time(raw_entry)
        exit_time = _normalize_time(raw_exit)
        status = STATUS_ALIASES.get(raw_status, raw_status)
        hours_clean = _clean_cell(raw_hours).rstrip("*") or None

        is_weekend = day_of_week in WEEKEND_DAYS or status in NON_WORK_STATUSES
        if is_weekend:
            records.append(
                AttendanceRecord(
                    date=full_date,
                    priority_date=short_date,
                    day_of_week=day_of_week,
                    entry_time=None,
                    exit_time=None,
                    status=status,
                    hours=None,
                    action="skip_weekend",
                    skip_reason="יום שישי/שבת או יום פנוי — לא מדווח בפריוריטי",
                )
            )
            continue

        if not entry_time or not exit_time:
            records.append(
                AttendanceRecord(
                    date=full_date,
                    priority_date=short_date,
                    day_of_week=day_of_week,
                    entry_time=entry_time,
                    exit_time=exit_time,
                    status=status,
                    hours=hours_clean,
                    action="skip_empty",
                    skip_reason="חסרות שעות כניסה/יציאה",
                )
            )
            continue

        notes = "לא מחושב" if "לא מחושב" in raw_status else None
        records.append(
            AttendanceRecord(
                date=full_date,
                priority_date=short_date,
                day_of_week=day_of_week,
                entry_time=entry_time,
                exit_time=exit_time,
                status=status,
                hours=hours_clean,
                action="report",
                notes=notes,
            )
        )

    return records


def summarize_records(records: list[AttendanceRecord]) -> dict:
    """Return summary counts and total reportable hours."""
    reportable = [r for r in records if r.action == "report"]
    skipped_weekend = [r for r in records if r.action == "skip_weekend"]
    skipped_empty = [r for r in records if r.action == "skip_empty"]

    total_hours = 0.0
    for r in reportable:
        if r.hours:
            try:
                total_hours += float(r.hours)
            except ValueError:
                pass

    return {
        "total_days": len(records),
        "reportable_days": len(reportable),
        "skipped_weekend_days": len(skipped_weekend),
        "skipped_empty_days": len(skipped_empty),
        "total_reported_hours": round(total_hours, 2),
    }
