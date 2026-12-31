from __future__ import annotations

import pyarrow as pa
import pytest

import dldb
from dldb.doris.session import DorisSession
from dldb.olap.dual_write import DualWriteSession
from dldb.session import LanceSession
from dldb.starrocks.session import StarRocksSession


SCHEMA = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("v", pa.int64(), nullable=True),
    ]
)


def test_connect_doris_uri_returns_doris_session():
    session = dldb.connect(
        "doris://root:@127.0.0.1:9030/test_db",
        _lazy_connect=True,
    )
    try:
        assert isinstance(session, DorisSession)
        assert not isinstance(session, DualWriteSession)
    finally:
        session.shutdown()


def test_connect_starrocks_uri_returns_starrocks_session():
    session = dldb.connect(
        "starrocks://root:@127.0.0.1:9030/test_db",
        _lazy_connect=True,
    )
    try:
        assert isinstance(session, StarRocksSession)
        assert not isinstance(session, DualWriteSession)
    finally:
        session.shutdown()


def test_connect_without_olap_env_falls_back_to_lance(tmp_path, monkeypatch):
    monkeypatch.delenv("DLDB_DORIS_URI", raising=False)
    monkeypatch.delenv("DLDB_STARROCKS_URI", raising=False)
    monkeypatch.delenv("DLDB_DUAL_WRITE_URI", raising=False)
    session = dldb.connect(str(tmp_path / "local-lance"))
    try:
        assert isinstance(session, LanceSession)
    finally:
        session.shutdown()


def test_dual_write_uri_kwarg_wraps_doris_primary(monkeypatch):
    monkeypatch.delenv("DLDB_DORIS_URI", raising=False)
    monkeypatch.delenv("DLDB_STARROCKS_URI", raising=False)
    session = dldb.connect(
        "doris://root:@127.0.0.1:9030/dual_db",
        dual_write_uri="starrocks://root:@127.0.0.1:9030/dual_db",
        _lazy_connect=True,
    )
    try:
        assert isinstance(session, DualWriteSession)
        assert isinstance(session.primary, DorisSession)
        assert isinstance(session.secondary, StarRocksSession)
        assert session.primary.olap_config.database == "dual_db"
        assert session.secondary.olap_config.database == "dual_db"
    finally:
        session.shutdown()


def test_both_engine_envs_enable_implicit_dual_write(monkeypatch):
    monkeypatch.setenv("DLDB_DORIS_URI", "doris://root:@127.0.0.1:9030?http_port=8030")
    monkeypatch.setenv(
        "DLDB_STARROCKS_URI", "starrocks://root:@127.0.0.1:9030?http_port=8030"
    )
    session = dldb.connect("s3://wt-data-platform", _lazy_connect=True)
    try:
        assert isinstance(session, DualWriteSession)
        assert isinstance(session.primary, StarRocksSession)
        assert isinstance(session.secondary, DorisSession)
        assert session.primary.olap_config.database == session.secondary.olap_config.database
    finally:
        session.shutdown()


def test_dual_write_fans_out_writes_and_reads_primary():
    calls = {"primary": [], "secondary": []}

    class _Fake:
        def __init__(self, name):
            self.name = name
            self.olap_config = type("cfg", (), {"database": "db"})()
            self.client = object()
            self.stream_loader = object()
            self.schema_table = object()
            self.db_conn = object()
            self.tables = {}
            self.raw_db_name = "db"
            self.last_calls = []
            self.last_call = None

        def add(self, table_name, datas, partition=None):
            calls[self.name].append(("add", table_name, partition))

        def filter(self, table_name, **kwargs):
            calls[self.name].append(("filter", table_name))
            return f"{self.name}-rows"

        def shutdown(self):
            calls[self.name].append(("shutdown",))

        def _drop_database_for_test(self):
            calls[self.name].append(("dropdb",))

    session = DualWriteSession(_Fake("primary"), _Fake("secondary"))
    session.add("t", None)
    assert session.filter("t") == "primary-rows"
    assert calls["primary"] == [("add", "t", None), ("filter", "t")]
    assert calls["secondary"] == [("add", "t", None)]


def test_dual_write_secondary_failure_raises():
    class _Primary:
        olap_config = type("cfg", (), {"database": "db"})()
        client = stream_loader = schema_table = db_conn = object()
        tables = {}
        raw_db_name = "db"
        last_calls = []
        last_call = None

        def create_table(self, *args, **kwargs):
            return "ok"

        def shutdown(self):
            return None

    class _Secondary(_Primary):
        def create_table(self, *args, **kwargs):
            raise RuntimeError("secondary down")

    session = DualWriteSession(_Primary(), _Secondary())
    with pytest.raises(RuntimeError, match="secondary down"):
        session.create_table("t", SCHEMA)
