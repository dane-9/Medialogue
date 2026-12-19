"""Deciding what has to change in Kodi. No Kodi calls in here.

``library`` is what Medialogue sent, with the folders of hidden titles apart. ``kodi`` is what Kodi has now:
    movies:   [{id, title, tmdb, files: [path, ...]}]   every version's file
    shows:    [{id, title, tmdb, path}]
    episodes: [{id, show, season, episode, file}]
``roots`` maps a media folder's id to where Kodi finds it. ``retired`` lists
addresses a folder used to have: nothing there is wanted any more.
"""

import unicodedata

from .paths import child_of, normalize

#: More than this at once is more likely a mistake than a tidy-up, so it waits
#: for a yes on this Kodi.
MOVIES_AT_ONCE = 10
EPISODES_AT_ONCE = 50
SHARE_AT_ONCE = 0.1


class Plan:
    def __init__(self):
        #: [{kind: movie|episode|show, id, title, key}]; a movie with ``rescan`` has copies that stay.
        self.removals = []
        #: Removals that wait for confirmation, same form.
        self.waiting = []
        #: {(root, folder): title} folders Kodi has to scan.
        self.scans = {}
        #: {(root, folder): files Kodi lacks}, to notice an attempt that changed nothing.
        self.missing = {}
        #: [{kind: movie|show, id, tmdb, title, key}] entries matched to the wrong title.
        self.fixes = []
        #: {file: edition or None} of every movie file in Kodi that Medialogue has.
        self.editions = {}

    @property
    def empty(self):
        return not (self.removals or self.scans or self.fixes)


def _nfc(text):
    return unicodedata.normalize('NFC', text)


class _Locator:
    """Which media folder, and which title's folder in it, a Kodi path belongs to."""

    def __init__(self, library, roots, retired):
        available = {root['id'] for root in library['roots'] if root['available']}
        self.roots = {root: normalize(path) for root, path in roots.items()}
        self.usable = {root for root in self.roots if root in available}
        # The longest address first: one media folder can sit inside another.
        places = [(path, root) for root, path in self.roots.items()]
        places += [(normalize(path), None) for path in retired]
        self.places = sorted(places, key=lambda place: -len(place[0]))

    def find(self, path):
        """(root, folder); (None, folder) at a retired address; None if not ours to touch."""
        path = normalize(path)
        for place, root in self.places:
            child = child_of(place, path)
            if child is not None:
                return (root, child) if root is None or root in self.usable else None
        return None


def wanted_folders(titles, usable):
    folders = {}
    for title in titles:
        for folder in title['folders']:
            if folder['root'] in usable:
                folders[(folder['root'], _nfc(folder['name']))] = (title, folder)
    return folders


def make_plan(library, kodi, roots, retired=(), keep=(), approved=()):
    plan = Plan()
    # Titles hidden in Medialogue: going is the point, so nothing is asked.
    hidden = {(folder['root'], _nfc(folder['name'])) for folder in library.get('hidden', ())}
    where = _Locator(library, roots, retired)
    keep, approved = set(keep), set(approved)
    _plan_movies(plan, library, kodi, where, keep, approved, hidden)
    _plan_shows(plan, library, kodi, where, keep, approved, hidden)
    return plan


def _plan_movies(plan, library, kodi, where, keep, approved, hidden):
    wanted = wanted_folders(library['movies'], where.usable)
    wanted_ids = {title['tmdb_id'] for title, _ in wanted.values() if title['tmdb_id']}
    present = set()
    gone = []
    managed = 0
    for movie in kodi['movies']:
        places = [where.find(path) for path in movie['files']]
        good = [place for place in places if place in wanted]
        present.update(good)
        for path, place in zip(movie['files'], places):
            if place in wanted:
                plan.editions[path] = wanted[place][1].get('edition')
        if not places or None in places:
            # A version somewhere Medialogue does not manage: not ours to remove.
            continue
        managed += 1
        bad = [place for place in places if place not in wanted]
        if not bad:
            expected = {wanted[place][0]['tmdb_id'] for place in good}
            tmdb = expected.pop() if len(expected) == 1 else None
            if tmdb and movie['tmdb'] and movie['tmdb'] != tmdb:
                plan.fixes.append({'kind': 'movie', 'id': movie['id'], 'tmdb': tmdb,
                                   'title': wanted[good[0]][0]['title'], 'key': '/'.join(good[0])})
            continue
        key = next(normalize(path) for path, place in zip(movie['files'], places) if place not in wanted)
        on_purpose = all(place in hidden for place in bad)
        if key in keep and not on_purpose:
            continue
        # Kodi files every copy of a movie under one entry and only removes the
        # whole entry, so the copies that stay are scanned again afterwards.
        present.difference_update(good)
        gone.append(({'kind': 'movie', 'id': movie['id'], 'title': movie['title'], 'key': key, 'rescan': bool(good)},
                     on_purpose or bool(good) or movie['tmdb'] in wanted_ids))
    _queue(plan, gone, managed, MOVIES_AT_ONCE, approved)
    waiting = {item['id'] for item in plan.waiting if item['kind'] == 'movie'}
    if waiting:
        for movie in kodi['movies']:
            if movie['id'] in waiting:
                present.update(place for place in map(where.find, movie['files']) if place in wanted)
    for place, (title, _) in wanted.items():
        if place not in present:
            plan.scans[place] = title['title']
            plan.missing[place] = ['movie']


def _plan_shows(plan, library, kodi, where, keep, approved, hidden):
    wanted = wanted_folders(library['shows'], where.usable)
    wanted_ids = {title['tmdb_id'] for title, _ in wanted.values() if title['tmdb_id']}
    files = {
        (place, _nfc(entry['path']))
        for place, (_, folder) in wanted.items() for entry in folder['files']
    }
    shows = {show['id']: show for show in kodi['shows']}
    roots = {**where.roots}
    present = set()
    gone = []
    managed = 0
    # Per Kodi show: episodes that stay, episodes going, and what Medialogue calls it.
    staying, leaving, votes = {}, {}, {}
    for episode in kodi['episodes']:
        show = episode['show']
        place = where.find(episode['file'])
        if place is None:
            staying[show] = staying.get(show, 0) + 1
            continue
        managed += 1
        path = normalize(episode['file'])
        if place in wanted:
            relative = path[len(roots[place[0]]) + len(place[1]) + 2:]
            if (place, relative) in files:
                present.add((place, relative))
                staying[show] = staying.get(show, 0) + 1
                title = wanted[place][0]
                if title['tmdb_id']:
                    counts = votes.setdefault(show, {})
                    entry = counts.setdefault(title['tmdb_id'], [0, title['title'], place])
                    entry[0] += 1
                continue
        if path in keep and place not in hidden:
            staying[show] = staying.get(show, 0) + 1
            continue
        known = shows.get(show, {})
        name = '{} {}x{:02d}'.format(known.get('title', ''), episode['season'], episode['episode']).strip()
        leaving.setdefault(show, []).append(path)
        gone.append(({'kind': 'episode', 'id': episode['id'], 'title': name, 'key': path},
                     place in hidden or known.get('tmdb') in wanted_ids))
    _queue(plan, gone, managed, EPISODES_AT_ONCE, approved)

    waiting = {item['key'] for item in plan.waiting}
    for show in kodi['shows']:
        if staying.get(show['id']) or any(path in waiting for path in leaving.get(show['id'], ())):
            continue
        path = normalize(show['path'])
        place = where.find(path) if path else None
        if place is None or place in wanted or (path in keep and place not in hidden):
            continue
        plan.removals.append({'kind': 'show', 'id': show['id'], 'title': show['title'], 'key': path})

    for show, counts in votes.items():
        tmdb, (_, title, place) = max(counts.items(), key=lambda item: item[1][0])
        current = shows.get(show, {}).get('tmdb')
        if current and current != tmdb:
            plan.fixes.append({'kind': 'show', 'id': show, 'tmdb': tmdb, 'title': title, 'key': '/'.join(place)})

    for place, (title, folder) in wanted.items():
        # Only files Medialogue knows the episode of: nothing says Kodi can place the rest.
        missing = sorted(
            entry['path'] for entry in folder['files']
            if entry['episodes'] and (place, _nfc(entry['path'])) not in present
        )
        if missing:
            plan.scans[place] = title['title']
            plan.missing[place] = missing


def _queue(plan, gone, managed, at_once, approved):
    """Sort removals into those to do now and, if there are suspiciously many, those to ask about."""
    # A title that stays but whose files moved (an upgrade) is not a loss.
    losses = [item for item, replaced in gone if not replaced and item['key'] not in approved]
    ask = len(losses) > max(at_once, managed * SHARE_AT_ONCE) or (len(losses) > 1 and len(gone) == managed)
    held = {item['key'] for item in losses} if ask else set()
    for item, _ in gone:
        (plan.waiting if item['key'] in held else plan.removals).append(item)
