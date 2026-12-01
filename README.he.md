# סוכן דיווח שעות לפריוריטי (Priority Attendance Agent)

[English](./README.md)

סוכן אוטומטי לדיווח שעות נוכחות במערכת **Priority ERP**. המערכת מקבלת דוח נוכחות חודשי מהעובד (דרך ממשק ווב ייעודי, שורת פקודה CLI, או כ-Skill ב-Antigravity), מאמתת את כל הימים לפי חוקי העבודה, ומעדכנת את פריוריטי אוטומטית דרך דפדפן Chrome (CDP).

---

## חוקי בטיחות מחייבים

1. **אין למחוק רשומות ללא אישור מפורש מהמשתמש:** כברירת מחדל הסוכן מבצע עדכון בלבד (`Update-Only`). מחיקה מותרת רק ב"איפוס אמיתי" שהמשתמש בחר ואישר במפורש, והיא מוחקת אך ורק את שורות הדיווח (תת-הטופס) של ימי העבודה שבדוח, ולעולם לא ימי שישי/שבת ולא שורות האב.
2. **ימי שישי ושבת אינם ימי עבודה:** ימים המסומנים כ-`ו`, `שבת`, `פנוי` או `שבת/חג` מדולגים אוטומטית ולעולם לא מדווחים כשעות עבודה.
3. **מצב בדיקה כברירת מחדל (Dry Run):** הן בממשק הווב והן ב-CLI, ברירת המחדל היא הרצת בדיקה ללא שינוי במערכת, כדי לאפשר אימות לפני עדכון חי.

---

## ארכיטקטורה

```mermaid
flowchart LR
    A["דוח נוכחות מהעובד (הדבקה / CSV / TSV)"] --> B["ממשק ווב (ui/index.html) או CLI"]
    B --> C["מפענח ומאמת (src/parser.py)"]
    C -->|"סינון סופי שבוע ואימות שעות"| D["מנוע עדכון פריוריטי (src/priority_automator.py)"]
    D -->|"Chrome CDP (פורט 9222 / DevToolsActivePort)"| E["מערכת Priority Web"]
    F["Antigravity Skill (SKILL.md)"] -->|"סוכן דפדפן + חוקים"| E
```

---

## מבנה הפרויקט

```text
priority-attendance-agent/
├── README.md                  # תיעוד באנגלית
├── README.he.md               # תיעוד בעברית
├── setup.bat                  # התקנה אוטומטית (PowerShell, .venv, תלויות, Playwright, הרשאות Chrome, קיצור דרך בשולחן העבודה)
├── Priority Attendance.vbs    # הפעלה שקטה ללא טרמינל (מריץ את הממשק ברקע דרך pythonw.exe)
├── requirements.txt           # תלויות פייתון (playwright, pytest)
├── server.py                  # שרת ממשק העובד ו-API מקומי
├── cli.py                     # הרצה משורת הפקודה
├── src/
│   ├── __init__.py
│   ├── parser.py              # פיענוח טבלת הנוכחות ואכיפת חוקים
│   └── priority_automator.py  # אוטומציה מול Chrome CDP
├── ui/
│   └── index.html             # ממשק קלט ותצוגה מקדימה דו-לשוני (עברית/אנגלית)
├── tests/
│   └── test_parser.py         # בדיקות יחידה אוטומטיות
└── .agents/
    └── skills/
        └── priority-attendance/
            └── SKILL.md       # הגדרת Skill עבור Antigravity
```

---

## תצוגת הממשק (צילומי מסך)

### ממשק בעברית (RTL)
![סוכן דיווח שעות לפריוריטי - ממשק בעברית](./docs/ui-he.png)

### ממשק באנגלית (LTR)
![Priority Attendance Agent - English UI](./docs/ui-en.png)

---

## הפעלה מהירה

### התקנה והפעלה ללא טרמינל (מומלץ ל-Windows)

1. הריצו את `.\setup.bat` פעם אחת (יוצר `.venv`, מתקין תלויות ו-Playwright, בודק Chrome CDP, יוצר קיצור דרך **Priority Attendance** בשולחן העבודה ופותח את הממשק ללא טרמינל).
2. לאחר מכן, לחיצה כפולה על **`Priority Attendance.vbs`** (או על קיצור הדרך בשולחן העבודה) תפתח את הממשק ישירות בדפדפן **בלי שום חלון טרמינל**.
3. בתוך הממשק עצמו יש כפתור **פתח / חבר Chrome לפריוריטי** לחיבור מהיר וכפתור **סגור שרת** לסגירה נקייה.

הסקריפט מטפל באופן אוטומטי בכל הדרישות:
- מתקן את הרשאות PowerShell (`RemoteSigned` למשתמש הנוכחי) כדי ש-`.venv\Scripts\activate` יעבוד.
- יוצר את סביבת ה-`.venv`, מתקין את כל התלויות מ-`requirements.txt` ואת דרייבר `playwright`.
- מריץ בדיקות (`pytest -v`) לאימות ההתקנה.
- בודק ומפעיל את **Chrome Remote Debugging (פורט 9222)** ופותח את Priority ואת `chrome://inspect/#remote-debugging` לאישור הרשאות הדפדפן.
- מציע להפעיל את ממשק הווב (`server.py`) מיד בסיום.

---

### התקנה ידנית (חלופה)

#### 1. התקנת תלויות

```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

#### 2. הפעלת Remote Debugging ב-Chrome

פתחו את Google Chrome, התחברו למערכת Priority (`https://priority.aman.co.il`), והפעילו Remote Debugging דרך:
- `chrome://inspect/#remote-debugging`, **או**
- הפעלת Chrome עם הדגל `--remote-debugging-port=9222`.

### 3. הפעלת ממשק הקלט לעובד (Web UI)

```powershell
python server.py
```

הממשק ייפתח אוטומטית בכתובת `http://127.0.0.1:8765`:
1. הדביקו את טבלת הנוכחות החודשית (או העלו קובץ `.csv` / `.tsv` / `.txt`).
2. לחצו על **נתח ואמת דוח** כדי לראות את הימים שידווחו, ימי שישי/שבת שידולגו, וסה"כ השעות.
3. בצעו הרצת בדיקה (**Dry Run**), ולאחר מכן בטלו את הסימון ולחצו **הפעל עדכון בפריוריטי**.

### 4. הרצה משורת הפקודה (CLI)

```powershell
# הרצת בדיקה בלבד
python cli.py --file sample_report.txt

# הרצה חיה מול Chrome פתוח
python cli.py --file sample_report.txt --execute
```

### 5. הרצת בדיקות (Tests)

```powershell
pytest -v
```
