"""Attendance report parser and validator for Priority ERP automation.

Parses Hebrew attendance tables (tab/pipe/multi-space separated or CSV) into
structured day records while enforcing Priority business rules:
- Fridays ('ו') and Saturdays ('שבת') are NEVER reported as work days.
- Existing records are NOT deleted (update-only), except in an explicitly confirmed "Delete reports" action.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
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
    "עב-חוץ לאמחושב": "עב-חוץ (לא מחושב)",
    "עב-חוץ לאמחוש": "עב-חוץ (לא מחושב)",
    "עב-חוץ (לאמחושב)": "עב-חוץ (לא מחושב)",
    "עב-חוץ (לאמחוש)": "עב-חוץ (לא מחושב)",
    "חופש.ח": "חופש.ח",
    "חופש": "חופש",
    "מחלה": "מחלה",
    "מילואים": "מילואים",
    "פנוי": "פנוי",
    "שבת/חג": "שבת/חג",
}

# Hebrew day letters -> Python weekday() (Mon=0 ... Sun=6)
DAY_TO_WEEKDAY = {"א": 6, "ב": 0, "ג": 1, "ד": 2, "ה": 3, "ו": 4, "ש": 5, "שבת": 5}
DAY_LETTER_BY_WEEKDAY = {6: "א", 0: "ב", 1: "ג", 2: "ד", 3: "ה", 4: "ו", 5: "שבת"}
DAY_TOKENS = set(DAY_TO_WEEKDAY) | {"ו'", "ש'"}

# Invisible bidi/format characters that PDF / web copy-paste injects into Hebrew text
_INVISIBLE_RE = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff\u00a0]")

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

    # Workday row: date, day, [entry], [exit], [optional status...], [optional 1-2 hours columns]
    rest = parts[2:]
    times: list[str] = []
    while rest and len(times) < 2 and TIME_RE.match(rest[0]):
        times.append(rest.pop(0))
    hours_tokens: list[str] = []
    while rest and HOURS_TOKEN_RE.match(rest[-1]):
        hours_tokens.insert(0, rest.pop())

    status = " ".join(rest).strip() or "רגיל"
    hours = hours_tokens[0] if hours_tokens else ""
    if len(times) == 2:
        entry, exit_ = times
    elif len(times) == 1:
        if hours_tokens:
            # A single time token alongside a decimal hours column cannot be classified as entry or exit
            entry, exit_ = times[0], "?"
        else:
            # Single time token without decimal hours represents exit-only (WFH duration)
            entry, exit_ = "", times[0]
    else:
        entry, exit_ = "", ""
    return [parts[0], parts[1], entry, exit_, status, hours]


def _to_minutes(t: str) -> int:
    hh, mm = t.split(":")
    return int(hh) * 60 + int(mm)


def _from_minutes(total: int) -> str:
    total %= 24 * 60
    return f"{total // 60:02d}:{total % 60:02d}"


def _hours_to_minutes(hours: str | None) -> int | None:
    if not hours:
        return None
    try:
        return round(float(hours) * 60)
    except ValueError:
        return None


def _infer_next_date(prev_iso: str, day_letter: str) -> str | None:
    """Return the first date after prev_iso (DD/MM/YYYY) whose weekday matches day_letter."""
    weekday = DAY_TO_WEEKDAY.get(day_letter.rstrip("'"))
    if weekday is None:
        return None
    prev = datetime.strptime(prev_iso, "%d/%m/%Y")
    for delta in range(1, 8):
        cand = prev + timedelta(days=delta)
        if cand.weekday() == weekday:
            return cand.strftime("%d/%m/%Y")
    return None


def _fill_missing_dates(records: list[AttendanceRecord]) -> list[AttendanceRecord]:
    """Insert calendar days that are absent between the first and last record.

    Weekend days become skip_weekend; missing work days are NOT invented: they are
    emitted as skip_empty so the user sees them and nothing is fabricated.
    """
    if len(records) < 2:
        return records
    by_date = {r.date: r for r in records}
    parsed = sorted(datetime.strptime(d, "%d/%m/%Y") for d in by_date)
    out: list[AttendanceRecord] = []
    cur = parsed[0]
    while cur <= parsed[-1]:
        key = cur.strftime("%d/%m/%Y")
        if key in by_date:
            out.append(by_date[key])
        else:
            letter = DAY_LETTER_BY_WEEKDAY[cur.weekday()]
            short = cur.strftime("%d/%m/%y")
            if cur.weekday() in (4, 5):
                out.append(AttendanceRecord(
                    date=key, priority_date=short, day_of_week=letter, entry_time=None,
                    exit_time=None, status="שבת/חג" if cur.weekday() == 5 else "פנוי",
                    hours=None, action="skip_weekend",
                    skip_reason="יום שישי/שבת או יום פנוי — לא מדווח בפריוריטי",
                    notes="תאריך חסר בדוח — הושלם אוטומטית",
                ))
            else:
                out.append(AttendanceRecord(
                    date=key, priority_date=short, day_of_week=letter, entry_time=None,
                    exit_time=None, status="חסר", hours=None, action="skip_empty",
                    skip_reason="היום חסר בדוח — לא מדווח (לא מומצאות שעות)",
                    notes="תאריך חסר בדוח",
                ))
        cur += timedelta(days=1)
    return out


def parse_attendance_text(raw_text: str, fill_gaps: bool = True) -> list[AttendanceRecord]:
    """Parse a raw attendance report into normalized AttendanceRecord objects.

    Supports tab-separated (Excel/table paste), pipe-separated (Markdown),
    CSV, or multi-space/single-space aligned text (e.g. BIT-TIME reports).
    Non-date header, title, page-number, and summary lines are skipped.
    """
    records: list[AttendanceRecord] = []
    for line_no, raw_line in enumerate(_INVISIBLE_RE.sub(" ", raw_text).splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        # Strip stray leading Hebrew letter glued to a date (e.g. "ב2/11/26") from PDF/web copy-paste
        stripped = re.sub(r"^[א-ת](?=\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}(?:\s|$))", "", stripped)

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

        # Partially filled row: the date is missing but the weekday letter is present.
        # Infer the date as the next calendar day matching that weekday after the previous row.
        if records and not DATE_RE.match(cells[0].strip()) and not DATE_RE.match(first_token):
            letter = None
            if cells[0].strip() in DAY_TOKENS or (len(cells) == 1 and first_token in DAY_TOKENS):
                letter = first_token if len(cells) == 1 else cells[0].strip()
                has_cells_layout = len(cells) >= 4 and "\t" in stripped
                inferred = _infer_next_date(records[-1].date, letter)
                if inferred:
                    stripped = ("\t".join([inferred] + cells) if has_cells_layout else f"{inferred} {stripped}")
            elif cells[0].strip() == "" and len(cells) > 1 and cells[1].strip() in DAY_TOKENS:
                inferred = _infer_next_date(records[-1].date, cells[1].strip())
                if inferred:
                    cells[0] = inferred
                    stripped = "\t".join(cells)
            if letter or cells[0].strip() == "" or DATE_RE.match(stripped.split()[0]):
                cells = _split_row(stripped)
                tokens = stripped.split()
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
        ambiguous_single_time = raw_exit.strip() == "?"
        entry_time = _normalize_time(raw_entry)
        exit_time = None if ambiguous_single_time else _normalize_time(raw_exit)
        status = STATUS_ALIASES.get(raw_status, raw_status)
        hours_clean = _clean_cell(raw_hours).rstrip("*") or None
        notes_list: list[str] = []

        try:
            expected_wd = datetime.strptime(full_date, "%d/%m/%Y").weekday()
            given_wd = DAY_TO_WEEKDAY.get(day_of_week.rstrip("'"))
            if given_wd is not None and given_wd != expected_wd:
                notes_list.append(
                    f"אזהרה: היום '{day_of_week}' אינו תואם לתאריך (בפועל {DAY_LETTER_BY_WEEKDAY[expected_wd]})"
                )
        except ValueError:
            pass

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

        is_vacation = status.startswith("חופש")
        dur = _hours_to_minutes(hours_clean)
        if not ambiguous_single_time:
            if entry_time and not exit_time and dur:
                exit_time = _from_minutes(_to_minutes(entry_time) + dur)
                notes_list.append(f"שעת יציאה חושבה מכניסה + שעות ({hours_clean})")
            elif exit_time and not entry_time and dur:
                entry_time = _from_minutes(_to_minutes(exit_time) - dur)
                notes_list.append(f"שעת כניסה חושבה מיציאה - שעות ({hours_clean})")
            elif exit_time and not entry_time and not dur:
                work_minutes = _to_minutes(exit_time)
                if work_minutes > 0:
                    raw_duration = exit_time
                    entry_time = "08:00"
                    exit_time = _from_minutes(_to_minutes(entry_time) + work_minutes)
                    hours_clean = f"{work_minutes / 60:.2f}"
                    dur = work_minutes
                    notes_list.append(
                        f"עבודה מהבית לפי שעות ביציאה ({raw_duration}) — הוגדר {entry_time}–{exit_time}"
                    )
                else:
                    exit_time = None
        if is_vacation and not entry_time and not exit_time:
            entry_time, exit_time = "08:00", "17:00"
            notes_list.append("חופשה ללא שעות — הוגדר 08:00–17:00 לפי כלל החופשה")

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
                    skip_reason=(
                        "שעה אחת בלבד בדוח — לא ניתן לדעת אם כניסה או יציאה"
                        if ambiguous_single_time
                        else "חסרות שעות כניסה/יציאה"
                    ),
                    notes="; ".join(notes_list) or None,
                )
            )
            continue

        if "לא מחושב" in status:
            notes_list.append("לא מחושב")
        if entry_time and exit_time and dur and hours_clean:
            span = (_to_minutes(exit_time) - _to_minutes(entry_time)) % (24 * 60)
            if abs(span - dur) > 1 and not is_vacation:
                notes_list.append(
                    f"אזהרה: שעות הדוח ({hours_clean}) לא תואמות להפרש כניסה-יציאה ({span / 60:.2f})"
                )
        notes = "; ".join(notes_list) or None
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

    return _fill_missing_dates(records) if fill_gaps else records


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
