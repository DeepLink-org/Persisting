from __future__ import annotations

import importlib.util
import os
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse, urlunparse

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


# Prefer DLDB_TEST_DORIS_URI. Example for the shared SelectDB VIP:
# doris://fangtianshun:fangtianshun%402026@10.12.111.133:9030/dldb_test?http_port=8030&group_commit=off_mode
DEFAULT_DORIS_TEST_BASE_URI = (
    "doris://root:@172.31.41.13:9030?http_port=8030&flight_port=8070"
)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "doris_e2e: marks tests requiring a live Doris 4.1.5 Cloud cluster",
    )


@pytest.fixture
def doris_base_uri() -> str:
    return os.environ.get("DLDB_TEST_DORIS_URI", DEFAULT_DORIS_TEST_BASE_URI)


@pytest.fixture
def doris_session(doris_base_uri):
    db_name = f"dldb_ut_{uuid.uuid4().hex[:12]}"
    parsed = urlparse(doris_base_uri)
    # Replace any existing DB path so callers can pass .../dldb_test?... safely.
    uri = urlunparse(parsed._replace(path=f"/{db_name}"))
    session = dldb.connect(uri, auto_create_db=True)
    try:
        yield session
    finally:
        try:
            session._drop_database_for_test()
        except Exception:
            pass
        session.shutdown()
