from dldb.olap.dialects import STARROCKS_DIALECT
from dldb.olap.session import OlapSession


class StarRocksSession(OlapSession):
    def __init__(self, starrocks_config, **kwargs):
        super().__init__(olap_config=starrocks_config, dialect=STARROCKS_DIALECT, **kwargs)
