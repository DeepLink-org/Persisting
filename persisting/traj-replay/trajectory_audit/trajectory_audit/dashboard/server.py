"""Local read-only HTTP API and dependency-free dashboard assets."""
from __future__ import annotations

import argparse
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit, parse_qs

from .data import DashboardData, DEFAULT_ROOT

STATIC = Path(__file__).parent / "static"


def handler_for(data: DashboardData):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, value, status=200, content_type="application/json; charset=utf-8"):
            body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
            compressed = len(body) > 2048 and "gzip" in self.headers.get("Accept-Encoding", "")
            if compressed:
                body = gzip.compress(body, compresslevel=4)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'self'; base-uri 'none'")
            self.send_header("Vary", "Accept-Encoding")
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            parts = url.path.strip("/").split("/")
            try:
                assets = {"/": ("index.html", "text/html; charset=utf-8"),
                          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                          "/styles.css": ("styles.css", "text/css; charset=utf-8"),
                          "/favicon.svg": ("favicon.svg", "image/svg+xml")}
                if url.path in assets:
                    name, mime = assets[url.path]
                    self.reply((STATIC / name).read_bytes(), content_type=mime)
                elif parts == ["api", "runs"]:
                    self.reply(data.runs())
                elif len(parts) == 3 and parts[:2] == ["api", "runs"]:
                    self.reply(data.run(parts[2]))
                elif len(parts) in (5, 6) and parts[:2] == ["api", "runs"] and parts[3] == "cases":
                    run_id, audit_id = parts[2], parts[4]
                    if len(parts) == 5:
                        self.reply(data.case(run_id, audit_id))
                    elif parts[5] == "trace":
                        experiment_id = parse_qs(url.query).get("experiment", [None])[0]
                        self.reply(data.trace(run_id, audit_id, experiment_id))
                    elif parts[5] == "events":
                        self.reply(data.events(run_id, audit_id))
                    else:
                        self.reply({"error": "页面不存在"}, 404)
                else:
                    self.reply({"error": "页面不存在"}, 404)
            except KeyError as error:
                self.reply({"error": str(error).strip("'")}, 404)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                self.reply({"error": "暂时无法读取运行结果，请稍后刷新。"}, 503)

        def log_message(self, fmt, *args):
            # Keep API refreshes quiet; HTTP failures remain visible in the console.
            if len(args) > 1 and str(args[1]) not in {"200", "304"}:
                super().log_message(fmt, *args)

    return Handler


def main():
    parser = argparse.ArgumentParser(description="只读浏览 trajectory-audit 的运行、轨迹与回放证据")
    parser.add_argument("--root", type=Path, action="append", help="包含 run 子目录的目录，可重复指定")
    parser.add_argument("--run-dir", type=Path, action="append", help="额外的 run 目录，可重复指定")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--export-html", type=Path, help="导出可离线打开的完整 HTML 快照，然后退出")
    args = parser.parse_args()
    data = DashboardData(args.root if args.root is not None else [DEFAULT_ROOT], args.run_dir)
    if args.export_html:
        from .snapshot import export_snapshot
        print(json.dumps(export_snapshot(data, args.export_html), ensure_ascii=False), flush=True)
        return
    server = ThreadingHTTPServer((args.host, args.port), handler_for(data))
    print(f"Trajectory Audit · http://{args.host}:{server.server_port}", flush=True)
    print("只读模式 · 自动发现最新 run · Ctrl+C 停止", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
