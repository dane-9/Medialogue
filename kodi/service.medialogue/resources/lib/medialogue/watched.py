"""Keeping what you have watched when a file is replaced.

Kodi ties the play count and resume point to the file, so an upgraded release
comes in as unwatched. This remembers them per title and edition, and gives
them back to the new file.
"""

STATE = ('playcount', 'lastplayed', 'position', 'total')


def movie_key(movie, edition=None):
    """Each edition has its own state: seeing one cut is not seeing the other."""
    if not movie['tmdb']:
        return None
    edition = (edition or '').strip().casefold()
    # Medialogue treats a movie without an edition as the theatrical cut.
    return 'm:{}'.format(movie['tmdb']) + (':' + edition if edition not in ('', 'theatrical cut') else '')


def episode_key(show, episode):
    tmdb = (show or {}).get('tmdb')
    return 'e:{}:{}:{}'.format(tmdb, episode['season'], episode['episode']) if tmdb else None


def entries(kodi, editions):
    """(key, kind, item) of everything in Kodi that can be recognised again, one per file."""
    for movie in kodi['movies']:
        versions = {movie['file']: movie, **movie.get('versions', {})}
        for file, state in versions.items():
            key = movie_key(movie, editions.get(file))
            if key:
                yield key, 'movie', dict({name: state[name] for name in STATE}, id=movie['id'], file=file,
                                         default=file == movie['file'])
    shows = {show['id']: show for show in kodi['shows']}
    for episode in kodi['episodes']:
        key = episode_key(shows.get(episode['show']), episode)
        if key:
            yield key, 'episode', dict(episode, default=True)


def _watched(item):
    return bool(item['playcount'] or item['position'])


def update(memory, kodi, skip=(), editions=None):
    """Bring ``memory`` up to date, and return [(kind, id, state, file)] to give back.

    A file that was watched and now is not, was marked unwatched by hand. A
    *different* file that is not watched yet gets what the old one had; ``file``
    is None when it is the one Kodi plays by default. ``editions`` is
    {file: edition} of the movies, and ``skip`` holds (kind, id) whose match is
    not settled, so their key is wrong.
    """
    groups = {}
    for key, kind, item in entries(kodi, editions or {}):
        if (kind, item['id']) not in skip and (kind != 'episode' or ('show', item['show']) not in skip):
            groups.setdefault(key, []).append((kind, item))
    files = {item['file']: key for key, group in groups.items() for _, item in group}
    for key in [key for key, entry in memory.items() if files.get(entry['file'], key) != key]:
        # That file turned out to be another title.
        del memory[key]

    restore = []
    for key, group in groups.items():
        before = memory.get(key)

        def seen(item):
            return before and item['id'] == before['id'] and item['file'] in (before['file'], *before.get('files', ()))

        watched = [item for _, item in group if _watched(item)]
        if not watched and any(seen(item) for _, item in group):
            del memory[key]
            continue
        if watched:
            best = max(watched, key=lambda item: (item['playcount'], item['position']))
            memory[key] = dict({name: best[name] for name in STATE}, id=best['id'], file=best['file'],
                               files=sorted(item['file'] for _, item in group))
        if before:
            state = {name: memory[key][name] for name in STATE}
            restore.extend((kind, item['id'], state, None if item['default'] else item['file'])
                           for kind, item in group if not _watched(item) and not seen(item))
    return restore
