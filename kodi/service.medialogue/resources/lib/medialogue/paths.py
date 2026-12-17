"""Comparing the many ways Kodi writes the same file path.

Kodi keeps the address exactly as the server listed it, so one server writes
``Lilo%20&%20Stitch`` and another ``Lilo%20%26%20Stitch``. Paths are compared
decoded, and only ever handed back to Kodi the way Kodi wrote them.
"""

import unicodedata
from urllib.parse import unquote

#: Protocols whose addresses Kodi keeps percent-encoded.
ENCODED = ('dav', 'davs', 'http', 'https')


def normalize(path):
    """The path decoded, without credentials or a closing slash."""
    path = (path or '').split('|', 1)[0]
    if path.startswith('stack://'):
        path = path[len('stack://'):].split(' , ', 1)[0]
    scheme, separator, rest = path.partition('://')
    if separator and scheme == 'bluray':
        # The disc's own address is the encoded host part.
        return normalize(unquote(rest.split('/', 1)[0]))
    if separator:
        host, slash, tail = rest.partition('/')
        host = host.rsplit('@', 1)[-1].lower()
        if scheme.lower() in ENCODED:
            tail = unquote(tail)
        path = '{}://{}{}{}'.format(scheme.lower(), host, slash, tail)
    else:
        path = path.replace('\\', '/')
    return unicodedata.normalize('NFC', path).rstrip('/')


def child_of(root, path):
    """The folder of ``root`` that holds ``path``; both normalized. None if outside."""
    if not path.startswith(root + '/'):
        return None
    return path[len(root) + 1:].split('/', 1)[0] or None


def name_of(path):
    return normalize(path).rsplit('/', 1)[-1]


def server_of(path):
    """``dav://192.168.0.5:16000`` of an address, or '' for a local path."""
    scheme, separator, rest = normalize(path).partition('://')
    return '{}://{}'.format(scheme, rest.split('/', 1)[0]) if separator else ''
