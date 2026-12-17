"""Naming each movie version in Kodi after the edition Medialogue has for it.

Kodi has no official call for this, and only reads an edition from file names
written its own way. So this is the one place that writes to Kodi's database
itself: the version a file is labelled with, in one transaction, the same way
Kodi's "Manage versions" does it. Anything unexpected in there changes nothing.
"""

import glob
import os
import re
import sqlite3

import xbmcvfs

from .paths import normalize

STANDARD = 40400
#: Kodi's own names are translated, so those it shares with Medialogue go by number.
BUILT_IN = {'theatrical cut': 40406, "director's cut": 40407, 'super duper cut': 40412}
#: In Kodi: a version (not an extra), made by the user. Kodi hides versions it
#: made up itself from the list library.py reads.
VERSION, USER = 1, 2


class EditionError(Exception):
    pass


def database_path(folder=None):
    """The video database of this Kodi: the newest, as older ones stay behind after an update."""
    folder = folder or xbmcvfs.translatePath('special://database/')
    found = []
    for path in glob.glob(os.path.join(glob.escape(folder), 'MyVideos*.db')):
        number = re.match(r'MyVideos(\d+)\.db$', os.path.basename(path))
        if number:
            found.append((int(number[1]), path))
    if not found:
        raise EditionError('Kodi has no video database on this device')
    return max(found)[1]


def _type_id(db, edition):
    number = BUILT_IN.get(edition.casefold())
    if number and db.execute('SELECT 1 FROM videoversiontype WHERE id = ? AND itemType = ?', (number, VERSION)).fetchone():
        return number
    row = db.execute('SELECT id, owner FROM videoversiontype WHERE name = ? COLLATE NOCASE AND itemType = ? ORDER BY owner, id',
                     (edition, VERSION)).fetchone()
    if row is None:
        return db.execute('INSERT INTO videoversiontype (id, name, owner, itemType) VALUES (NULL, ?, ?, ?)',
                          (edition, USER, VERSION)).lastrowid
    if row[1] not in (0, USER):
        db.execute('UPDATE videoversiontype SET owner = ? WHERE id = ?', (USER, row[0]))
    return row[0]


def apply(editions, before, path=None):
    """Label files with their edition. Returns [(file, edition)] of what changed.

    ``editions`` is {file: edition or None}, and ``before`` the same from the
    last sync: only files that had an edition then go back to standard, so a
    version named by hand in Kodi stays.
    """
    wanted = {normalize(file): edition for file, edition in editions.items()}
    named = {normalize(file) for file, edition in before.items() if edition}
    due = {file: edition for file, edition in wanted.items() if edition or file in named}
    if not due:
        return []
    changed = []
    db = None
    try:
        db = sqlite3.connect(path or database_path(), timeout=20, isolation_level=None)
        db.execute('BEGIN IMMEDIATE')
        rows = db.execute(
            'SELECT version.idFile, version.idType, path.strPath, files.strFilename FROM videoversion AS version'
            ' JOIN files ON files.idFile = version.idFile JOIN path ON path.idPath = files.idPath'
            " WHERE version.media_type = 'movie' AND version.itemType = ?", (VERSION,),
        ).fetchall()
        found = set()
        for file_id, current, folder, name in rows:
            file = normalize(name if '://' in name else folder + name)
            if file not in due:
                continue
            found.add(file)
            edition = due[file]
            number = _type_id(db, edition) if edition else STANDARD
            if number != current:
                db.execute('UPDATE videoversion SET idType = ? WHERE idFile = ?', (number, file_id))
                changed.append((file, edition))
        if not found:
            raise EditionError("the movies are not in this device's own database")
        db.execute('COMMIT')
    except sqlite3.Error as error:
        raise EditionError(str(error))
    finally:
        # Closing without a commit undoes what was not finished.
        if db is not None:
            db.close()
    return changed
