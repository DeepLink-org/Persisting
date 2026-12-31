from functools import partial

from dldb.olap.dialect import build_where_clause, transpile_predicate_for

transpile_predicate_to_starrocks = partial(transpile_predicate_for, sqlglot_name="starrocks")


def build_starrocks_where_clause(*args, **kwargs):
    kwargs.setdefault("sqlglot_name", "starrocks")
    return build_where_clause(*args, **kwargs)
