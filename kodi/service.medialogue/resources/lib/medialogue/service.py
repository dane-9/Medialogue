"""The background service: keeps Kodi in step while it runs."""

import threading

import xbmc
import xbmcaddon
import xbmcgui

from . import store
from .client import MedialogueError, NotConnected
from .library import KodiError, log, scanning
from .sync import Sync

SYNC_NOW = 'sync_now'


class Monitor(xbmc.Monitor):
    def __init__(self):
        super().__init__()
        self.scans_finished = 0
        self.requested = threading.Event()

    def onScanFinished(self, library):
        if library == 'video':
            self.scans_finished += 1

    def onNotification(self, sender, method, data):
        if sender == store.ADDON_ID and method.endswith(SYNC_NOW):
            self.requested.set()


def notify(text, icon=None):
    addon = xbmcaddon.Addon(store.ADDON_ID)
    xbmcgui.Dialog().notification('Medialogue', text, icon or addon.getAddonInfo('icon'), 5000, False)


def _summary(added, removed):
    parts = []
    for word, titles in (('Added', added), ('Removed', removed)):
        if titles:
            parts.append('{} {}'.format(word, next(iter(titles)) if len(titles) == 1 else '{} titles'.format(len(titles))))
    return '. '.join(parts)


def run():
    monitor = Monitor()
    sync = Sync(monitor)
    told = None
    waiting_told = 0
    scans_seen = -1
    # Let Kodi finish starting, and the network come up.
    pause = 10
    while True:
        for _ in range(int(pause)):
            if monitor.requested.is_set() or monitor.waitForAbort(1):
                break
        if monitor.abortRequested():
            return
        addon = xbmcaddon.Addon(store.ADDON_ID)
        pause = max(30, addon.getSettingInt('interval'))
        asked = monitor.requested.is_set()
        if not asked and addon.getSettingBool('pause_while_playing') and xbmc.getCondVisibility('Player.HasVideo'):
            continue
        if scanning():
            # Never into someone else's scan; look again shortly.
            pause = 10
            continue
        monitor.requested.clear()
        try:
            # After a scan of Kodi's own, what it added has to be checked too.
            result = sync.run(force=asked or monitor.scans_finished != scans_seen)
            scans_seen = monitor.scans_finished
            told = None
            if result and addon.getSettingBool('notify') and any(result):
                notify(_summary(*result))
            waiting = len(store.load('state')['waiting'])
            if waiting and waiting != waiting_told:
                notify('{} removals need your OK. Open the Medialogue add-on.'.format(waiting), xbmcgui.NOTIFICATION_WARNING)
            waiting_told = waiting
        except (MedialogueError, KodiError) as error:
            log(str(error), xbmc.LOGWARNING)
            state = store.load('state')
            state['error'] = str(error)
            store.save('state', state)
            if str(error) != told and (asked or isinstance(error, NotConnected)):
                notify(str(error), xbmcgui.NOTIFICATION_WARNING)
            told = str(error)
