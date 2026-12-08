from __future__ import annotations

import pytest

import dldb
from dldb.session import LanceSession


def test_parse_explicit_doris_uri():
    from dldb.doris.config import DorisConnectionConfig

    cfg = DorisConnectionConfig.from_uri(
        "doris://admin:s3cr%23t@10.0.0.5:9030/wt_prod?http_port=8030&flight_port=8070&be_flight_port=8050"
    )
    assert cfg.host == "10.0.0.5"
    assert cfg.query_port == 9030
    assert cfg.http_port == 8030
    assert cfg.flight_port == 8070
    assert cfg.be_flight_port == 8050
    assert cfg.user == "admin"
    assert cfg.password == "s3cr#t"
    assert cfg.database == "wt_prod"


def test_parse_doris_uri_defaults_and_db_derivation():
    from dldb.doris.config import DorisConnectionConfig

    # Base URI without database path derives deterministic database from legacy URI
    cfg_gpfs = DorisConnectionConfig.from_env_override(
        env_doris_uri="doris://root:@172.31.41.13:9030?http_port=8030&flight_port=8070",
        legacy_db_uri="/mnt/gpfs/wt-platform/landing",
    )
    cfg_s3 = DorisConnectionConfig.from_env_override(
        env_doris_uri="doris://root:@172.31.41.13:9030?http_port=8030&flight_port=8070",
        legacy_db_uri="s3://wt-data-platform/serving",
    )
    assert cfg_gpfs.database.startswith("dldb_landing_")
    assert cfg_s3.database.startswith("dldb_serving_")
    assert cfg_gpfs.database != cfg_s3.database

    # Calling again with exact same legacy_db_uri resolves to the exact same Doris database
    cfg_gpfs_2 = DorisConnectionConfig.from_env_override(
        env_doris_uri="doris://root:@172.31.41.13:9030?http_port=8030&flight_port=8070",
        legacy_db_uri="/mnt/gpfs/wt-platform/landing",
    )
    assert cfg_gpfs.database == cfg_gpfs_2.database


def test_parse_doris_uri_fixed_database_when_env_specifies_db():
    from dldb.doris.config import DorisConnectionConfig

    # If DLDB_DORIS_URI explicitly pins a database path (e.g. /wt_prod) and pin_db=true, use it directly
    cfg = DorisConnectionConfig.from_env_override(
        env_doris_uri="doris://root:@172.31.41.13:9030/wt_prod?pin_db=true",
        legacy_db_uri="s3://wt-data-platform",
    )
    assert cfg.database == "wt_prod"


def test_connect_without_doris_falls_back_to_lance_session(tmp_path, monkeypatch):
    monkeypatch.delenv("DLDB_DORIS_URI", raising=False)
    session = dldb.connect(str(tmp_path / "local-lance"))
    try:
        assert isinstance(session, LanceSession)
    finally:
        session.shutdown()


def test_connect_doris_session_offline_instrumentation(monkeypatch):
    from dldb.doris.session import DorisSession

    # Offline mock client so unit test runs without network
    session = dldb.connect(
        "doris://root:@127.0.0.1:9030/test_db",
        model="metrics",
        _lazy_connect=True,
    )
    assert isinstance(session, DorisSession)
    summary = session.shutdown()
    assert isinstance(summary, dict)
    assert summary["model"] == "metrics"
    assert summary["total_calls"] == 0


def test_connect_env_override_routes_legacy_s3_and_gpfs_to_doris(monkeypatch):
    from dldb.doris.session import DorisSession

    monkeypatch.setenv("DLDB_DORIS_URI", "doris://root:@127.0.0.1:9030?http_port=8030")
    session = dldb.connect(
        "s3://wt-data-platform",
        storage_options={"aws_access_key_id": "ak", "aws_secret_access_key": "sk"},
        model="debug",
        heartbeat_interval_s=0,
        _lazy_connect=True,
    )
    try:
        assert isinstance(session, DorisSession)
        assert session.doris_config.database.startswith("dldb_wt_data_platform_")
    finally:
        session.shutdown()
