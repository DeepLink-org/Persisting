from dldb.olap.dialects import DORIS_DIALECT
from dldb.olap.session import OlapSession


class DorisSession(OlapSession):
    def __init__(self, doris_config, **kwargs):
        super().__init__(doris_config=doris_config, dialect=DORIS_DIALECT, **kwargs)
