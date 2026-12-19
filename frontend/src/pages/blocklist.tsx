import { useState } from 'react'
import { formatAge } from '../lib/age'
import { Link } from 'react-router-dom'
import { Note } from '../components/settings'
import { useConfirm } from '../components/Confirm'
import { Icon } from '../components/Icon'
import { Modal } from '../components/Modal'
import { SelectCheck } from '../components/SelectionBar'
import { Tooltip } from '../components/Tooltip'
import { Button, ClearSearch, EmptyState, Input, Panel } from '../components/ui'
import { blocklistApi } from '../api/modules/blocklist'
import { moviesApi } from '../api/modules/movies'
import { showsApi } from '../api/modules/shows'
import { ApiError } from '../api/transport'
import { toggleIdSelection } from '../lib/uiState'
import { useUrlState } from '../lib/urlState'
import type { BlocklistEntry, TitleBlocklistEntry } from '../types'
import { Page, PosterImage, tmdbPosterUrl } from './shared'
import { useLiveRefresh } from '../lib/liveRefresh'

type Tab = 'movies' | 'shows' | 'releases'
const TABS: { value: Tab; label: string }[] = [
  { value: 'movies', label: 'Movies' },
  { value: 'shows', label: 'Shows' },
  { value: 'releases', label: 'Releases' },
]

export function BlocklistPage() {
  const confirm = useConfirm()
  const [tab, setTab] = useUrlState('tab', 'movies')
  const active = (TABS.some((item) => item.value === tab) ? tab : 'movies') as Tab
  const [releases, setReleases] = useState<BlocklistEntry[]>([])
  const [movies, setMovies] = useState<TitleBlocklistEntry[]>([])
  const [shows, setShows] = useState<TitleBlocklistEntry[]>([])
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [adding, setAdding] = useState(false)

  const load = async () => {
    try {
      const [releaseRows, movieRows, showRows] = await Promise.all([blocklistApi.entries(), blocklistApi.titles('movies'), blocklistApi.titles('shows')])
      setReleases(releaseRows); setMovies(movieRows); setShows(showRows); setError('')
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not load the blocklist.') }
    finally { setLoading(false) }
  }
  useLiveRefresh(load, { events: ['blocklist.changed', 'download.failed'], immediate: true })

  const switchTab = (next: Tab) => { setTab(next); setSelected(new Set()) }
  const titles = active === 'movies' ? movies : shows
  const ids = active === 'releases' ? releases.map((item) => item.id) : titles.map((item) => item.id)
  const noun = active === 'movies' ? 'movie' : active === 'shows' ? 'show' : 'release'

  const unblock = async (chosen: string[]) => {
    if (!chosen.length) return
    const many = chosen.length > 1
    const approved = await confirm({
      title: many ? `Unblock ${chosen.length} ${noun}s?` : `Unblock this ${noun}?`,
      body: active === 'releases'
        ? <p>The release will become eligible in future searches again. Failure history will remain in Events.</p>
        : <p>Scans and searches can add {many ? `these ${noun}s` : `this ${noun}`} to the library again.</p>,
      confirmLabel: 'Unblock',
      icon: 'unlock',
    })
    if (!approved) return
    try {
      if (active === 'releases') {
        if (chosen.length === 1) await blocklistApi.remove(chosen[0])
        else await blocklistApi.removeMany(chosen)
      } else await blocklistApi.unblockTitles(chosen)
      setSelected(new Set())
      await load()
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not update the blocklist.') }
  }

  const clearReleases = async () => {
    const approved = await confirm({
      title: 'Clear every blocked release?',
      body: <p>Every failed release will become eligible again. Recorded failure events are not deleted. Blocked movies and shows stay blocked.</p>,
      confirmLabel: 'Clear releases',
      icon: 'unlock',
    })
    if (!approved) return
    try { await blocklistApi.clear(); setSelected(new Set()); await load() }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not clear the blocklist.') }
  }

  const counts: Record<Tab, number> = { movies: movies.length, shows: shows.length, releases: releases.length }
  const allSelected = ids.length > 0 && ids.every((id) => selected.has(id))
  return <Page
    title="Blocklist"
    subtitle="Movies and shows that are never added to the library, and failed releases excluded from future searches."
  >
    <div className="blocklist-toolbar">
      <div className="filter-tabs" role="tablist" aria-label="Blocklist section">{TABS.map((item) => <button key={item.value} type="button" role="tab" aria-selected={active === item.value} className={active === item.value ? 'active' : ''} onClick={() => switchTab(item.value)}>
        {item.label}<span className="blocklist-tab-count">{counts[item.value]}</span>
      </button>)}</div>
      <div className="blocklist-toolbar-actions">
        {active !== 'releases' && titles.length > 0 && <Button variant="ghost" onClick={() => setSelected(allSelected ? new Set() : new Set(ids))}>{allSelected ? 'Select none' : 'Select all'}</Button>}
        <Button variant="ghost" icon="unlock" disabled={!selected.size} onClick={() => void unblock([...selected])}>Unblock selected{selected.size ? ` (${selected.size})` : ''}</Button>
        {active === 'releases'
          ? <Button variant="danger" disabled={!releases.length} onClick={() => void clearReleases()}>Clear all</Button>
          : <Button variant="primary" icon="plus" onClick={() => setAdding(true)}>Add {noun}</Button>}
      </div>
    </div>
    {error && <Note message={{ tone: 'error', text: error }} />}
    {loading ? <Panel><div className="history-empty">Loading blocklist…</div></Panel>
      : active === 'releases'
        ? <ReleaseTable items={releases} selected={selected} allSelected={allSelected} onSelectAll={() => setSelected(allSelected ? new Set() : new Set(ids))} onToggle={(id) => setSelected((current) => toggleIdSelection(current, id))} onUnblock={(id) => void unblock([id])} />
        : titles.length
          ? <div className="media-grid blocklist-grid">{titles.map((item) => <TitleCard key={item.id} item={item} selected={selected.has(item.id)} onToggle={() => setSelected((current) => toggleIdSelection(current, item.id))} onUnblock={() => void unblock([item.id])} />)}</div>
          : <EmptyState icon="blocklist" title={`No blocked ${noun}s`} detail={`A blocked ${noun} is never added to the library. Block one here, or tick Add to the Blocklist when you remove it from ${active === 'movies' ? 'Movies' : 'Shows'}.`} />}
    {adding && active !== 'releases' && <BlockTitleModal mediaType={active} onClose={() => setAdding(false)} onBlocked={() => { setAdding(false); void load() }} />}
  </Page>
}

function TitleCard({ item, selected, onToggle, onUnblock }: { item: TitleBlocklistEntry; selected: boolean; onToggle: () => void; onUnblock: () => void }) {
  return <article className={`media-card blocklist-card ${selected ? 'media-selected' : ''}`}>
    <SelectCheck checked={selected} label={item.title} onToggle={onToggle} />
    <div className={`poster ${item.posterRef ? 'poster-has-image' : 'poster-empty'}`}>
      <PosterImage reference={item.posterRef} title={item.title} size="w342" />
      {!item.posterRef && <span className="poster-fallback-title">{item.title}</span>}
      <span className="poster-marks"><span className="media-card-actions">
        <Tooltip asChild content="Unblock"><button type="button" className="icon-button" aria-label={`Unblock ${item.title}`} onClick={onUnblock}><Icon name="unlock" size={13} /></button></Tooltip>
      </span></span>
    </div>
    <div className="media-card-body">
      {item.reason && <Tooltip content={item.reason}><span className="blocklist-card-reason">{item.reason}</span></Tooltip>}
      <div className="media-card-title"><strong>{item.title}</strong><span>{[item.year, `Blocked ${formatAge(item.createdAt)}`].filter(Boolean).join(' · ')}</span></div>
    </div>
  </article>
}

function ReleaseTable({ items, selected, allSelected, onSelectAll, onToggle, onUnblock }: {
  items: BlocklistEntry[]
  selected: Set<string>
  allSelected: boolean
  onSelectAll: () => void
  onToggle: (id: string) => void
  onUnblock: (id: string) => void
}) {
  if (!items.length) return <EmptyState icon="blocklist" title="No blocked releases" detail="Failed releases you exclude will appear here. Failure records remain available under Events." />
  return <Panel className="blocklist-panel"><table className="data-table blocklist-table"><thead><tr>
    <th className="blocklist-select"><input type="checkbox" aria-label="Select all blocked releases" checked={allSelected} onChange={onSelectAll} /></th>
    <th>Media</th><th>Failed release</th><th>Quality</th><th>Indexer</th><th>Failed</th><th>Reason</th><th />
  </tr></thead><tbody>{items.map((item) => {
    const poster = tmdbPosterUrl(item.mediaPosterRef, 'w92')
    return <tr key={item.id}>
      <td className="blocklist-select"><input type="checkbox" aria-label={`Select ${item.sourceTitle}`} checked={selected.has(item.id)} onChange={() => onToggle(item.id)} /></td>
      <td><div className="blocklist-media">
        <span className="blocklist-thumb">{poster ? <img src={poster} alt="" loading="lazy" referrerPolicy="no-referrer" /> : <Icon name={item.mediaType === 'movies' ? 'clapper' : 'tv-screen'} size={14} />}</span>
        <span><strong>{item.mediaTitle ?? (item.mediaType === 'movies' ? 'Movie' : 'Show')}</strong><span className="table-sub">{item.targetEntityType}</span></span>
      </div></td>
      <td><strong>{item.sourceTitle}</strong>{item.infoHash && <code className="table-sub">{item.infoHash.slice(0, 12)}…</code>}</td>
      <td>{item.quality ?? 'Unknown'}</td><td>{item.indexerName ?? 'Unknown'}</td><td>{formatAge(item.createdAt)}</td>
      <td className="blocklist-reason">{item.reason}</td>
      <td><div className="blocklist-actions">{item.mediaResourceId && <Link className="button button-secondary" to={item.mediaType === 'movies' ? `/movies/${item.mediaResourceId}?search=1` : `/shows/${item.mediaResourceId}`}>{item.mediaType === 'movies' ? 'Search alternatives' : 'Open show'}</Link>}<Button variant="ghost" icon="unlock" onClick={() => onUnblock(item.id)}>Unblock</Button></div></td>
    </tr>
  })}</tbody></table></Panel>
}

type Candidate = { tmdbId: number; title: string; year?: number; posterRef?: string; overview?: string }

/** Block a movie or show that is not in the library, found through TMDB. */
function BlockTitleModal({ mediaType, onClose, onBlocked }: { mediaType: 'movies' | 'shows'; onClose: () => void; onBlocked: () => void }) {
  const noun = mediaType === 'movies' ? 'movie' : 'show'
  const [query, setQuery] = useState('')
  const [results, setResults] = useState<Candidate[] | null>(null)
  const [searching, setSearching] = useState(false)
  const [picked, setPicked] = useState<Candidate | null>(null)
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const search = async () => {
    const text = query.trim()
    if (!text) return
    // "Title 2010" narrows by year, as in Add.
    const year = /\b(19|20)\d{2}$/.exec(text)
    setSearching(true); setError(''); setPicked(null)
    try {
      const name = year ? text.slice(0, year.index).trim() || text : text
      const rows = mediaType === 'movies'
        ? await moviesApi.lookupMovies(name, year ? Number(year[0]) : undefined)
        : await showsApi.lookupShows(name, year ? Number(year[0]) : undefined)
      setResults(rows.map((row) => ({ tmdbId: row.tmdbId, title: row.title, year: row.year, posterRef: row.posterRef, overview: row.overview })))
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'TMDB search failed.') }
    finally { setSearching(false) }
  }

  const block = async () => {
    if (!picked) return
    setBusy(true); setError('')
    try {
      await blocklistApi.blockTitle({ mediaType, tmdbId: picked.tmdbId, title: picked.title, year: picked.year, posterRef: picked.posterRef, reason })
      onBlocked()
    } catch (reason) {
      setError(reason instanceof ApiError && reason.code === 'TITLE_IN_LIBRARY'
        ? `${reason.message} Right-click it in ${mediaType === 'movies' ? 'Movies' : 'Shows'} and choose Add to Blocklist.`
        : reason instanceof Error ? reason.message : 'Could not add it to the Blocklist.')
      setBusy(false)
    }
  }

  return <Modal
    title={`Block a ${noun}`}
    eyebrow="BLOCKLIST"
    icon="blocklist"
    onClose={onClose}
    footer={<><span className="footer-state">{picked ? <>Blocks <strong>{picked.title}{picked.year ? ` (${picked.year})` : ''}</strong></> : `Choose the ${noun} to block`}</span>
      <Button variant="ghost" onClick={onClose}>Cancel</Button>
      <Button variant="danger" icon="blocklist" disabled={!picked || busy} onClick={() => void block()}>{busy ? 'Blocking…' : 'Add to Blocklist'}</Button></>}
  >
    <div className="block-title">
      <form className="block-title-search" onSubmit={(event) => { event.preventDefault(); void search() }}>
        <div className="search-field">
          <Input autoFocus value={query} onChange={(event) => setQuery(event.target.value)} placeholder={`Search TMDB for a ${noun}`} aria-label={`Search TMDB for a ${noun}`} />
          <ClearSearch value={query} onClear={() => setQuery('')} />
        </div>
        <Button variant="secondary" icon="search" type="submit" disabled={searching || !query.trim()}>{searching ? 'Searching…' : 'Search'}</Button>
      </form>
      {error && <div className="settings-note error-note"><Icon name="alert" size={15} /><span>{error}</span></div>}
      {results && (results.length
        ? <div className="block-title-results" role="radiogroup" aria-label={`${noun} to block`}>{results.map((item) => {
          const poster = tmdbPosterUrl(item.posterRef, 'w92')
          return <button key={item.tmdbId} type="button" role="radio" aria-checked={picked?.tmdbId === item.tmdbId} className={`block-title-result ${picked?.tmdbId === item.tmdbId ? 'selected' : ''}`} onClick={() => setPicked(item)}>
            <span className="blocklist-thumb">{poster ? <img src={poster} alt="" loading="lazy" referrerPolicy="no-referrer" /> : <Icon name={mediaType === 'movies' ? 'clapper' : 'tv-screen'} size={14} />}</span>
            <span><strong>{item.title}{item.year ? ` (${item.year})` : ''}</strong>{item.overview && <small>{item.overview}</small>}</span>
          </button>
        })}</div>
        : <p className="block-title-empty">No {noun}s matched.</p>)}
      {picked && <Input value={reason} maxLength={2000} onChange={(event) => setReason(event.target.value)} placeholder="Reason (optional)" aria-label="Reason" />}
    </div>
  </Modal>
}
