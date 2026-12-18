"""One set of trusted certificates for every outgoing connection.

httpx reads the whole certificate bundle for each client it creates, which
holds up every other request for up to half a second. Clients are made per
search, per tracker and per metadata read, so they share one instead.
"""

import ssl
from functools import lru_cache

import httpx


@lru_cache(maxsize=1)
def shared_ssl_context() -> ssl.SSLContext:
    return httpx.create_ssl_context()
