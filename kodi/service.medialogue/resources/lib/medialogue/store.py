"""The add-on's files in Kodi's profile.

Setup writes ``config`` and ``decisions``; the service writes ``state``. Each
file has one writer, so the two never overwrite each other.
"""

import json
import os

import xbmcvfs

ADDON_ID = 'service.medialogue'
FOLDER = xbmcvfs.translatePath('special://profile/addon_data/{}/'.format(ADDON_ID))

DEFAULTS = {
    # roots: {media folder id: {name, kind, path}}; retired: addresses folders used to have
    'config': {'url': '', 'token': '', 'roots': {}, 'retired': []},
    # keep: never remove; approved: remove without asking again
    'decisions': {'keep': [], 'approved': []},
    'state': {'watched': {}, 'editions': {}, 'attempts': {}, 'waiting': [], 'not_added': [], 'last_sync': '', 'error': ''},
}


def load(name):
    values = json.loads(json.dumps(DEFAULTS[name]))
    try:
        with open(os.path.join(FOLDER, name + '.json'), encoding='utf-8') as handle:
            values.update(json.load(handle))
    except (OSError, ValueError):
        pass
    return values


def save(name, values):
    os.makedirs(FOLDER, exist_ok=True)
    path = os.path.join(FOLDER, name + '.json')
    with open(path + '.new', 'w', encoding='utf-8') as handle:
        json.dump(values, handle)
    os.replace(path + '.new', path)
