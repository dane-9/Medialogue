"""What opens when the add-on is started: setup, and what needs a decision."""

import re

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from . import library as kodi_library
from . import match, store
from .client import Client, MedialogueError, clean_url
from .library import KodiError
from .paths import name_of, normalize, server_of
from .plan import make_plan
from .service import SYNC_NOW

TITLE = 'Medialogue'


class Cancelled(Exception):
    pass


def open_menu():
    try:
        if store.load('config')['token']:
            _menu()
        else:
            _setup()
    except Cancelled:
        pass
    except (MedialogueError, KodiError) as error:
        xbmcgui.Dialog().ok(TITLE, str(error))


def _yes(text, yeslabel='Yes', nolabel='No'):
    """A question whose usual answer is yes, so OK on the remote gives it."""
    return xbmcgui.Dialog().yesno(TITLE, text, yeslabel=yeslabel, nolabel=nolabel, defaultbutton=xbmcgui.DLG_YESNO_YES_BTN)


def _sync_now():
    kodi_library.rpc('JSONRPC.NotifyAll', sender=store.ADDON_ID, message=SYNC_NOW)


def _menu():
    state = store.load('state')
    actions = [('Sync now', _menu_sync)]
    if state['waiting']:
        actions.insert(0, ('Review {} removals'.format(len(state['waiting'])), lambda: _review(state['waiting'])))
    if state['not_added']:
        actions.append(('{} titles Kodi could not add'.format(len(state['not_added'])), lambda: _not_added(state['not_added'])))
    if state['error']:
        actions.append(('Last problem', lambda: xbmcgui.Dialog().ok(TITLE, state['error'])))
    actions.append(('Set up again', _setup))
    actions.append(('Settings', lambda: xbmcaddon.Addon(store.ADDON_ID).openSettings()))
    heading = '{} - last sync {}'.format(TITLE, state['last_sync']) if state['last_sync'] else TITLE
    choice = xbmcgui.Dialog().select(heading, [label for label, _ in actions])
    if choice >= 0:
        actions[choice][1]()


def _menu_sync():
    _sync_now()
    xbmcgui.Dialog().notification(TITLE, 'Syncing in the background', time=3000, sound=False)


def _not_added(titles):
    xbmcgui.Dialog().textviewer(
        'Kodi could not add these',
        'They are on disk in Medialogue, but Kodi did not recognise the files. It tries again every day, '
        'and whenever their files change.\n\n' + '\n'.join(titles),
    )


def _review(waiting):
    """Ask what to do with removals held back. True if decided."""
    dialog = xbmcgui.Dialog()
    while True:
        choice = dialog.select('In Kodi but not in Medialogue: {}'.format(len(waiting)), [
            'Show the list', 'Remove them from Kodi (files are not touched)', 'Keep them in Kodi', 'Decide later',
        ])
        if choice == 0:
            dialog.textviewer('Not in Medialogue', '\n'.join(sorted(item['title'] for item in waiting)))
            continue
        if choice in (1, 2):
            decisions = store.load('decisions')
            keys = {item['key'] for item in waiting}
            if choice == 1:
                # Kept: Kodi's own scans can bring them back, and the answer is the same.
                decisions['approved'] = sorted(set(decisions['approved']) | keys)
                decisions['keep'] = sorted(set(decisions['keep']) - keys)
            else:
                decisions['keep'] = sorted(set(decisions['keep']) | keys)
            store.save('decisions', decisions)
            _sync_now()
            return True
        return False


# --- Setup ---------------------------------------------------------------

def _setup():
    old = store.load('config')
    client = _connect(old)
    progress = xbmcgui.DialogProgress()
    progress.create(TITLE, 'Reading both libraries...')
    try:
        library = client.library()
        kodi = kodi_library.read()
        progress.update(40, 'Finding your media folders...')
        matches, listings = _find_folders(library, kodi, progress)
    finally:
        progress.close()
    if not library['roots']:
        raise MedialogueError('Medialogue has no media folders yet. Add one there first, then set up Kodi.')

    roots = _choose_folders(library, matches, listings)
    config = {'url': client.url, 'token': client.token, 'roots': roots, 'retired': _retired(old, roots)}
    _prepare(roots, kodi)
    _check_skin(roots)

    decisions = store.load('decisions')
    # Nothing runs before this is answered, so a wrong folder cannot empty Kodi.
    if not _confirm(config, library, kodi, decisions):
        raise Cancelled
    store.save('decisions', decisions)
    store.save('config', config)
    _sync_now()
    xbmcgui.Dialog().notification(TITLE, 'Connected. Syncing in the background', time=5000, sound=False)


def _connect(old):
    dialog = xbmcgui.Dialog()
    if old['token'] and _yes('Stay connected to {}?'.format(old['url']), nolabel='Connect again', yeslabel='Stay connected'):
        return Client(old['url'], old['token'])
    address = old['url'] or _guess_address()
    while True:
        address = dialog.input('Medialogue address, such as 192.168.0.10:8000', address)
        if not address:
            raise Cancelled
        client = Client(address)
        try:
            client.check()
            break
        except MedialogueError as error:
            if not _yes('{}\n\nTry another address?'.format(error)):
                raise Cancelled
    dialog.ok(TITLE, 'In Medialogue, open Settings > Kodi and choose "Connect a Kodi". It shows an 8-digit code to enter here.')
    while True:
        code = dialog.input('Code from Medialogue', type=xbmcgui.INPUT_NUMERIC)
        if not code:
            raise Cancelled
        try:
            client.pair(code, xbmc.getInfoLabel('System.FriendlyName') or 'Kodi')
            return client
        except MedialogueError as error:
            if not _yes('{}\n\nEnter a code again?'.format(error)):
                raise Cancelled


def _guess_address():
    """Medialogue usually runs where the media is."""
    for source in _sources():
        host = re.match(r'[a-z]+://([^/:]+)', server_of(source))
        if host:
            return clean_url(host.group(1) + ':8000')
    return 'http://'


def _sources():
    sources = (kodi_library.rpc('Files.GetSources', media='video') or {}).get('sources') or []
    return [source['file'] for source in sources if not source['file'].startswith(('addons://', 'plugin://', 'pvr://', 'upnp://'))]


def _find_folders(library, kodi, progress):
    """Compare what is in Kodi's folders with what is in Medialogue's."""
    used = match.library_places(kodi)
    candidates = sorted(used, key=lambda place: -used[place])[:20] + _sources()
    names = match.wanted_names(library)
    listings = {}
    seen = set()

    def look(path):
        key = normalize(path)
        if key in seen:
            return []
        seen.add(key)
        try:
            inside = kodi_library.list_folder(path)
        except KodiError:
            return []
        listings[path] = {name_of(address) for address in inside}
        return inside

    for index, path in enumerate(candidates):
        progress.update(40 + 50 * index // max(1, len(candidates)), 'Looking in {}'.format(normalize(path)))
        if progress.iscanceled():
            raise Cancelled
        inside = look(path)
        # A source can be one level above the media folders. Not worth it for a folder of titles.
        if len(inside) <= 20:
            for child in inside:
                look(child)
    return match.best_matches(names, listings), listings


def _choose_folders(library, matches, listings):
    dialog = xbmcgui.Dialog()
    names = match.wanted_names(library)
    chosen = {root: path for root, (path, _) in matches.items()}
    while True:
        rows = ['Continue']
        for root in library['roots']:
            place = chosen.get(root['id'])
            rows.append('{}  =  {}'.format(root['name'], normalize(place) if place else 'not synced'))
        choice = dialog.select('Where Kodi finds each Medialogue folder', rows)
        if choice < 0:
            raise Cancelled
        if choice == 0:
            if chosen:
                break
            dialog.ok(TITLE, 'Choose where at least one folder is.')
            continue
        root = library['roots'][choice - 1]
        action = dialog.select(root['name'], ['Browse for it', 'Type its address', 'Do not sync this folder'])
        if action == 0:
            path = dialog.browse(0, 'Where is {}?'.format(root['name']), 'video')
        elif action == 1:
            path = dialog.input('Address, such as dav://192.168.0.10:8080/Movies/', chosen.get(root['id'], ''))
        elif action == 2:
            chosen.pop(root['id'], None)
            continue
        else:
            continue
        if not path:
            continue
        path = path if path.endswith(('/', '\\')) else path + '/'
        try:
            found = set(kodi_library.folder_addresses(path))
        except KodiError:
            dialog.ok(TITLE, 'Kodi cannot open {}, or it is empty.'.format(normalize(path)))
            continue
        if names[root['id']] and not match.best_matches({root['id']: names[root['id']]}, {path: found}):
            dialog.ok(TITLE, 'That folder does not hold what Medialogue has in {}.'.format(root['name']))
            continue
        chosen[root['id']] = path
    info = {root['id']: root for root in library['roots']}
    return {root: {'path': path, 'name': info[root]['name'], 'kind': info[root]['kind']} for root, path in chosen.items()}


def _retired(old, roots):
    """Addresses that moved: their entries are replaced by those at the new one."""
    current = {normalize(value['path']) for value in roots.values()}
    moved = [value['path'] for root, value in old['roots'].items() if root in roots]
    return [path for path in {*old['retired'], *moved} if normalize(path) not in current]


def _prepare(roots, kodi):
    """Set what each folder holds, unless Kodi's library already uses it: that keeps its own settings."""
    used = {normalize(place) for place in match.library_places(kodi)}
    for value in roots.values():
        if normalize(value['path']) not in used:
            try:
                kodi_library.prepare_source(value['path'], value['kind'])
            except KodiError:
                xbmcgui.Dialog().ok(TITLE, 'Kodi could not be told what {} holds. This needs Kodi 22 or newer. Set its content to {} in Kodi, '
                                    'then continue.'.format(value['name'], 'Movies' if value['kind'] == 'movies' else 'TV shows'))


def _check_skin(roots):
    """Skins can hold playlists for fixed addresses; say so if they would come up empty."""
    values = []
    folder = 'special://skin/playlists/'
    try:
        for name in xbmcvfs.listdir(folder)[1]:
            if name.endswith('.xsp'):
                with xbmcvfs.File(folder + name) as handle:
                    values += re.findall(r'<value>\s*([a-z]+://[^<]+?)\s*</value>', handle.read())
    except Exception as error:  # a skin's files are none of our business if unreadable
        kodi_library.log('Could not read the skin playlists: {}'.format(error))
    empty = match.unreachable_playlist_paths(values, [value['path'] for value in roots.values()])
    if empty:
        xbmcgui.Dialog().textviewer(
            'Your skin uses other addresses',
            'Playlists in your skin only show titles from these addresses, and none of the synced folders is there:\n\n'
            + '\n'.join(empty) + '\n\nThe synced folders are at:\n\n' + '\n'.join(normalize(value['path']) for value in roots.values())
            + '\n\nThose rows stay empty until the addresses match. You can set up again with the same address as the skin.',
        )


def _confirm(config, library, kodi, decisions):
    """Show what the first sync will do, and settle what it would remove."""
    dialog = xbmcgui.Dialog()
    roots = {root: value['path'] for root, value in config['roots'].items()}
    plan = make_plan(library, kodi, roots, config['retired'], decisions['keep'])
    removals = plan.removals + plan.waiting
    moved = {title['tmdb_id'] for title in library['movies'] + library['shows']}
    show_ids = {show['id']: show['tmdb'] for show in kodi['shows']}
    tmdb = {('movie', movie['id']): movie['tmdb'] for movie in kodi['movies']}
    tmdb.update({('show', show): value for show, value in show_ids.items()})
    tmdb.update({('episode', episode['id']): show_ids.get(episode['show']) for episode in kodi['episodes']})
    lost = [item for item in removals if tmdb.get((item['kind'], item['id'])) not in moved]
    summary = 'Both libraries were compared.\n\nFolders to add: {}\nMatches to correct: {}'.format(len(plan.scans), len(plan.fixes))
    if not lost:
        if removals:
            summary += '\nEntries to replace: {}'.format(len(removals))
        decisions['approved'] = sorted(set(decisions['approved']) | {item['key'] for item in removals})
        return _yes(summary, yeslabel='Start', nolabel='Cancel')
    while True:
        choice = dialog.select('To add: {}. To correct: {}. In Kodi but not in Medialogue: {}'.format(len(plan.scans), len(plan.fixes), len(lost)), [
            'Remove them from Kodi and start (files are not touched)', 'Keep them in Kodi and start', 'Show the list', 'Cancel',
        ])
        if choice == 2:
            dialog.textviewer('In Kodi but not in Medialogue', '\n'.join(sorted(item['title'] for item in lost)))
            continue
        if choice not in (0, 1):
            return False
        keys = {item['key'] for item in lost}
        if choice == 1:
            decisions['keep'] = sorted(set(decisions['keep']) | keys)
        approved = set(decisions['approved']) | {item['key'] for item in removals}
        decisions['approved'] = sorted(approved - keys if choice == 1 else approved)
        return True
