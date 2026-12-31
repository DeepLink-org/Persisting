from dldb.olap.dialects import STARROCKS_DIALECT
from dldb.olap.schema import *  # noqa: F401,F403
from dldb.olap.schema import arrow_type_to_sql as arrow_type_to_starrocks_sql
from dldb.olap import schema as _olap_schema


def compile_create_table_plan(*args, **kwargs):
    kwargs.setdefault("dialect", STARROCKS_DIALECT)
    return _olap_schema.compile_create_table_plan(*args, **kwargs)


def normalize_keys_type(keys_type=None):
    return _olap_schema.normalize_keys_type(keys_type, dialect=STARROCKS_DIALECT)
