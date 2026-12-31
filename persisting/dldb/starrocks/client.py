from dldb.olap.client import OlapClient, quote_ident
from dldb.olap.dialects import STARROCKS_DIALECT


class StarRocksClient(OlapClient):
    def __init__(self, config, **kwargs):
        super().__init__(config, dialect=STARROCKS_DIALECT, **kwargs)
