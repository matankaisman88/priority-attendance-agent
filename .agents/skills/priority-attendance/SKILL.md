---
name: priority-attendance
description: >-
  Automates entering monthly employee attendance reports into Priority ERP
  via the Chrome browser subagent, strictly enforcing update-only (delete only in an explicitly confirmed "Delete reports" action)
  and weekend-skipping rules.
---

# Priority Attendance Reporting Skill

Use this skill whenever the user pastes or provides a monthly attendance report
(table of `תאריך | יום | כניסה | יציאה | קוד / סטטוס | שעות עבודה`) and asks to
enter or update it in **Priority ERP**.

## Mandatory Rules (NEVER Violate)

1. **NEVER delete a record without explicit user approval:** By default, only
   update existing rows/fields in Priority (`עדכון בלבד`). Never click Delete
   Row (`מחק רשומה`) on your own. If a row must be deleted (for example, an
   accidental entry on a Friday/Saturday), pause and ask the user for explicit
   approval first, and delete only after the user confirms.
2. **Fridays and Saturdays are NOT work days:**
   - Days marked `ו` / `פנוי` (Friday) or `שבת` / `שבת/חג` (Saturday) MUST be
     skipped and left empty (`000:00`). Never enter hours, entry/exit times, or
     project codes on Fridays or Saturdays.
3. **Inspect existing entries first & use verified Priority codes:**
   - Parent form: `משטח דווח שעות לפרוייקט` | Subform: `דווח שעות לפרוייקט`
   - Tab order: `משעה` -> `עד שעה` -> `לקוח` -> `פרויקט` -> (skip `הזמנה`, `שורה`) -> `פעילות` -> `ArrowDown` (saves row).
   - Work days (`רגיל`, `ש.מתקן`, `עב-חוץ`, `עב-חוץ (לא מחושב)`): `לקוח=10600642`, `פרויקט=P2400960`, `פעילות=1` (`דיווח שעות`).
   - Vacation (`חופש.ח`): `לקוח=10600168`, `פרויקט=P1600592`, `פעילות=1` (`_חופשה`), `08:00`–`17:00`.
   - Always take a fresh snapshot after scrolling or saving because Priority's virtualized grid re-renders row UIDs.
4. **Handle Priority Business Rule 5412:** A `דווח שעות לפרוייקט` subform row
   cannot be saved with `00:00–00:00`. If an accidental row exists on a non-work
   day, pause and ask the user before taking any destructive action.

## Execution Workflow

1. **Parse & Validate:**
   - Normalize all dates (`DD/MM/YYYY` -> `DD/MM/YY` in Priority).
   - Separate rows into `report` vs. `skip_weekend` (`ו`, `שבת`, `פנוי`, `שבת/חג`).
   - Strip trailing `*` from hours (e.g., `9.00*` -> `9.00`, noting `לא מחושב`).
2. **Delegate to `browser` Subagent:**
   - Locate the open Priority tab (`https://priority.aman.co.il/#`).
   - If Chrome Remote Debugging is not enabled, instruct the user to enable it
     at `chrome://inspect/#remote-debugging` and wait.
   - Verify the target month is open, inspect existing row pattern, and enter
     only the `report` rows (`רגיל`, `ש.מתקן`, `עב-חוץ`, `עב-חוץ (לא מחושב)`, `חופש.ח`).
3. **Final Verification:**
   - Scroll through the entire month in Priority and verify every single day
     against the user's table, confirming all Fridays and Saturdays remain `000:00`.
