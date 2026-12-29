"""Loopback-only HTTP bridge used by the Pi TypeScript extension."""

from __future__ import annotations

from contextlib import AbstractContextManager
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import threading
from typing import Any
from urllib.parse import unquote, urlsplit

from ..core.service import AuditToolService


MAX_REQUEST_BYTES = 2 * 1024 * 1024


class AuditToolServer(AbstractContextManager["AuditToolServer"]):
    def __init__(
        self,
        service: AuditToolService,
        audit_id: str,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        token: str | None = None,
    ) -> None:
        if host not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("audit tool server must bind to loopback")
        self.service = service
        self.audit_id = audit_id
        self.token = token or secrets.token_urlsafe(32)
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                server_ref._handle(self)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        self._server = ThreadingHTTPServer((host, port), Handler)
        self._server.daemon_threads = False
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "AuditToolServer":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name=f"audit-tools-{self.audit_id}",
            daemon=True,
        )
        self._thread.start()
        return self

    def close(self) -> None:
        if self._thread is None:
            return
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        self._thread = None

    def __enter__(self) -> "AuditToolServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        del exc_type, exc, traceback
        self.close()

    def _handle(self, handler: BaseHTTPRequestHandler) -> None:
        path = urlsplit(handler.path).path
        parts = path.strip("/").split("/")
        if len(parts) != 5 or parts[:2] != ["v1", "audits"] or parts[3] != "tools":
            self._reply(handler, 404, {"ok": False, "error": {"type": "not_found"}})
            return
        request_audit_id = unquote(parts[2])
        tool = unquote(parts[4])
        if request_audit_id != self.audit_id:
            self._reply(handler, 404, {"ok": False, "error": {"type": "unknown_audit"}})
            return
        authorization = handler.headers.get("Authorization", "")
        if not hmac.compare_digest(authorization, f"Bearer {self.token}"):
            self._reply(handler, 401, {"ok": False, "error": {"type": "unauthorized"}})
            return
        try:
            length = int(handler.headers.get("Content-Length", "0"))
        except ValueError:
            self._reply(handler, 400, {"ok": False, "error": {"type": "invalid_length"}})
            return
        if length <= 0 or length > MAX_REQUEST_BYTES:
            self._reply(handler, 413, {"ok": False, "error": {"type": "request_too_large"}})
            return
        try:
            request = json.loads(handler.rfile.read(length))
            if not isinstance(request, dict):
                raise ValueError("request must be an object")
            params = request.get("params") or {}
            if not isinstance(params, dict):
                raise ValueError("params must be an object")
            result = self.service.invoke(self.audit_id, tool, params)
        except Exception as exc:
            self._reply(
                handler,
                400,
                {
                    "ok": False,
                    "error": {"type": type(exc).__name__, "message": str(exc)},
                },
            )
            return
        self._reply(handler, 200, {"ok": True, "result": result})

    @staticmethod
    def _reply(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return
