import { useState } from 'react'
import { kodiApi } from '../api/modules/kodi'
import { useKodiConnected } from '../lib/kodi'
import type { Library, Movie, Show } from '../types'
import { Icon } from './Icon'
import { Tooltip } from './Tooltip'

/** Beside a title's Monitored button: whether Kodi shows it, and the switch for that. */
export function KodiVisibilityButton({ mediaType, title, library, onChange, onFailure }: {
  mediaType: 'movies' | 'shows'
  title: Movie | Show
  library?: Library
  onChange: (hidden: boolean) => void
  onFailure: (message: string) => void
}) {
  const connected = useKodiConnected()
  const [busy, setBusy] = useState(false)
  if (!connected && !title.kodiHidden) return null
  const byLibrary = Boolean(library?.kodiHidden)
  const hidden = byLibrary || Boolean(title.kodiHidden)
  const toggle = async () => {
    const next = !title.kodiHidden
    setBusy(true)
    onChange(next)
    try { await kodiApi.setVisibility(mediaType, [title.internalId ?? title.id], next) }
    catch (reason) { onChange(!next); onFailure(reason instanceof Error ? reason.message : 'Could not change what Kodi shows.') }
    finally { setBusy(false) }
  }
  return <Tooltip content={byLibrary ? `All of ${library?.name} is hidden from Kodi. Change it in the library's options.`
    : hidden ? 'Kodi does not show it. Click to show it.' : 'Kodi shows it. Click to hide it there.'}>
    <button type="button" className={`detail-monitor ${hidden ? 'off' : 'on'}`} disabled={busy || byLibrary} onClick={() => void toggle()}>
      <Icon name={hidden ? 'eye-off' : 'eye'} size={15} />
      {hidden ? 'Hidden from Kodi' : 'In Kodi'}
    </button>
  </Tooltip>
}

/** On a card or table row, only for a hidden title. */
export function KodiHiddenMark() {
  return <Tooltip asChild content="Hidden from Kodi">
    <span className="title-mark title-mark-kodi" aria-label="Hidden from Kodi"><Icon name="eye-off" size={13} /></span>
  </Tooltip>
}
