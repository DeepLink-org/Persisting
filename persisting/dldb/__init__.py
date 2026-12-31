import os
from typing import TYPE_CHECKING, Union

from dldb.session import HEARTBEAT_INTERVAL_UNSET

if TYPE_CHECKING:
    from dldb.doris.session import DorisSession
    from dldb.starrocks.session import StarRocksSession
    from dldb.session import LanceSession


def connect(
    db_name,
    use_memory_queue: bool = False,
    flush_every: int = 1000,
    storage_options: dict = None,
    model=None,
    heartbeat_interval_s=HEARTBEAT_INTERVAL_UNSET,
    **kwargs,
) -> Union["LanceSession", "DorisSession", "StarRocksSession"]:
    import atexit

    from dldb.doris.config import DorisConnectionConfig, is_doris_uri
    from dldb.starrocks.config import StarRocksConnectionConfig, is_starrocks_uri
    from dldb.instrumentation import instrument_session

    assert not use_memory_queue, "memory queue not supported, will support later"

    if model is not None and model != "" and model not in {"metrics", "debug"}:
        raise ValueError(f"Invalid model={model!r}. Allowed: None, '', 'metrics', 'debug'")

    if heartbeat_interval_s is not HEARTBEAT_INTERVAL_UNSET:
        kwargs["heartbeat_interval_s"] = heartbeat_interval_s

    if not isinstance(db_name, str):
        raise TypeError("db_name must be a string")
    if not db_name:
        raise ValueError("db_name cannot be empty")

    env_starrocks_uri = os.environ.get("DLDB_STARROCKS_URI", "").strip()
    env_doris_uri = os.environ.get("DLDB_DORIS_URI", "").strip()
    if is_starrocks_uri(db_name) or (env_starrocks_uri and not is_doris_uri(db_name)):
        from dldb.starrocks.session import StarRocksSession

        starrocks_cfg = (
            StarRocksConnectionConfig.from_uri(db_name)
            if is_starrocks_uri(db_name)
            else StarRocksConnectionConfig.from_env_override(env_starrocks_uri, db_name)
        )
        session = StarRocksSession(
            starrocks_config=starrocks_cfg,
            raw_db_name=db_name,
            use_memory_queue=use_memory_queue,
            flush_every=flush_every,
            storage_options=storage_options,
            model=model,
            **kwargs,
        )
        instrument_session(session)
        atexit.register(session.shutdown)
        return session

    if is_doris_uri(db_name) or env_doris_uri:
        from dldb.doris.session import DorisSession

        doris_cfg = (
            DorisConnectionConfig.from_uri(db_name)
            if is_doris_uri(db_name)
            else DorisConnectionConfig.from_env_override(env_doris_uri, db_name)
        )
        session = DorisSession(
            doris_config=doris_cfg,
            raw_db_name=db_name,
            use_memory_queue=use_memory_queue,
            flush_every=flush_every,
            storage_options=storage_options,
            model=model,
            **kwargs,
        )
        instrument_session(session)
        atexit.register(session.shutdown)
        return session

    from dldb.session import LanceSession

    session = LanceSession(
        db_name=db_name,
        use_memory_queue=use_memory_queue,
        flush_every=flush_every,
        storage_options=storage_options,
        model=model,
        **kwargs,
    )
    instrument_session(session)
    atexit.register(session.shutdown)
    return session
