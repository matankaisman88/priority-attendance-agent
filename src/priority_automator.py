"""Automated Priority ERP attendance updater via Chrome DevTools Protocol (CDP).

Safety invariants enforced by this module:
1. NEVER delete any record in Priority (update-only).
2. NEVER report Fridays or Saturdays (records with action != 'report' are skipped).
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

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
                if self._browser is not None:
                    try:
                        self._browser.close()
                    except Exception:
                        pass
                self._browser = self._pw.chromium.connect_over_cdp(cdp_endpoint, timeout=15000)
                self._endpoint = cdp_endpoint

            return fn(self._browser)

        return self._executor.submit(_task).result()

    def close(self) -> None:
        def _cleanup() -> None:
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
        markers = ("משטח דווח שעות לפרוייקט", "דווח שעות לפרוייקט", "משעה")
        if any(self._any_scope_contains(priority_page, m) for m in markers):
            return True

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
                        return any(self._any_scope_contains(priority_page, m) for m in markers)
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

    def _ensure_month_filtered(self, priority_page: Any, reportable: list[dict[str, Any]]) -> bool:
        """Filter Priority's attendance screen to the target month (via F11 query or date filter) if dates aren't visible."""
        if not reportable:
            return False
        if self._any_target_date_visible(priority_page, reportable):
            return True

        first_date = reportable[0]["priority_date"]  # e.g. 01/11/26
        last_date = reportable[-1]["priority_date"]  # e.g. 30/11/26
        month_suffix = "/".join(first_date.split("/")[1:])  # e.g. 11/26

        # Try Priority F11 Query mode in the active form
        try:
            priority_page.keyboard.press("F11")
            priority_page.wait_for_timeout(600)
            for scope in self._iter_scopes(priority_page):
                date_inputs = scope.locator('input[aria-label*="תאריך"], input[name*="DATE"], input[placeholder*="תאריך"]')
                if date_inputs.count() > 0:
                    inp = date_inputs.first
                    if inp.is_visible(timeout=500):
                        inp.fill(f"{first_date}..{last_date}")
                        inp.press("Enter")
                        priority_page.wait_for_timeout(1200)
                        if self._any_target_date_visible(priority_page, reportable):
                            return True
                        inp.fill(f"*{month_suffix}")
                        inp.press("Enter")
                        priority_page.wait_for_timeout(1200)
                        if self._any_target_date_visible(priority_page, reportable):
                            return True
        except Exception:
            pass
        return self._any_target_date_visible(priority_page, reportable)

    def _inspect_row_status(self, priority_page: Any, priority_date: str) -> dict[str, Any]:
        """Inspect a single date row across all Priority frames (including <input> values)."""
        short_no_zero = "/".join(str(int(p)) if idx < 2 else p for idx, p in enumerate(priority_date.split("/")))
        candidates = list(dict.fromkeys([priority_date, short_no_zero]))
        row_text = ""
        found = False

        # First check extracted grid rows (handles Priority Web <input> cells)
        for scope in self._iter_scopes(priority_page):
            data = self._extract_scope_grid_data(scope)
            for row in data["rows"]:
                if any(c in row for c in candidates):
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

        return self._classify_row_text(row_text)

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
        if self._focus_parent_grid(priority_page):
            for _ in range(4):
                priority_page.keyboard.press("PageUp")
                priority_page.wait_for_timeout(200)
        else:
            self._scroll_grid_dom(priority_page, to_top=True)
            priority_page.wait_for_timeout(200)

    def _page_down_parent_grid(self, priority_page: Any) -> None:
        """Advance Priority's virtualized parent grid by one page of rows."""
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
            priority_page.keyboard.press("PageDown")
            priority_page.wait_for_timeout(450)
        else:
            self._scroll_grid_dom(priority_page, to_top=False)
            priority_page.wait_for_timeout(300)

    def _classify_row_text(self, row_text: str) -> dict[str, Any]:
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
            return {
                "status": "already_updated" if has_reported else "needs_update",
                "row_text": normalized,
            }

        has_nonzero_hours = bool(
            any(tok in normalized for tok in ("10600642", "10600168", "P2400960", "P1600592", "דיווח שעות", "_חופשה"))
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
        prev_found_count = -1
        for step in range(8):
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
                matched_row = next((r for r in all_rows if any(c in r for c in candidates)), None)
                if matched_row is not None:
                    row_cache[d] = self._classify_row_text(matched_row)
                else:
                    row_cache[d] = {"status": "not_visible", "row_text": ""}

            found_count = sum(1 for v in row_cache.values() if v["status"] != "not_visible")
            if found_count == len(reportable) or (step >= 1 and found_count == prev_found_count):
                break
            prev_found_count = found_count
            if step < 7:
                self._page_down_parent_grid(priority_page)
        return row_cache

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
                month_visible = self._ensure_month_filtered(priority_page, reportable)

                row_cache = self._scan_all_month_rows(priority_page, reportable)

                already_updated = 0
                needs_update = 0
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
                    else:
                        not_visible += 1
                    details.append({"date": item["date"], **info})

                total_reportable = len(reportable)
                visible_count = already_updated + needs_update
                if visible_count > 0 and needs_update == 0 and not_visible == 0:
                    overall = "already_updated"
                elif already_updated > 0 and needs_update == 0 and not_visible > 0:
                    overall = "partial_scan"
                elif already_updated > 0 and needs_update > 0:
                    overall = "partially_updated"
                elif needs_update > 0:
                    overall = "needs_update"
                else:
                    overall = "not_visible"

                return {
                    "mode": "analyzed",
                    "overall_status": overall,
                    "cdp_endpoint": cdp_endpoint,
                    "frames_checked": len(self._iter_scopes(priority_page)),
                    "form_open": form_open,
                    "month_visible": month_visible,
                    "total_reportable": total_reportable,
                    "already_updated": already_updated,
                    "needs_update": needs_update,
                    "not_visible": not_visible,
                    "pending_dates": pending_dates,
                    "details": details,
                }
            finally:
                self._restore_agent_focus(agent_page)

        try:
            return _SHARED_CDP_SESSION.run_with_browser(cdp_endpoint, _execute)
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

    def _locate_date_element(self, priority_page: Any, priority_date: str) -> Any | None:
        """Locate a date cell/input in Priority across all frames, checking live JS .value."""
        short_no_zero = "/".join(str(int(p)) if idx < 2 else p for idx, p in enumerate(priority_date.split("/")))
        candidates = list(dict.fromkeys([priority_date, short_no_zero]))

        self._scroll_grid_to_top(priority_page)
        for _scroll_try in range(8):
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
            self._page_down_parent_grid(priority_page)
        return None

    def _ensure_subform_open(self, priority_page: Any, date_locator: Any) -> None:
        """Ensure the Priority subform ('דווח שעות לפרוייקט' with משעה/עד שעה) is expanded."""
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
        return ""

    def _tag_subform_input_under_header(self, scope: Any, header_label: str) -> bool:
        """Tag the first subform row's editable Priority <input> directly below the given column header."""
        try:
            return bool(
                scope.evaluate(
                    """(label) => {
                        document.querySelectorAll('[data-pri-subcol]').forEach(e => e.removeAttribute('data-pri-subcol'));
                        const vis = (el) => {
                            const r = el.getBoundingClientRect();
                            return r.width > 0 && r.height > 0 ? r : null;
                        };
                        // Clear accidental text in global search box #esquery if present
                        const esq = document.getElementById('esquery');
                        if (esq && esq.value === '10600642') esq.value = '';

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
                        if (best && bestDist < 85) {
                            best.setAttribute('data-pri-subcol', label);
                            return true;
                        }
                        return false;
                    }""",
                    header_label,
                )
            )
        except Exception:
            return False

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

        targets = [
            ("משעה", entry_t),
            ("עד שעה", exit_t),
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

        for label, val in targets:
            for scope in self._iter_scopes(priority_page):
                if self._tag_subform_input_under_header(scope, label):
                    try:
                        loc = scope.locator(f'[data-pri-subcol="{label}"]').first
                        loc.click(timeout=1500)
                        priority_page.wait_for_timeout(200)
                        if ":" in val:
                            # Try HH:MM first, then HHMM if the Priority time mask rejected the colon
                            for attempt_val in (val, val.replace(":", "")):
                                priority_page.keyboard.press("Control+A")
                                priority_page.keyboard.press("Backspace")
                                priority_page.keyboard.type(attempt_val, delay=35)
                                priority_page.wait_for_timeout(120)
                                cur_val = scope.evaluate(
                                    "() => (document.activeElement && 'value' in document.activeElement) ? String(document.activeElement.value).trim() : ''"
                                )
                                if cur_val and cur_val not in {"00:00", "0:00", "__:__"}:
                                    break
                        else:
                            priority_page.keyboard.press("Control+A")
                            priority_page.keyboard.press("Backspace")
                            priority_page.keyboard.type(val, delay=25)
                        priority_page.keyboard.press("Tab")
                        priority_page.wait_for_timeout(280)
                        filled_map[label] = val
                        break
                    except Exception:
                        continue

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

        def _execute(browser: Any) -> dict[str, Any]:
            results: list[dict[str, Any]] = []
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
                reportable = [p for p in plan if p["action"] == "update_only"]
                self._ensure_attendance_form_open(priority_page)
                self._ensure_month_filtered(priority_page, reportable)
                row_cache = self._scan_all_month_rows(priority_page, reportable)
                for item in plan:
                    if item["action"] == "skip":
                        results.append({"date": item["date"], "status": "skipped", "reason": item["reason"]})
                        continue

                    row_info = row_cache.get(item["date"], {"status": "not_visible", "row_text": ""})
                    if row_info["status"] == "already_updated":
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

                    # Locate the date row across Priority frames (checks live JS .value)
                    date_locator = self._locate_date_element(priority_page, item["priority_date"])
                    if date_locator is None:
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
                        results.append(
                            {
                                "date": item["date"],
                                "status": "click_error",
                                "error": str(exc),
                            }
                        )
                        continue

                    priority_page.wait_for_timeout(400)
                    self._ensure_subform_open(priority_page, date_locator)
                    fill_note = self._fill_subform_row(priority_page, item)
                    # Refresh cached row status after saving: ONLY report 'updated' if Priority actually saved non-zero hours!
                    refreshed = self._inspect_row_status(priority_page, item["priority_date"])
                    if refreshed["status"] != "not_visible":
                        row_cache[item["date"]] = refreshed
                    is_updated = refreshed["status"] == "already_updated"
                    results.append(
                        {
                            "date": item["date"],
                            "status": "updated" if is_updated else "located",
                            "entry_time": item["entry_time"],
                            "exit_time": item["exit_time"],
                            "note": fill_note,
                        }
                    )

                live_details = [
                    {"date": p["date"], **row_cache.get(p["date"], {"status": "not_visible", "row_text": ""})}
                    for p in reportable
                ]
                return {
                    "mode": "live",
                    "cdp_endpoint": cdp_endpoint,
                    "delete_allowed": self.DELETE_ALLOWED,
                    "details": live_details,
                    "results": results,
                }
            finally:
                self._restore_agent_focus(agent_page)

        try:
            return _SHARED_CDP_SESSION.run_with_browser(cdp_endpoint, _execute)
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
