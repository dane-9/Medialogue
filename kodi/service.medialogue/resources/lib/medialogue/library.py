"""Reading and changing Kodi's video library, through its JSON-RPC API only."""

import json
import time

import xbmc
import xbmcvfs

from .paths import name_of

VERSIONS = 'videodb://movies/videoversions/'
SCRAPERS = {'movies': 'metadata.themoviedb.org.python', 'shows': 'metadata.tvshows.themoviedb.org.python'}


class KodiError(Exception):
    pass


def log(text, level=xbmc.LOGINFO):
    xbmc.log('[service.medialogue] {}'.format(text), level)


def rpc(method, **params):
    answer = json.loads(xbmc.executeJSONRPC(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})))
    if 'error' in answer:
        raise KodiError('{}: {}'.format(method, answer['error'].get('message')))
    return answer.get('result')


def _tmdb(item):
    value = str((item.get('uniqueid') or {}).get('tmdb') or '')
    return int(value) if value.isdigit() else None


def _watched(item):
    resume = item.get('resume') or {}
    return {
        'playcount': item.get('playcount') or 0, 'lastplayed': item.get('lastplayed') or '',
        'position': resume.get('position') or 0, 'total': resume.get('total') or 0,
    }


def list_folder(path):
    """The addresses of the folders in ``path``, as Kodi writes them.

    Not through JSON-RPC, which only opens places that are a source in Kodi.
    """
    separator = '/' if '://' in path or '\\' not in path else '\\'
    folders, files = xbmcvfs.listdir(path)
    if not folders and not files:
        # Kodi does not tell "empty" from "could not open it".
        raise KodiError('Kodi could not open {}, or it is empty.'.format(path))
    return [path.rstrip(separator) + separator + name + separator for name in folders]


def _version_files():
    """{movie id: {file: watched state}}: Kodi files a second copy as a version its movie list does not show."""
    files = {}
    for kind in (rpc('Files.GetDirectory', directory=VERSIONS, media='video') or {}).get('files') or []:
        listing = rpc('Files.GetDirectory', directory=kind['file'], media='video', properties=['file', 'playcount', 'lastplayed', 'resume'])
        for entry in (listing or {}).get('files') or []:
            if entry.get('id') and entry.get('file'):
                files.setdefault(entry['id'], {})[entry['file']] = _watched(entry)
    return files


def read():
    """Everything in the video library, as plan.py wants it."""
    properties = ['file', 'uniqueid', 'playcount', 'lastplayed', 'resume']
    movies = (rpc('VideoLibrary.GetMovies', properties=properties) or {}).get('movies') or []
    # Not knowing the other versions could remove a wanted one, so a failure here stops the sync.
    versions = _version_files() if movies else {}
    shows = (rpc('VideoLibrary.GetTVShows', properties=['file', 'uniqueid']) or {}).get('tvshows') or []
    episodes = (rpc('VideoLibrary.GetEpisodes', properties=[
        'file', 'tvshowid', 'season', 'episode', 'playcount', 'lastplayed', 'resume',
    ]) or {}).get('episodes') or []
    return {
        'movies': [dict(
            _watched(item), id=item['movieid'], title=item['label'], tmdb=_tmdb(item), file=item['file'],
            files=sorted({item['file'], *versions.get(item['movieid'], ())}),
            versions=versions.get(item['movieid'], {}),
        ) for item in movies],
        'shows': [{'id': item['tvshowid'], 'title': item['label'], 'tmdb': _tmdb(item), 'path': item['file']} for item in shows],
        'episodes': [dict(
            _watched(item), id=item['episodeid'], show=item['tvshowid'], season=item['season'],
            episode=item['episode'], file=item['file'],
        ) for item in episodes],
    }


def remove(kind, item_id):
    method, name = {
        'movie': ('VideoLibrary.RemoveMovie', 'movieid'),
        'episode': ('VideoLibrary.RemoveEpisode', 'episodeid'),
        'show': ('VideoLibrary.RemoveTVShow', 'tvshowid'),
    }[kind]
    rpc(method, **{name: item_id})


def restore_watched(kind, item_id, state, file=None):
    """``file`` names a version of a movie other than its default one."""
    method, name = {
        'movie': ('VideoLibrary.SetMovieDetails', 'movieid'),
        'episode': ('VideoLibrary.SetEpisodeDetails', 'episodeid'),
    }[kind]
    if file:
        method, name, item_id = 'Files.SetFileDetails', 'file', file
    details = {name: item_id, 'playcount': state['playcount']}
    if state['lastplayed']:
        details['lastplayed'] = state['lastplayed']
    if state['position'] and state['total']:
        details['resume'] = {'position': state['position'], 'total': state['total']}
    if file:
        details['media'] = 'video'
    rpc(method, **details)


def rematch(kind, item_id, tmdb, monitor, timeout=90):
    """Match an entry to exactly this TMDB title. True once Kodi has it."""
    if kind == 'movie':
        rpc('VideoLibrary.RefreshMovie', movieid=item_id, ignorenfo=True, title='tmdb/{}'.format(tmdb))
    else:
        rpc('VideoLibrary.RefreshTVShow', tvshowid=item_id, ignorenfo=True, refreshepisodes=True, title='tmdb/{}'.format(tmdb))
    deadline = time.time() + timeout
    while time.time() < deadline and not monitor.waitForAbort(1):
        # The entry can get a new number, so look for the title rather than the entry.
        method, key = ('VideoLibrary.GetMovies', 'movies') if kind == 'movie' else ('VideoLibrary.GetTVShows', 'tvshows')
        number = 'movieid' if kind == 'movie' else 'tvshowid'
        items = (rpc(method, properties=['uniqueid']) or {}).get(key) or []
        current = next((item for item in items if item[number] == item_id), None)
        if (current is None or _tmdb(current) == tmdb) and any(_tmdb(item) == tmdb for item in items):
            return True
    return False


def scanning():
    return xbmc.getCondVisibility('Library.IsScanningVideo')


def scan(path, monitor, dialogs=False):
    """Scan one folder and wait until Kodi is done with it."""
    before = monitor.scans_finished
    rpc('VideoLibrary.Scan', directory=path, showdialogs=dialogs)
    idle = 0
    while monitor.scans_finished == before and not monitor.waitForAbort(0.5):
        # In case the end of the scan is never announced.
        idle = 0 if scanning() else idle + 1
        if idle > 20:
            break


def folder_addresses(path):
    """{folder name: address, as Kodi writes it} of the folders in ``path``."""
    return {name_of(address): address for address in list_folder(path)}


def prepare_source(path, kind):
    """Tell Kodi what a folder holds, as its "Set content" dialog does."""
    if kind == 'movies':
        rpc('VideoLibrary.SetSourceContent', path=path, content='movies', scraperid=SCRAPERS[kind],
            usedirectorynames=True, scanrecursive=True)
    else:
        rpc('VideoLibrary.SetSourceContent', path=path, content='tvshows', scraperid=SCRAPERS[kind])
