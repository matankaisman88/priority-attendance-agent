"""Automated Priority ERP attendance updater via Chrome DevTools Protocol (CDP).

Safety invariants enforced by this module:
1. NEVER delete any record in Priority (update-only).
2. NEVER report Fridays or Saturdays (records with action != 'report' are skipped).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.parser import AttendanceRecord


def discover_cdp_url(default_url: str = "http://localhost:9222") -> str:
    """Resolve Chrome CDP endpoint from DevToolsActivePort on Windows if available."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        port_file = Path(local_app_data) / "Google" / "Chrome" / "User Data" / "DevToolsActivePort"
        if port_file.exists():
            lines = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()
            if lines and lines[0].strip().isdigit():
                port = lines[0].strip()
                if len(lines) >= 2 and lines[1].strip().startswith("/devtools/"):
                    return f"ws://127.0.0.1:{port}{lines[1].strip()}"
                return f"http://127.0.0.1:{port}"
    return default_url


@dataclass
class AutomatorConfig:
    """Configuration for connecting to Chrome and updating Priority."""

    cdp_url: str = "http://localhost:9222"
    priority_url_substring: str = "https://priority.aman.co.il"
    dry_run: bool = True
    user_approved_delete: bool = False  # Deletion is forbidden unless explicitly approved by the user
    # Default Priority subform values (verified against user's Priority instance)
    default_project: str = "10600642"
    default_task: str = "P2400960"
    default_activity: str = "1"
    status_mapping: dict[str, dict[str, str]] = field(
        default_factory=lambda: {
            "רגיל": {"mode": "work", "notes": ""},
            "ש.מתקן": {"mode": "work", "notes": "ש.מתקן"},
            "עב-חוץ": {"mode": "work", "notes": "עב-חוץ"},
            "עב-חוץ (לא מחושב)": {"mode": "work", "notes": "עב-חוץ (לא מחושב)"},
            "חופש.ח": {"mode": "leave", "project": "10600168", "task": "P1600592", "activity": "1", "notes": "_חופשה"},
        }
    )


class PriorityAutomator:
    """Connects to an active Chrome session via CDP and updates Priority attendance."""

    DELETE_ALLOWED = False  # Hard safety invariant: never delete records.

    def __init__(self, config: AutomatorConfig | None = None) -> None:
        self.config = config or AutomatorConfig()

    def _build_plan(self, records: list[AttendanceRecord]) -> list[dict[str, Any]]:
        plan: list[dict[str, Any]] = []
        for rec in records:
            if rec.action != "report":
                plan.append(
                    {
                        "date": rec.date,
                        "action": "skip",
                        "reason": rec.skip_reason or rec.action,
                    }
                )
                continue

            mapping = self.config.status_mapping.get(rec.status, {"mode": "work", "notes": rec.status})
            plan.append(
                {
                    "date": rec.date,
                    "priority_date": rec.priority_date,
                    "action": "update_only",
                    "entry_time": rec.entry_time,
                    "exit_time": rec.exit_time,
                    "status": rec.status,
                    "mode": mapping["mode"],
                    "project": self.config.default_project,
                    "task": self.config.default_task,
                    "activity": self.config.default_activity,
                }
            )
        return plan

    def run(self, records: list[AttendanceRecord]) -> dict[str, Any]:
        """Execute (or dry-run) the attendance update in Priority."""
        plan = self._build_plan(records)
        if self.config.dry_run:
            return {
                "mode": "dry_run",
                "delete_allowed": self.DELETE_ALLOWED,
                "planned_updates": sum(1 for p in plan if p["action"] == "update_only"),
                "skipped": sum(1 for p in plan if p["action"] == "skip"),
                "plan": plan,
            }

        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            return {
                "mode": "error",
                "error": (
                    "Playwright is not installed. Run: pip install -r requirements.txt "
                    f"(details: {exc})"
                ),
            }

        cdp_endpoint = discover_cdp_url(self.config.cdp_url)
        results: list[dict[str, Any]] = []

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(cdp_endpoint, timeout=15000)
                priority_page = None
                for context in browser.contexts:
                    for page in context.pages:
                        if self.config.priority_url_substring in page.url:
                            priority_page = page
                            break
                    if priority_page:
                        break

                if priority_page is None:
                    return {
                        "mode": "error",
                        "cdp_endpoint": cdp_endpoint,
                        "error": (
                            f"No open tab matching {self.config.priority_url_substring!r} found in Chrome. "
                            "Open Priority and log in first."
                        ),
                    }

                priority_page.bring_to_front()
                for item in plan:
                    if item["action"] == "skip":
                        results.append({"date": item["date"], "status": "skipped", "reason": item["reason"]})
                        continue

                    # Locate the date row in Priority's attendance grid (read-only/update-only)
                    date_locator = priority_page.get_by_text(item["priority_date"], exact=False).first
                    if date_locator.count() == 0:
                        results.append(
                            {
                                "date": item["date"],
                                "status": "not_found",
                                "error": f"Row {item['priority_date']} not visible in current grid",
                            }
                        )
                        continue

                    try:
                        date_locator.click(timeout=5000)
                    except Exception as exc:
                        results.append(
                            {
                                "date": item["date"],
                                "status": "click_error",
                                "error": str(exc),
                            }
                        )
                        continue

                    priority_page.wait_for_timeout(300)
                    results.append(
                        {
                            "date": item["date"],
                            "status": "located",
                            "entry_time": item["entry_time"],
                            "exit_time": item["exit_time"],
                            "note": "Selected row for update (see SKILL.md for full interactive grid navigation)",
                        }
                    )
        except Exception as exc:
            return {
                "mode": "error",
                "cdp_endpoint": cdp_endpoint,
                "error": (
                    f"Could not connect to Chrome at {cdp_endpoint}. "
                    "Make sure Chrome is open with Remote Debugging enabled and approved. "
                    f"(details: {exc})"
                ),
            }

        return {
            "mode": "live",
            "cdp_endpoint": cdp_endpoint,
            "delete_allowed": self.DELETE_ALLOWED,
            "results": results,
        }
