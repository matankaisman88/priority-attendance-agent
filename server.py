"""Local HTTP server providing the Employee Attendance Input UI and automation API."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from src.parser import parse_attendance_text, summarize_records
from src.priority_automator import AutomatorConfig, PriorityAutomator, _SHARED_CDP_SESSION, discover_cdp_url

ROOT_DIR = Path(__file__).resolve().parent
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", ROOT_DIR))
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT_DIR
UI_FILE = BUNDLE_DIR / "ui" / "index.html"
LOG_DIR = APP_DIR / "logs"


def write_system_log(endpoint: str, payload: dict[str, Any]) -> None:
    """Append one JSON line per automation call to logs/agent-YYYY-MM-DD.log (system log, not shown in the UI)."""
    try:
        LOG_DIR.mkdir(exist_ok=True)
        entry = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "endpoint": endpoint, **payload}
        path = LOG_DIR / f"agent-{time.strftime('%Y-%m-%d')}.log"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass  # logging must never break an automation run


def _find_chrome_exe() -> str | None:
    candidates = [
        Path(os.environ.get("ProgramFiles", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def _check_chrome_cdp(cdp_url: str = "http://localhost:9222") -> dict[str, Any]:
    resolved = discover_cdp_url(cdp_url)
    session_connected = _SHARED_CDP_SESSION.is_connected()
    chrome_running = _is_chrome_running()
    port_ready = False

    if resolved.startswith("http"):
        check_url = resolved.rstrip("/") + "/json/version"
        try:
            with urllib.request.urlopen(check_url, timeout=1.5) as resp:
                if resp.status == 200:
                    port_ready = True
        except Exception:
            pass

    local_app_data = os.environ.get("LOCALAPPDATA", "")
    port_file = Path(local_app_data) / "Google" / "Chrome" / "User Data" / "DevToolsActivePort"
    if not port_ready and local_app_data and port_file.is_file() and (os.name != "nt" or chrome_running):
        try:
            first_line = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
            if first_line.isdigit():
                with socket.create_connection(("127.0.0.1", int(first_line)), timeout=0.4):
                    port_ready = True
        except Exception:
            port_ready = False

    return {
        "connected": bool(session_connected or port_ready),
        "session_connected": session_connected,
        "port_ready": port_ready,
        "chrome_running": chrome_running,
        "chrome_installed": bool(_find_chrome_exe()),
        "cdp_url": resolved,
    }


def _open_url_in_chrome_or_default(url: str) -> None:
    chrome_exe = _find_chrome_exe()
    if chrome_exe:
        try:
            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            subprocess.Popen([chrome_exe, url], creationflags=creationflags)
            return
        except Exception:
            pass
    webbrowser.open(url)


def _is_chrome_running() -> bool:
    if os.name != "nt":
        return False
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe"],
            creationflags=subprocess.CREATE_NO_WINDOW,
            text=True,
            errors="ignore",
        )
        return "chrome.exe" in out.lower()
    except Exception:
        return False


def _build_automator_config(
    data: dict[str, Any],
    *,
    dry_run: bool,
    overwrite_all: bool = False,
    reset_zero: bool = False,
) -> AutomatorConfig:
    """Build an AutomatorConfig from an API request payload, falling back to defaults for blank fields."""
    cfg = AutomatorConfig(
        cdp_url=str(data.get("cdp_url") or "http://localhost:9222").strip() or "http://localhost:9222",
        priority_url_substring=str(data.get("priority_url") or "https://priority.aman.co.il").strip()
        or "https://priority.aman.co.il",
        dry_run=dry_run,
        overwrite_all=overwrite_all,
        reset_zero=reset_zero,
        user_approved_delete=reset_zero,
        progress_file=(str(LOG_DIR / "progress.log") if (not dry_run and LOG_DIR.mkdir(exist_ok=True) is None) else None),
    )
    if val := str(data.get("default_customer", "")).strip():
        cfg.default_project = val
    if val := str(data.get("default_project", "")).strip():
        cfg.default_task = val
    if val := str(data.get("default_activity", "")).strip():
        cfg.default_activity = val

    leave = cfg.status_mapping.get("חופש.ח")
    if leave is not None:
        if val := str(data.get("leave_customer", "")).strip():
            leave["project"] = val
        if val := str(data.get("leave_project", "")).strip():
            leave["task"] = val
        if val := str(data.get("leave_activity", "")).strip():
            leave["activity"] = val
    return cfg


class AttendanceHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the Priority Attendance Agent UI and API."""

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    @staticmethod
    def _dev_reload() -> None:
        """Dev only (AGENT_DEV_RELOAD=1): reload automator code but keep the live Chrome CDP session."""
        if os.environ.get("AGENT_DEV_RELOAD") != "1":
            return
        import importlib

        import src.priority_automator as mod

        session = mod._SHARED_CDP_SESSION
        mod = importlib.reload(mod)
        mod._SHARED_CDP_SESSION = session
        globals()["PriorityAutomator"] = mod.PriorityAutomator
        globals()["AutomatorConfig"] = mod.AutomatorConfig

    def do_GET(self) -> None:  # noqa: N802
        self._dev_reload()
        if self.path in {"/", "/index.html"}:
            html = UI_FILE.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/api/health":
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return

        if self.path == "/api/chrome-status":
            self._send_json(HTTPStatus.OK, _check_chrome_cdp())
            return

        if self.path.startswith("/api/debug-grid") and os.environ.get("AGENT_DEV_RELOAD") == "1":  # dev diagnostics only
            from urllib.parse import parse_qs, urlparse

            qs = parse_qs(urlparse(self.path).query)
            shot = qs.get("shot", [None])[0]
            try:
                self._send_json(HTTPStatus.OK, PriorityAutomator().debug_grid(shot, qs.get("adv", ["0"])[0] == "1", qs.get("open", ["0"])[0] == "1"))
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if self.path.startswith("/api/probe-day") and os.environ.get("AGENT_DEV_RELOAD") == "1":
            from urllib.parse import parse_qs, urlparse

            qs = parse_qs(urlparse(self.path).query)
            try:
                self._send_json(HTTPStatus.OK, PriorityAutomator().handle_probe(qs))
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if self.path == "/api/inspect-priority":
            try:
                info = PriorityAutomator().inspect_dom()
                self._send_json(HTTPStatus.OK, info)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        self._dev_reload()
        try:
            data = self._read_json_body()
        except json.JSONDecodeError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
            return

        if self.path == "/api/parse":
            raw_text = data.get("text", "")
            try:
                records = parse_attendance_text(raw_text)
                summary = summarize_records(records)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "records": [r.to_dict() for r in records],
                        "summary": summary,
                    },
                )
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if self.path == "/api/run":
            raw_text = data.get("text", "")
            dry_run = bool(data.get("dry_run", True))
            overwrite_all = bool(data.get("overwrite", False))
            # "Delete reports" deletes report rows: needs BOTH flags (the UI asks the user twice).
            reset_zero = bool(data.get("reset", False)) and bool(data.get("approve_delete", False))

            try:
                records = parse_attendance_text(raw_text)
                summary = summarize_records(records)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            config = _build_automator_config(
                data,
                dry_run=dry_run,
                overwrite_all=overwrite_all,
                reset_zero=reset_zero,
            )
            automator = PriorityAutomator(config)
            try:
                result = automator.run(records)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Execution failed: {exc}"})
                return
            write_system_log("/api/run", {"dry_run": dry_run, "overwrite": overwrite_all, "reset": reset_zero, "summary": summary, "execution": result})
            self._send_json(
                HTTPStatus.OK,
                {
                    "summary": summary,
                    "execution": result,
                },
            )
            return

        if self.path == "/api/analyze-priority":
            raw_text = data.get("text", "")
            try:
                records = parse_attendance_text(raw_text)
                summary = summarize_records(records)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            config = _build_automator_config(data, dry_run=True)
            automator = PriorityAutomator(config)
            try:
                analysis = automator.analyze_priority(records)
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Priority analysis failed: {exc}"})
                return
            write_system_log("/api/analyze-priority", {"summary": summary, "analysis": analysis})
            self._send_json(HTTPStatus.OK, {"summary": summary, "analysis": analysis})
            return

        if self.path in {"/api/launch-chrome", "/api/connect-chrome"}:
            cdp_url = str(data.get("cdp_url") or "http://localhost:9222").strip() or "http://localhost:9222"
            status = _check_chrome_cdp(cdp_url)
            if status["session_connected"]:
                self._send_json(HTTPStatus.OK, {"status": "connected", **status})
                return

            if not status["port_ready"]:
                self._send_json(HTTPStatus.OK, {"status": "needs_enable_debugging", **status})
                return

            cfg = _build_automator_config(data, dry_run=True)
            res = PriorityAutomator(cfg).request_chrome_permission()
            updated_status = _check_chrome_cdp(cdp_url)
            if res.get("connected"):
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "connected",
                        **updated_status,
                        "has_priority_tab": res.get("has_priority_tab", False),
                    },
                )
            else:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "permission_denied_or_timeout",
                        **updated_status,
                        "error": res.get("error", ""),
                    },
                )
            return

        if self.path == "/api/shutdown":
            self._send_json(HTTPStatus.OK, {"status": "shutting_down"})
            _SHARED_CDP_SESSION.close()
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep console clean
        pass


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8765"))
    url = f"http://{host}:{port}"
    try:
        server = ThreadingHTTPServer((host, port), AttendanceHandler)
    except OSError:
        # Already running: just open the browser to the existing UI and exit cleanly
        if os.environ.get("NO_BROWSER") != "1":
            _open_url_in_chrome_or_default(url)
        return

    print(f"Priority Attendance Agent UI running at {url}")
    if os.environ.get("NO_BROWSER") != "1":
        _open_url_in_chrome_or_default(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server.")
        server.server_close()


if __name__ == "__main__":
    main()
