// Kodi tab: installing the add-on, connecting a Kodi, and how each one is doing.
import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { kodiApi } from '../../api/modules/kodi'
import { librariesApi } from '../../api/modules/libraries'
import type { KodiDevice, KodiHidden } from '../../api/modules/kodi'
import { useConfirm } from '../../components/Confirm'
import { Icon } from '../../components/Icon'
import { Note, SectionHead, failed, ok } from '../../components/settings'
import type { Message } from '../../components/settings'
import { Badge, Button } from '../../components/ui'
import { formatAge } from '../../lib/age'
import { libraryIcon, useLibraries } from '../../lib/libraries'

const REFRESH_MS = 15_000
const WAITING_MS = 3_000

const count = (value: number, word: string) => `${value.toLocaleString()} ${word}${value === 1 ? '' : 's'}`

function DeviceRow({ device, busy, onDisconnect }: { device: KodiDevice; busy: boolean; onDisconnect: () => void }) {
  const { status } = device
  const notAdded = status.not_added ?? []
  return <div className="session-row">
    <span className="session-row-icon"><Icon name="tv-screen" size={17} /></span>
    <span className="session-row-copy">
      <span className="session-row-title">
        <strong>{device.name}</strong>
        {status.error ? <Badge tone="red">Problem</Badge>
          : !device.last_seen_at ? <Badge tone="amber">Waiting for first sync</Badge>
          : status.waiting_removals ? <Badge tone="amber">Needs your OK on the Kodi</Badge>
          : <Badge tone="green">In sync</Badge>}
      </span>
      <span className="session-row-facts">
        <span>{device.last_seen_at ? `Last change ${formatAge(device.last_seen_at)}` : `Connected ${formatAge(device.created_at)}`}</span>
        {device.last_seen_at && <span>{count(status.movies ?? 0, 'movie')}, {count(status.episodes ?? 0, 'episode')}</span>}
        {status.waiting_removals ? <span>{count(status.waiting_removals, 'removal')} waiting</span> : null}
      </span>
      {status.error && <span className="muted">{status.error}</span>}
      {notAdded.length > 0 && <details className="muted">
        <summary>{count(notAdded.length, 'title')} Kodi could not add</summary>
        {notAdded.join(', ')}
      </details>}
    </span>
    <Button variant="ghost" onClick={onDisconnect} disabled={busy}>Disconnect</Button>
  </div>
}

/** Everything kept out of Kodi, so nothing hidden is ever lost track of. */
function HiddenFromKodi() {
  const { reload: reloadLibraries } = useLibraries()
  const [hidden, setHidden] = useState<KodiHidden | null>(null)
  const [busy, setBusy] = useState('')
  const [message, setMessage] = useState<Message>(null)
  const load = useCallback(() => kodiApi.hidden().then(setHidden), [])
  useEffect(() => { load().catch((reason) => setMessage(failed(reason, 'Could not load what is hidden.'))) }, [load])

  const show = async (id: string, save: () => Promise<unknown>) => {
    setBusy(id); setMessage(null)
    try { await save(); await load() }
    catch (reason) { setMessage(failed(reason, 'Could not show it in Kodi.')) }
    finally { setBusy('') }
  }
  const total = (hidden?.libraries.length ?? 0) + (hidden?.titles.length ?? 0)
  const row = (id: string, kind: 'movies' | 'shows', name: React.ReactNode, detail: string, save: () => Promise<unknown>) => <div className="session-row" key={id}>
    <span className="session-row-icon"><Icon name={libraryIcon(kind)} size={17} /></span>
    <span className="session-row-copy">
      <span className="session-row-title"><strong>{name}</strong></span>
      <span className="session-row-facts"><span>{detail}</span></span>
    </span>
    <Button variant="ghost" icon="eye" onClick={() => void show(id, save)} disabled={Boolean(busy)}>Show in Kodi</Button>
  </div>
  return <>
    <SectionHead title="Hidden from Kodi" divided
      description="Right-click titles in Movies or Shows to hide them, or hide a whole library under Advanced in its options. What you watched is kept."
      status={hidden === null ? undefined : total ? `${total} hidden` : 'Nothing hidden'} />
    <Note message={message} />
    {total > 0 && <div className="session-list kodi-hidden-list">
      {hidden?.libraries.map((item) => row(item.id, item.kind, item.name, 'Whole library', async () => {
        await librariesApi.update(item.id, { kodi_hidden: false })
        await reloadLibraries()
      }))}
      {hidden?.titles.map((item) => row(item.id, item.media_type, <Link to={`/${item.media_type}/${item.resource_id}`}>{item.title}</Link>,
        [item.media_type === 'movies' ? 'Movie' : 'Show', item.year].filter(Boolean).join(' · '),
        () => kodiApi.setVisibility(item.media_type, [item.id], false)))}
    </div>}
  </>
}

export function KodiSettings() {
  const confirm = useConfirm()
  const [devices, setDevices] = useState<KodiDevice[] | null>(null)
  const [pairing, setPairing] = useState<{ code: string; expiresAt: number; known: string[] } | null>(null)
  const [message, setMessage] = useState<Message>(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    const next = await kodiApi.devices()
    setDevices(next)
    return next
  }, [])

  useEffect(() => { load().catch((reason) => setMessage(failed(reason, 'Could not load the connected Kodis.'))) }, [load])

  useEffect(() => {
    const timer = window.setInterval(() => {
      load().then((next) => {
        if (!pairing) return
        const added = next.find((device) => !pairing.known.includes(device.id))
        if (added) { setPairing(null); setMessage(ok(`${added.name} is connected. Finish the setup on the Kodi.`)) }
        else if (Date.now() >= pairing.expiresAt) { setPairing(null); setMessage({ tone: 'error', text: 'The code expired before a Kodi used it.' }) }
      }).catch(() => { /* the next refresh tries again */ })
    }, pairing ? WAITING_MS : REFRESH_MS)
    return () => window.clearInterval(timer)
  }, [load, pairing])

  const connect = async () => {
    setBusy(true); setMessage(null)
    try {
      const known = (await load()).map((device) => device.id)
      const { code, expires_in } = await kodiApi.pairingCode()
      setPairing({ code, expiresAt: Date.now() + expires_in * 1000, known })
    } catch (reason) { setMessage(failed(reason, 'Could not create a code.')) }
    finally { setBusy(false) }
  }

  const disconnect = async (device: KodiDevice) => {
    if (!await confirm({
      title: `Disconnect ${device.name}?`,
      body: 'It stops following Medialogue. What is in its library now stays there.',
      confirmLabel: 'Disconnect', tone: 'danger',
    })) return
    setBusy(true)
    try { await kodiApi.disconnect(device.id); await load(); setMessage(ok(`${device.name} was disconnected.`)) }
    catch (reason) { setMessage(failed(reason, 'Could not disconnect it.')) }
    finally { setBusy(false) }
  }

  return <>
    <SectionHead title="Kodi"
      description="Keeps Kodi's movies and shows the same as Medialogue's. Kodi plays the files over its own connection, such as WebDAV."
      status={devices === null ? 'Loading' : devices.length ? `${devices.length} connected` : 'Not connected'}
      statusTone={devices?.length ? 'green' : 'neutral'}
      action={<Button variant="primary" icon="plus" onClick={() => void connect()} disabled={busy || Boolean(pairing)}>Connect a Kodi</Button>} />
    {pairing && <div className="settings-note" role="status">
      <Icon name="tv-screen" size={15} />
      <span>Enter <strong className="kodi-code">{pairing.code.slice(0, 4)} {pairing.code.slice(4)}</strong> in the Medialogue add-on on your Kodi. It works once, for 10 minutes.</span>
    </div>}
    <Note message={message} />
    {Boolean(devices?.length) && <div className="session-list">
      {devices?.map((device) => <DeviceRow key={device.id} device={device} busy={busy} onDisconnect={() => void disconnect(device)} />)}
    </div>}
    <HiddenFromKodi />
    <SectionHead title="Install the add-on" divided description="Once on each Kodi. Needs Kodi 22 or newer." />
    <ol className="kodi-steps">
      <li>In Kodi, turn on <strong>Settings → System → Add-ons → Unknown sources</strong>.</li>
      <li>In <strong>Settings → File manager → Add source</strong>, enter <code>{window.location.origin}/kodi/</code> and name it Medialogue.</li>
      <li>Choose <strong>Settings → Add-ons → Install from zip file → Medialogue</strong> and pick the file.</li>
      <li>Open <strong>Add-ons → Program add-ons → Medialogue</strong>. It asks for a code from <strong>Connect a Kodi</strong> above, then finds your folders.</li>
    </ol>
  </>
}
