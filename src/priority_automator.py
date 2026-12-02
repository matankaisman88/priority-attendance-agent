"""Automated Priority ERP attendance updater via Chrome DevTools Protocol (CDP).

Safety invariants enforced by this module:
1. Update-only: records are never deleted, EXCEPT the "Delete reports" action that the user chose and explicitly
   confirmed (config.user_approved_delete): it deletes only the report (subform) rows of the report's work days.
2. NEVER report Fridays or Saturdays (records with action != 'report' are skipped).
"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable

from src.parser import AttendanceRecord


def discover_cdp_url(default_url: str = "http://localhost:9222") -> str:
    """Resolve Chrome CDP endpoint: prefer live default_url/json/version, then DevToolsActivePort."""
    import urllib.request

    if default_url.startswith("http"):
        try:
            with urllib.request.urlopen(default_url.rstrip("/") + "/json/version", timeout=0.6) as resp:
                if resp.status == 200:
                    return default_url
        except Exception:
            pass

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
    progress_file: str | None = None  # append one line per finished day while a live run is in progress
    debug_dir: str | None = None  # developer diagnostics: save a screenshot per step into this folder
    reset_zero: bool = False  # "Delete reports": delete the report rows of the report's work days (needs user_approved_delete)
    overwrite_all: bool = False  # Reset mode: rewrite EVERY reportable day from the report, even if it already matches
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


class _PersistentCDPSession:
    """Keeps a single Playwright CDP connection alive on one dedicated thread.

    Prevents Chrome 136+ from showing repeated 'Allow remote debugging?' prompts
    across multiple UI actions (analyze -> partial fill -> run).
    """

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cdp-worker")
        self._pw: Any = None
        self._browser: Any = None
        self._endpoint: str | None = None
        self._connected: bool = False

    def is_connected(self) -> bool:
        return self._connected

    def run_with_browser(self, cdp_endpoint: str, fn: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        def _task() -> dict[str, Any]:
            from playwright.sync_api import sync_playwright

            if self._pw is None:
                self._pw = sync_playwright().start()

            needs_connect = (
                self._browser is None
                or self._endpoint != cdp_endpoint
                or not self._browser.is_connected()
            )
            if needs_connect:
                self._connected = False
                if self._browser is not None:
                    try:
                        self._browser.close()
                    except Exception:
                        pass
                self._browser = self._pw.chromium.connect_over_cdp(cdp_endpoint, timeout=15000)
                self._endpoint = cdp_endpoint
                self._connected = True

            try:
                return fn(self._browser)
            except Exception:
                try:
                    self._connected = bool(self._browser and self._browser.is_connected())
                except Exception:
                    self._connected = False
                raise

        return self._executor.submit(_task).result()

    def close(self) -> None:
        def _cleanup() -> None:
            self._connected = False
            if self._browser is not None:
                try:
                    self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._pw is not None:
                try:
                    self._pw.stop()
                except Exception:
                    pass
                self._pw = None

        try:
            self._executor.submit(_cleanup).result(timeout=3)
        except Exception:
            pass


_SHARED_CDP_SESSION = _PersistentCDPSession()


class _ProgressList(list):
    """List of per-day results that also appends one line per day to a progress file (developer/operator aid)."""

    def __init__(self, path: str | None) -> None:
        super().__init__()
        self._path = path
        self._last = time.monotonic()

    def append(self, item: Any) -> None:  # noqa: D401
        super().append(item)
        now = time.monotonic()
        seconds, self._last = now - self._last, now
        if self._path:
            try:
                with open(self._path, "a", encoding="utf-8") as fh:
                    fh.write(f"{item.get('date')} {item.get('status')} [{seconds:.1f}s] {str(item.get('note') or item.get('error') or '')[:110]}\n")
            except Exception:
                pass


class PriorityAutomator:
    """Connects to an active Chrome session via CDP and updates Priority attendance."""

    DELETE_ALLOWED = False  # Hard safety invariant: never delete, unless the user approved "Delete reports" (see delete_allowed).

    def __init__(self, config: AutomatorConfig | None = None) -> None:
        self.config = config or AutomatorConfig()
        self.wedged = False  # Priority screen stuck on a re-appearing error dialog
        # Deletion is possible ONLY for an explicitly chosen and approved "Delete reports".
        self.delete_allowed = bool(self.DELETE_ALLOWED or (self.config.reset_zero and self.config.user_approved_delete))
        self.trace: list[str] = []  # human-readable log of what the automation did (returned to the UI)

    WEDGED_MESSAGE = (
        "Priority is stuck on an error dialog ('Priority Error') caused by an unsaved draft row. "
        "Refresh the Priority tab (F5), log in if asked, and run again. Nothing was changed."
    )

    def _snap(self, page: Any, label: str) -> None:
        """Record a trace step; with AGENT_DEBUG_SHOTS=<dir> also save a screenshot (developer diagnostics)."""
        self.trace.append(label)
        shots = self.config.debug_dir or os.environ.get("AGENT_DEBUG_SHOTS")
        if shots:
            try:
                page.screenshot(path=str(Path(shots) / f"{len(self.trace):02d}_{label}.png"))
            except Exception:
                pass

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
                    "project": mapping.get("project", self.config.default_project),
                    "task": mapping.get("task", self.config.default_task),
                    "activity": mapping.get("activity", self.config.default_activity),
                }
            )
        return plan

    def _find_priority_page(self, browser: Any) -> Any | None:
        for context in browser.contexts:
            for page in context.pages:
                if self.config.priority_url_substring in page.url:
                    return page
        return None

    def _find_agent_page(self, browser: Any) -> Any | None:
        for context in browser.contexts:
            for page in context.pages:
                if page.url.startswith(("http://127.0.0.1:8765", "http://localhost:8765")):
                    return page
        return None

    @staticmethod
    def _restore_agent_focus(agent_page: Any | None) -> None:
        if agent_page is not None:
            try:
                agent_page.bring_to_front()
            except Exception:
                pass

    def _iter_scopes(self, priority_page: Any) -> list[Any]:
        """Return page and all child frames (Priority Web often renders forms in iframes)."""
        scopes: list[Any] = [priority_page]
        for frame in priority_page.frames:
            if frame is not priority_page.main_frame and frame not in scopes:
                scopes.append(frame)
        return scopes

    def _extract_scope_grid_data(self, scope: Any) -> dict[str, Any]:
        """Extract all table/grid rows including <input> values (Priority Web renders cells as inputs)."""
        try:
            return scope.evaluate(
                """() => {
                    const rows = [];
                    const seen = new Set();
                    document.querySelectorAll('tr, [role="row"]').forEach(tr => {
                        const parts = [];
                        tr.querySelectorAll('input, textarea, select, td, [role="gridcell"]').forEach(el => {
                            const tag = el.tagName;
                            let v = '';
                            if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') {
                                v = (el.value || '').trim();
                            } else if (!el.querySelector('input, textarea, select')) {
                                v = (el.innerText || '').trim();
                            }
                            if (v) parts.push(v);
                        });
                        const line = parts.join(' | ');
                        if (line && !seen.has(line)) {
                            seen.add(line);
                            rows.push(line);
                        }
                    });
                    const inputs = Array.from(document.querySelectorAll('input'))
                        .map(i => (i.value || '').trim())
                        .filter(Boolean);
                    return { rows, inputs };
                }"""
            )
        except Exception:
            return {"rows": [], "inputs": []}

    def _any_scope_contains(self, priority_page: Any, text: str) -> bool:
        for scope in self._iter_scopes(priority_page):
            try:
                if scope.get_by_text(text, exact=False).count() > 0:
                    return True
                data = self._extract_scope_grid_data(scope)
                if any(text in r for r in data["rows"]) or any(text in v for v in data["inputs"]):
                    return True
            except Exception:
                continue
        return False

    def _ensure_attendance_form_open(self, priority_page: Any) -> bool:
        """Navigate to 'משטח דווח שעות לפרוייקט' via Priority menu search if not already open."""
        # Only the form's own column header proves it is open (the home screen also shows the form's name).
        markers = ("משעה",)

        def _form_open() -> bool:
            for scope in self._iter_scopes(priority_page):
                try:
                    if scope.evaluate(
                        r"""() => Array.from(document.querySelectorAll('div, span, th, label'))
                            .some(el => { const r = el.getBoundingClientRect();
                                if (!(r.width > 0 && r.height > 0 && (el.innerText || '').trim() === 'משעה')) return false;
                                // on screen (hidden leftover frames have a zero-size rect); a modal may cover it
                                const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                                return cx >= 0 && cy >= 0 && cx <= innerWidth && cy <= innerHeight; })"""
                    ):
                        return True
                except Exception:
                    continue
            return False

        if _form_open():
            return True

        # Home screen shortcut card / 'recently used' entry: click the first VISIBLE match.
        for scope in self._iter_scopes(priority_page):
            try:
                matches = scope.get_by_text("משטח דווח שעות לפרוייקט", exact=False)
                for i in range(min(matches.count(), 8)):
                    cand = matches.nth(i)
                    if cand.is_visible(timeout=300):
                        cand.click(timeout=2000)
                        priority_page.wait_for_timeout(4000)
                        if _form_open():
                            return True
                        break
            except Exception:
                continue

        search_selectors = (
            'input[placeholder*="חפש"]',
            'input[placeholder*="חיפוש"]',
            'input[aria-label*="חפש"]',
            '[role="searchbox"]',
            'input[type="search"]',
        )
        for scope in self._iter_scopes(priority_page):
            for sel in search_selectors:
                try:
                    box = scope.locator(sel).first
                    if box.count() > 0 and box.is_visible(timeout=500):
                        box.click(timeout=1500)
                        box.fill("משטח דווח שעות לפרוייקט")
                        priority_page.wait_for_timeout(800)
                        option = scope.get_by_text("משטח דווח שעות לפרוייקט", exact=False).first
                        if option.count() > 0:
                            option.click(timeout=2000)
                        else:
                            box.press("Enter")
                        priority_page.wait_for_timeout(1500)
                        return _form_open()
                except Exception:
                    continue
        return False

    def _any_target_date_visible(self, priority_page: Any, reportable: list[dict[str, Any]]) -> bool:
        for item in reportable[:5]:
            pdate = item["priority_date"]
            short_no_zero = "/".join(str(int(p)) if idx < 2 else p for idx, p in enumerate(pdate.split("/")))
            for candidate in dict.fromkeys([pdate, short_no_zero]):
                if self._any_scope_contains(priority_page, candidate):
                    return True
        return False

    def _visible_date_rows(self, priority_page: Any) -> list[str]:
        """Return parent-grid date values (DD/MM/YY) currently rendered."""
        dates: list[str] = []
        for scope in self._iter_scopes(priority_page):
            try:
                dates.extend(
                    scope.evaluate(
                        r"""() => Array.from(document.querySelectorAll('input.priFieldStyle, input.priCurrentFieldStyle'))
                            .filter(i => { const r = i.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
                            .map(i => (i.value || '').trim())
                            .filter(v => /^\d{1,2}\/\d{1,2}\/\d{2,4}$/.test(v))"""
                    )
                )
            except Exception:
                continue
        return dates

    def _recover_grid_state(self, priority_page: Any) -> None:
        """Close stray side panels/dialogs and leave a stuck query mode so the grid shows data again."""
        # A pending invalid edit makes Priority re-show its error dialog on every action:
        # dismiss the dialog and revert the edit (Escape) until the screen is calm.
        self.wedged = False
        for _attempt in range(4):
            msg = self._dismiss_priority_modal_if_any(priority_page)
            if not msg:
                break
            self.wedged = _attempt == 3  # the same error kept coming back
            try:
                # Only now is there a pending edit to revert. NEVER press Escape otherwise: on a clean form
                # Escape closes the whole form.
                priority_page.keyboard.press("Escape")
                priority_page.wait_for_timeout(300)
            except Exception:
                pass
        for scope in self._iter_scopes(priority_page):
            try:
                closed = scope.evaluate(
                    r"""() => {
                        // A side panel (e.g. advanced-search/sort) hides the grid. Its header row holds a help icon
                        // (icon-question-circle) next to its own close icon; the form's own X is NOT in that row.
                        const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
                        document.querySelectorAll('[data-pri-panel-close]').forEach(e => e.removeAttribute('data-pri-panel-close'));
                        // Only act if the advanced-search panel is really open (its title is on screen).
                        const hasPanel = Array.from(document.querySelectorAll('div, span, h1, h2, h3'))
                            .some(el => vis(el) && (el.innerText || '').replace(/\s+/g, ' ').trim().startsWith('חיפוש מתקדם משטח'));
                        if (!hasPanel) return false;
                        for (const help of document.querySelectorAll('.icon-question-circle')) {
                            if (!vis(help)) continue;
                            const row = help.parentElement;
                            const close = row && row.querySelector('.icon-icon-close-big');
                            if (close && vis(close)) { close.setAttribute('data-pri-panel-close', '1'); return true; }
                        }
                        return false;
                    }"""
                )
                if closed:
                    scope.locator('[data-pri-panel-close="1"]').first.click(timeout=1500, force=True)
                    priority_page.wait_for_timeout(600)
                    break
            except Exception:
                continue

    # Priority's built-in "saved searches" (the dropdown next to the filter icon) load a whole month.
    SAVED_SEARCH_CURRENT_MONTH = "הצגת ימים מתחילת החודש"
    SAVED_SEARCH_PREVIOUS_MONTH = "הצגת ימים חודש קודם"

    def _saved_search_for_month(self, priority_date: str, today: date | None = None) -> str | None:
        """Saved-search label that shows the month of `priority_date` (DD/MM/YY), or None if there is none."""
        today = today or date.today()
        try:
            _, month, year = (int(x) for x in priority_date.split("/"))
        except ValueError:
            return None
        year += 2000 if year < 100 else 0
        diff = (today.year - year) * 12 + (today.month - month)
        if diff == 0:
            return self.SAVED_SEARCH_CURRENT_MONTH
        if diff == 1:
            return self.SAVED_SEARCH_PREVIOUS_MONTH
        return None

    def _open_saved_searches_menu(self, priority_page: Any) -> bool:
        """Click the small arrow next to the toolbar filter icon to open 'חיפושים שמורים'."""
        for scope in self._iter_scopes(priority_page):
            try:
                found = scope.evaluate(
                    r"""() => {
                        document.querySelectorAll('[data-pri-saved-menu]').forEach(e => e.removeAttribute('data-pri-saved-menu'));
                        const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 ? r : null; };
                        const funnel = Array.from(document.querySelectorAll('.icon-filter-outline')).find(e => vis(e) && vis(e).top < 200);
                        if (!funnel) return false;
                        const fr = funnel.getBoundingClientRect();
                        const cands = Array.from(document.querySelectorAll('[class*="arrow"], [class*="chevron"], [class*="expand"]'))
                            .map(el => ({ el, r: vis(el) }))
                            .filter(x => x.r && Math.abs((x.r.top + x.r.bottom) / 2 - (fr.top + fr.bottom) / 2) < 30
                                && x.r.right <= fr.left + 4 && fr.left - x.r.right < 120)
                            .sort((a, b) => b.r.right - a.r.right);
                        if (!cands.length) return false;
                        cands[0].el.setAttribute('data-pri-saved-menu', '1');
                        return true;
                    }"""
                )
                if found:
                    scope.locator('[data-pri-saved-menu="1"]').first.click(timeout=1500, force=True)
                    priority_page.wait_for_timeout(700)
                    return True
            except Exception:
                continue
        return False

    def _select_saved_search(self, priority_page: Any, label: str) -> bool:
        """Open the saved-searches menu and click `label` (retry once: the arrow toggles the menu)."""
        for attempt in range(2):
            if not self._open_saved_searches_menu(priority_page):
                self.trace.append("saved_menu_arrow_not_found")
                return False
            priority_page.wait_for_timeout(600)
            for scope in self._iter_scopes(priority_page):
                try:
                    matches = scope.get_by_text(label, exact=False)
                    for i in range(min(matches.count(), 6)):
                        item = matches.nth(i)
                        if item.is_visible():
                            item.click(timeout=2000)
                            priority_page.wait_for_timeout(2500)
                            return True
                except Exception as exc:
                    self.trace.append(f"saved_item_click_error:{str(exc)[:60]}")
            self.trace.append(f"saved_menu_item_not_found_attempt{attempt}")
        return False

    def _ensure_month_filtered(self, priority_page: Any, reportable: list[dict[str, Any]]) -> bool:
        """Load the report's month via Priority's saved searches; recover stuck screens first."""
        if not reportable:
            return False
        self._recover_grid_state(priority_page)
        self._snap(priority_page, "after_recover")

        first = reportable[0]["priority_date"]
        label = self._saved_search_for_month(first)
        if label is not None:
            selected = self._select_saved_search(priority_page, label)
            self._snap(priority_page, f"saved_search_{'ok' if selected else 'failed'}")
        else:
            self.trace.append("no_saved_search_for_this_month")

        # The month is loaded when a rendered parent-grid date belongs to the report's month.
        month_suffix = "/".join(first.split("/")[1:])  # MM/YY
        return any(d.endswith(month_suffix) or d.split("/", 1)[1].lstrip("0") == month_suffix.lstrip("0")
                   for d in self._visible_date_rows(priority_page) if "/" in d)

    def _ensure_ready(self, priority_page: Any, first_date: str) -> None:
        """Re-open the form / re-select the month if something (e.g. a popup) closed or reset the screen."""
        parts = first_date.split("/")
        suffix = "/".join(parts[1:])
        # Fast path: no popup and the report's month is on screen -> nothing to do.
        if not self._dismiss_priority_modal_if_any(priority_page) and any(
            d.endswith(suffix) for d in self._visible_date_rows(priority_page)
        ):
            return
        self._recover_grid_state(priority_page)
        if self.wedged:
            return
        self._ensure_attendance_form_open(priority_page)
        parts = first_date.split("/")
        month_suffix = "/".join(parts[1:])  # MM/YY
        if not any(d.endswith(month_suffix) for d in self._visible_date_rows(priority_page)):
            label = self._saved_search_for_month(first_date)
            if label:
                self._select_saved_search(priority_page, label)
            self.trace.append("ensure_ready: form/month was restored")

    def _row_text_fast(self, priority_page: Any, candidates: list[str]) -> str | None:
        """'a | b | c ...' text of the grid row whose first cell is one of `candidates` (None if not rendered)."""
        for scope in self._iter_scopes(priority_page):
            try:
                line = scope.evaluate(
                    """(cands) => {
                        for (const tr of document.querySelectorAll('tr, [role="row"]')) {
                            const parts = [];
                            tr.querySelectorAll('input, textarea, select, td, [role="gridcell"]').forEach(el => {
                                const tag = el.tagName;
                                let v = '';
                                if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') v = (el.value || '').trim();
                                else if (!el.querySelector('input, textarea, select')) v = (el.innerText || '').trim();
                                if (v) parts.push(v);
                            });
                            if (parts.length && cands.includes(parts[0])) return parts.join(' | ');
                        }
                        return null;
                    }""",
                    candidates,
                )
                if line:
                    return line
            except Exception:
                continue
        return None

    def _inspect_row_status(
        self,
        priority_page: Any,
        priority_date: str,
        expected_entry: str | None = None,
        expected_exit: str | None = None,
    ) -> dict[str, Any]:
        """Inspect a single date row across all Priority frames (including <input> values)."""
        short_no_zero = "/".join(str(int(p)) if idx < 2 else p for idx, p in enumerate(priority_date.split("/")))
        candidates = list(dict.fromkeys([priority_date, short_no_zero]))
        row_text = ""
        found = False

        # Fast path: read just this day's row (one small evaluate per frame) instead of the whole grid
        fast = self._row_text_fast(priority_page, candidates)
        if fast:
            return self._classify_row_text(fast, expected_entry, expected_exit)

        # Slow path: extracted grid rows (handles Priority Web <input> cells)
        for scope in self._iter_scopes(priority_page):
            data = self._extract_scope_grid_data(scope)
            for row in data["rows"]:
                if row.split("|")[0].strip() in candidates:
                    row_text = row
                    found = True
                    break
            if found:
                break

        # Fallback: text node search
        if not found:
            for scope in self._iter_scopes(priority_page):
                for candidate in candidates:
                    try:
                        loc = scope.get_by_text(candidate, exact=False).first
                        if loc.count() > 0:
                            found = True
                            try:
                                row_text = loc.locator("xpath=ancestor::tr[1]").inner_text(timeout=800)
                            except Exception:
                                try:
                                    row_text = loc.locator("xpath=..").inner_text(timeout=800)
                                except Exception:
                                    row_text = candidate
                            break
                    except Exception:
                        continue
                if found:
                    break

        if not found:
            return {"status": "not_visible", "row_text": ""}

        return self._classify_row_text(row_text, expected_entry, expected_exit)

    def _scroll_grid_dom(self, priority_page: Any, *, to_top: bool = False) -> None:
        """Scroll Priority's scrollable containers via DOM JS + scroll/wheel events without switching Chrome tabs."""
        js = (
            """(toTop) => {
                document.querySelectorAll('*').forEach(el => {
                    if (el.scrollHeight > el.clientHeight + 20) {
                        if (toTop) {
                            el.scrollTop = 0;
                        } else {
                            el.scrollTop = Math.min(el.scrollHeight, el.scrollTop + Math.max(250, el.clientHeight * 0.75));
                        }
                        el.dispatchEvent(new Event('scroll', { bubbles: true }));
                    }
                });
                const grid = document.querySelector('[role="grid"], table, tbody');
                if (grid) {
                    grid.dispatchEvent(new WheelEvent('wheel', { deltaY: toTop ? -2000 : 500, bubbles: true, cancelable: true }));
                }
                if (toTop) {
                    window.scrollTo(0, 0);
                } else {
                    window.scrollBy(0, 400);
                }
            }"""
        )
        for scope in self._iter_scopes(priority_page):
            try:
                scope.evaluate(js, to_top)
                if not to_top:
                    # Also ask Playwright to scroll the last visible grid row into view (triggers virtualized grids)
                    rows = scope.locator('tr, [role="row"]')
                    cnt = rows.count()
                    if cnt > 0:
                        rows.nth(cnt - 1).scroll_into_view_if_needed(timeout=500)
            except Exception:
                continue

    def _focus_parent_grid(self, priority_page: Any) -> bool:
        """Click the first visible date input (DD/MM/YY) in Priority's parent grid so keyboard navigation works."""
        for scope in self._iter_scopes(priority_page):
            try:
                clicked = scope.evaluate(
                    """() => {
                        document.querySelectorAll('[data-pri-parent-date]').forEach(e => e.removeAttribute('data-pri-parent-date'));
                        const dateRe = /^\\d{1,2}\\/\\d{1,2}\\/\\d{2,4}$/;
                        for (const inp of document.querySelectorAll('input.priFieldStyle, input.priCurrentFieldStyle')) {
                            const r = inp.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0 && dateRe.test((inp.value || '').trim())) {
                                inp.setAttribute('data-pri-parent-date', '1');
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
                if clicked:
                    scope.locator('[data-pri-parent-date="1"]').first.click(timeout=1500)
                    priority_page.wait_for_timeout(150)
                    return True
            except Exception:
                continue
        return False

    def _scroll_grid_to_top(self, priority_page: Any) -> None:
        """Rewind Priority's virtualized parent grid to the first day of the month."""
        # A previous action may have scrolled the whole form down (parent grid out of view): reset page scroll first.
        self._scroll_grid_dom(priority_page, to_top=True)
        priority_page.wait_for_timeout(250)
        if self._focus_parent_grid(priority_page):
            for _ in range(4):
                priority_page.keyboard.press("PageUp")
                priority_page.wait_for_timeout(200)
        else:
            self._scroll_grid_dom(priority_page, to_top=True)
            priority_page.wait_for_timeout(200)
        # Keys may not reach the top (e.g. after a long run left the grid at the bottom): wheel up until it stops.
        for _ in range(15):
            before = self._visible_date_rows(priority_page)
            self._wheel_parent_grid(priority_page, up=True)
            if self._visible_date_rows(priority_page) == before:
                break

    @staticmethod
    def _date_key(value: str) -> tuple[int, int, int] | None:
        """Sortable key (yy, mm, dd) of a DD/MM/YY(YY) date string, or None."""
        parts = (value or "").strip().split("/")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            return None
        d, m, y = (int(p) for p in parts)
        return (y % 100, m, d)

    def _wait_dates_change(self, priority_page: Any, before: list[str], timeout_ms: int = 900) -> bool:
        """Poll (100 ms steps) until the rendered grid dates differ from `before`; True if they changed."""
        waited = 0
        while waited < timeout_ms:
            priority_page.wait_for_timeout(100)
            waited += 100
            if self._visible_date_rows(priority_page) != before:
                return True
        return False

    def _wheel_parent_grid(self, priority_page: Any, up: bool = False) -> None:
        """Scroll the parent grid with a real mouse wheel over its rows (what a user does)."""
        sign = -1 if up else 1
        for scope in self._iter_scopes(priority_page):
            try:
                pos = scope.evaluate(
                    r"""() => {
                        const re = /^\d{1,2}\/\d{1,2}\/\d{2,4}$/;
                        const els = Array.from(document.querySelectorAll('input.priFieldStyle, input.priCurrentFieldStyle'))
                            .filter(i => { const r = i.getBoundingClientRect(); return r.width > 0 && r.height > 0 && re.test((i.value || '').trim()); });
                        if (!els.length) return null;
                        const r = els[Math.floor(els.length / 2)].getBoundingClientRect();
                        return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
                    }"""
                )
                if pos:
                    before = self._visible_date_rows(priority_page)
                    priority_page.mouse.move(pos["x"], pos["y"])
                    for delta in (320, 640, 1100):  # grow until the grid really moves
                        priority_page.mouse.wheel(0, sign * delta)
                        if self._wait_dates_change(priority_page, before, 900):
                            break
                    return
            except Exception:
                continue

    def _page_down_parent_grid(self, priority_page: Any) -> None:
        """Advance Priority's virtualized parent grid by one page of rows."""
        # Preferred: a real mouse wheel over the rows. It never clicks a cell, so the form does not scroll away.
        before_wheel = self._visible_date_rows(priority_page)
        self._wheel_parent_grid(priority_page)
        if self._visible_date_rows(priority_page) != before_wheel:
            return
        if self._focus_parent_grid(priority_page):
            # Click the last visible date input first, then press PageDown so Priority fetches the next rows
            for scope in self._iter_scopes(priority_page):
                try:
                    found_last = scope.evaluate(
                        """() => {
                            document.querySelectorAll('[data-pri-last-date]').forEach(e => e.removeAttribute('data-pri-last-date'));
                            const dateRe = /^\\d{1,2}\\/\\d{1,2}\\/\\d{2,4}$/;
                            const matches = Array.from(document.querySelectorAll('input.priFieldStyle, input.priCurrentFieldStyle'))
                                .filter(inp => {
                                    const r = inp.getBoundingClientRect();
                                    return r.width > 0 && r.height > 0 && dateRe.test((inp.value || '').trim());
                                });
                            if (matches.length > 0) {
                                matches[matches.length - 1].setAttribute('data-pri-last-date', '1');
                                return true;
                            }
                            return false;
                        }"""
                    )
                    if found_last:
                        scope.locator('[data-pri-last-date="1"]').first.click(timeout=1000)
                        break
                except Exception:
                    continue
            before = self._visible_date_rows(priority_page)
            priority_page.keyboard.press("PageDown")
            priority_page.wait_for_timeout(600)
            if self._visible_date_rows(priority_page) == before:
                # PageDown did not advance. Retry once after a longer wait for Priority's lazy row loading.
                # (Never use ArrowDown here: past the last row it enters the blank new-record row.)
                priority_page.wait_for_timeout(900)
                priority_page.keyboard.press("PageDown")
                priority_page.wait_for_timeout(600)
                if self._visible_date_rows(priority_page) == before:
                    self._wheel_parent_grid(priority_page)
        else:
            self._scroll_grid_dom(priority_page, to_top=False)
            priority_page.wait_for_timeout(300)

    @staticmethod
    def _time_to_minutes(value: str | None) -> int | None:
        """Parse Priority time text ('08:25', '8:25', '008:25') to minutes; None if not a time."""
        if not value or ":" not in value:
            return None
        hh, _, mm = value.strip().partition(":")
        if not (hh.isdigit() and mm.isdigit()):
            return None
        return int(hh) * 60 + int(mm)

    def _classify_row_text(
        self,
        row_text: str,
        expected_entry: str | None = None,
        expected_exit: str | None = None,
    ) -> dict[str, Any]:
        """Classify a Priority month-grid row.

        Statuses: needs_update (nothing reported), already_updated (reported and matches the
        input report), mismatch (reported but entry/exit differ from the input report).
        """
        normalized = " ".join(row_text.split())
        cols = [c.strip() for c in normalized.split("|")]
        # Exact Priority 'דווח שעות לפרוייקט' grid format:
        # [0]=date | [1]=emp_id | [2]=name | [3]=day | [4]=total_hours | [5]=standard_hours (e.g. 008:54) | [6]=diff | [7]=first_in | [8]=last_out | ...
        if len(cols) >= 9 and ":" in cols[4] and ":" in cols[5]:
            zero_vals = {"000:00", "00:00", "0:00", ""}
            has_reported = (
                cols[4] not in zero_vals
                or cols[7] not in zero_vals
                or cols[8] not in zero_vals
            )
            if not has_reported:
                return {"status": "needs_update", "row_text": normalized}

            found_in, found_out = cols[7], cols[8]
            result: dict[str, Any] = {
                "status": "already_updated",
                "row_text": normalized,
                "found_entry": found_in,
                "found_exit": found_out,
            }
            if expected_entry and expected_exit:
                same_in = self._time_to_minutes(found_in) == self._time_to_minutes(expected_entry)
                same_out = self._time_to_minutes(found_out) == self._time_to_minutes(expected_exit)
                span = (self._time_to_minutes(expected_exit) - self._time_to_minutes(expected_entry)) % (24 * 60)
                found_total = self._time_to_minutes(cols[4])
                # Extra/overlapping subform rows inflate the day's total even if first/last match.
                same_total = found_total is None or found_total == span
                if not (same_in and same_out and same_total):
                    result["status"] = "mismatch"
                    result["expected_entry"] = expected_entry
                    result["expected_exit"] = expected_exit
            return result

        tokens: list[str] = [
            self.config.default_project,
            self.config.default_task,
            "דיווח שעות",
        ]
        for mapping in self.config.status_mapping.values():
            for key in ("project", "task", "notes"):
                val = mapping.get(key, "")
                if val:
                    tokens.append(val)
        has_nonzero_hours = bool(
            any(tok in normalized for tok in tokens if tok)
            or any(
                part not in {"00:00", "000:00", "0:00", "008:54"}
                and len(part) in {4, 5, 6}
                and ":" in part
                and part.replace(":", "").isdigit()
                for part in normalized.replace("|", " ").split()
            )
        )
        return {
            "status": "already_updated" if has_nonzero_hours else "needs_update",
            "row_text": normalized,
        }

    def _scan_all_month_rows(self, priority_page: Any, reportable: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Scan the Priority month grid once per scroll step (fast, background-safe)."""
        self._scroll_grid_to_top(priority_page)
        row_cache: dict[str, dict[str, Any]] = {}
        prev_seen: frozenset[str] = frozenset()
        stagnant = 0
        for step in range(40):
            all_rows: list[str] = []
            for scope in self._iter_scopes(priority_page):
                data = self._extract_scope_grid_data(scope)
                all_rows.extend(data["rows"])

            for item in reportable:
                d = item["date"]
                if d in row_cache and row_cache[d]["status"] != "not_visible":
                    continue
                pdate = item["priority_date"]
                short_no_zero = "/".join(str(int(p)) if idx < 2 else p for idx, p in enumerate(pdate.split("/")))
                candidates = list(dict.fromkeys([pdate, short_no_zero]))
                matched_row = next((r for r in all_rows if r.split("|")[0].strip() in candidates), None)
                if matched_row is not None:
                    row_cache[d] = self._classify_row_text(matched_row, item.get("entry_time"), item.get("exit_time"))
                else:
                    row_cache[d] = {"status": "not_visible", "row_text": ""}

            found_count = sum(1 for v in row_cache.values() if v["status"] != "not_visible")
            if found_count == len(reportable):
                break
            # The grid is virtualized: keep paging until the rendered dates stop changing (end of month).
            seen_dates = frozenset(r.split("|")[0].strip() for r in all_rows if r[:1].isdigit())
            stagnant = stagnant + 1 if seen_dates == prev_seen else 0
            if stagnant >= 3:
                break
            prev_seen = seen_dates
            self._page_down_parent_grid(priority_page)

        # Fallback: for every day still unseen, navigate towards it from wherever the grid is now
        # (up or down), so the result does not depend on where the grid happened to start.
        for item in reportable:
            d = item["date"]
            if d in row_cache and row_cache[d]["status"] != "not_visible":
                continue
            pdate = item["priority_date"]
            short_no_zero = "/".join(str(int(p)) if idx < 2 else p for idx, p in enumerate(pdate.split("/")))
            candidates = list(dict.fromkeys([pdate, short_no_zero]))
            target = self._date_key(pdate)
            for _step in range(30):
                all_rows = []
                for scope in self._iter_scopes(priority_page):
                    all_rows.extend(self._extract_scope_grid_data(scope)["rows"])
                matched_row = next((r for r in all_rows if r.split("|")[0].strip() in candidates), None)
                if matched_row is not None:
                    row_cache[d] = self._classify_row_text(matched_row, item.get("entry_time"), item.get("exit_time"))
                    break
                keys = [k for k in (self._date_key(x) for x in self._visible_date_rows(priority_page)) if k]
                if not keys or target is None:
                    break
                before_nav = self._visible_date_rows(priority_page)
                if target > max(keys):
                    self._page_down_parent_grid(priority_page)
                elif target < min(keys):
                    self._wheel_parent_grid(priority_page, up=True)
                else:
                    break  # inside the rendered range but absent (e.g. no row for that date)
                if self._visible_date_rows(priority_page) == before_nav:
                    break  # the grid did not move: stop instead of spinning
        return row_cache

    PROBE_KEYS = {"Tab", "Shift+Tab", "Enter", "ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight", "Escape"}

    def _run_probe_steps(self, page: Any, steps: list[str]) -> list[str]:
        """Developer-only mini script: click:<column> | type:<text> | key:<allowed key> | shot:<name>.

        Typing is only allowed when the focused <input> is inside the subform (below its column headers)."""
        log: list[str] = []
        for step in steps:
            kind, _, arg = step.partition(":")
            if kind == "click":
                ok = self._activate_subform_cell(page, arg) is not None
                log.append(f"click {arg}: {'ok' if ok else 'NO INPUT'}")
            elif kind == "type":
                allowed = False
                for scope in self._iter_scopes(page):
                    try:
                        allowed = bool(scope.evaluate(
                            r"""() => { const a = document.activeElement; if (!a || a.tagName !== 'INPUT') return false;
                                const ar = a.getBoundingClientRect();
                                for (const el of document.querySelectorAll('div, span, th')) {
                                    if ((el.innerText || '').trim() === 'משעה') {
                                        const r = el.getBoundingClientRect();
                                        if (r.width > 0 && r.height > 0 && ar.top > r.bottom - 2) return true;
                                    }
                                }
                                return false; }"""
                        ))
                        if allowed:
                            break
                    except Exception:
                        continue
                if not allowed:
                    log.append(f"type {arg!r}: REFUSED (focus is not a subform input)")
                    break
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                page.keyboard.type(arg, delay=35)
                log.append(f"type {arg!r}: ok")
            elif kind == "key":
                if arg not in self.PROBE_KEYS:
                    log.append(f"key {arg}: REFUSED")
                    break
                page.keyboard.press(arg)
                log.append(f"key {arg}: ok")
            elif kind == "trash":
                # toolbar delete icon; only when the focus is inside the subform
                if not any(self._active_in_subform(sc) for sc in self._iter_scopes(page)):
                    log.append("trash: REFUSED (focus is not in the subform)")
                    break
                clicked = False
                for scope in self._iter_scopes(page):
                    try:
                        icons = scope.locator('[class*="icon-new_delete"], [class*="icon-delete"]')
                        for i in range(min(icons.count(), 6)):
                            if icons.nth(i).is_visible():
                                icons.nth(i).click(timeout=1500, force=True)
                                clicked = True
                                break
                        if clicked:
                            break
                    except Exception:
                        continue
                log.append(f"trash: {'clicked' if clicked else 'NO ICON'}")
            elif kind == "dlgtext":
                txt = ""
                for scope in self._iter_scopes(page):
                    try:
                        dlg = scope.locator('dialog[open], [role="dialog"]').first
                        if dlg.count() > 0 and dlg.is_visible(timeout=300):
                            txt = " ".join(dlg.inner_text(timeout=500).split())
                            break
                    except Exception:
                        continue
                log.append(f"dialog: {txt or '(none)'}")
            elif kind == "dlg":
                if arg not in {"אישור", "כן", "ביטול", "לא"}:
                    log.append(f"dlg {arg}: REFUSED")
                    break
                done = False
                for scope in self._iter_scopes(page):
                    try:
                        dlg = scope.locator('dialog[open], [role="dialog"]').first
                        if dlg.count() > 0 and dlg.is_visible(timeout=300):
                            b = dlg.locator("button").filter(has_text=arg).first
                            if b.count() > 0:
                                b.click(timeout=1500)
                                done = True
                                break
                    except Exception:
                        continue
                log.append(f"dlg {arg}: {'clicked' if done else 'NO BUTTON'}")
            elif kind == "shot":
                pass
            page.wait_for_timeout(500)
            self._snap(page, f"step_{kind}_{arg[:8].replace(':', '').replace(' ', '_')}")
            msg = self._dismiss_priority_modal_if_any(page) if kind == "key" else ""
            if msg:
                log.append(f"  dialog: {msg}")
        return log

    def handle_probe(self, qs: dict[str, list[str]]) -> dict[str, Any]:
        """Dev-only query handler (server enables it only with AGENT_DEV_RELOAD=1)."""
        self.config.debug_dir = (qs.get("dir") or [None])[0]
        steps = (qs.get("steps") or [""])[0]
        return self.probe_day(
            (qs.get("day") or [""])[0],
            [x for x in steps.split(";") if x] or None,
            nonav=(qs.get("nonav") or ["0"])[0] == "1",
        )

    def probe_day(self, day: str, steps: list[str] | None = None, nonav: bool = False) -> dict[str, Any]:
        """Developer probe: navigate to one day and open its subform, taking screenshots. Types NOTHING."""
        cdp_endpoint = discover_cdp_url(self.config.cdp_url)
        pdate = day  # DD/MM/YY

        def _execute(browser: Any) -> dict[str, Any]:
            page = self._find_priority_page(browser)
            if page is None:
                return {"error": "Priority page not found"}
            if nonav:  # continue from the current screen state without navigating (keeps a pending edit alive)
                return {"steps": self._run_probe_steps(page, steps or [])}
            self._ensure_attendance_form_open(page)
            self._recover_grid_state(page)
            if self.wedged:
                return {"error": self.WEDGED_MESSAGE}
            label = self._saved_search_for_month(pdate)
            if label:
                self._select_saved_search(page, label)
            self._snap(page, "month_loaded")
            loc = self._locate_date_element(page, pdate)
            self._snap(page, f"located_{loc is not None}")
            if loc is None:
                return {"trace": self.trace}
            loc.click(timeout=5000)
            page.wait_for_timeout(500)
            self._snap(page, "date_clicked")
            self._ensure_subform_open(page, loc)
            self._reset_horizontal_scroll(page)
            self._snap(page, "subform_ready")
            info = {}
            for scope in self._iter_scopes(page):
                try:
                    info = scope.evaluate(
                        r"""() => {
                            const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 ? r : null; };
                            const hdr = {};
                            for (const el of document.querySelectorAll('div, span, th')) {
                                const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
                                if (['משעה','עד שעה','לקוח','פרויקט','פרוייקט','פעילות'].includes(t) && vis(el)) {
                                    const r = vis(el); hdr[t] = {l: Math.round(r.left), t: Math.round(r.top), w: Math.round(r.width)};
                                }
                            }
                            const anchor = hdr['משעה'];
                            const inputs = !anchor ? [] : Array.from(document.querySelectorAll('input')).map(i => ({ i, r: vis(i) }))
                                .filter(x => x.r && x.r.top > anchor.t && x.r.top < anchor.t + 160)
                                .map(x => ({ cls: String(x.i.className).slice(0, 40), val: x.i.value, ro: x.i.readOnly,
                                    l: Math.round(x.r.left), t: Math.round(x.r.top), w: Math.round(x.r.width) }));
                            return { headers: hdr, inputs_under_headers: inputs };
                        }"""
                    )
                    if info.get("headers"):
                        break
                except Exception:
                    continue
            out: dict[str, Any] = {"trace": self.trace}
            if steps:
                out["steps"] = self._run_probe_steps(page, steps)
            return out

        return _SHARED_CDP_SESSION.run_with_browser(cdp_endpoint, _execute)

    def debug_grid(self, screenshot_path: str | None = None, open_advanced_search: bool = False, open_form: bool = False) -> dict[str, Any]:
        """Read-only diagnostics: grid rows currently rendered, toolbar/filter controls, optional screenshot."""
        cdp_endpoint = discover_cdp_url(self.config.cdp_url)

        def _execute(browser: Any) -> dict[str, Any]:
            page = self._find_priority_page(browser)
            if page is None:
                return {"error": "Priority page not found"}
            opened = None
            if open_form:
                opened = self._ensure_attendance_form_open(page)
            if open_advanced_search:
                for scope in self._iter_scopes(page):
                    try:
                        btn = scope.get_by_text("חיפוש מתקדם", exact=True).first
                        if btn.count() > 0 and btn.is_visible(timeout=300):
                            btn.click(timeout=1500)
                            page.wait_for_timeout(1200)
                            break
                    except Exception:
                        continue
            if screenshot_path:
                try:
                    page.screenshot(path=screenshot_path)
                except Exception as exc:  # noqa: BLE001
                    return {"error": f"screenshot failed: {exc}"}
            rows: list[str] = []
            for scope in self._iter_scopes(page):
                rows.extend(self._extract_scope_grid_data(scope)["rows"])
            buttons: list[str] = []
            for scope in self._iter_scopes(page):
                try:
                    buttons.extend(
                        scope.evaluate(
                            """() => Array.from(document.querySelectorAll('button, [role="button"], [title], [aria-label]'))
                                .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
                                .map(e => ((e.innerText || '').trim() || e.getAttribute('title') || e.getAttribute('aria-label') || '').slice(0, 40))
                                .filter(Boolean)"""
                        )
                    )
                except Exception:
                    continue
            corner: list[Any] = []
            for idx, scope in enumerate(self._iter_scopes(page)):
                try:
                    corner.extend(
                        {"frame": idx, **c}
                        for c in scope.evaluate(
                            """() => Array.from(document.querySelectorAll('*'))
                                .map(e => ({ e, r: e.getBoundingClientRect() }))
                                .filter(x => x.r.width > 0 && x.r.height > 0 && x.r.width < 80 && x.r.left > 85 && x.r.left < 130 && x.r.top > 120 && x.r.top < 165)
                                .map(x => ({ tag: x.e.tagName, cls: String(x.e.className && x.e.className.baseVal !== undefined ? x.e.className.baseVal : x.e.className).slice(0, 80), id: x.e.id, l: Math.round(x.r.left), t: Math.round(x.r.top), w: Math.round(x.r.width) }))"""
                        )
                    )
                except Exception:
                    continue
            probe: list[Any] = []
            for idx, scope in enumerate(self._iter_scopes(page)):
                try:
                    probe.append({"frame": idx, "url": scope.url[:80], "hits": scope.evaluate(
                        """() => Array.from(document.querySelectorAll('div, span, th, label'))
                            .filter(el => (el.innerText || '').trim() === 'משעה')
                            .slice(0, 5).map(el => { const r = el.getBoundingClientRect();
                                return { tag: el.tagName, l: Math.round(r.left), t: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height), vw: innerWidth, vh: innerHeight }; })"""
                    )})
                except Exception as exc:
                    probe.append({"frame": idx, "error": str(exc)[:80]})
            report_text = ""
            agent_page = self._find_agent_page(browser)
            if agent_page is not None:
                try:
                    report_text = agent_page.locator("#reportInput").input_value(timeout=1500)
                except Exception:
                    report_text = ""
            return {
                "rows": rows[:80],
                "controls": list(dict.fromkeys(buttons))[:80],
                "corner": corner[:400],
                "agent_report": report_text,
                "form_probe": probe,
                "opened": opened,
            }

        return _SHARED_CDP_SESSION.run_with_browser(cdp_endpoint, _execute)

    def inspect_dom(self) -> dict[str, Any]:
        """Return live Priority DOM structure (tabs, subforms, inputs, headers) for exact selector targeting."""
        cdp_endpoint = discover_cdp_url(self.config.cdp_url)

        def _execute(browser: Any) -> dict[str, Any]:
            priority_page = self._find_priority_page(browser)
            if priority_page is None:
                return {"error": "Priority page not found"}
            frames_info = []
            for idx, scope in enumerate(self._iter_scopes(priority_page)):
                try:
                    info = scope.evaluate(
                        """() => {
                            const vis = (el) => {
                                const r = el.getBoundingClientRect();
                                return r.width > 0 && r.height > 0;
                            };
                            const inputs = Array.from(document.querySelectorAll('input, textarea, select')).map(el => {
                                const r = el.getBoundingClientRect();
                                return {
                                    tag: el.tagName,
                                    type: el.type || '',
                                    name: el.name || '',
                                    id: el.id || '',
                                    aria: el.getAttribute('aria-label') || '',
                                    placeholder: el.getAttribute('placeholder') || '',
                                    title: el.getAttribute('title') || '',
                                    cls: (el.className || '').toString().slice(0, 60),
                                    val: (el.value || '').slice(0, 40),
                                    readOnly: !!el.readOnly,
                                    rect: { top: Math.round(r.top), left: Math.round(r.left), bottom: Math.round(r.bottom), right: Math.round(r.right) },
                                    visible: r.width > 0 && r.height > 0,
                                };
                            }).filter(x => x.visible);

                            const clickables = Array.from(document.querySelectorAll('button, [role="tab"], [role="button"], a, .subform, [class*="subform"], [class*="tab"]'))
                                .filter(vis)
                                .map(el => ({
                                    tag: el.tagName,
                                    role: el.getAttribute('role') || '',
                                    aria: el.getAttribute('aria-label') || '',
                                    title: el.getAttribute('title') || '',
                                    cls: (el.className || '').toString().slice(0, 60),
                                    text: (el.innerText || '').trim().slice(0, 60),
                                }))
                                .filter(x => x.text || x.aria || x.title);

                            const headers = Array.from(document.querySelectorAll('th, [role="columnheader"], [class*="header"], [class*="col"]'))
                                .filter(vis)
                                .map(el => (el.innerText || '').trim())
                                .filter(t => t && t.length < 35);

                            const subformHeaderRects = [];
                            const targetLabels = ['משעה', 'עד שעה', 'לקוח', 'פרויקט', 'פרוייקט', 'פעילות'];
                            for (const el of document.querySelectorAll('th, [role="columnheader"], [class*="header"], [class*="col"], div, span, td, label')) {
                                const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                                if (targetLabels.includes(txt)) {
                                    const r = el.getBoundingClientRect();
                                    if (r.width > 0 && r.height > 0) {
                                        subformHeaderRects.push({
                                            label: txt,
                                            tag: el.tagName,
                                            children: el.children.length,
                                            rect: { top: Math.round(r.top), left: Math.round(r.left), bottom: Math.round(r.bottom), right: Math.round(r.right) }
                                        });
                                    }
                                }
                            }

                            return {
                                url: location.href,
                                inputs: inputs.slice(0, 300),
                                clickables: clickables.slice(0, 80),
                                headers: Array.from(new Set(headers)).slice(0, 50),
                                subformHeaderRects: subformHeaderRects.slice(0, 30),
                            };
                        }"""
                    )
                    if info["inputs"] or info["clickables"] or info["headers"]:
                        frames_info.append({"frame_index": idx, **info})
                except Exception as exc:
                    frames_info.append({"frame_index": idx, "error": str(exc)})
            return {"cdp_endpoint": cdp_endpoint, "frames": frames_info}

        return _SHARED_CDP_SESSION.run_with_browser(cdp_endpoint, _execute)

    def analyze_priority(self, records: list[AttendanceRecord]) -> dict[str, Any]:
        """Connect to Chrome Priority tab, navigate/filter to the month, and check if already updated."""
        plan = self._build_plan(records)
        reportable = [p for p in plan if p["action"] == "update_only"]
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            return {"mode": "error", "error": f"Playwright is not installed: {exc}"}

        cdp_endpoint = discover_cdp_url(self.config.cdp_url)

        def _execute(browser: Any) -> dict[str, Any]:
            agent_page = self._find_agent_page(browser)
            priority_page = self._find_priority_page(browser)
            if priority_page is None:
                self._restore_agent_focus(agent_page)
                return {
                    "mode": "error",
                    "cdp_endpoint": cdp_endpoint,
                    "error": (
                        f"No open tab matching {self.config.priority_url_substring!r} found in Chrome. "
                        "Open Priority and log in first."
                    ),
                }

            try:
                # Run silently in the background Priority tab without switching away from the Agent UI
                form_open = self._ensure_attendance_form_open(priority_page)
                self._snap(priority_page, f"form_open_{form_open}")
                month_visible = self._ensure_month_filtered(priority_page, reportable)
                self._snap(priority_page, f"month_visible_{month_visible}")
                if self.wedged:
                    return {"mode": "error", "cdp_endpoint": cdp_endpoint, "error": self.WEDGED_MESSAGE}

                row_cache = self._scan_all_month_rows(priority_page, reportable)
                if any(v["status"] == "not_visible" for v in row_cache.values()):
                    self.trace.append("rescan: some days were not seen, scanning again from the top")
                    row_cache = self._scan_all_month_rows(priority_page, reportable)

                already_updated = 0
                needs_update = 0
                mismatched = 0
                not_visible = 0
                pending_dates: list[str] = []
                details: list[dict[str, Any]] = []

                for item in reportable:
                    info = row_cache.get(item["date"], {"status": "not_visible", "row_text": ""})
                    if info["status"] == "already_updated":
                        already_updated += 1
                    elif info["status"] == "needs_update":
                        needs_update += 1
                        pending_dates.append(item["date"])
                    elif info["status"] == "mismatch":
                        mismatched += 1
                        pending_dates.append(item["date"])
                    else:
                        not_visible += 1
                    details.append({"date": item["date"], **info})

                total_reportable = len(reportable)
                pending = needs_update + mismatched
                visible_count = already_updated + pending
                if visible_count > 0 and pending == 0 and not_visible == 0:
                    overall = "already_updated"
                elif already_updated > 0 and pending == 0 and not_visible > 0:
                    overall = "partial_scan"
                elif already_updated > 0 and pending > 0:
                    overall = "partially_updated"
                elif pending > 0:
                    overall = "needs_update"
                else:
                    overall = "not_visible"

                return {
                    "mode": "analyzed",
                    "trace": self.trace,
                    "overall_status": overall,
                    "cdp_endpoint": cdp_endpoint,
                    "frames_checked": len(self._iter_scopes(priority_page)),
                    "form_open": form_open,
                    "month_visible": month_visible,
                    "total_reportable": total_reportable,
                    "already_updated": already_updated,
                    "needs_update": needs_update,
                    "mismatched": mismatched,
                    "not_visible": not_visible,
                    "pending_dates": pending_dates,
                    "details": details,
                }
            finally:
                self._restore_agent_focus(agent_page)

        try:
            return _SHARED_CDP_SESSION.run_with_browser(cdp_endpoint, _execute)
        except Exception as exc:
            return self._error_result(exc, cdp_endpoint)

    @staticmethod
    def _is_connection_error(exc: Exception) -> bool:
        err_text = str(exc)
        return isinstance(exc, (ConnectionError, TimeoutError)) or any(
            tok in err_text
            for tok in (
                "connect_over_cdp",
                "ECONNREFUSED",
                "ERR_CONNECTION_REFUSED",
                "retrieving websocket url",
            )
        )

    @staticmethod
    def _error_result(exc: Exception, cdp_endpoint: str) -> dict[str, Any]:
        """Error payload: a real connection failure is described as such; any other failure keeps its own type/text."""
        is_conn = PriorityAutomator._is_connection_error(exc)
        if is_conn:
            msg = (
                f"Could not connect to Chrome at {cdp_endpoint}. "
                "Make sure Chrome is open with Remote Debugging enabled and approved (click Allow). "
                f"(details: {exc})"
            )
        else:
            msg = f"Automation error ({type(exc).__name__}): {exc}"
        payload: dict[str, Any] = {"mode": "error", "cdp_endpoint": cdp_endpoint, "error": msg}
        if is_conn:
            payload["needs_chrome_permission"] = True
        return payload

    def request_chrome_permission(self) -> dict[str, Any]:
        """Attempt to connect via CDP so Chrome prompts the user with the 'Allow' dialog if needed."""
        cdp_endpoint = discover_cdp_url(self.config.cdp_url)
        try:
            return _SHARED_CDP_SESSION.run_with_browser(
                cdp_endpoint,
                lambda browser: {
                    "mode": "connected",
                    "connected": True,
                    "cdp_endpoint": cdp_endpoint,
                    "has_priority_tab": self._find_priority_page(browser) is not None,
                },
            )
        except Exception as exc:
            return self._error_result(exc, cdp_endpoint)

    def _tag_date_element(self, priority_page: Any, candidates: list[str]) -> Any | None:
        """Tag + return the grid cell whose live value is one of `candidates` (rendered rows only), or None."""
        for scope in self._iter_scopes(priority_page):
            try:
                found = scope.evaluate(
                    """(cands) => {
                        document.querySelectorAll('[data-agent-target]').forEach(e => e.removeAttribute('data-agent-target'));
                        for (const el of document.querySelectorAll('input, td, [role="gridcell"]')) {
                            const val = (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA')
                                ? String(el.value || '').trim()
                                : String(el.innerText || '').trim();
                            if (cands.includes(val)) {
                                el.setAttribute('data-agent-target', '1');
                                return true;
                            }
                        }
                        return false;
                    }""",
                    candidates,
                )
                if found:
                    return scope.locator('[data-agent-target="1"]').first
            except Exception:
                continue
        return None

    def _locate_date_element(self, priority_page: Any, priority_date: str) -> Any | None:
        """Locate a date cell/input across all frames (live JS .value).

        Fast path: look at the rendered rows first and scroll from the CURRENT position towards the target
        (days are processed in date order, so this is usually 0-1 steps). Fallback: rewind to the top."""
        short_no_zero = "/".join(str(int(p)) if idx < 2 else p for idx, p in enumerate(priority_date.split("/")))
        candidates = list(dict.fromkeys([priority_date, short_no_zero]))
        target = self._date_key(priority_date)

        for _step in range(25):
            loc = self._tag_date_element(priority_page, candidates)
            if loc is not None:
                return loc
            keys = [k for k in (self._date_key(d) for d in self._visible_date_rows(priority_page)) if k]
            if not keys or target is None:
                break
            if target > max(keys):
                self._page_down_parent_grid(priority_page)
            elif target < min(keys):
                self._wheel_parent_grid(priority_page, up=True)
            else:
                break  # inside the rendered range but not found: use the slow path

        self._scroll_grid_to_top(priority_page)
        for _scroll_try in range(16):
            loc = self._tag_date_element(priority_page, candidates)
            if loc is not None:
                return loc
            seen = self._visible_date_rows(priority_page)
            self.trace.append(f"locate {priority_date} (slow path) try{_scroll_try}: {seen[:1]}..{seen[-1:]}")
            self._page_down_parent_grid(priority_page)
        return None

    def _ensure_subform_open(self, priority_page: Any, date_locator: Any) -> None:
        """Ensure the Priority subform ('דווח שעות לפרוייקט' with משעה/עד שעה) is expanded."""
        for scope in self._iter_scopes(priority_page):
            try:
                if scope.evaluate(
                    """() => Array.from(document.querySelectorAll('div, span, th, label')).some(el => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && (el.innerText || '').trim() === '\u05de\u05e9\u05e2\u05d4'; })"""
                ):
                    return
            except Exception:
                continue
        if self._any_scope_contains(priority_page, "משעה"):
            return

        for scope in self._iter_scopes(priority_page):
            try:
                subform_btn = scope.locator('div.SubForm, [role="button"], [role="tab"]').filter(has_text="דווח שעות לפרוייקט").first
                if subform_btn.count() > 0 and subform_btn.is_visible(timeout=300):
                    subform_btn.click(timeout=1000)
                    priority_page.wait_for_timeout(500)
                    if self._any_scope_contains(priority_page, "משעה"):
                        return
            except Exception:
                continue

        try:
            priority_page.keyboard.press("F6")
            priority_page.wait_for_timeout(500)
        except Exception:
            pass

    def _dismiss_priority_modal_if_any(self, priority_page: Any) -> str:
        """Read and dismiss an open Priority modal message dialog (e.g. Rule 5412) if present."""
        for scope in self._iter_scopes(priority_page):
            try:
                dlg = scope.locator('dialog[open], [role="dialog"]').first
                if dlg.count() > 0 and dlg.is_visible(timeout=250):
                    msg = ""
                    try:
                        msg = " ".join(dlg.inner_text(timeout=400).split())
                    except Exception:
                        pass
                    ok_btn = dlg.locator('button').filter(has_text="אישור").first
                    if ok_btn.count() == 0:
                        ok_btn = dlg.locator('button').first
                    if ok_btn.count() > 0 and ok_btn.is_visible(timeout=250):
                        ok_btn.click(timeout=1000)
                        priority_page.wait_for_timeout(300)
                    return msg
            except Exception:
                continue
        # Priority's own "Priority Error" popup is not a <dialog>: find it by its title text.
        for scope in self._iter_scopes(priority_page):
            try:
                title = scope.get_by_text("Priority Error", exact=True).first
                if title.count() > 0 and title.is_visible(timeout=250):
                    box = title.locator("xpath=ancestor::*[.//button][1]")
                    msg = " ".join(box.first.inner_text(timeout=400).split())
                    btn = box.first.locator("button").filter(has_text="אישור").first
                    if btn.count() > 0:
                        btn.click(timeout=1000, force=True)
                        priority_page.wait_for_timeout(300)
                    return msg or "Priority Error"
            except Exception:
                continue
        return ""

    def _tag_subform_input_under_header(self, scope: Any, header_label: str) -> bool:
        """Tag the first subform row's editable Priority <input> directly below the given column header."""
        clear_vals = [
            v
            for v in (
                self.config.default_project,
                self.config.default_task,
                *(m.get("project", "") for m in self.config.status_mapping.values()),
                *(m.get("task", "") for m in self.config.status_mapping.values()),
            )
            if v
        ]
        try:
            return bool(
                scope.evaluate(
                    """({label, clearVals}) => {
                        document.querySelectorAll('[data-pri-subcol]').forEach(e => e.removeAttribute('data-pri-subcol'));
                        const vis = (el) => {
                            const r = el.getBoundingClientRect();
                            return r.width > 0 && r.height > 0 ? r : null;
                        };
                        // Clear accidental text in global search box #esquery if present
                        const esq = document.getElementById('esquery');
                        if (esq && clearVals.includes(esq.value)) esq.value = '';

                        // Helper to find the smallest visible element matching a header label
                        const findHeaderRect = (lbl, nearTop = null) => {
                            const els = Array.from(document.querySelectorAll('th, [role="columnheader"], [class*="header"], [class*="col"], div, span, td, label'));
                            let bestRect = null;
                            let bestArea = 1e12;
                            for (const el of els) {
                                const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                                const matches = (txt === lbl) || (lbl === 'פרויקט' && txt === 'פרוייקט');
                                if (!matches) continue;
                                const r = vis(el);
                                if (!r) continue;
                                if (nearTop !== null && Math.abs(r.top - nearTop) > 35) continue;
                                const area = r.width * r.height;
                                if (area < bestArea) {
                                    bestArea = area;
                                    bestRect = r;
                                }
                            }
                            return bestRect;
                        };

                        const anchorRect = findHeaderRect('משעה');
                        if (!anchorRect) return false;

                        const headerRect = findHeaderRect(label, anchorRect.top);
                        if (!headerRect) return false;

                        // Match Priority subform inputs below anchorRect.top
                        // Note: Priority marks inactive grid cells readOnly=true until clicked, so do NOT filter !inp.readOnly!
                        const candidates = Array.from(
                            document.querySelectorAll('input[class*="pri"], div.SubForm input, table input')
                        )
                            .filter(inp => inp.id !== 'esquery' && !inp.className.includes('priReadonlyFieldStyle'))
                            .map(inp => ({ inp, r: vis(inp) }))
                            .filter(x => x.r && x.r.left >= 0 && x.r.top >= anchorRect.bottom - 2 && x.r.top <= anchorRect.bottom + 180);

                        if (!candidates.length) return false;

                        // Pick the first subform row (smallest top Y)
                        const minTop = Math.min(...candidates.map(x => x.r.top));
                        const firstRow = candidates.filter(x => Math.abs(x.r.top - minTop) < 14);

                        const hCenter = (headerRect.left + headerRect.right) / 2;
                        let best = null;
                        let bestDist = 9999;
                        for (const item of firstRow) {
                            const cCenter = (item.r.left + item.r.right) / 2;
                            const dist = Math.abs(cCenter - hCenter);
                            if (dist < bestDist) {
                                bestDist = dist;
                                best = item.inp;
                            }
                        }
                        if (best && bestDist < 40) {
                            best.setAttribute('data-pri-subcol', label);
                            return true;
                        }
                        return false;
                    }""",
                    {"label": header_label, "clearVals": clear_vals},
                )
            )
        except Exception:
            return False

    @staticmethod
    def _same_date(a: str | None, b: str | None) -> bool:
        def norm(v: str | None) -> tuple[int, ...] | None:
            parts = (v or "").strip().split("/")
            if len(parts) != 3 or not all(p.isdigit() for p in parts):
                return None
            d, m, y = (int(p) for p in parts)
            return d, m, y % 100

        na, nb = norm(a), norm(b)
        return na is not None and na == nb

    def _current_parent_date(self, priority_page: Any) -> str | None:
        """Date value of the parent-grid row that currently has the cursor (None if no dated row is active)."""
        for scope in self._iter_scopes(priority_page):
            try:
                val = scope.evaluate(
                    r"""() => {
                        const re = /^\d{1,2}\/\d{1,2}\/\d{2,4}$/;
                        const act = document.activeElement;
                        if (act && act.tagName === 'INPUT' && re.test((act.value || '').trim())) return act.value.trim();
                        for (const i of document.querySelectorAll('input.priCurrentFieldStyle')) {
                            const r = i.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0 && re.test((i.value || '').trim())) return i.value.trim();
                        }
                        return null;
                    }"""
                )
                if val:
                    return val
            except Exception:
                continue
        return None

    def _reset_horizontal_scroll(self, priority_page: Any) -> None:
        """Scroll horizontally scrolled grids back to their start so 'עד שעה' / 'לקוח' headers are on screen."""
        for scope in self._iter_scopes(priority_page):
            try:
                scope.evaluate(
                    """() => {
                        document.querySelectorAll('*').forEach(el => {
                            if (el.scrollLeft !== 0 && el.scrollWidth > el.clientWidth + 20) {
                                el.scrollLeft = 0;
                                el.dispatchEvent(new Event('scroll', { bubbles: true }));
                            }
                        });
                    }"""
                )
            except Exception:
                continue
        priority_page.wait_for_timeout(250)

    def _click_subform_cell(self, priority_page: Any, scope: Any, label: str) -> bool:
        """Click the first subform row's cell under header `label` (cells of a new row are divs, not inputs)."""
        try:
            pos = scope.evaluate(
                r"""(label) => {
                    const norm = t => (t || '').replace(/\s+/g, ' ').trim();
                    const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 ? r : null; };
                    const same = t => t === label || (label === 'פרויקט' && t === 'פרוייקט');
                    const find = (lbl, nearTop) => {
                        let best = null, area = 1e12;
                        for (const el of document.querySelectorAll('th, [role="columnheader"], [class*="header"], [class*="col"], div, span, td, label')) {
                            const t = norm(el.innerText);
                            if (!(lbl === label ? same(t) : t === lbl)) continue;
                            const r = vis(el);
                            if (!r) continue;
                            if (nearTop !== null && Math.abs(r.top - nearTop) > 35) continue;
                            if (r.width * r.height < area) { area = r.width * r.height; best = r; }
                        }
                        return best;
                    };
                    const anchor = find('משעה', null);
                    if (!anchor) return null;
                    const h = label === 'משעה' ? anchor : find(label, anchor.top);
                    if (!h) return null;
                    return { x: (h.left + h.right) / 2, y: h.bottom + 22 };
                }""",
                label,
            )
            if not pos:
                return False
            priority_page.mouse.click(pos["x"], pos["y"])
            priority_page.wait_for_timeout(300)
            return True
        except Exception:
            return False

    def _type_into_active(self, priority_page: Any, scope: Any, val: str) -> None:
        """Replace the content of the focused input with `val` (time fields: HH:MM, then HHMM if the mask balks)."""
        if ":" in val:
            for attempt_val in (val, val.replace(":", "")):
                priority_page.keyboard.press("Control+A")
                priority_page.keyboard.press("Backspace")
                priority_page.keyboard.type(attempt_val, delay=8)
                priority_page.wait_for_timeout(60)
                cur_val = scope.evaluate(
                    "() => (document.activeElement && 'value' in document.activeElement) ? String(document.activeElement.value).trim() : ''"
                )
                if cur_val and cur_val not in {"00:00", "0:00", "__:__"}:
                    break
        else:
            priority_page.keyboard.press("Control+A")
            priority_page.keyboard.press("Backspace")
            priority_page.keyboard.type(val, delay=8)

    def _active_input_aligned_with_header(self, scope: Any, label: str) -> bool:
        """True if the focused <input> sits horizontally under the subform column header `label`."""
        try:
            return bool(
                scope.evaluate(
                    r"""(label) => {
                        const a = document.activeElement;
                        if (!a || a.tagName !== 'INPUT' || a.id === 'esquery') return false;
                        const ar = a.getBoundingClientRect();
                        if (!(ar.width > 0 && ar.height > 0)) return false;
                        const norm = t => (t || '').replace(/\s+/g, ' ').trim();
                        const same = t => t === label || (label === 'פרויקט' && t === 'פרוייקט');
                        let best = null, bestArea = 1e12;
                        for (const el of document.querySelectorAll('th, [role="columnheader"], [class*="header"], [class*="col"], div, span, td, label')) {
                            if (!same(norm(el.innerText))) continue;
                            const r = el.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0 || r.bottom > ar.top + 4) continue;  // header is above the cell
                            if (ar.top - r.bottom > 160) continue;
                            if (r.width * r.height < bestArea) { bestArea = r.width * r.height; best = r; }
                        }
                        if (!best) return false;
                        return Math.abs((ar.left + ar.right) / 2 - (best.left + best.right) / 2) < 60;
                    }""",
                    label,
                )
            )
        except Exception:
            return False

    def _active_in_subform(self, scope: Any) -> bool:
        """True if the focused element is an <input> located in the subform (below its 'משעה' column header)."""
        try:
            return bool(
                scope.evaluate(
                    r"""() => { const a = document.activeElement; if (!a || a.tagName !== 'INPUT' || a.id === 'esquery') return false;
                        const ar = a.getBoundingClientRect();
                        for (const el of document.querySelectorAll('div, span, th')) {
                            if ((el.innerText || '').trim() === 'משעה') {
                                const r = el.getBoundingClientRect();
                                if (r.width > 0 && r.height > 0 && ar.top > r.bottom - 2) return true;
                            }
                        }
                        return false; }"""
                )
            )
        except Exception:
            return False

    # JS shared by the header-aligned cell helpers: finds the subform column header and the cell under it.
    _JS_HEADER_RECT = r"""
        const norm = t => (t || '').replace(/\s+/g, ' ').trim();
        const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 ? r : null; };
        // The status bar at the bottom shows the active field name ("שדה משעה"), which has the same text as the
        // column header: the real header is the TOPMOST match; other headers are the matches closest to its row.
        const findHeader = (lbl, nearTop) => {
            let best = null, bestScore = 1e12, bestArea = 1e12;
            for (const el of document.querySelectorAll('th, [role="columnheader"], [class*="header"], [class*="col"], div, span, td, label')) {
                const t = norm(el.innerText);
                if (!(t === lbl || (lbl === 'פרויקט' && t === 'פרוייקט'))) continue;
                const r = vis(el);
                if (!r) continue;
                if (nearTop !== null && Math.abs(r.top - nearTop) > 35) continue;
                const score = nearTop === null ? r.top : Math.abs(r.top - nearTop);
                const area = r.width * r.height;
                if (score < bestScore - 0.5 || (Math.abs(score - bestScore) <= 0.5 && area < bestArea)) {
                    bestScore = score; bestArea = area; best = r;
                }
            }
            return best;
        };
    """

    def _tag_cell_under_header(self, scope: Any, label: str) -> bool:
        """Tag the first subform row's <input> whose horizontal span CONTAINS the centre of column header `label`.

        Containment (not 'nearest centre') is what keeps adjacent columns (הזמנה / שורה / פעילות) apart."""
        try:
            return bool(
                scope.evaluate(
                    "(label) => {" + self._JS_HEADER_RECT + r"""
                        document.querySelectorAll('[data-pri-cell]').forEach(e => e.removeAttribute('data-pri-cell'));
                        const anchor = findHeader('משעה', null);
                        if (!anchor) return false;
                        const h = label === 'משעה' ? anchor : findHeader(label, anchor.top);
                        if (!h) return false;
                        const hc = (h.left + h.right) / 2;
                        const rows = Array.from(document.querySelectorAll('input'))
                            .filter(i => i.id !== 'esquery')
                            .map(i => ({ i, r: vis(i) }))
                            .filter(x => x.r && x.r.top >= anchor.bottom - 2 && x.r.top <= anchor.bottom + 180);
                        if (!rows.length) return false;
                        const top = Math.min(...rows.map(x => x.r.top));
                        const hit = rows.find(x => Math.abs(x.r.top - top) < 14 && x.r.left <= hc && hc <= x.r.right);
                        if (!hit) return false;
                        hit.i.setAttribute('data-pri-cell', label);
                        return true;
                    }""",
                    label,
                )
            )
        except Exception:
            return False

    def _active_under_header(self, label: str, priority_page: Any) -> Any | None:
        """Scope if the FOCUSED <input> sits exactly under column header `label` of the subform, else None."""
        for scope in self._iter_scopes(priority_page):
            try:
                ok = scope.evaluate(
                    "(label) => {" + self._JS_HEADER_RECT + r"""
                        const a = document.activeElement;
                        if (!a || a.tagName !== 'INPUT' || a.id === 'esquery') return false;
                        const ar = a.getBoundingClientRect();
                        if (!(ar.width > 0 && ar.height > 0)) return false;
                        const anchor = findHeader('משעה', null);
                        if (!anchor || ar.top < anchor.bottom - 2) return false;
                        const h = label === 'משעה' ? anchor : findHeader(label, anchor.top);
                        if (!h) return false;
                        const hc = (h.left + h.right) / 2;
                        return ar.left <= hc && hc <= ar.right;
                    }""",
                    label,
                )
                if ok:
                    return scope
            except Exception:
                continue
        return None

    def _mouse_click_cell(self, priority_page: Any, scope: Any, label: str) -> bool:
        """Mouse click at the centre of the tagged cell (works when Playwright's actionability checks time out)."""
        try:
            pos = scope.evaluate(
                """(label) => { const el = document.querySelector('[data-pri-cell="' + label + '"]');
                    if (!el) return null; const r = el.getBoundingClientRect();
                    if (!(r.width > 0 && r.height > 0)) return null;
                    return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; }""",
                label,
            )
            if not pos or pos["x"] < 0 or pos["y"] < 0:
                return False
            priority_page.mouse.click(pos["x"], pos["y"])
            return True
        except Exception:
            return False

    def _activate_subform_cell(self, priority_page: Any, label: str) -> Any | None:
        """Click the first subform row's cell under header `label` until THAT cell is the focused input (Priority
        needs up to two clicks: the first one may only select/scroll). Returns the scope, or None."""
        for scope in self._iter_scopes(priority_page):
            for attempt in range(3):
                if not self._tag_cell_under_header(scope, label):
                    if attempt == 0:
                        break  # this frame has no such column
                    self.trace.append(f"activate {label}: lost the cell on attempt {attempt}")
                    continue
                try:
                    scope.locator(f'[data-pri-cell="{label}"]').first.click(timeout=1500)
                except Exception as exc:
                    self.trace.append(f"activate {label}: click error {str(exc)[:60]!r}, trying a mouse click")
                    if not self._mouse_click_cell(priority_page, scope, label):
                        priority_page.wait_for_timeout(500)
                        continue
                found = None
                for _poll in range(8):  # up to ~0.8 s, ends as soon as the cell is active
                    priority_page.wait_for_timeout(100)
                    found = self._active_under_header(label, priority_page)
                    if found is not None:
                        return found
                self.trace.append(f"activate {label}: attempt {attempt} clicked but focus is not under that header")
        return None

    def _click_toolbar_trash(self, priority_page: Any) -> bool:
        """Click the toolbar delete icon (acts on the focused subform row). Caller must have focused a subform cell."""
        for scope in self._iter_scopes(priority_page):
            try:
                if not self._active_in_subform(scope):
                    continue
                icons = scope.locator('[class*="icon-new_delete"]')
                for i in range(min(icons.count(), 6)):
                    if icons.nth(i).is_visible():
                        icons.nth(i).click(timeout=1500, force=True)
                        return True
            except Exception:
                continue
        return False

    def _answer_delete_dialog(self, priority_page: Any, confirm: bool) -> str | None:
        """Handle Priority's 'למחוק את הפריט?' confirmation. Returns its text, or None if no such dialog."""
        for _ in range(8):
            for scope in self._iter_scopes(priority_page):
                try:
                    dlg = scope.locator('dialog[open], [role="dialog"]').first
                    if dlg.count() > 0 and dlg.is_visible(timeout=250):
                        text = " ".join(dlg.inner_text(timeout=500).split())
                        if "למחוק" not in text:
                            return None  # some other dialog: never confirm it
                        wanted = "כן" if confirm else "ביטול"
                        btn = dlg.locator("button").filter(has_text=wanted).first
                        if btn.count() > 0:
                            btn.click(timeout=1500)
                            return text
                except Exception:
                    continue
            priority_page.wait_for_timeout(250)
        return None

    def _reset_day(self, priority_page: Any, item: dict[str, Any]) -> dict[str, Any]:
        """TRUE RESET of one day: delete the day's report rows in the subform until the day is back to 000:00.

        Only runs when the user chose the true reset AND approved deletion (delete_allowed). It deletes subform
        rows only, never the parent day record, and only for work days of the report."""
        base = {"date": item["date"]}
        if not self.delete_allowed:
            return {**base, "status": "reset_failed", "note": "Deletion is not approved (delete_allowed is false)"}
        active_date = self._current_parent_date(priority_page)
        if not self._same_date(active_date, item["priority_date"]):
            return {**base, "status": "reset_failed", "note": f"Skipped: cursor is on {active_date!r}, not on {item['priority_date']}"}

        deleted = 0
        for _ in range(8):
            state = self._inspect_row_status(priority_page, item["priority_date"])
            if state["status"] != "already_updated":
                break  # needs_update == the day is back to 000:00 (not_visible: stop, verified below)
            if self._activate_subform_cell(priority_page, "עד שעה") is None:
                break
            if not self._click_toolbar_trash(priority_page):
                break
            if self._answer_delete_dialog(priority_page, confirm=True) is None:
                break
            deleted += 1
            self._dismiss_priority_modal_if_any(priority_page)
            # Wait only until Priority has applied the deletion (the day's row text changed), max ~3 s,
            # so the next loop round never works on a stale row (e.g. never presses trash on the blank row).
            before_text = state.get("row_text", "")
            for _poll in range(15):
                priority_page.wait_for_timeout(200)
                now_text = self._row_text_fast(
                    priority_page, [item["priority_date"], "/".join(str(int(x)) if i < 2 else x for i, x in enumerate(item["priority_date"].split("/")))]
                )
                if now_text and " ".join(now_text.split()) != before_text:
                    break

        final = self._inspect_row_status(priority_page, item["priority_date"])
        ok = final["status"] == "needs_update"
        return {
            **base,
            "status": "reset_done" if ok else "reset_failed",
            "deleted_rows": deleted,
            "note": f"Deleted {deleted} report row(s); day is {'back to 000:00' if ok else 'NOT zero: ' + final.get('row_text', '')}",
        }

    def _fill_by_tab_order(
        self, priority_page: Any, entry_t: str, exit_t: str, customer: str, task: str, activity: str
    ) -> str | None:
        """Fill the subform row following Priority's real tab order (verified live on an empty 25/11 row):

        עד שעה -> Tab -> לקוח -> Tab -> פרויקט -> Tab x3 (הזמנה, שורה, then פעילות) -> פעילות -> click משעה -> ArrowDown.
        The end time goes first (a start time without an end triggers Priority's rule 5412 popup).
        Returns a status note, or None if the first cell could not be activated (nothing was typed yet)."""
        if self._activate_subform_cell(priority_page, "עד שעה") is None:
            return None  # nothing typed yet

        def abort(reason: str, typed: list[str]) -> str:
            self._dismiss_priority_modal_if_any(priority_page)
            for _ in range(2):
                still_editing = any(self._active_in_subform(sc) for sc in self._iter_scopes(priority_page))
                if not still_editing:
                    break  # nothing left to revert; Escape here would close the whole form
                priority_page.keyboard.press("Escape")
                priority_page.wait_for_timeout(300)
                if self._dismiss_priority_modal_if_any(priority_page):
                    continue
            return f"Incomplete subform fill (reverted, nothing saved): {reason}; typed so far: {', '.join(typed) or '-'}"

        def type_under(label: str, val: str, typed: list[str]) -> str | None:
            """Type `val` ONLY if the focused input is the cell under `label` (click that cell if it is not).
            Returns an abort note, or None on success. Never types into a neighbouring column."""
            scope = self._active_under_header(label, priority_page)
            if scope is None:
                scope = self._activate_subform_cell(priority_page, label)
            if scope is None:
                return abort(f"could not reach the {label} cell (nothing typed there)", typed)
            self._type_into_active(priority_page, scope, val)
            typed.append(f"{label}={val}")
            return None

        typed: list[str] = []
        # (label, value, press Tab after typing to commit / accept the lookup)
        steps = (("עד שעה", exit_t, True), ("לקוח", customer, True), ("פרויקט", task, True), ("פעילות", activity, False))
        for idx, (label, val, tab) in enumerate(steps):
            note = type_under(label, val, typed)
            if note:
                return note
            if tab:
                priority_page.keyboard.press("Tab")
                # Poll (50 ms steps, max ~500 ms) until focus reached the next column; type_under re-clicks if not.
                next_label = steps[idx + 1][0]
                for _poll in range(10):
                    priority_page.wait_for_timeout(50)
                    if self._active_under_header(next_label, priority_page) is not None:
                        break
            popup_msg = self._dismiss_priority_modal_if_any(priority_page)
            if popup_msg:
                return abort(f"Priority popup after {label}: {popup_msg[:140]}", typed)

        # Back to the start time (same row: no validation yet).
        priority_page.wait_for_timeout(120)  # let the activity lookup list close
        note = type_under("משעה", entry_t, typed)
        if note:
            return note
        priority_page.keyboard.press("Tab")
        priority_page.wait_for_timeout(80)
        popup_msg = self._dismiss_priority_modal_if_any(priority_page)
        if popup_msg:
            return abort(f"Priority popup after משעה: {popup_msg[:140]}", typed)

        priority_page.keyboard.press("ArrowDown")  # saves the row
        priority_page.wait_for_timeout(300)
        popup = self._dismiss_priority_modal_if_any(priority_page)
        if not popup:
            priority_page.wait_for_timeout(250)  # a rejection popup can arrive late: check once more
            popup = self._dismiss_priority_modal_if_any(priority_page)
        if popup:
            # Priority rejected the row (e.g. business rule 5407: activity is mandatory). Never leave the broken
            # draft behind: it would re-trigger the error on every following action. Revert it.
            for _ in range(2):
                priority_page.keyboard.press("Escape")
                priority_page.wait_for_timeout(300)
                if not self._dismiss_priority_modal_if_any(priority_page):
                    break
            return f"Priority rejected the row, draft reverted: {popup} | typed: {', '.join(typed)}"
        return "Filled (tab order): " + ", ".join(typed)

    def _fill_subform_row(self, priority_page: Any, item: dict[str, Any]) -> str:
        """Fill Priority's subform ('דווח שעות לפרוייקט') by matching editable inputs under each column header."""
        mapping = self.config.status_mapping.get(item["status"], {"mode": "work"})
        customer = mapping.get("project", self.config.default_project)
        task = mapping.get("task", self.config.default_task)
        activity = mapping.get("activity", self.config.default_activity)
        entry_t = item.get("entry_time")
        exit_t = item.get("exit_time")
        if not entry_t or not exit_t:
            # Never fabricate hours: refuse to touch Priority without real entry/exit times.
            return "Skipped: missing entry/exit time in report (no hours were invented)"

        # Safety: never type unless the cursor is on the target day's parent row (e.g. not the blank new-record row).
        active_date = self._current_parent_date(priority_page)
        if not self._same_date(active_date, item["priority_date"]):
            return f"Skipped: cursor is on {active_date!r}, not on {item['priority_date']} (nothing was typed)"

        tab_note = self._fill_by_tab_order(priority_page, entry_t, exit_t, customer, task, activity)
        if tab_note is not None:
            return tab_note

        times = [("משעה", entry_t), ("עד שעה", exit_t)]
        if item.get("_empty_row"):
            # Entering a start time first in an empty row triggers Priority's rule 5412 popup: set the end first.
            times.reverse()
        targets = [
            *times,
            ("לקוח", customer),
            ("פרויקט", task),
            ("פעילות", activity),
        ]
        filled_map: dict[str, str] = {}

        # Priority Web requires keyboard/focus events on the active tab when editing subform inputs
        try:
            priority_page.bring_to_front()
            priority_page.wait_for_timeout(150)
        except Exception:
            pass

        self._dismiss_priority_modal_if_any(priority_page)
        self._reset_horizontal_scroll(priority_page)

        for label, val in targets:
            done = False
            for scope in self._iter_scopes(priority_page):
                try:
                    if self._tag_subform_input_under_header(scope, label):
                        scope.locator(f'[data-pri-subcol="{label}"]').first.click(timeout=1500)
                        priority_page.wait_for_timeout(200)
                    elif self._click_subform_cell(priority_page, scope, label) and self._active_input_aligned_with_header(scope, label):
                        pass  # geometry click activated the right cell
                    elif not (filled_map and self._active_input_aligned_with_header(scope, label)):
                        try:
                            info = scope.evaluate(
                                """() => { const a = document.activeElement; if (!a) return null; const r = a.getBoundingClientRect();
                                    return { tag: a.tagName, cls: String(a.className).slice(0, 40), val: a.value || '', l: Math.round(r.left), t: Math.round(r.top), w: Math.round(r.width) }; }"""
                            )
                            self.trace.append(f"no_input_for_{label}: active={info}")
                        except Exception:
                            pass
                        # In a NEW subform row cells are plain divs until focused; after Tab the next cell becomes
                        # the active input. Type ONLY if that active input sits exactly under this column's header.
                        continue
                    self._type_into_active(priority_page, scope, val)
                    priority_page.keyboard.press("Tab")
                    priority_page.wait_for_timeout(280)
                    filled_map[label] = val
                    done = True
                    break
                except Exception:
                    continue
            if not done and label in ("משעה", "עד שעה"):
                break  # a required time could not be placed safely: stop; the row is reverted below

        # Guard against Business Rule 5412: NEVER press ArrowDown to save unless BOTH משעה and עד שעה were filled!
        if "משעה" in filled_map and "עד שעה" in filled_map:
            priority_page.keyboard.press("ArrowDown")
            priority_page.wait_for_timeout(900)
            popup_msg = self._dismiss_priority_modal_if_any(priority_page)
            filled_str = ", ".join(f"{k}={v}" for k, v in filled_map.items())
            if popup_msg:
                return f"Filled: {filled_str} | Priority popup: {popup_msg}"
            return f"Filled: {filled_str}"

        if filled_map:
            # Revert incomplete row edit with Escape so Rule 5412 is not triggered
            priority_page.keyboard.press("Escape")
            priority_page.wait_for_timeout(250)
            filled_str = ", ".join(f"{k}={v}" for k, v in filled_map.items())
            return f"Incomplete subform match (reverted to avoid Rule 5412): {filled_str}"

        return "Selected row (could not match subform inputs under משעה header)"

    def run(self, records: list[AttendanceRecord]) -> dict[str, Any]:
        """Execute (or dry-run) the attendance update in Priority."""
        plan = self._build_plan(records)
        if self.config.dry_run:
            return {
                "mode": "dry_run",
                "overwrite_all": self.config.overwrite_all,
                "delete_allowed": self.delete_allowed,
                "reset_zero": self.config.reset_zero,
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

        def _execute(browser: Any) -> dict[str, Any]:
            results: list[dict[str, Any]] = _ProgressList(self.config.progress_file)
            agent_page = self._find_agent_page(browser)
            priority_page = self._find_priority_page(browser)

            if priority_page is None:
                self._restore_agent_focus(agent_page)
                return {
                    "mode": "error",
                    "cdp_endpoint": cdp_endpoint,
                    "error": (
                        f"No open tab matching {self.config.priority_url_substring!r} found in Chrome. "
                        "Open Priority and log in first."
                    ),
                }

            try:
                run_started = time.monotonic()
                reportable = [p for p in plan if p["action"] == "update_only"]
                self._ensure_attendance_form_open(priority_page)
                self._ensure_month_filtered(priority_page, reportable)
                if self.wedged:
                    return {"mode": "error", "cdp_endpoint": cdp_endpoint, "error": self.WEDGED_MESSAGE}
                self.trace.append(f"t+{time.monotonic() - run_started:.1f}s month ready")
                row_cache: dict[str, dict[str, Any]] = {}  # filled lazily, one day at a time
                for item in plan:
                    if item["action"] == "skip":
                        results.append({"date": item["date"], "status": "skipped", "reason": item["reason"]})
                        continue

                    self._ensure_ready(priority_page, reportable[0]["priority_date"])
                    if self.wedged:
                        results.append({"date": item["date"], "status": "stopped", "error": self.WEDGED_MESSAGE})
                        break
                    # Locate the day's row (moves from the current grid position), then read it right here.
                    date_locator = self._locate_date_element(priority_page, item["priority_date"])
                    if date_locator is None:
                        row_cache[item["date"]] = {"status": "not_visible", "row_text": ""}
                        results.append(
                            {
                                "date": item["date"],
                                "status": "not_found",
                                "error": f"Row {item['priority_date']} not visible in current grid",
                            }
                        )
                        continue
                    row_info = self._inspect_row_status(
                        priority_page, item["priority_date"], item.get("entry_time"), item.get("exit_time")
                    )
                    row_cache[item["date"]] = row_info
                    was_mismatch = row_info["status"] == "mismatch"
                    item["_empty_row"] = row_info["status"] == "needs_update"
                    was_overwrite = self.config.overwrite_all and row_info["status"] in ("already_updated", "mismatch")
                    if self.config.reset_zero and row_info["status"] == "needs_update":
                        results.append({"date": item["date"], "status": "already_zero", "note": "Day is already 000:00"})
                        continue
                    if (
                        row_info["status"] == "already_updated"
                        and not self.config.overwrite_all
                        and not self.config.reset_zero
                    ):
                        results.append(
                            {
                                "date": item["date"],
                                "status": "already_updated",
                                "row_text": row_info["row_text"],
                                "note": "Row already has reported hours in Priority; skipped",
                            }
                        )
                        continue
                    if row_info["status"] == "not_visible":
                        results.append(
                            {
                                "date": item["date"],
                                "status": "not_found",
                                "error": f"Row {item['priority_date']} not visible in current grid",
                            }
                        )
                        continue

                    try:
                        self._dismiss_priority_modal_if_any(priority_page)
                        date_locator.click(timeout=5000)
                    except Exception as exc:
                        blocking = self._dismiss_priority_modal_if_any(priority_page)
                        if blocking:
                            # Priority refuses to leave the previous row (e.g. 5412 / 5407): never push on.
                            results.append(
                                {
                                    "date": item["date"],
                                    "status": "stopped",
                                    "error": f"Priority blocks the screen: {blocking[:160]} | {self.WEDGED_MESSAGE}",
                                }
                            )
                            break
                        results.append(
                            {
                                "date": item["date"],
                                "status": "click_error",
                                "error": str(exc)[:200],
                            }
                        )
                        continue

                    priority_page.wait_for_timeout(150)
                    # The first click does not always move the cursor to this day: click again (max 2 retries)
                    # before anything is typed or deleted.
                    for _retry in range(2):
                        if self._same_date(self._current_parent_date(priority_page), item["priority_date"]):
                            break
                        try:
                            date_locator.click(timeout=3000, force=True)
                        except Exception:
                            break
                        priority_page.wait_for_timeout(250)
                    self._snap(priority_page, f"day_clicked_{item['date'].replace('/', '-')}")
                    self._ensure_subform_open(priority_page, date_locator)
                    if self.config.reset_zero:
                        results.append(self._reset_day(priority_page, item))
                        continue
                    fill_note = self._fill_subform_row(priority_page, item)
                    # Refresh cached row status after saving: ONLY report 'updated' if Priority actually saved non-zero hours!
                    refreshed = self._inspect_row_status(
                        priority_page, item["priority_date"], item["entry_time"], item["exit_time"]
                    )
                    if refreshed["status"] != "not_visible":
                        row_cache[item["date"]] = refreshed
                    # 'already_updated' after the refresh means Priority now matches the input report.
                    is_updated = refreshed["status"] == "already_updated"
                    if was_overwrite:
                        status = "overwritten" if is_updated else "overwrite_failed"
                    elif was_mismatch:
                        status = "corrected" if is_updated else "correction_failed"
                    else:
                        status = "updated" if is_updated else "located"
                    entry: dict[str, Any] = {
                        "date": item["date"],
                        "status": status,
                        "entry_time": item["entry_time"],
                        "exit_time": item["exit_time"],
                        "note": fill_note,
                    }
                    if was_mismatch or was_overwrite:
                        entry["previous_entry"] = row_info.get("found_entry")
                        entry["previous_exit"] = row_info.get("found_exit")
                        if not is_updated:
                            entry["now_in_priority"] = refreshed.get("row_text", "")
                    results.append(entry)

                live_details = [
                    {"date": p["date"], **row_cache.get(p["date"], {"status": "not_visible", "row_text": ""})}
                    for p in reportable
                ]
                return {
                    "mode": "live",
                    "trace": self.trace,
                    "cdp_endpoint": cdp_endpoint,
                    "delete_allowed": self.delete_allowed,
                    "details": live_details,
                    "results": results,
                }
            finally:
                self._restore_agent_focus(agent_page)

        try:
            return _SHARED_CDP_SESSION.run_with_browser(cdp_endpoint, _execute)
        except Exception as exc:
            return self._error_result(exc, cdp_endpoint)
