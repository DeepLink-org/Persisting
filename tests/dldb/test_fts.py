import pandas as pd
import pyarrow as pa
import pytest


@pytest.fixture
def fts_schema():
    return pa.schema(
        [
            pa.field("id", pa.int64()),
            pa.field("name", pa.string()),
            pa.field("bio", pa.string()),
            pa.field("status", pa.string()),
        ]
    )


def _users() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "id": [1, 2, 3, 4],
            "name": ["alice", "bob", "carol", "dave"],
            "bio": [
                "loves hiking and dogs",
                "enjoys cooking pasta",
                "hiking with cats",
                "reads science fiction",
            ],
            "status": ["active", "active", "inactive", "active"],
        }
    )


@pytest.fixture
def simple_users(session, fts_schema):
    session.create_table("users", fts_schema)
    session.add("users", _users())
    return "users"


def test_simple_create_fts_index_and_search(session, simple_users):
    session.create_fts_index(simple_users, "bio")
    names = {idx.name for idx in session.list_indices(simple_users)}
    assert "bio_idx" in names

    result = session.fts_search(simple_users, "hiking")
    assert isinstance(result, pd.DataFrame)
    assert set(result["name"]) == {"alice", "carol"}


def test_simple_fts_search_with_where_and_limit(session, simple_users):
    session.create_fts_index(simple_users, "bio")
    result = session.fts_search(
        simple_users,
        "hiking",
        where="status = 'active'",
        limit=1,
        columns=["id", "name", "status"],
    )
    assert len(result) == 1
    assert result.iloc[0]["name"] == "alice"
    assert result.iloc[0]["status"] == "active"
    assert {"id", "name", "status"}.issubset(set(result.columns))


def test_simple_fts_rejects_partition_kwarg(session, simple_users):
    with pytest.raises(NotImplementedError, match="partition="):
        session.create_fts_index(simple_users, "bio", partition="x")
    session.create_fts_index(simple_users, "bio")
    with pytest.raises(NotImplementedError, match="partition="):
        session.fts_search(simple_users, "hiking", partition="x")


def test_value_partition_fts_not_implemented(session, fts_schema):
    session.create_table(
        "events",
        fts_schema,
        partition_column="status",
        partition_type="VALUE",
    )
    session.add(
        "events",
        pd.DataFrame(
            {
                "id": [1],
                "name": ["alice"],
                "bio": ["loves hiking"],
                "status": ["active"],
            }
        ),
    )
    with pytest.raises(NotImplementedError, match="VALUE"):
        session.create_fts_index("events", "bio")
    with pytest.raises(NotImplementedError, match="VALUE"):
        session.fts_search("events", "hiking")


def _hash_users() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "id": [1, 2, 3, 4, 5, 6],
            "name": ["alice", "bob", "carol", "dave", "erin", "frank"],
            "bio": [
                "loves hiking and dogs",
                "enjoys cooking pasta",
                "hiking with cats",
                "reads science fiction",
                "hiking near the lake",
                "bakes bread on sunday",
            ],
            "status": ["active", "active", "inactive", "active", "active", "inactive"],
        }
    )


@pytest.fixture
def hash_users(session, fts_schema):
    session.create_table(
        "users",
        fts_schema,
        partition_column="id",
        partition_type="HASH",
        partitions=4,
    )
    session.add("users", _hash_users())
    return "users"


def test_hash_create_fts_index_and_search(session, hash_users):
    session.create_fts_index(hash_users, "bio")
    result = session.fts_search(
        hash_users,
        "hiking",
        limit=10,
        columns=["id", "name", "status"],
        max_concurrency=2,
    )
    assert set(result["name"]) == {"alice", "carol", "erin"}
    assert len(result) <= 10
    assert "_score" not in result.columns


def test_hash_fts_search_with_where_limit_and_partition(session, hash_users):
    session.create_fts_index(hash_users, "bio")
    result = session.fts_search(
        hash_users,
        "hiking",
        where="status = 'active'",
        limit=1,
        columns=["id", "name", "status"],
    )
    assert len(result) == 1
    assert result.iloc[0]["status"] == "active"

    table = session._get_table(hash_users, None)
    partitions = table.list_partitions()
    indexed = partitions[0]
    part_result = session.fts_search(
        hash_users,
        "hiking",
        partition=indexed,
        limit=10,
        columns=["id", "name"],
    )
    assert len(part_result) <= 10
    assert set(part_result["id"]).issubset({1, 3, 5})


def test_hash_fts_skips_buckets_without_index(session, hash_users):
    table = session._get_table(hash_users, None)
    partitions = sorted(table.list_partitions())
    assert len(partitions) >= 2
    session.create_fts_index(hash_users, "bio", partition=partitions[0])

    result = session.fts_search(
        hash_users,
        "hiking",
        limit=10,
        columns=["id", "name"],
        max_concurrency=4,
    )
    indexed_ids = set(
        session.filter(
            hash_users,
            "id >= 0",
            columns=["id"],
            partitions=[partitions[0]],
        )["id"]
    )
    assert set(result["id"]).issubset(indexed_ids)

    with pytest.raises(ValueError, match="no FTS index"):
        session.fts_search(
            hash_users,
            "hiking",
            partition=partitions[1],
            limit=10,
            columns=["id", "name"],
        )


def test_hash_fts_requires_columns_and_limit(session, hash_users):
    session.create_fts_index(hash_users, "bio")
    with pytest.raises(ValueError, match="columns"):
        session.fts_search(hash_users, "hiking", limit=5)
    with pytest.raises(ValueError, match="limit"):
        session.fts_search(hash_users, "hiking", columns=["id", "name"])


def test_hash_fts_concurrency_keeps_limit(session, hash_users):
    session.create_fts_index(hash_users, "bio")
    serial = session.fts_search(
        hash_users,
        "hiking",
        limit=2,
        columns=["id", "name"],
        max_concurrency=1,
    )
    parallel = session.fts_search(
        hash_users,
        "hiking",
        limit=2,
        columns=["id", "name"],
        max_concurrency=4,
    )
    assert len(serial) <= 2
    assert len(parallel) <= 2
    assert set(serial["id"]) == set(parallel["id"])


def test_create_fts_index_wait_false_still_builds(session, simple_users):
    session.create_fts_index(simple_users, "bio", wait=False)
    session.create_fts_index(simple_users, "bio", wait=True, replace=True)
    result = session.fts_search(simple_users, "pasta")
    assert set(result["name"]) == {"bob"}
