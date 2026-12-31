"""Resolve implicit dual-write targets from URIs, env, and kwargs."""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Any, Optional, Tuple
from urllib.parse import urlparse, urlunparse

from dldb.doris.config import DorisConnectionConfig, is_doris_uri
from dldb.starrocks.config import StarRocksConnectionConfig, is_starrocks_uri


def _opt_get(mapping: Optional[dict], key: str) -> str:
    if not mapping:
        return ""
    val = mapping.get(key)
    return str(val).strip() if val else ""


def resolve_dual_write_uri(
    *,
    db_name: str,
    kwargs: dict,
    storage_options: Optional[dict],
) -> str:
    explicit = (
        str(kwargs.pop("dual_write_uri", "") or "").strip()
        or _opt_get(storage_options, "dual_write_uri")
        or os.environ.get("DLDB_DUAL_WRITE_URI", "").strip()
    )
    if explicit:
        return explicit

    env_doris = os.environ.get("DLDB_DORIS_URI", "").strip()
    env_starrocks = os.environ.get("DLDB_STARROCKS_URI", "").strip()
    if not (env_doris and env_starrocks):
        return ""

    if is_starrocks_uri(db_name):
        return env_doris
    if is_doris_uri(db_name):
        return env_starrocks
    # Legacy path routing currently prefers StarRocks when both envs are set.
    return env_doris


def pin_database(uri: str, database: str) -> str:
    parsed = urlparse(uri)
    return urlunparse(parsed._replace(path=f"/{database}"))


def build_secondary_config(uri: str, *, database: str):
    pinned = pin_database(uri, database) if database else uri
    if is_starrocks_uri(pinned) or is_starrocks_uri(uri):
        cfg = StarRocksConnectionConfig.from_uri(pinned if is_starrocks_uri(pinned) else uri)
        return replace(cfg, database=database) if database else cfg
    if is_doris_uri(pinned) or is_doris_uri(uri):
        cfg = DorisConnectionConfig.from_uri(pinned if is_doris_uri(pinned) else uri)
        return replace(cfg, database=database) if database else cfg
    raise ValueError(f"dual_write_uri must be doris:// or starrocks://, got {uri!r}")


def secondary_session(cfg, *, raw_db_name: str, auto_create_db: bool, lazy: bool, kwargs: dict):
    if isinstance(cfg, StarRocksConnectionConfig):
        from dldb.starrocks.session import StarRocksSession

        return StarRocksSession(
            starrocks_config=cfg,
            raw_db_name=raw_db_name,
            auto_create_db=auto_create_db,
            _lazy_connect=lazy,
            **kwargs,
        )
    from dldb.doris.session import DorisSession

    return DorisSession(
        doris_config=cfg,
        raw_db_name=raw_db_name,
        auto_create_db=auto_create_db,
        _lazy_connect=lazy,
        **kwargs,
    )
