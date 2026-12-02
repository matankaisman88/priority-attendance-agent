"""Unit tests for the Priority attendance report parser."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.parser import parse_attendance_text, summarize_records
from src.priority_automator import PriorityAutomator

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
    records = parse_attendance_text(SAMPLE_REPORT, fill_gaps=False)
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
    records = parse_attendance_text(SAMPLE_REPORT, fill_gaps=False)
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
    records = parse_attendance_text(raw, fill_gaps=False)
    assert len(records) == 3
    assert records[0].action == "report"
    assert records[0].status == "רגיל"
    assert records[1].action == "skip_weekend"
    assert records[2].status == "עב-חוץ (לא מחושב)"
    assert records[2].hours == "9.00"


def test_parse_full_real_bittime_report() -> None:
    raw = """דף 1- דוח פיצול תקופתי (דו'ח בלבד) BIT-TIME
בוצע ב - 1/12/26 בשעה: 2:51 מתאריך: 1/11/26 עד תאריך: 30/11/26 זיהוי התוכנית - 2042TBAB
====================================================================================================================================
עובד : 30149122 קייסמן מתן מפעל 33 מיקור חוץ - עובדי מטה
הסכם ראשי 13 מיקור חוץ % משרה : 100.00
אגף: 00050 חטיבת טכנולוגיות מחלקה: 00056 דיגיטל ודאטה מדור: 00001 כללי
====================================================================================================================================
תקן
תאריך יום כניסה יציאה קוד סה"כ סה"כ ...... ...... ...... ...... ...... ...... ...... ...... ...... ...... ...... יומי
------ ------ ------ ------ ------ ------ ------ ------ ------ ------ ------ ------ ------ ---- --- ----- ----- --- -----
1/11/26 א 8:00 17:00 ש.מתקן 9.00 9.00
2/11/26 ב 8:25 16:25 8.00 8.00
3/11/26 ג 8:00 17:00 חופש.ח
4/11/26 ד 8:00 17:00 עב-חוץ
9.00 9.00
5/11/26 ה 8:25 16:55 8.50 8.50
6/11/26 ו פנוי
7/11/26 שבת שבת/חג
8/11/26 א 8:00 17:00 ש.מתקן 9.00 9.00
9/11/26 ב 8:00 17:00 עב-חוץ
9.00 9.00
10/11/26 ג 8:25 16:45 8.33 8.33
11/11/26 ד 8:00 17:00 עב-חוץ
9.00 9.00
12/11/26 ה 8:25 17:25 9.00 9.00
13/11/26 ו פנוי
14/11/26 שבת שבת/חג
15/11/26 א 8:30 16:55 8.42 8.42
16/11/26 ב 8:00 17:00 עב-חוץ
9.00 9.00
17/11/26 ג 8:55 16:25 7.50 7.50
18/11/26 ד 8:00 17:00 עב-חוץ
9.00 9.00
19/11/26 ה 8:25 16:25 8.00 8.00
20/11/26 ו פנוי
21/11/26 שבת שבת/חג
22/11/26 א 8:00 17:00 עב-חוץ
9.00 9.00
23/11/26 ב 8:00 17:00 עב-חוץ
9.00 9.00
24/11/26 ג 8:25 16:55 8.50 8.50
25/11/26 ד 9:35 16:55 7.33 7.33
26/11/26 ה 8:25 16:20 7.92 7.92
27/11/26 ו פנוי
28/11/26 שבת שבת/חג
29/11/26 א 8:00 17:00 ש.מתקן 9.00 9.00
30/11/26 ב 8:00 17:00 עב-חוץ לא מחושב
====================================================================================================================================
סה"כ שעות לפני הקיזוז : 171.50
====================================================================================================================================
הדוח אושר ע"י עובד: 30149122 בתאריך 1/12/26 בשעה 8:23
"""
    records = parse_attendance_text(raw, fill_gaps=False)
    assert len(records) == 30
    summary = summarize_records(records)
    assert summary["reportable_days"] == 22
    assert summary["skipped_weekend_days"] == 8
    # Regular day without code defaults to "רגיל"
    assert records[1].status == "רגיל"
    assert records[1].hours == "8.00"
    # Wrapped hours line attached to עב-חוץ
    assert records[3].status == "עב-חוץ"
    assert records[3].hours == "9.00"
    # Uncomputed outside work
    assert records[29].status == "עב-חוץ (לא מחושב)"


def test_classify_priority_row_empty_vs_reported() -> None:
    automator = PriorityAutomator()
    empty_row = "01/11/26 | 54,267 | קייסמן מתן | א | 000:00 | 008:54 | -8.900 | 00:00 | 00:00 | ✔ | 000:00"
    reported_row = "02/11/26 | 54,267 | קייסמן מתן | ב | 008:00 | 008:54 | -0.900 | 08:25 | 16:25 | ✔ | 008:00"
    assert automator._classify_row_text(empty_row)["status"] == "needs_update"
    assert automator._classify_row_text(reported_row)["status"] == "already_updated"


def test_missing_date_row_is_inferred_from_weekday():
    text = "1/11/26 א 8:00 17:00 ש.מתקן 9.00 9.00\nב 8:25 16:25 8.00 8.00\n"
    recs = parse_attendance_text(text)
    assert [r.date for r in recs] == ["01/11/2026", "02/11/2026"]
    assert recs[1].entry_time == "08:25" and recs[1].exit_time == "16:25"


def test_gap_days_are_filled_without_inventing_hours():
    text = "1/11/26 א 8:00 17:00 רגיל 9.00\n4/11/26 ד 8:00 17:00 עב-חוץ\n9.00 9.00\n"
    recs = {r.date: r for r in parse_attendance_text(text)}
    assert recs["02/11/2026"].action == "skip_empty" and recs["02/11/2026"].entry_time is None
    assert recs["04/11/2026"].hours == "9.00"


def test_missing_exit_derived_from_hours_in_tsv():
    text = "01/11/2026\tא\t08:00\t17:00\tרגיל\t9.00\n02/11/2026\tב\t08:25\t\tרגיל\t8.00\n"
    recs = parse_attendance_text(text)
    assert recs[1].exit_time == "16:25" and recs[1].action == "report"


def test_single_time_without_label_is_not_guessed():
    recs = parse_attendance_text("8/11/26 א 8:25 8.50\n")
    assert recs[0].action == "skip_empty"


def test_classify_priority_row_detects_time_mismatch() -> None:
    from src.priority_automator import PriorityAutomator

    automator = PriorityAutomator()
    row = "26/11/26 | 54,267 | קייסמן מתן | ה | 006:00 | 008:54 | -2.900 | 02:00 | 08:00 | ✔ | 006:00"
    res = automator._classify_row_text(row, "08:00", "17:00")
    assert res["status"] == "mismatch"
    assert (res["found_entry"], res["found_exit"]) == ("02:00", "08:00")
    # Same row matches its own times (also tolerating leading zeros)
    assert automator._classify_row_text(row, "2:00", "08:00")["status"] == "already_updated"
    # Without expected times behaviour is unchanged
    assert automator._classify_row_text(row)["status"] == "already_updated"


def test_same_date_ignores_leading_zeros_and_year_format() -> None:
    from src.priority_automator import PriorityAutomator

    assert PriorityAutomator._same_date("01/11/26", "1/11/2026")
    assert not PriorityAutomator._same_date("11/11/26", "1/11/26")
    assert not PriorityAutomator._same_date(None, "1/11/26")


def test_classify_detects_extra_subform_rows_via_total() -> None:
    from src.priority_automator import PriorityAutomator

    # first/last match the report but the day total is inflated by an extra row
    row = "26/11/26 | 54,267 | x | ה | 012:00 | 008:54 | 3.1 | 08:25 | 16:20 | ✔ | 012:00"
    assert PriorityAutomator()._classify_row_text(row, "08:25", "16:20")["status"] == "mismatch"


def test_overwrite_flag_defaults_off_and_is_reported_in_dry_run() -> None:
    from src.parser import parse_attendance_text
    from src.priority_automator import AutomatorConfig, PriorityAutomator

    recs = parse_attendance_text("01/11/2026\tא\t08:00\t17:00\tרגיל\t9.00")
    assert AutomatorConfig().overwrite_all is False
    res = PriorityAutomator(AutomatorConfig(dry_run=True, overwrite_all=True)).run(recs)
    assert res["overwrite_all"] is True and res["delete_allowed"] is False


def test_delete_is_only_allowed_for_an_approved_true_reset() -> None:
    from src.priority_automator import AutomatorConfig, PriorityAutomator

    assert PriorityAutomator().delete_allowed is False
    assert PriorityAutomator(AutomatorConfig(reset_zero=True)).delete_allowed is False  # chosen but not approved
    assert PriorityAutomator(AutomatorConfig(user_approved_delete=True)).delete_allowed is False  # approved, no reset
    assert PriorityAutomator(AutomatorConfig(reset_zero=True, user_approved_delete=True)).delete_allowed is True


def test_every_internal_method_call_exists() -> None:
    """Guards against deleting a helper that another code path still calls (e.g. _reset_day)."""
    import re
    from pathlib import Path

    from src.priority_automator import PriorityAutomator

    src = (Path(__file__).resolve().parent.parent / "src" / "priority_automator.py").read_text(encoding="utf-8")
    called = set(re.findall(r"self\.(_\w+)\(", src))
    missing = sorted(m for m in called if not hasattr(PriorityAutomator, m))
    assert not missing, f"methods called but not defined: {missing}"


def test_error_result_distinguishes_connection_failures_from_other_errors() -> None:
    from src.priority_automator import PriorityAutomator

    conn = PriorityAutomator._error_result(RuntimeError("BrowserType.connect_over_cdp: Timeout 15000ms exceeded"), "ws://x")
    econn = PriorityAutomator._error_result(
        RuntimeError("connect ECONNREFUSED ::1:9222 connect ECONNREFUSED 127.0.0.1:9222 Call log: - retrieving websocket url from http://localhost:9222"),
        "http://localhost:9222",
    )
    other = PriorityAutomator._error_result(AttributeError("no attribute '_reset_day'"), "ws://x")
    assert "Could not connect to Chrome" in conn["error"] and conn.get("needs_chrome_permission") is True
    assert "Could not connect to Chrome" in econn["error"] and econn.get("needs_chrome_permission") is True
    assert "Could not connect" not in other["error"] and "AttributeError" in other["error"]
    assert other.get("needs_chrome_permission") is None


def test_exit_only_wfh_tsv_generates_fictitious_times() -> None:
    raw = (
        "תאריך\tיום\tכניסה\tיציאה\tקוד / סטטוס\tשעות עבודה\n"
        "01/11/2026\tא\t\t09:45\tעב-חוץ (לא מחושב)\t\n"
        "02/11/2026\tב\t\t00:00\tעב-חוץ\t\n"
    )
    recs = parse_attendance_text(raw, fill_gaps=False)
    assert len(recs) == 2
    assert recs[0].action == "report"
    assert recs[0].entry_time == "08:00"
    assert recs[0].exit_time == "17:45"
    assert recs[0].hours == "9.75"
    assert recs[1].action == "skip_empty"


def test_exit_only_wfh_full_bittime_report() -> None:
    raw = """====תקן
------------------------------------------------------------------------------------------------------תאריך יום כניסה יציאה קוד סה"כ סה"כ ...... ...... ............ .................. .................. ...... יומי
1/11/26 א 9:45 עב-חוץ לאמחוש
ב2/11/26 ב 9:30 עב-חוץ לאמחושב
3/11/26 ג 9:30 עב-חוץ לאמחושב
4/11/26 ד 11:20 18:05 6.75 6.75
5/11/26 ה 11:30 18:10 6.67 6.67
6/11/26 ו פנוי
7/11/26 שבת שבת/חג
8/11/26 א 8:45 עב-חוץ לאמחוש
9/11/26 ב 9:30 עב-חוץ לאמחושב
10/11/26 ג 10:00 עב-חוץ לאמחושב
11/11/26 ד 11:55 18:55 7.00 7.00
12/11/26 ה 10:55 19:35 8.67 8.67
13/11/26 ו פנוי
14/11/26 שבת שבת/חג
15/11/26 א 9:45 עב-חוץ לאמחוש
16/11/26 ב 9:30 עב-חוץ לאמחושב
17/11/26 ג 10:00 עב-חוץ לאמחושב
18/11/26 ד 11:45 19:35 7.83 7.83
19/11/26 ה 11:35 18:05 6.50 6.50
20/11/26 ו פנוי
21/11/26 שבת שבת/חג
22/11/26 א 9:45 עב-חוץ לאמחוש
23/11/26 ב 9:30 עב-חוץ לאמחושב
24/11/26 ג 9:30 עב-חוץ לאמחושב
25/11/26 ד 8:30 עב-חוץ לאמחושב
26/11/26 ה 9:30 עב-חוץ לאמחושב
27/11/26 ו פנוי
28/11/26 שבת שבת/חג
29/11/26 א 9:00 עב-חוץ לאמחושב
30/11/26 ב 9:30 עב-חוץ לאמחושב

====================================================================================================================================ס
"""
    recs = parse_attendance_text(raw, fill_gaps=False)
    assert len(recs) == 30
    summary = summarize_records(recs)
    assert summary["reportable_days"] == 22
    assert summary["skipped_weekend_days"] == 8
    assert summary["skipped_empty_days"] == 0

    # 1/11: 9:45 -> 08:00 - 17:45
    assert recs[0].entry_time == "08:00"
    assert recs[0].exit_time == "17:45"
    assert recs[0].hours == "9.75"
    assert recs[0].status == "עב-חוץ (לא מחושב)"

    # 2/11 (with glued 'ב' prefix): 9:30 -> 08:00 - 17:30
    assert recs[1].date == "02/11/2026"
    assert recs[1].entry_time == "08:00"
    assert recs[1].exit_time == "17:30"
    assert recs[1].hours == "9.50"
    assert recs[1].status == "עב-חוץ (לא מחושב)"

    # 4/11: regular office day preserved
    assert recs[3].entry_time == "11:20"
    assert recs[3].exit_time == "18:05"
    assert recs[3].hours == "6.75"

    # 8/11: 8:45 -> 08:00 - 16:45
    assert recs[7].entry_time == "08:00"
    assert recs[7].exit_time == "16:45"

    # 10/11: 10:00 -> 08:00 - 18:00
    assert recs[9].entry_time == "08:00"
    assert recs[9].exit_time == "18:00"

    # 29/11: 9:00 -> 08:00 - 17:00
    assert recs[28].entry_time == "08:00"
    assert recs[28].exit_time == "17:00"
