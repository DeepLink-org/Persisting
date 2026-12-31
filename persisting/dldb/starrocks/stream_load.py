import time  # noqa: F401

from dldb.olap.dialects import STARROCKS_DIALECT
from dldb.olap.stream_load import (
    OlapStreamLoader,
    _normalize_json_value,
    columns_dict_to_jsonl_bytes,
    dataframe_to_jsonl_bytes,
    try_datas_to_arrow_ipc_bytes,
)


class StarRocksStreamLoader(OlapStreamLoader):
    def __init__(self, config):
        super().__init__(config, dialect=STARROCKS_DIALECT)
