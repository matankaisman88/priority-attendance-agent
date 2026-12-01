"""Unit tests for the Priority attendance report parser."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.parser import parse_attendance_text, summarize_records

SAMPLE_REPORT = """תאריך\tיום\tכניסה\tיציאה\tקוד / סטטוס\tשעות עבודה
01/11/2026\tא\t08:00\t17:00\tש.מתקן\t9.00
02/11/2026\tב\t08:25\t16:25\tרגיל\t8.00
03/11/2026\tג\t08:00\t17:00\tחופש.ח\t—
04/11/2026\tד\t08:00\t17:00\tעב-חוץ\t9.00
06/11/2026\tו\t—\t—\tפנוי\t—
07/11/2026\tשבת\t—\t—\tשבת/חג\t—
30/11/2026\tב\t08:00\t17:00\tעב-חוץ (לא מחושב)\t9.00*
"""


def test_parse_sample_report() -> None:
    records = parse_attendance_text(SAMPLE_REPORT)
    assert len(records) == 7

    # 01/11 work day
    assert records[0].date == "01/11/2026"
    assert records[0].priority_date == "01/11/26"
    assert records[0].action == "report"
    assert records[0].status == "ש.מתקן"
    assert records[0].entry_time == "08:00"
    assert records[0].exit_time == "17:00"

    # 03/11 vacation/special code with hours
    assert records[2].action == "report"
    assert records[2].status == "חופש.ח"
    assert records[2].hours is None

    # 06/11 Friday and 07/11 Saturday must ALWAYS be skipped
    assert records[4].action == "skip_weekend"
    assert records[4].entry_time is None
    assert records[5].action == "skip_weekend"
    assert records[5].exit_time is None

    # 30/11 strips asterisk from hours and preserves note
    assert records[6].action == "report"
    assert records[6].hours == "9.00"
    assert records[6].notes == "לא מחושב"


def test_summary_counts() -> None:
    records = parse_attendance_text(SAMPLE_REPORT)
    summary = summarize_records(records)
    assert summary["total_days"] == 7
    assert summary["reportable_days"] == 5
    assert summary["skipped_weekend_days"] == 2
    assert summary["skipped_empty_days"] == 0
    assert summary["total_reported_hours"] == 35.0


def test_parse_bittime_with_headers_and_single_spaces() -> None:
    raw = """דף 1- דוח פיצול תקופתי (דו'ח בלבד) BIT-TIME
עובד: ישראל ישראלי | חודש: 11/2026
תאריך יום כניסה יציאה סטטוס שעות
01/11/2026 א 08:00 17:00 רגיל 9.00
06/11/2026 ו — — פנוי —
30/11/2026 ב 08:00 17:00 עב-חוץ (לא מחושב) 9.00*
סה"כ שעות לתקופה: 18.00
"""
    records = parse_attendance_text(raw)
    assert len(records) == 3
    assert records[0].action == "report"
    assert records[0].status == "רגיל"
    assert records[1].action == "skip_weekend"
    assert records[2].status == "עב-חוץ (לא מחושב)"
    assert records[2].hours == "9.00"
