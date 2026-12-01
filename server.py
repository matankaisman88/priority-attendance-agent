"""Local HTTP server providing the Employee Attendance Input UI and automation API."""

from __future__ import annotations

import json
import os
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from src.parser import parse_attendance_text, summarize_records
from src.priority_automator import AutomatorConfig, PriorityAutomator

ROOT_DIR = Path(__file__).resolve().parent
UI_FILE = ROOT_DIR / "ui" / "index.html"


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

    def do_GET(self) -> None:  # noqa: N802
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

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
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
            cdp_url = str(data.get("cdp_url", "http://localhost:9222")).strip()
            priority_url = str(data.get("priority_url", "https://priority.aman.co.il")).strip()

            try:
                records = parse_attendance_text(raw_text)
                summary = summarize_records(records)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            config = AutomatorConfig(
                cdp_url=cdp_url,
                priority_url_substring=priority_url,
                dry_run=dry_run,
            )
            automator = PriorityAutomator(config)
            result = automator.run(records)
            self._send_json(
                HTTPStatus.OK,
                {
                    "summary": summary,
                    "execution": result,
                },
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep console clean
        pass


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8765"))
    server = ThreadingHTTPServer((host, port), AttendanceHandler)
    url = f"http://{host}:{port}"
    print(f"Priority Attendance Agent UI running at {url}")
    if os.environ.get("NO_BROWSER") != "1":
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server.")
        server.server_close()


if __name__ == "__main__":
    main()
