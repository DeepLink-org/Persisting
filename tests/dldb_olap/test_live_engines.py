from __future__ import annotations

import uuid
from urllib.parse import urlparse, urlunparse

import pandas as pd
import pyarrow as pa
import pytest

import dldb
from dldb.olap.dual_write import DualWriteSession


SCHEMA = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("v", pa.int64(), nullable=True),
        pa.field("msg", pa.string(), nullable=True),
    ]
)


def _uri_with_db(base_uri: str, db_name: str) -> str:
    parsed = urlparse(base_uri)
    return urlunparse(parsed._replace(path=f"/{db_name}"))


@pytest.mark.doris_e2e
@pytest.mark.olap_e2e
def test_doris_olap_roundtrip(doris_base_uri, monkeypatch):
    monkeypatch.delenv("DLDB_STARROCKS_URI", raising=False)
    monkeypatch.delenv("DLDB_DUAL_WRITE_URI", raising=False)
    db_name = f"dldb_olap_{uuid.uuid4().hex[:10]}"
    session = dldb.connect(_uri_with_db(doris_base_uri, db_name), auto_create_db=True)
    try:
        session.create_table("items", SCHEMA, unique_keys=["id"])
        session.add("items", pd.DataFrame({"id": ["a"], "v": [1], "msg": ["hello"]}))
        out = session.filter("items", query="id = 'a'")
        assert list(out["id"]) == ["a"]
        session.upsert(
            "items",
            ["id"],
            pd.DataFrame({"id": ["a"], "v": [2]}),
            insert_missing=False,
        )
        out = session.filter("items", query="id = 'a'")
        assert int(out["v"].iloc[0]) == 2
    finally:
        try:
            session._drop_database_for_test()
        except Exception:
            pass
        session.shutdown()


@pytest.mark.starrocks_e2e
@pytest.mark.olap_e2e
def test_starrocks_olap_roundtrip(starrocks_base_uri, monkeypatch):
    monkeypatch.delenv("DLDB_DORIS_URI", raising=False)
    monkeypatch.delenv("DLDB_DUAL_WRITE_URI", raising=False)
    db_name = f"dldb_olap_{uuid.uuid4().hex[:10]}"
    session = dldb.connect(_uri_with_db(starrocks_base_uri, db_name), auto_create_db=True)
    try:
        session.create_table("items", SCHEMA, unique_keys=["id"])
        session.add("items", pd.DataFrame({"id": ["a"], "v": [1], "msg": ["hello"]}))
        out = session.filter("items", query="id = 'a'")
        assert list(out["id"]) == ["a"]
        session.upsert(
            "items",
            ["id"],
            pd.DataFrame({"id": ["a"], "v": [2]}),
            insert_missing=False,
        )
        out = session.filter("items", query="id = 'a'")
        assert int(out["v"].iloc[0]) == 2
        with pytest.raises(NotImplementedError):
            session.create_fts_index("items", "msg")
    finally:
        try:
            session._drop_database_for_test()
        except Exception:
            pass
        session.shutdown()


@pytest.mark.doris_e2e
@pytest.mark.starrocks_e2e
@pytest.mark.olap_e2e
def test_implicit_dual_write_roundtrip(doris_base_uri, starrocks_base_uri, monkeypatch):
    db_name = f"dldb_olap_{uuid.uuid4().hex[:10]}"
    primary_uri = _uri_with_db(doris_base_uri, db_name)
    secondary_uri = _uri_with_db(starrocks_base_uri, db_name)
    session = dldb.connect(primary_uri, dual_write_uri=secondary_uri, auto_create_db=True)
    sr_reader = dldb.connect(_uri_with_db(starrocks_base_uri, db_name), auto_create_db=True)
    try:
        assert isinstance(session, DualWriteSession)
        session.create_table("items", SCHEMA, unique_keys=["id"])
        session.add("items", pd.DataFrame({"id": ["a"], "v": [1], "msg": ["hello"]}))
        primary_rows = session.filter("items", query="id = 'a'")
        secondary_rows = sr_reader.filter("items", query="id = 'a'")
        assert list(primary_rows["id"]) == ["a"]
        assert list(secondary_rows["id"]) == ["a"]
        session.upsert(
            "items",
            ["id"],
            pd.DataFrame({"id": ["a"], "v": [9]}),
            insert_missing=False,
        )
        assert int(session.filter("items", query="id = 'a'")["v"].iloc[0]) == 9
        assert int(sr_reader.filter("items", query="id = 'a'")["v"].iloc[0]) == 9
    finally:
        for sess in (session, sr_reader):
            try:
                sess._drop_database_for_test()
            except Exception:
                pass
            sess.shutdown()
