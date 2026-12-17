"""Making Kodi's library the same as Medialogue's."""

import hashlib
import time

import xbmc
import xbmcaddon

from . import editions, store, watched
from . import library as kodi_library
from .client import Client
from .library import KodiError, log
from .plan import make_plan

#: A folder Kodi could not add is tried again after this, or once its files change.
RETRY_SECONDS = 24 * 3600
#: A media folder Kodi could not open is tried again after this.
PROBLEM_RETRY_SECONDS = 10 * 60
#: From this many folders in one place, one full scan is quicker than one each.
FULL_SCAN_AT = 25


def _signature(files):
    return hashlib.sha1('\n'.join(files).encode('utf-8')).hexdigest()


class Sync:
    def __init__(self, monitor):
        self.monitor = monitor
        self.library = None
        self.problem = ''
        self.unfinished = False
        self.url = None
        #: When to compare again even if Medialogue's library did not change.
        self.compare_at = 0

    def run(self, force=False):
        """Bring Kodi up to date. Returns (titles added, titles removed), or None if nothing was due."""
        config = store.load('config')
        if not config['token'] or not config['roots']:
            return None
        client = Client(config['url'], config['token'])
        if self.url != (config['url'], config['token']):
            self.library, self.url = None, (config['url'], config['token'])
        latest = client.library(self.library and self.library['revision'])
        if latest is None and not force and time.time() < self.compare_at:
            return None
        library = latest or self.library
        result = self._apply(config, library, client)
        # Only remembered once applied: a sync that failed is done again.
        self.library = library
        self.compare_at = time.time() + (PROBLEM_RETRY_SECONDS if self.problem or self.unfinished else RETRY_SECONDS)
        return result

    def _plan(self, config, library, kodi, decisions):
        roots = {root: value['path'] for root, value in config['roots'].items()}
        return make_plan(library, kodi, roots, config['retired'], decisions['keep'], decisions['approved'])

    def _due(self, state, key, signature):
        attempt = state['attempts'].get(key)
        return not attempt or attempt['of'] != signature or time.time() - attempt['at'] > RETRY_SECONDS

    def _apply(self, config, library, client):
        state, decisions = store.load('state'), store.load('decisions')
        kodi = kodi_library.read()
        first = self._plan(config, library, kodi, decisions)
        watched.update(state['watched'], kodi, {(fix['kind'], fix['id']) for fix in first.fixes},
                       # A file on its way out still has the edition it had.
                       {**state['editions'], **first.editions})
        # Saved before anything is removed, so it survives Kodi being closed halfway.
        store.save('state', state)

        titles = {item['title'] for item in first.removals if item['kind'] != 'episode'}
        for item in first.removals:
            log('Removing {} {}'.format(item['kind'], item['title']))
            kodi_library.remove(item['kind'], item['id'])
            if self.monitor.abortRequested():
                return None
        error = self._scan(config, state, first)
        if self.monitor.abortRequested():
            return None

        changed = bool(first.removals or first.scans)
        if changed:
            kodi = kodi_library.read()
        second = self._plan(config, library, kodi, decisions) if changed else first
        # A scan adds all it finds in a folder, so also what Medialogue does not want.
        extra = [item for item in second.removals if not item.get('rescan')] if changed else []
        for item in extra:
            log('Removing {} {} again'.format(item['kind'], item['title']))
            kodi_library.remove(item['kind'], item['id'])
        if extra:
            kodi = kodi_library.read()
            second = self._plan(config, library, kodi, decisions)
        if self._rematch(state, second):
            kodi = kodi_library.read()
            second = self._plan(config, library, kodi, decisions)
        unsettled = {(fix['kind'], fix['id']) for fix in second.fixes}
        for kind, item_id, values, file in watched.update(state['watched'], kodi, unsettled, second.editions):
            try:
                kodi_library.restore_watched(kind, item_id, values, file)
            except KodiError as problem:
                # Kodi refuses a version at an address that is not one of its sources.
                log('Could not restore what was watched: {}'.format(problem), xbmc.LOGWARNING)
        try:
            for file, edition in editions.apply(second.editions, state['editions']):
                log('{} is now {}'.format(file, edition or 'the standard edition'))
        except editions.EditionError as problem:
            log('Could not name the editions: {}'.format(problem), xbmc.LOGWARNING)
            error = error or 'Kodi could not name the editions: {}.'.format(problem)

        state['editions'] = second.editions
        added = {title for place, title in first.scans.items() if place not in second.scans}
        present = {'/'.join(place) for place in second.scans} | {fix['key'] for fix in second.fixes}
        state['attempts'] = {key: value for key, value in state['attempts'].items() if key in present}
        state['waiting'] = second.waiting
        state['not_added'] = sorted(set(second.scans.values()))
        state['error'] = self.problem = error
        self.unfinished = bool(second.removals)
        state['last_sync'] = time.strftime('%Y-%m-%d %H:%M')
        store.save('state', state)
        client.report({
            'addon_version': xbmcaddon.Addon(store.ADDON_ID).getAddonInfo('version'),
            'kodi_version': xbmc.getInfoLabel('System.BuildVersion')[:64],
            'movies': len(kodi['movies']), 'episodes': len(kodi['episodes']),
            'waiting_removals': len(second.waiting),
            'not_added': state['not_added'][:200],
            'error': error[:512] or None,
        })
        return added, titles - added

    def _scan(self, config, state, plan):
        """Have Kodi scan the folders it lacks. Returns what went wrong, if anything."""
        error = ''
        by_root = {}
        for place in plan.scans:
            signature = _signature(plan.missing[place])
            if self._due(state, '/'.join(place), signature):
                by_root.setdefault(place[0], []).append((place, signature))
        for root, places in by_root.items():
            source = config['roots'][root]
            try:
                addresses = kodi_library.folder_addresses(source['path'])
            except KodiError:
                error = 'Kodi could not open {} ({}).'.format(source['name'], source['path'])
                log(error, xbmc.LOGWARNING)
                continue
            found = [(place, signature, addresses[place[1]]) for place, signature in places if place[1] in addresses]
            if len(found) >= FULL_SCAN_AT:
                log('Scanning {} for {} folders'.format(source['name'], len(found)))
                kodi_library.scan(source['path'], self.monitor, dialogs=True)
            else:
                for place, _, address in found:
                    log('Scanning {}'.format(plan.scans[place]))
                    kodi_library.scan(address, self.monitor)
                    if self.monitor.abortRequested():
                        return error
            for place, signature, _ in found:
                state['attempts']['/'.join(place)] = {'of': signature, 'at': time.time()}
        return error

    def _rematch(self, state, plan):
        changed = False
        for fix in plan.fixes:
            signature = 'tmdb/{}'.format(fix['tmdb'])
            if not self._due(state, fix['key'], signature):
                continue
            log('Matching {} to {}'.format(fix['title'], signature))
            if not kodi_library.rematch(fix['kind'], fix['id'], fix['tmdb'], self.monitor):
                log('Kodi did not accept {} as {}'.format(signature, fix['title']), xbmc.LOGWARNING)
            state['attempts'][fix['key']] = {'of': signature, 'at': time.time()}
            changed = True
            if self.monitor.abortRequested():
                break
        return changed
