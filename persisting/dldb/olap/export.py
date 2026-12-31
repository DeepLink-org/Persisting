from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

import pyarrow.parquet as pq

from dldb.olap.catalog import OlapSchemaRecord
from dldb.olap.client import OlapClient, quote_ident
from dldb.olap.dialect import build_where_clause, transpile_predicate
from dldb.olap.dialects import dialect_of
from dldb.olap.reader import (
    _projected_schema,
    _run_select_arrow,
    _topn_hint,
)


def execute_export_parquet(
    *,
    client: OlapClient,
    rec: OlapSchemaRecord,
    output_path: str,
    query: str = "1 = 1",
    columns: Optional[Sequence[str]] = None,
    partitions: Optional[Sequence[Any]] = None,
    partition_cond: Optional[str] = None,
    order_by: Optional[str] = None,
    ascending: bool = True,
    checkout_latest: bool = False,
    max_rows_per_file: int = 100_000,
    compression: str = "zstd",
    s3_properties: Optional[Dict[str, str]] = None,
) -> Union[List[str], List[dict]]:
    target_schema = _projected_schema(rec.schema, columns)
    select_cols_sql = ", ".join(quote_ident(f.name) for f in target_schema)

    hash_buckets = (
        [int(p) for p in partitions]
        if (partitions is not None and rec.has_dldb_bucket)
        else None
    )
    val_col = (
        rec.partition_column
        if (partitions is not None and not rec.has_dldb_bucket and rec.partition_column)
        else None
    )
    val_parts = list(partitions) if val_col else None

    where_sql = build_where_clause(
        query,
        hash_buckets=hash_buckets,
        value_partition_col=val_col,
        value_partitions=val_parts,
        partition_cond=partition_cond,
    )

    order_clause = ""
    if order_by:
        order_expr = transpile_predicate(order_by)
        direction = "ASC" if ascending else "DESC"
        order_clause = f" ORDER BY {order_expr} {direction}"

    hint = _topn_hint(client, checkout_latest=checkout_latest)
    dialect = dialect_of(client)

    # Mode 1: engine-native server-side export to object storage
    if output_path.startswith(("s3://", "s3a://", "oss://", "cos://", "hdfs://")):
        props = dict(s3_properties or {})
        escaped_out = output_path.replace('"', '\\"')
        if dialect.export_style == "files":
            props.setdefault("format", "parquet")
            prop_items = [
                f'"{k}" = "{str(v).replace(chr(34), chr(92) + chr(34))}"'
                for k, v in props.items()
            ]
            outfile_sql = (
                f'INSERT INTO FILES("path" = "{escaped_out}", {", ".join(prop_items)}) '
                f"SELECT {hint}{select_cols_sql} "
                f"FROM {quote_ident(rec.table_name)} "
                f"WHERE {where_sql}{order_clause}"
            )
            return client.query_dicts(outfile_sql)
        prop_items = [
            f'"{k}" = "{str(v).replace(chr(34), chr(92) + chr(34))}"'
            for k, v in props.items()
        ]
        props_clause = f"\nPROPERTIES ({', '.join(prop_items)})" if prop_items else ""
        outfile_sql = (
            f"SELECT {hint}{select_cols_sql} "
            f"FROM {quote_ident(rec.table_name)} "
            f"WHERE {where_sql}{order_clause}\n"
            f'INTO OUTFILE "{escaped_out}"\n'
            f"FORMAT AS PARQUET{props_clause}"
        )
        return client.query_dicts(outfile_sql)

    # Mode 2: Local / mounted filesystem export via Arrow Flight SQL zero-copy chunks
    sql = (
        f"SELECT {hint}{select_cols_sql} "
        f"FROM {quote_ident(rec.table_name)} "
        f"WHERE {where_sql}{order_clause}"
    )
    arrow_tbl = _run_select_arrow(client, sql, target_schema)

    dest = Path(output_path)
    if dest.suffix.lower() == ".parquet":
        dest.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(arrow_tbl, dest, compression=compression)
        return [str(dest)]

    dest.mkdir(parents=True, exist_ok=True)
    chunk_rows = max(1, int(max_rows_per_file))
    written: List[str] = []
    if arrow_tbl.num_rows == 0:
        out_file = dest / "part-00000.parquet"
        pq.write_table(arrow_tbl, out_file, compression=compression)
        return [str(out_file)]

    for file_idx, start in enumerate(range(0, arrow_tbl.num_rows, chunk_rows)):
        part_tbl = arrow_tbl.slice(start, chunk_rows)
        out_file = dest / f"part-{file_idx:05d}.parquet"
        pq.write_table(part_tbl, out_file, compression=compression)
        written.append(str(out_file))
    return written
