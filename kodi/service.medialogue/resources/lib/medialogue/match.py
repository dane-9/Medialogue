"""Finding which Kodi folder is which Medialogue media folder, by what is in it."""

import unicodedata

from .paths import normalize

#: How much of a media folder must be in a Kodi folder for them to be the same.
ENOUGH = 0.5


def wanted_names(library):
    names = {root['id']: set() for root in library['roots']}
    for kind in ('movies', 'shows'):
        for title in library[kind]:
            for folder in title['folders']:
                names[folder['root']].add(unicodedata.normalize('NFC', folder['name']))
    return names


def _parent(path):
    separator = '/' if '://' in path or '\\' not in path else '\\'
    return path.rstrip(separator).rsplit(separator, 1)[0] + separator


def library_places(kodi):
    """Folders Kodi's library already uses: {folder: titles in it}."""
    places = {}
    # A movie is a file in its own folder; a show is a folder.
    found = [_parent(path) for movie in kodi['movies'] for path in movie['files']]
    found += [show['path'] for show in kodi['shows']]
    for path in found:
        if path and not path.startswith(('bluray://', 'stack://', 'plugin://', 'videodb://')):
            folder = _parent(path)
            places[folder] = places.get(folder, 0) + 1
    return places


def best_matches(names, listings):
    """{root: (Kodi folder, share found)} given {Kodi folder: its folder names}, in order of preference."""
    matches = {}
    for root, expected in names.items():
        best = None
        for folder, found in listings.items():
            share = len(expected & found) / len(expected) if expected else 0
            if share >= ENOUGH and (best is None or share > best[1]):
                best = (folder, share)
        if best:
            matches[root] = best
    return matches


def unreachable_playlist_paths(values, roots):
    """Addresses a skin's playlists filter on that no synced folder is under."""
    places = [normalize(root) for root in roots]
    found = []
    for value in values:
        path = normalize(value)
        if '://' in path and not any((path + '/').startswith(place + '/') or (place + '/').startswith(path + '/') for place in places):
            found.append(value)
    return sorted(set(found))
