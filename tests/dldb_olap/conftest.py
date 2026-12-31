from __future__ import annotations

import importlib.util
import os
import socket
import sys
import threading
from pathlib import Path
from urllib.parse import urlparse

import pytest

_dldb = sys.modules.get("dldb")
if _dldb is None or not hasattr(_dldb, "connect"):
    if _dldb is not None:
        for name in [k for k in sys.modules if k == "dldb" or k.startswith("dldb.")]:
            del sys.modules[name]
    _pkg_root = Path(__file__).resolve().parents[2] / "persisting" / "dldb"
    _spec = importlib.util.spec_from_file_location(
        "dldb",
        _pkg_root / "__init__.py",
        submodule_search_locations=[str(_pkg_root)],
    )
    dldb = importlib.util.module_from_spec(_spec)
    sys.modules["dldb"] = dldb
    _spec.loader.exec_module(dldb)
else:
    dldb = _dldb


PROXY_HOST = os.environ.get("DLDB_STARROCKS_PROXY_HOST", "httpproxy-headless.kubebrain.svc.pjlab.local")
PROXY_PORT = int(os.environ.get("DLDB_STARROCKS_PROXY_PORT", "3128"))


def pytest_configure(config):
    config.addinivalue_line("markers", "olap_e2e: live Doris and/or StarRocks cluster")
    config.addinivalue_line("markers", "starrocks_e2e: live StarRocks cluster")
    config.addinivalue_line("markers", "doris_e2e: live Doris cluster")


def _relay(client: socket.socket, remote_host: str, remote_port: int) -> None:
    upstream = socket.create_connection((PROXY_HOST, PROXY_PORT), timeout=10)
    try:
        req = (
            f"CONNECT {remote_host}:{remote_port} HTTP/1.1\r\n"
            f"Host: {remote_host}:{remote_port}\r\n\r\n"
        )
        upstream.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = upstream.recv(4096)
            if not chunk:
                break
            buf += chunk
        if b" 200 " not in buf.split(b"\r\n", 1)[0]:
            raise OSError(f"CONNECT failed: {buf[:200]!r}")
        leftover = buf.split(b"\r\n\r\n", 1)[1]
        if leftover:
            client.sendall(leftover)

        sockets = [client, upstream]
        while True:
            readable, _, _ = __import__("select").select(sockets, [], [], 60)
            if not readable:
                break
            for src in readable:
                data = src.recv(65536)
                if not data:
                    return
                dst = upstream if src is client else client
                dst.sendall(data)
    finally:
        try:
            upstream.close()
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass


def start_tcp_relay(remote_host: str, remote_port: int) -> int:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    local_port = server.getsockname()[1]

    def _accept_loop():
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            threading.Thread(
                target=_relay, args=(client, remote_host, remote_port), daemon=True
            ).start()

    threading.Thread(target=_accept_loop, daemon=True).start()
    return local_port


@pytest.fixture(scope="session")
def doris_base_uri() -> str:
    uri = os.environ.get("DLDB_TEST_DORIS_URI", "").strip()
    if not uri:
        env_file = Path("/tmp/dldb_test_doris_uri.env")
        if env_file.exists():
            uri = env_file.read_text().strip()
    if not uri:
        pytest.skip("DLDB_TEST_DORIS_URI is not set")
    return uri


@pytest.fixture(scope="session")
def starrocks_base_uri() -> str:
    uri = os.environ.get("DLDB_TEST_STARROCKS_URI", "").strip()
    if uri:
        return uri
    host = os.environ.get("DLDB_TEST_STARROCKS_HOST", "10.12.105.139")
    query_port = int(os.environ.get("DLDB_TEST_STARROCKS_QUERY_PORT", "30002"))
    http_port = int(os.environ.get("DLDB_TEST_STARROCKS_HTTP_PORT", "30003"))
    user = os.environ.get("DLDB_TEST_STARROCKS_USER", "root")
    password = os.environ.get("DLDB_TEST_STARROCKS_PASSWORD", "")
    if not password:
        pytest.skip("StarRocks test password is not configured")
    local_query = start_tcp_relay(host, query_port)
    local_http = start_tcp_relay(host, http_port)
    from urllib.parse import quote

    return (
        f"starrocks://{quote(user, safe='')}:{quote(password, safe='')}"
        f"@127.0.0.1:{local_query}?http_port={local_http}"
    )
