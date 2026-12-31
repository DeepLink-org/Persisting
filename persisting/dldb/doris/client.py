from dldb.olap.client import OlapClient, quote_ident
from dldb.olap.dialects import DORIS_DIALECT


class DorisClient(OlapClient):
    def __init__(self, config, **kwargs):
        super().__init__(config, dialect=DORIS_DIALECT, **kwargs)
