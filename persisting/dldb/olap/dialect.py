from __future__ import annotations

from typing import Optional, Sequence

import sqlglot
from sqlglot import exp

from dldb.olap.client import quote_ident
from dldb.olap.schema import HIDDEN_BUCKET_COL


def _extract_array_elements(arr_expr: exp.Expression) -> list[exp.Expression]:
    if isinstance(arr_expr, (exp.Array, exp.Tuple)):
        return list(arr_expr.expressions)
    return [arr_expr]


def _chain_bool(op_cls: type[exp.Binary], items: list[exp.Expression]) -> exp.Expression:
    if not items:
        return exp.Boolean(this=op_cls is exp.And)
    cur = items[0]
    for nxt in items[1:]:
        cur = op_cls(this=cur, expression=nxt)
    return exp.Paren(this=cur) if len(items) > 1 else cur


def _rewrite_node(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.Anonymous):
        fn_name = (node.name or "").lower()
        args = list(node.expressions)
        if fn_name in {"array_has_any", "array_has_all"} and len(args) == 2:
            col_expr, arr_expr = args[0], args[1]
            elems = _extract_array_elements(arr_expr)
            checks = [
                exp.Anonymous(this="array_contains", expressions=[col_expr.copy(), el.copy()])
                for el in elems
            ]
            return _chain_bool(exp.Or if fn_name == "array_has_any" else exp.And, checks)
        if fn_name == "array_has" and len(args) == 2:
            return exp.Anonymous(
                this="array_contains",
                expressions=[args[0].copy(), args[1].copy()],
            )

    if isinstance(node, exp.ArrayContainsAll):
        col_expr = node.this
        elems = _extract_array_elements(node.expression)
        checks = [
            exp.Anonymous(this="array_contains", expressions=[col_expr.copy(), el.copy()])
            for el in elems
        ]
        return _chain_bool(exp.And, checks)

    if isinstance(node, exp.ArrayOverlaps):
        col_expr = node.this
        elems = _extract_array_elements(node.expression)
        checks = [
            exp.Anonymous(this="array_contains", expressions=[col_expr.copy(), el.copy()])
            for el in elems
        ]
        return _chain_bool(exp.Or, checks)

    return node


def transpile_predicate(predicate: str) -> str:
    if not isinstance(predicate, str) or not predicate.strip():
        raise ValueError("SQL predicate cannot be empty")
    parsed = sqlglot.parse_one(predicate)
    transformed = parsed.transform(_rewrite_node)
    return transformed.sql(dialect="doris", identify=True)


def transpile_predicate_for(predicate: str, sqlglot_name: str) -> str:
    if not isinstance(predicate, str) or not predicate.strip():
        raise ValueError("SQL predicate cannot be empty")
    parsed = sqlglot.parse_one(predicate)
    transformed = parsed.transform(_rewrite_node)
    return transformed.sql(dialect=sqlglot_name, identify=True)


def _sql_literal(val: object) -> str:
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    s = str(val).replace("\\", "\\\\").replace("'", "''")
    return f"'{s}'"


def build_where_clause(
    query: str,
    *,
    hash_buckets: Optional[Sequence[int]] = None,
    value_partition_col: Optional[str] = None,
    value_partitions: Optional[Sequence[object]] = None,
    partition_cond: Optional[str] = None,
    sqlglot_name: str = "doris",
) -> str:
    base_sql = transpile_predicate_for(query, sqlglot_name)
    clauses: list[str] = [f"({base_sql})"]

    if hash_buckets is not None:
        bucket_list = [int(b) for b in hash_buckets]
        if not bucket_list:
            clauses.append("1 = 0")
        elif len(bucket_list) == 1:
            clauses.append(f"{quote_ident(HIDDEN_BUCKET_COL)} = {bucket_list[0]}")
        else:
            joined = ", ".join(str(b) for b in bucket_list)
            clauses.append(f"{quote_ident(HIDDEN_BUCKET_COL)} IN ({joined})")

    if value_partition_col and value_partitions is not None:
        vals = list(value_partitions)
        if not vals:
            clauses.append("1 = 0")
        elif len(vals) == 1:
            clauses.append(f"{quote_ident(value_partition_col)} = {_sql_literal(vals[0])}")
        else:
            joined = ", ".join(_sql_literal(v) for v in vals)
            clauses.append(f"{quote_ident(value_partition_col)} IN ({joined})")

    if partition_cond:
        cond_sql = transpile_predicate_for(partition_cond, sqlglot_name)
        clauses.append(f"({cond_sql})")

    if len(clauses) == 1:
        return clauses[0]
    return " AND ".join(clauses)
