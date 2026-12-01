# Priority Attendance Agent

[עברית (Hebrew)](./README.he.md)

Automated attendance reporting agent for **Priority ERP**. Accepts a monthly employee attendance report (via an interactive Web UI, CLI, or Antigravity AI Skill), validates every day against strict business rules, and updates Priority automatically over Chrome DevTools Protocol (CDP).

---

## Mandatory Safety Rules

1. **Never Delete Without Explicit Approval:** By default, the agent is update-only. Deletion is allowed only in the "Delete reports" action that the user chose and explicitly confirmed, and it deletes only the report rows (subform) of the work days in the report, never Fridays/Saturdays and never parent day records.
2. **Weekends Are Never Work Days:** Fridays (`ו`) and Saturdays (`שבת`), as well as `פנוי` and `שבת/חג` statuses, are automatically skipped and never reported as work hours.
3. **Dry-Run by Default:** Both the Web UI and CLI default to `dry_run=True` so you can preview every planned change before touching Priority.

---

## Architecture

```mermaid
flowchart LR
    A["Employee Report (Paste / CSV / TSV)"] --> B["Web UI (ui/index.html) or CLI (cli.py)"]
    B --> C["Parser & Validator (src/parser.py)"]
    C -->|"Filter Weekends & Validate Times"| D["Priority Automator (src/priority_automator.py)"]
    D -->|"Chrome CDP (Port 9222 / DevToolsActivePort)"| E["Priority Web ERP"]
    F["Antigravity Skill (SKILL.md)"] -->|"Browser Subagent + Rules"| E
```

---

## Project Structure

```text
priority-attendance-agent/
├── README.md                  # English documentation
├── README.he.md               # Hebrew documentation (תיעוד בעברית)
├── setup.bat                  # One-click Windows setup (PowerShell policy, .venv, deps, Playwright, Chrome CDP, Desktop shortcut)
├── Priority Attendance.vbs    # Silent no-terminal launcher (starts Web UI in background via pythonw.exe)
├── requirements.txt           # Python dependencies (playwright, pytest)
├── server.py                  # Local Web UI + REST API server
├── cli.py                     # Command-line runner
├── src/
│   ├── __init__.py
│   ├── parser.py              # Attendance table parser & business-rule validator
│   └── priority_automator.py  # Chrome CDP Priority updater
├── ui/
│   └── index.html             # Bilingual (HE/EN) employee input & preview interface
├── tests/
│   └── test_parser.py         # Automated parser & rule tests
└── .agents/
    └── skills/
        └── priority-attendance/
            └── SKILL.md       # Antigravity AI Skill definition
```

---

## Interface Preview

### Hebrew UI (RTL)
![Priority Attendance Agent - Hebrew UI](./docs/ui-he.png)

### English UI (LTR)
![Priority Attendance Agent - English UI](./docs/ui-en.png)

---

## Quick Start

### One-Click Setup & No-Terminal Launch (Recommended for Windows)

1. Run `.\setup.bat` once (creates `.venv`, installs dependencies + Playwright, checks Chrome CDP, creates a **Priority Attendance** shortcut on your Desktop, and opens the UI without a terminal).
2. Afterwards, double-click **`Priority Attendance.vbs`** (or the Desktop shortcut) anytime to open the Web UI silently with **zero terminal window**.
3. Inside the UI, click **Open / Connect Chrome** if Chrome isn't connected yet, and click **Stop Server** when you're done.

The script automatically handles everything:
- Configures PowerShell execution policy (`RemoteSigned` for `CurrentUser`) so `.venv\Scripts\activate` works.
- Creates `.venv`, installs all dependencies from `requirements.txt`, and installs the `playwright` Chromium driver.
- Runs `pytest -v` to verify the environment.
- Checks and configures **Chrome Remote Debugging (port 9222)** and opens Priority + `chrome://inspect/#remote-debugging` so you can grant browser permissions.
- Offers to launch the Web UI (`server.py`) immediately when done.

---

### Manual Setup (Alternative)

#### 1. Install Dependencies

```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

#### 2. Enable Chrome Remote Debugging

Open Google Chrome, log in to Priority ERP (`https://priority.aman.co.il`), and enable remote debugging via:
- `chrome://inspect/#remote-debugging`, **or**
- Launch Chrome with `--remote-debugging-port=9222`.

### 3. Launch the Employee Web UI

```powershell
python server.py
```

The browser opens `http://127.0.0.1:8765`:
1. Paste your monthly attendance table (or upload a `.csv`/`.tsv`/`.txt` file).
2. Click **Parse & Validate** to inspect reportable days, skipped weekends, and total hours.
3. Run a **Dry Run** first, then uncheck Dry Run and click **Run Priority Update**.

### 4. CLI Usage

```powershell
# Dry-run preview
python cli.py --file sample_report.txt

# Live execution against open Chrome
python cli.py --file sample_report.txt --execute
```

### 5. Run Tests

```powershell
pytest -v
```
