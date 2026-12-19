import { Icon } from './Icon'

/** The right-click menu on Movies and Shows: what is selected, Remove, and Add to Blocklist. */
export function LibraryContextMenu({ position, count, noun, onRemove, onBlocklist, onCheckUpgrades, kodi, onClear }: {
  position: { x: number; y: number }
  count: number
  noun: 'movie' | 'show'
  onRemove: () => void
  onBlocklist: () => void
  /** Checks every selected title for an upgrade; each card shows its own check. */
  onCheckUpgrades?: () => void
  /** Only with a Kodi connected. Both choices are offered when the selection is mixed. */
  kodi?: { hidden: number; libraryName?: string; onSet: (hidden: boolean) => void }
  onClear: () => void
}) {
  const left = Math.max(12, Math.min(position.x, window.innerWidth - 232))
  const top = Math.max(12, Math.min(position.y, window.innerHeight - 264))
  return <div className="bulk-context-menu library-context-menu" role="menu" style={{ left, top }} onClick={(event) => event.stopPropagation()}>
    <div className="bulk-context-head">
      <strong>{count} {noun}{count === 1 ? '' : 's'} selected</strong>
      <button type="button" className="icon-button" onClick={onClear} aria-label="Clear selection"><Icon name="close" size={14} /></button>
    </div>
    {onCheckUpgrades && <button type="button" role="menuitem" className="download-menu-item tone-blue" onClick={onCheckUpgrades}><Icon name="upgrade-media" size={13} />Check for upgrades</button>}
    {kodi?.libraryName ? <button type="button" role="menuitem" className="download-menu-item" disabled title={`All of ${kodi.libraryName} is hidden from Kodi. Change it in the library's options.`}><Icon name="eye-off" size={13} />Library is hidden from Kodi</button>
      : kodi && <>
        {kodi.hidden < count && <button type="button" role="menuitem" className="download-menu-item" onClick={() => kodi.onSet(true)}><Icon name="eye-off" size={13} />Hide from Kodi</button>}
        {kodi.hidden > 0 && <button type="button" role="menuitem" className="download-menu-item" onClick={() => kodi.onSet(false)}><Icon name="eye" size={13} />Show in Kodi</button>}
      </>}
    <button type="button" role="menuitem" className="download-menu-item tone-red" onClick={onRemove}><Icon name="close" size={13} />Remove…</button>
    <button type="button" role="menuitem" className="download-menu-item tone-red" onClick={onBlocklist}><Icon name="blocklist" size={13} />Add to Blocklist…</button>
  </div>
}
