import { memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { cachedList, rememberList } from '../lib/listCache'
import { needsAttention, statusTone } from '../lib/status'
import { MovieDownloadWizard } from '../components/MovieDownloadWizard'
import { ChangeMatchModal } from '../components/ChangeMatchModal'
import { ReleaseEdition } from '../components/ReleaseEdition'
import { editionLabel, qualityMark } from '../lib/qualityMark'
import { releaseScoreBreakdown } from '../lib/releaseScore'
import { profileFormChanged, profileFormState } from '../lib/profileForm'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { Field, SettingsGroup } from '../components/settings'
import { Icon } from '../components/Icon'
import { Tooltip } from '../components/Tooltip'
import { usePlexAvailable } from '../components/Shell'
import { useRememberedState, useScrollMemory } from '../lib/libraryViewState'
import { useCurrentLibrary, useLibraries } from '../lib/libraries'
import { Badge, Button, ClearSearch, EmptyState, Input, Panel, Progress, Select } from '../components/ui'
import { LibraryHistoryModal } from '../components/LibraryHistoryModal'
import { LibraryContextMenu } from '../components/LibraryContextMenu'
import { RemoveTitlesModal } from '../components/RemoveTitlesModal'
import { TorrentHistoryPanel } from '../components/TorrentHistoryPanel'
import { CustomFiltersModal, LibraryFilterMenu, useCustomFilters } from '../components/CustomFilters'
import { movieFilterFields } from '../lib/libraryFilterFields'
import { moviesApi } from '../api/modules/movies'
import { settingsApi } from '../api/modules/settings'
import { systemApi } from '../api/modules/system'
import { upgradesApi } from '../api/modules/upgrades'
import { normalizeMediaView } from '../lib/uiState'
import { useLibrarySelection, type SelectionModifiers } from '../lib/useLibrarySelection'
import { SelectionBar, SelectCheck } from '../components/SelectionBar'
import { reuseUnchanged } from '../lib/reuseUnchanged'
import { VirtualGrid, useVirtualRows } from '../components/VirtualList'
import type { IncomingDownload, Library, MediaProfileSettings, Movie, MovieRelease, QualityDefinition, QualityProfile, ReconciliationEvidence, ReleaseState, TorrentArchiveItem, Tag } from '../types'
import { MonitorMark, NOT_IN_PLEX_FILTER, Page, PosterImage, QbitStatusBadge, defaultProfileLabel, formatEvidenceDate, libraryListEvents, missingFromPlex, useLiveLibraryRefresh } from './shared'
import { useLiveEvent } from '../lib/liveRefresh'
import { useUpgradeTargets } from '../lib/upgradeTargets'
import { UpgradeCheckButton } from '../components/UpgradeCheckButton'
import { useUpgradeChecks, type UpgradeCheckState } from '../lib/upgradeChecks'
import { useReplaceTargets } from '../lib/replaceTargets'
import { TitleMarks } from '../components/TitleMarks'
import { KodiHiddenMark, KodiVisibilityButton } from '../components/KodiVisibility'
import { KODI_HIDDEN_FILTER, useKodiConnected, useKodiVisibility } from '../lib/kodi'
import { useFreshLoad } from '../lib/freshness'
import { formatEta } from '../api/mappers/downloads'
import { IncomingReleaseRow, useLiveDownloads, withLiveUpdate } from '../components/IncomingDownload'

const moviesKey = (library: string, tag: string, sort: string) => `movies:${library}:${tag}:${sort}`

export function MoviesPage({ library }: { library?: Library } = {}) {
  const libraryId = library?.id ?? ''
  const [searchParams, setSearchParams] = useSearchParams()
  // The library as last loaded in this tab: shown at once on return.
  const [movies, setMovies] = useState<Movie[]>(() => cachedList<Movie>(moviesKey(libraryId, searchParams.get('tag') ?? '', 'title')) ?? [])
  const [tags, setTags] = useState<Tag[]>([])
  const [loading, setLoading] = useState(() => cachedList(moviesKey(libraryId, searchParams.get('tag') ?? '', 'title')) === undefined)
  const [partial, setPartial] = useState(false)
  // How many there are while only the first of them are loaded.
  const [partialTotal, setPartialTotal] = useState(0)
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [view, setView] = useState<'cards' | 'table'>(() => normalizeMediaView(window.localStorage.getItem('medialogue.movies.view')))
  // Kept for the tab, so returning from a movie finds the list as it was left.
  const viewKey = `movies:${libraryId}`
  const [filter, setFilter] = useRememberedState(`${viewKey}.filter`, 'All')
  const [sort, setSort] = useRememberedState(`${viewKey}.sort`, 'title')
  const [query, setQuery] = useRememberedState(`${viewKey}.query`, '')
  const plexAvailable = usePlexAvailable()
  const [historyOpen, setHistoryOpen] = useState(false)
  const [tagFilter, setTagFilter] = useState(searchParams.get('tag') ?? '')
  const [context, setContext] = useState<{ x: number; y: number } | null>(null)
  const [removing, setRemoving] = useState<string[] | null>(null)
  const [removeToBlocklist, setRemoveToBlocklist] = useState(false)
  const [cardBusy, setCardBusy] = useState<string | null>(null)
  const [filtersOpen, setFiltersOpen] = useState(false)
  const [editionOptions, setEditionOptions] = useState<string[]>([])
  useEffect(() => { void moviesApi.movieEditionOptions().then(setEditionOptions).catch(() => undefined) }, [])
  const filterFields = useMemo(() => movieFilterFields(editionOptions), [editionOptions])
  const customFilters = useCustomFilters('movies', filterFields, filter)
  // A saved filter deleted elsewhere leaves nothing to apply.
  useEffect(() => { if (customFilters.isCustom && customFilters.filters.length && !customFilters.active) setFilter('All') }, [customFilters.isCustom, customFilters.active, customFilters.filters.length])

  const applyMovies = (items: Movie[]) => {
    rememberList(moviesKey(libraryId, tagFilter, sort), items)
    setMovies((current) => reuseUnchanged(current, items))
    setPartial(false)
    setError('')
  }

  // Only the newest read, and none a change overtook, reaches the list.
  const fresh = useFreshLoad()
  const loadMovies = async () => {
    try { await fresh(() => moviesApi.movies('', tagFilter, sort, libraryId), applyMovies) }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not load movies.') }
    finally { setLoading(false) }
  }

  // Live events already trigger a reload, so the poll is only a fallback.
  useLiveLibraryRefresh(loadMovies, 60000, false, [...libraryListEvents, 'results.movies'])

  useEffect(() => {
    let alive = true
    const cached = cachedList<Movie>(moviesKey(libraryId, tagFilter, sort))
    if (cached) {
      setMovies((current) => reuseUnchanged(current, cached))
      setPartial(false)
      setLoading(false)
    }
    const load = async () => {
      if (!cached && (sort === 'title' || sort === '-title')) {
        let complete = false
        const applied = await fresh(() => moviesApi.firstMoviePage(tagFilter, sort, libraryId), (page) => {
          if (!alive) return
          complete = page.items.length === page.total
          if (complete) applyMovies(page.items)
          else {
            setMovies((current) => reuseUnchanged(current, page.items))
            setPartial(true)
            setPartialTotal(page.total)
            setError('')
          }
          setLoading(false)
        }).catch(() => true) // Fall back to the full list if the first request fails.
        if (!alive || !applied || complete) return
      }
      await fresh(() => moviesApi.movies('', tagFilter, sort, libraryId), (items) => { if (alive) applyMovies(items) })
    }
    load()
      .catch((reason) => { if (alive) setError(reason instanceof Error ? reason.message : 'Could not load movies.') })
      .finally(() => { if (alive) setLoading(false) })
    return () => { alive = false }
  }, [tagFilter, sort, libraryId])

  useEffect(() => {
    let alive = true
    moviesApi.tags().then((tagRows) => { if (alive) setTags(tagRows) }).catch(() => undefined)
    return () => { alive = false }
  }, [])

  const updateTagFilter = (value: string) => {
    setTagFilter(value)
    const next = new URLSearchParams(searchParams)
    if (value) next.set('tag', value); else next.delete('tag')
    setSearchParams(next, { replace: true })
  }


  const changeMovieView = (next: 'cards' | 'table') => {
    setView(next)
    window.localStorage.setItem('medialogue.movies.view', next)
  }

  const { targets: upgradeTargets, reload: reloadUpgradeTargets } = useUpgradeTargets('movies')
  const replaceTargets = useReplaceTargets('movies')
  const kodiConnected = useKodiConnected()
  const setKodiHidden = useKodiVisibility<Movie>('movies', setMovies, () => void loadMovies(), setMessage)
  // The buttons show how each check went, so only a failure needs words.
  const { states: upgradeChecks, check: checkUpgrades } = useUpgradeChecks({ mediaType: 'movies', reloadTargets: reloadUpgradeTargets, onFailure: setMessage })
  const checkTitle = (movie: Movie) => ({ key: movie.internalId ?? movie.id, resource: movie.id, title: movie.title })
  const onCheckUpgrade = useCallback((movie: Movie) => { void checkUpgrades([checkTitle(movie)]) }, [checkUpgrades])

  const runMovieCardAction = async (movie: Movie, action: 'plex' | 'monitor' | 'unmonitor') => {
    if (action === 'monitor' || action === 'unmonitor') {
      // The mark flips at once and is saved behind; waiting for the whole
      // library to reload made it look like the click did nothing. It is not
      // tied to the card's busy state, so a running upgrade check does not block it.
      const monitored = action === 'monitor'
      setMovies((current) => current.map((item) => item.id === movie.id ? { ...item, monitored } : item))
      try {
        await moviesApi.bulkMovies({ movie_ids: [movie.id], action })
        setMessage('')
      } catch (reason) {
        setMovies((current) => current.map((item) => item.id === movie.id ? { ...item, monitored: movie.monitored } : item))
        setMessage(reason instanceof Error ? reason.message : `Could not ${action} ${movie.title}.`)
      }
      void loadMovies()
      return
    }
    setCardBusy(movie.id)
    try {
      const accepted = action === 'plex'
        ? await moviesApi.recheckMoviePlex(movie.id)
        : await moviesApi.bulkMovies({ movie_ids: [movie.id], action })
      if ('job_id' in accepted) setMessage(`Plex recheck queued as job ${accepted.job_id.slice(0, 8)}….`)
      // Monitor/unmonitor needs no notice: the mark on the card already shows
      // the new state as soon as the reload lands.
      else setMessage('')
      await loadMovies()
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : `Could not ${action} ${movie.title}.`)
    } finally { setCardBusy(null) }
  }

  // Cards are memoised, so they get one stable handler that always calls the
  // latest version of the action.
  const cardActionRef = useRef(runMovieCardAction)
  cardActionRef.current = runMovieCardAction
  const onCardAction = useCallback((movie: Movie, action: 'plex' | 'monitor' | 'unmonitor') => cardActionRef.current(movie, action), [])

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase()
    return movies.filter((movie) => {
      const matchesFilter = customFilters.isCustom ? customFilters.matches(movie) : filter === 'All' || (filter === 'Problems' ? needsReview(movie) : filter === 'Unmonitored' ? movie.monitored === false : filter === KODI_HIDDEN_FILTER ? Boolean(movie.kodiHidden || library?.kodiHidden) : filter === NOT_IN_PLEX_FILTER ? missingFromPlex(movie.plex) : movie.status === filter)
      return matchesFilter && (!needle || movie.title.toLowerCase().includes(needle) || String(movie.year ?? '').includes(needle))
    })
  }, [movies, filter, query, library?.kodiHidden, customFilters.isCustom, customFilters.matches])
  useScrollMemory(viewKey, !loading && filtered.length > 0)
  const visibleIds = useMemo(() => filtered.map((movie) => movie.id), [filtered])
  const { selected, click: toggleSelected, focus, selectAll, clear } = useLibrarySelection(visibleIds, { enabled: !partial && !context && !historyOpen && !removing && !filtersOpen })
  const openContext = useCallback((event: React.MouseEvent, movieId: string) => {
    event.preventDefault()
    event.stopPropagation()
    focus(movieId)
    setContext({ x: event.clientX, y: event.clientY })
  }, [focus])
  return <Page title={library?.name ?? 'Movies'} subtitle="Your library, exactly where it was downloaded." action={<Button variant="secondary" icon="clock" onClick={() => setHistoryOpen(true)}>History</Button>}>
    {historyOpen && <LibraryHistoryModal mediaType="movies" onClose={() => setHistoryOpen(false)} />}
    <div className="toolbar"><div className="search-field"><Icon name="search" size={16} /><Input value={query} onChange={(event) => setQuery(event.target.value)} placeholder={`Search ${partial ? partialTotal : movies.length} ${movies.length === 1 ? 'movie' : 'movies'}…`} /><ClearSearch value={query} onClear={() => setQuery('')} /></div><SelectionBar count={selected.size} total={partial ? selected.size : filtered.length} noun="movie" onSelectAll={selectAll} onClear={clear} /><div className="toolbar-spacer" /><Select className="library-control" selectedPrefix="SORT" aria-label="Sort movies" value={sort} onChange={(event) => setSort(event.target.value)}><option value="title">Title A–Z</option><option value="-title">Title Z–A</option><option value="year">Year oldest</option><option value="-year">Year newest</option><option value="quality">Quality low–high</option><option value="-quality">Quality high–low</option><option value="last_observed">Last observed oldest</option><option value="-last_observed">Last observed newest</option><option value="problems">Problems fewest</option><option value="-problems">Problems most</option></Select><LibraryFilterMenu ariaLabel="Filter movies" value={filter} builtIn={['All', 'Downloading', 'Missing', 'Problems', 'Unmonitored', 'Present', ...(plexAvailable ? [NOT_IN_PLEX_FILTER] : []), ...(kodiConnected || filter === KODI_HIDDEN_FILTER ? [KODI_HIDDEN_FILTER] : [])]} custom={customFilters.filters} onChange={setFilter} onManage={() => setFiltersOpen(true)} /><div className="view-toggle"><button className={view === 'cards' ? 'selected' : ''} onClick={() => changeMovieView('cards')} aria-label="Card view"><Icon name="grid" size={16} /></button><button className={view === 'table' ? 'selected' : ''} onClick={() => changeMovieView('table')} aria-label="Table view"><Icon name="list" size={16} /></button></div></div>
    <div className="media-filter-row media-tag-filter">{tags.map((tag) => <button type="button" className={`filter-chip ${tagFilter === tag.name ? 'active' : ''}`} key={tag.id} onClick={() => updateTagFilter(tagFilter === tag.name ? '' : tag.name)}>{tag.name}</button>)}</div>
    {message && <div className="settings-note"><Icon name="info" size={16} /><span>{message}</span></div>}
    {partial && <div className="settings-note" role="status"><span>{error || 'Loading more movies…'}</span></div>}
    {error && !partial && <EmptyState title="Could not load the movie library" detail={error} />}
    {(!error || partial) && !loading && (view === 'cards' ? <VirtualGrid className="media-grid" items={filtered} itemKey={(movie) => movie.id} renderItem={(movie) => <MovieCard movie={movie} selected={selected.has(movie.id)} onToggle={toggleSelected} onContext={openContext} busy={cardBusy === movie.id} onAction={onCardAction} upgradeId={upgradeTargets.get(movie.internalId ?? movie.id)} upgradeState={upgradeChecks.get(movie.internalId ?? movie.id)} replaceKey={replaceTargets.get(movie.internalId ?? movie.id)} onCheckUpgrade={onCheckUpgrade} />} /> : <MovieTable items={filtered} selected={selected} partial={partial} onToggle={toggleSelected} onSelectAll={selectAll} onClear={clear} onContext={openContext} onTagClick={updateTagFilter} />)}
    {!error && !loading && !partial && !filtered.length && <EmptyState icon="clapper" title="No movies discovered yet" detail={tagFilter ? `No movies match the tag “${tagFilter}”.` : 'Add a Movie media folder, then scan it once to find your files.'} />}
    {context && <><div className="context-dismiss-layer" onClick={() => setContext(null)} onContextMenu={(event) => { event.preventDefault(); setContext(null) }} /><LibraryContextMenu position={context} count={selected.size} noun="movie" onRemove={() => { setRemoveToBlocklist(false); setRemoving([...selected]); setContext(null) }} onBlocklist={() => { setRemoveToBlocklist(true); setRemoving([...selected]); setContext(null) }} onCheckUpgrades={() => { void checkUpgrades(movies.filter((movie) => selected.has(movie.id)).map(checkTitle)); setContext(null) }} kodi={kodiConnected ? { hidden: movies.filter((movie) => selected.has(movie.id) && movie.kodiHidden).length, libraryName: library?.kodiHidden ? library.name : undefined, onSet: (hidden) => { void setKodiHidden(movies.filter((movie) => selected.has(movie.id)), hidden); setContext(null) } } : undefined} onClear={() => { clear(); setContext(null) }} /></>}
    {filtersOpen && <CustomFiltersModal mediaType="movies" noun="movies" filters={customFilters.filters} fields={filterFields} items={movies} onChanged={customFilters.setFilters} onApply={setFilter} onClose={() => setFiltersOpen(false)} />}
    {removing && <RemoveTitlesModal kind="movie" ids={removing} blocklist={removeToBlocklist} onClose={() => setRemoving(null)} onDone={(text) => { setRemoving(null); clear(); setMessage(text); void loadMovies() }} />}
  </Page>
}

function MovieTagChips({ movie, onTagClick }: { movie: Movie; onTagClick?: (tag: string) => void }) {
  if (!movie.tags?.length) return null
  return <div className="tag-chip-row">{movie.tags.map((tag) => <span key={tag.id} className="tag-chip" role={onTagClick ? 'button' : undefined} tabIndex={onTagClick ? 0 : undefined} onClick={(event) => { if (!onTagClick) return; event.preventDefault(); event.stopPropagation(); onTagClick(tag.name) }} onKeyDown={(event) => { if (onTagClick && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); onTagClick(tag.name) } }}>{tag.name}</span>)}</div>
}

const needsReview = (movie: Movie) => movie.status === 'Duplicate' || (movie.problemCount ?? 0) > 0

const MovieCard = memo(function MovieCard({ movie, selected, onToggle, onContext, busy, onAction, upgradeId, upgradeState, replaceKey, onCheckUpgrade }: { movie: Movie; selected: boolean; onToggle: (id: string, modifiers?: SelectionModifiers) => void; onContext: (event: React.MouseEvent, id: string) => void; busy: boolean; onAction: (movie: Movie, action: 'plex' | 'monitor' | 'unmonitor') => Promise<void>; upgradeId?: string; upgradeState?: UpgradeCheckState; replaceKey?: string; onCheckUpgrade: (movie: Movie) => void }) {
  const plexAvailable = usePlexAvailable()
  const tier = qualityMark(movie.quality)
  const edition = editionLabel(movie.edition)
  const run = (action: 'plex' | 'monitor' | 'unmonitor') => (event: React.MouseEvent) => { event.preventDefault(); event.stopPropagation(); void onAction(movie, action) }
  return <article className={`media-card ${selected ? 'media-selected' : ''} ${needsAttention(movie.status) ? 'media-attention' : ''}`} onContextMenu={(event) => onContext(event, movie.id)}>
    <SelectCheck checked={selected} label={movie.title} onToggle={(modifiers) => onToggle(movie.id, modifiers)} />
    <Link className="media-card-link" to={`/movies/${movie.id}`} onMouseDown={(event) => { if (event.shiftKey) event.preventDefault() }} onClick={(event) => { if (event.ctrlKey || event.metaKey || event.shiftKey) { event.preventDefault(); onToggle(movie.id, event) } }}>
      <div className={`poster poster-${movie.id} ${movie.poster ? 'poster-has-image' : 'poster-empty'}`}><PosterImage reference={movie.poster} title={movie.title} size="w342" />{!movie.poster && <span className="poster-fallback-title">{movie.title}</span>}{movie.incomingKind && <span className="poster-progress" aria-hidden="true"><span style={{ width: `${movie.incomingProgress ?? 0}%` }} /></span>}{movie.incomingKind && <Tooltip asChild content={`${movie.incomingKind === 'replacement' ? 'Downloading a replacement' : 'Downloading'} · ${Math.round(movie.incomingProgress ?? 0)}%`}><span className="incoming-mark" aria-label={`${movie.incomingKind === 'replacement' ? 'Downloading a replacement' : 'Downloading'}, ${Math.round(movie.incomingProgress ?? 0)}%`}><Icon name="download" size={13} /><span>{Math.round(movie.incomingProgress ?? 0)}%</span></span></Tooltip>}<span className="poster-marks"><span className="media-card-actions" aria-label={`Actions for ${movie.title}`}><UpgradeCheckButton title={movie.title} candidateId={upgradeId} state={upgradeState} onCheck={() => onCheckUpgrade(movie)} />{plexAvailable && <Tooltip asChild content="Recheck Plex"><button className="icon-button" aria-label={`Recheck Plex for ${movie.title}`} disabled={busy} onClick={run('plex')}><Icon name="refresh" size={13} /></button></Tooltip>}</span><TitleMarks title={movie.title} problems={movie.problemCount ?? 0} replaceKey={replaceKey} />{movie.kodiHidden && <KodiHiddenMark />}<MonitorMark monitored={movie.monitored !== false} title={movie.title} onToggle={(next) => void onAction(movie, next ? 'monitor' : 'unmonitor')} /></span></div>
      <div className="media-card-body"><div className="media-card-meta"><QbitStatusBadge status={movie.torrentStatus} compact />{plexAvailable && <Tooltip content={`Plex ${movie.plex}`}><Badge tone={statusTone(movie.plex)} className="media-card-secondary-badge">Plex</Badge></Tooltip>}</div><div className="media-card-title"><strong>{movie.title}</strong>{/* An edition is long enough that sharing a row with the tier truncated one
        of them, so it takes the year's row and the tier drops to its own. */}
        <span className="media-card-sub">{movie.year || 'Year unknown'}{edition && <em className="media-card-quality">{edition}</em>}{!edition && tier && <em className="media-card-quality">{tier}</em>}</span>{edition && tier && <span className="media-card-sub media-card-tier">{tier}</span>}</div></div>
    </Link>
  </article>
})

function MovieTable({ items, selected, partial, onToggle, onSelectAll, onClear, onContext, onTagClick }: { items: Movie[]; selected: Set<string>; partial: boolean; onToggle: (id: string, modifiers?: SelectionModifiers) => void; onSelectAll: () => void; onClear: () => void; onContext: (event: React.MouseEvent, id: string) => void; onTagClick: (tag: string) => void }) {
  const plexAvailable = usePlexAvailable()
  const rows = useVirtualRows(items, plexAvailable ? 8 : 7)
  return <Panel className="table-panel"><table className="data-table media-table"><thead><tr>
    <th className="select-cell">{!partial && <SelectCheck inline checked={items.length > 0 && selected.size === items.length} mixed={selected.size > 0 && selected.size < items.length} label="all movies" onToggle={() => selected.size ? onClear() : onSelectAll()} />}</th>
    <th>Title</th><th>Edition</th><th>Quality</th><th>Status</th><th>qBittorrent</th>{plexAvailable && <th>Plex</th>}<th>Media folder</th>
  </tr></thead><tbody ref={rows.bodyRef}>{rows.before}{rows.visible.map((movie) => {
    const problems = movie.problemCount ?? 0
    return <tr key={movie.id} className={selected.has(movie.id) ? 'row-selected' : ''} onContextMenu={(event) => onContext(event, movie.id)} onMouseDown={(event) => { if (event.shiftKey) event.preventDefault() }} onClick={(event) => { if (event.ctrlKey || event.metaKey || event.shiftKey) { event.preventDefault(); onToggle(movie.id, event) } }}>
      <td className="select-cell"><SelectCheck inline checked={selected.has(movie.id)} label={movie.title} onToggle={(modifiers) => onToggle(movie.id, modifiers)} /></td>
      <td><div className="media-table-title">
        <span className={`table-poster poster-${movie.id}`}><PosterImage reference={movie.poster} title={movie.title} size="w92" /></span>
        <MonitorMark monitored={movie.monitored !== false} />
        {movie.kodiHidden && <KodiHiddenMark />}
        <Link className="media-table-name" to={`/movies/${movie.id}`}>{movie.title}</Link>
        <span className="media-table-year">{movie.year || ''}</span>
        <MovieTagChips movie={movie} onTagClick={onTagClick} />
      </div></td>
      {/* Blank unless the release names one: theatrical is the default and says nothing. */}
      <td className="media-table-edition">{movie.edition ?? ''}</td>
      <td className="media-table-quality">{movie.quality}</td>
      <td><span className="media-table-badges"><Badge tone={statusTone(movie.status)}>{movie.status}</Badge>{problems > 0 && <Badge tone="red">{problems} problem{problems === 1 ? '' : 's'}</Badge>}</span></td>
      <td><QbitStatusBadge status={movie.torrentStatus} showState /></td>
      {plexAvailable && <td><Badge tone={statusTone(movie.plex)}>{movie.plex}</Badge></td>}
      {/* The library's folder name; the full path is long and lives in the tooltip. */}
      <td className="media-table-folder">{movie.storageRoot ? <Tooltip content={<span className="download-path">{movie.location}</span>}><span>{movie.storageRoot}</span></Tooltip> : <span className="muted">—</span>}</td>
    </tr>
  })}{rows.after}</tbody></table></Panel>
}

function releaseStateHelp(state: ReleaseState): string {
  if (state === 'duplicate') return 'Another registered copy has the same edition. Remove one outside Medialogue and recheck.'
  if (state === 'conflict') return 'The evidence for this copy disagrees with another source.'
  if (state === 'missing') return 'The files were registered once but are not on disk now.'
  if (state === 'replaced') return 'A newer copy took over this slot. The old evidence is kept.'
  if (state === 'removed') return 'This copy is no longer part of the library.'
  return 'This copy is registered and present.'
}

function releaseStateTone(state: ReleaseState) {
  if (state === 'current') return 'green'
  if (state === 'missing' || state === 'replaced' || state === 'removed') return 'amber'
  if (state === 'duplicate' || state === 'conflict') return 'red'
  return 'neutral'
}

/** The server only takes an edition for a copy that is in the library and on disk. */
function canSetEdition(release: MovieRelease): boolean {
  return Boolean(release.id) && (release.state === 'current' || release.state === 'duplicate') && release.directories.some((item) => item.exists)
}

/** Whether a torrent for this copy is still loaded in a download client.
 *
 * The question before deleting a copy is "am I still seeding this", and the
 * answer already exists per release in the torrent history; it was only ever
 * shown grouped at the bottom of the page.
 */
function ReleaseEvidenceRow({ release, edition, onChangeMatch }: { release: MovieRelease; torrents?: TorrentArchiveItem[]; edition?: ReactNode; onChangeMatch?: () => void }) {
  const directory = release.directories.find((item) => item.exists) ?? release.directories[0]
  const folder = directory?.path.split(/[\\/]/).filter(Boolean).pop()
  const filename = directory?.mediaFilename
  // The file is usually the folder name with an extension on the end, so it only
  // earns its own line when it actually says something different.
  const separateFile = filename && folder && filename.replace(/\.[^.]+$/, '').toLowerCase() !== folder.toLowerCase() ? filename : undefined
  const score = release.currentCustomFormatScore
  const scoreChanged = release.originalCustomFormatScore !== undefined && score !== undefined && release.originalCustomFormatScore !== score
  const breakdown = releaseScoreBreakdown(release.parser)
  return <div className="release-evidence-row">
    <Tooltip asChild content={directory?.storageRoot ? `Media folder: ${directory.storageRoot}` : 'No media folder recorded'}>
      <div className={`release-icon ${directory?.storageRoot ? 'release-icon-labelled' : ''}`}>
        <Icon name="clapper" size={18} />
        {directory?.storageRoot && <span>{directory.storageRoot}</span>}
      </div>
    </Tooltip>
    <div className="release-main">
      <strong title={directory?.path}>{folder ?? release.name}</strong>
      {separateFile && <small>{separateFile}</small>}
    </div>
    {edition}
    {/* A number belongs in a column, not in a pill among the format tags: as a
        pill it read as another attribute of the release rather than as the
        figure you compare between releases. Hovering shows what built it. */}
    <Tooltip asChild placement="below" delay={250} content={<span className="cf-breakdown">
      <span className="cf-breakdown-head"><strong>Custom Formats</strong><small>{breakdown.profileName ?? 'Current profile'}</small></span>
      {breakdown.matched.length
        ? <span className="cf-breakdown-rows">
            {breakdown.matched.map((format) => <span key={format.id} className="cf-breakdown-row cf-breakdown-pair">
              <span>{format.name}</span>
              <b className={format.contribution > 0 ? 'cf-plus' : format.contribution < 0 ? 'cf-minus' : 'cf-zero'}>{format.contribution > 0 ? '+' : ''}{format.contribution}</b>
            </span>)}
          </span>
        : <small>No Custom Formats matched this release.</small>}
      <span className="cf-breakdown-row cf-breakdown-pair cf-breakdown-total">
        <span>Total</span>
        <b>{breakdown.total ?? score ?? 0}</b>
      </span>
      {scoreChanged && <small>Scored {release.originalCustomFormatScore} when downloaded.</small>}
    </span>}>
      <div className="release-score">
        <em>CF score</em>
        <strong className={score === undefined ? '' : score < 0 ? 'score-negative' : score > 0 ? 'score-positive' : 'score-zero'}>{score ?? '—'}</strong>
        {scoreChanged && <small>was {release.originalCustomFormatScore}</small>}
      </div>
    </Tooltip>
    {/* Only exceptions get called out on the right. Saying "current, 100%" on
        every healthy row taught nobody what either number meant. */}
    <div className="release-tags">
      <QbitStatusBadge status={release.torrentStatus} showState />
      {directory && !directory.exists && <Tooltip content="This folder was not found on disk at the last file check"><Badge tone="amber">File missing</Badge></Tooltip>}
      {release.state !== 'current' && <Tooltip content={releaseStateHelp(release.state)}><Badge tone={releaseStateTone(release.state) as 'green' | 'amber' | 'red' | 'neutral'}>{release.state}</Badge></Tooltip>}
      {release.confidence !== undefined && release.confidence < 100 && <Tooltip content="How sure Medialogue is that this release belongs to this movie"><Badge tone="amber">{Math.round(release.confidence)}% match</Badge></Tooltip>}
    </div>
    {onChangeMatch && <Tooltip asChild content="Change match: this release is another movie">
      <button type="button" className="icon-button release-rematch" aria-label={`Change match for ${release.name}`} onClick={onChangeMatch}><Icon name="external" size={14} /></button>
    </Tooltip>}
  </div>
}

function evidenceFromMovie(movie: Movie): ReconciliationEvidence[] {
  const evidence = [...(movie.problems ?? [])]
  const aggregate = movie.reconciliation
  if (aggregate?.qbitMediaDisagreement && !evidence.some((item) => item.code === 'QBIT_MEDIA_DISAGREEMENT')) evidence.push({ code: 'QBIT_MEDIA_DISAGREEMENT', title: 'qBittorrent / media disagreement', detail: 'qBittorrent reports a completed item but the expected media path is not present.', severity: 'high', source: 'qBittorrent + filesystem' })
  if ((aggregate?.rootOffline || movie.rootHealth === 'unavailable') && !evidence.some((item) => item.code === 'ROOT_OFFLINE')) evidence.push({ code: 'ROOT_OFFLINE', title: 'Media folder offline', detail: `${aggregate?.rootAffectedCount ?? movie.rootAffectedCount ?? 0} media items are affected; absence is not treated as Missing while the folder is offline.`, severity: 'high', source: 'Media folder' })
  return evidence
}

/** ``onSaved``: the page re-reads the movie, whose release scores the save re-evaluated. */
function MovieProfilePanel({ resourceId, onSaved }: { resourceId: string; onSaved?: () => void }) {
  const [settings, setSettings] = useState<MediaProfileSettings | null>(null)
  const [profiles, setProfiles] = useState<QualityProfile[]>([])
  const [qualities, setQualities] = useState<QualityDefinition[]>([])
  const [profileId, setProfileId] = useState('')
  const [minimumOverrideId, setMinimumOverrideId] = useState('')
  const [minimumScoreOverride, setMinimumScoreOverride] = useState('')
  const [overrides, setOverrides] = useState<Record<string, number>>({})
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const load = async () => {
    try {
      const [value, profileRows, qualityRows] = await Promise.all([settingsApi.movieProfileSettings(resourceId), settingsApi.qualityProfiles(), settingsApi.qualityDefinitions()])
      setSettings(value); setProfiles(profileRows); setQualities(qualityRows)
      const form = profileFormState(value)
      setProfileId(form.profileId)
      setMinimumOverrideId(form.minimumOverrideId)
      setMinimumScoreOverride(form.minimumScoreOverride)
      setOverrides(Object.fromEntries(value.customFormatScores.filter((item) => item.overrideScore !== undefined).map((item) => [item.customFormatId, item.overrideScore ?? 0])))
      setMessage('')
    } catch (reason) { setMessage(reason instanceof Error ? reason.message : 'Could not load profile settings.') }
  }
  useEffect(() => { void load() }, [resourceId])
  const save = async () => {
    setBusy(true); setMessage('Saving profile assignment…')
    try {
      const value = await settingsApi.saveMovieProfileSettings(resourceId, {
        quality_profile_id: profileId || null,
        minimum_quality_definition_override_id: minimumOverrideId || null,
        minimum_custom_format_score_override: minimumScoreOverride === '' ? null : Number(minimumScoreOverride),
        custom_format_score_overrides: overrides,
        expected_revision: settings?.revision ?? 0,
      })
      setSettings(value); setMessage('Profile saved. Stored release scores were re-evaluated.')
      onSaved?.()
    } catch (reason) { setMessage(reason instanceof Error ? reason.message : 'Could not save profile settings.') }
    finally { setBusy(false) }
  }
  const dirty = profileFormChanged(settings, { profileId, minimumOverrideId, minimumScoreOverride })
  return <Panel className="profile-panel">
    <div className="settings-form profile-form">
      <SettingsGroup>
        <Field label="Quality profile" help="Which profile ranks and scores releases for this movie.">
          <Select value={profileId} onChange={(event) => setProfileId(event.target.value)}>
            <option value="">{defaultProfileLabel(profiles)}</option>
            {profiles.map((profile) => <option value={profile.id} key={profile.id}>{profile.name}</option>)}
          </Select>
        </Field>
        <Field label="Minimum quality" help={settings?.minimumQuality ? `Currently ${settings.minimumQuality.name}${settings.minimumQualityOverridden ? ', set here' : ', from the profile'}.` : 'Releases below this are rejected for automatic selection.'}>
          <Select value={minimumOverrideId} onChange={(event) => setMinimumOverrideId(event.target.value)}>
            <option value="">Same as profile</option>
            {qualities.filter((quality) => (profiles.find((profile) => profileId ? profile.id === profileId : profile.isDefault)?.qualities ?? []).some((item) => item.id === quality.id)).map((quality) => <option value={quality.id} key={quality.id}>{quality.name}</option>)}
          </Select>
        </Field>
        <Field label="Minimum Custom Format score" help={settings?.minimumCustomFormatScore !== undefined ? `Currently ${settings.minimumCustomFormatScore}${settings.minimumCustomFormatScoreOverridden ? ', set here' : ', from the profile'}.` : 'Leave blank to use the profile’s own minimum.'}>
          <Input type="number" value={minimumScoreOverride} onChange={(event) => setMinimumScoreOverride(event.target.value)} placeholder={settings?.profileMinimumCustomFormatScore === undefined ? 'Same as profile' : `Same as profile (${settings.profileMinimumCustomFormatScore})`} />
        </Field>
      </SettingsGroup>
    </div>
    <div className="settings-footer">
      {message && <span className="footer-state">{message}</span>}
      <Button variant="primary" onClick={() => void save()} disabled={busy || !dirty}>{busy ? 'Saving…' : 'Save'}</Button>
    </div>
  </Panel>
}

export function MovieDetailPage({ id }: { id: string }) {
  const [detailSearchParams, setDetailSearchParams] = useSearchParams()
  const openSearchFromQuery = detailSearchParams.get('search') === '1'
  const plexAvailable = usePlexAvailable()
  const [movie, setMovie] = useState<Movie | null>(null)
  useCurrentLibrary(movie?.libraryId)
  const { libraries } = useLibraries()
  const movieLibrary = libraries?.find((item) => item.id === movie?.libraryId)
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [searchOpen, setSearchOpen] = useState(false)
  const [blocklisting, setBlocklisting] = useState(false)
  // Change match: the release whose row it was picked on.
  const [match, setMatch] = useState<MovieRelease | null>(null)
  const [editionOptions, setEditionOptions] = useState<string[]>([])
  useEffect(() => { void moviesApi.movieEditionOptions().then(setEditionOptions).catch(() => undefined) }, [])
  const navigate = useNavigate()
  useEffect(() => {
    if (!openSearchFromQuery) return
    setSearchOpen(true)
    // One-shot deep link: drop the flag so reloads and back-navigation do not
    // reopen the search dialog.
    setDetailSearchParams((current) => { const next = new URLSearchParams(current); next.delete('search'); return next }, { replace: true })
  }, [id, openSearchFromQuery, setDetailSearchParams])
  const fresh = useFreshLoad()
  const load = async (reportError = true) => {
    try { if (await fresh(() => moviesApi.movie(id), setMovie) && reportError) setError('') }
    catch (reason) { if (reportError) setError(reason instanceof Error ? reason.message : 'Movie not found.') }
  }
  useEffect(() => { void load() }, [id])
  // Progress moves the incoming card in place; anything else reloads the movie.
  useLiveLibraryRefresh(() => load(false), 15000, false, libraryListEvents)
  // Progress moves the download row in place, every couple of seconds.
  useLiveDownloads(movie?.incoming?.torrentId ? [movie.incoming.torrentId] : [], (update) => {
    setMovie((current) => current?.incoming ? { ...current, incoming: withLiveUpdate(current.incoming, update) } : current)
  })
  const setMonitored = async (monitored: boolean) => {
    setBusy(true); setMessage(monitored ? 'Monitoring…' : 'Unmonitoring…')
    try {
      await moviesApi.bulkMovies({ movie_ids: [id], action: monitored ? 'monitor' : 'unmonitor' })
      await load()
      setMessage(monitored ? 'Now monitored. Medialogue will look for upgrades.' : 'No longer monitored. Nothing is searched for automatically.')
    }
    catch (reason) { setMessage(reason instanceof Error ? reason.message : 'Could not change monitoring.') }
    finally { setBusy(false) }
  }
  const recheckPlex = async () => {
    setBusy(true); setMessage('Starting Plex recheck…')
    try {
      const accepted = await moviesApi.recheckMoviePlex(id)
      setMessage(`Plex recheck queued as job ${accepted.job_id.slice(0, 8)}…. You can follow it in Tasks.`)
      const [job] = await systemApi.waitForJobs([accepted.job_id])
      await load()
      const summary = job?.summary ?? {}
      const count = (key: string) => Number(summary[key] ?? 0)
      if (job?.state === 'completed') setMessage(`Plex recheck complete: ${count('matched_releases')} matched, ${count('not_found_releases')} not in Plex, ${count('multiple_version_releases')} multiple-version matches, ${count('conflict_releases')} conflicts.`)
      else if (job?.state === 'cancelled') setMessage('Plex recheck cancelled. No further Plex verification was performed.')
      else setMessage(`Plex recheck failed${job?.error ? `: ${job.error}` : '.'} Check Tasks for details.`)
    }
    catch (reason) { setMessage(reason instanceof Error ? reason.message : 'Could not start Plex recheck.') }
    finally { setBusy(false) }
  }
  const refreshEvidence = async () => {
    setBusy(true); setMessage('Rechecking files…')
    try {
      const refresh = await systemApi.runReconciliation()
      const jobIds = [...new Set([...(refresh.job_ids ?? []), ...(refresh.active_job_ids ?? [])].map(String))]
      const jobs = jobIds.length ? await systemApi.waitForJobs(jobIds) : []
      await load()
      const failures = jobs.filter((job) => job.state !== 'completed')
      if (failures.length) setMessage(`File check finished with ${failures.length} failed, cancelled, or interrupted job${failures.length === 1 ? '' : 's'}. Review Tasks for details.`)
      else if (refresh.uninitialized_root_ids?.length) setMessage(`File check complete. ${refresh.uninitialized_root_ids.length} media folder${refresh.uninitialized_root_ids.length === 1 ? ' was' : 's were'} skipped; scan ${refresh.uninitialized_root_ids.length === 1 ? 'it' : 'them'} once first.`)
      else if (!jobs.length) setMessage('Nothing needed rechecking. No files were changed.')
      else setMessage('Recheck complete. No files were changed.')
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : 'Could not recheck the files.')
    } finally { setBusy(false) }
  }
  if (error) return <Page title="Movie unavailable" subtitle={error}><EmptyState title="Could not load this movie" detail={error} /></Page>
  if (!movie) return <Page title="Loading movie" subtitle="Retrieving current and historical release state."><EmptyState title="Loading…" detail="Loading this movie." /></Page>
  const releases = movie.releasesDetail ?? []
  const evidence = evidenceFromMovie(movie)
  const currentReleases = releases.filter((release) => release.state === 'current' || release.state === 'duplicate' || release.state === 'conflict')
  const historyReleases = releases.filter((release) => release.state === 'replaced' || release.state === 'removed' || release.state === 'missing')
  const history = movie.recentEvents ?? []
  // Downloading shows as a row in Current releases, so the hero needn't say it too.
  const heroStatus = needsAttention(movie.status) && movie.status !== 'Downloading'
  const currentSummary = <div className="release-summary-row"><div className="release-icon"><Icon name="clapper" size={18} /></div><div className="release-main"><strong>{movie.quality}{movie.edition ? ` · ${movie.edition}` : ''}</strong><span>{movie.location}</span></div><Badge tone={statusTone(movie.status)}>{movie.status}</Badge></div>
  return <Page title={movie.title} subtitle={`${movie.year} · ${movie.tmdbId ? `TMDB ${movie.tmdbId}` : `Internal ID ${movie.id}`}`} back={`Back to ${movieLibrary?.name ?? 'Movies'}`} backTo={movieLibrary ? `/library/${movieLibrary.id}` : '/movies'} action={<Button variant="ghost" icon="blocklist" onClick={() => setBlocklisting(true)}>Add to Blocklist</Button>}>
    {message && <div className="settings-note"><Icon name="info" size={16} /><span>{message}</span></div>}
    {(movie.rootHealth === 'unavailable' || movie.reconciliation?.rootOffline) && <div className="reconciliation-banner reconciliation-banner-red"><Icon name="alert" size={17} /><div><strong>Media Folder Offline</strong><span>{movie.reconciliation?.rootAffectedCount ?? movie.rootAffectedCount ?? 0} media affected. Missing grace is held until the folder is reachable.</span></div></div>}
    <div className="detail-single">
      <div className="detail-top">
      <Panel className="detail-hero">
        <div className="detail-poster"><PosterImage reference={movie.poster} title={movie.title} /></div>
        <div className="detail-intro">
          <div className="detail-title-row">
            <h2>{movie.title} <span className="detail-year">({movie.year})</span></h2>
            {/* Monitoring is a state of the movie, so it reads and toggles beside the title. */}
            <div className="detail-states">
            <Tooltip content={movie.monitored === false ? 'Not watched for upgrades or problems. Click to monitor.' : 'Watched for upgrades and problems. Click to stop.'}>
              <button type="button" className={`detail-monitor ${movie.monitored === false ? 'off' : 'on'}`} disabled={busy}
                onClick={() => void setMonitored(movie.monitored === false)}>
                <Icon name={movie.monitored === false ? 'monitored-off' : 'monitored'} size={15} />
                {movie.monitored === false ? 'Unmonitored' : 'Monitored'}
              </button>
            </Tooltip>
            <KodiVisibilityButton mediaType="movies" title={movie} library={movieLibrary} onFailure={setMessage}
              onChange={(kodiHidden) => setMovie((current) => current ? { ...current, kodiHidden } : current)} />
            </div>
          </div>
          {/* Only states worth acting on, then the tags, on one row. */}
          {(heroStatus || plexAvailable || movie.tags?.length) ? <div className="badge-row detail-badges">
            {heroStatus && <Badge tone={statusTone(movie.status)}>{movie.status}</Badge>}
            {plexAvailable && <Badge tone={statusTone(movie.plex)}>Plex {movie.plex}</Badge>}
            {movie.tags?.map((tag) => <Link key={tag.id} className="tag-chip" to={`/movies?tag=${encodeURIComponent(tag.name)}`}>{tag.name}</Link>)}
          </div> : null}
          <p className="detail-description">{movie.overview ?? 'Your files are the source of truth. Rechecking never moves or deletes media, and old paths are kept.'}</p>
          <div className="detail-factline">
            <span>Last observed {formatEvidenceDate(movie.lastObservedAt)}</span>
            {movie.tmdbId ? <a href={`https://www.themoviedb.org/movie/${movie.tmdbId}`} target="_blank" rel="noreferrer">TMDB <Icon name="external" size={12} /></a> : null}
          </div>
          {/* Pinned to the bottom of the card. Change match lives on each release row. */}
          <div className="detail-actions">
            <Button variant="primary" icon="search" onClick={() => setSearchOpen(true)}>Interactive search</Button>
            <Button variant="secondary" icon="refresh" onClick={refreshEvidence} disabled={busy}>{busy ? 'Refreshing…' : 'Refresh evidence'}</Button>
            {plexAvailable && <Button variant="secondary" icon="plex" onClick={recheckPlex} disabled={busy}>{busy ? 'Checking Plex…' : 'Recheck Plex'}</Button>}
          </div>
        </div>
      </Panel>
      <MovieProfilePanel resourceId={id} onSaved={() => void load(false)} />
      </div>
      {/* Problems appear only when there are problems. A titled panel saying
          nothing is wrong was the common case and pure furniture. */}
      {evidence.length > 0 && <Panel title="Problems" note={`${evidence.length} NEED ATTENTION`}>
        {evidence.map((item, index) => <div className="problem-mini problem-mini-alert" key={item.id ?? `${item.code}-${index}`}>
          <div className={`problem-icon severity-${item.severity}`}><Icon name="alert" size={14} /></div>
          <div><strong>{item.title}</strong><span>{item.detail}</span></div>
        </div>)}
      </Panel>}
      {/* A download on its way leads the panel; with nothing on disk yet it is all there is. */}
      <Panel title="Current releases">{movie.incoming && <IncomingReleaseRow incoming={movie.incoming} />}{currentReleases.length ? currentReleases.map((release) => <ReleaseEvidenceRow key={release.id || release.name} release={release} torrents={movie.torrentHistory} edition={canSetEdition(release) ? <ReleaseEdition movieId={id} release={release} options={editionOptions} onSaved={(text) => { setMessage(text); void load(false) }} onError={setMessage} /> : release.edition ? <Badge tone="neutral">{release.edition}</Badge> : undefined} onChangeMatch={release.id ? () => setMatch(release) : undefined} />) : !movie.incoming && currentSummary}</Panel>
      <Panel title="Release history">{history.length ? history.map((event, index) => <div className="history-row" key={event.id ?? `${event.type}-${index}`}><span className="history-line" /><div><strong>{event.message}</strong><span>{formatEvidenceDate(event.createdAt)}</span></div><Badge tone={event.type.includes('replaced') ? 'purple' : event.type.includes('duplicate') || event.type.includes('conflict') ? 'red' : 'neutral'}>{event.type.replaceAll('.', ' ')}</Badge></div>) : historyReleases.map((release) => <div className="history-row" key={release.id || release.name}><span className="history-line" /><div><strong>{release.name}</strong><span>{release.state} · first observed {formatEvidenceDate(release.firstSeenAt)}</span></div><Badge tone={releaseStateTone(release.state) as 'green' | 'amber' | 'red' | 'neutral'}>Release</Badge></div>)}{!history.length && !historyReleases.length && <div className="history-empty">No persisted release events yet. New replacement and reappearance events will appear here.</div>}</Panel>
      <TorrentHistoryPanel items={movie.torrentHistory} noun="movie" />
    </div>
    {blocklisting && <RemoveTitlesModal kind="movie" ids={[id]} blocklist onClose={() => setBlocklisting(false)} onDone={(text, tone) => {
      setBlocklisting(false)
      if (tone === 'error') { setMessage(text); return }
      navigate(movieLibrary ? `/library/${movieLibrary.id}` : '/movies')
    }} />}
    {searchOpen && <MovieDownloadWizard
      movie={{ tmdbId: movie.tmdbId ?? 0, title: movie.title, year: movie.year, poster: movie.poster, overview: movie.overview }}
      existing={{
        id,
        folderCategory: movie.folderCategory,
        currentReleases: releases.filter((release) => release.state === 'current').map((release) => release.name),
      }}
      onBack={() => setSearchOpen(false)}
      onClose={() => setSearchOpen(false)}
      onComplete={(_movieId, outcome) => {
        setSearchOpen(false)
        setMessage(outcome.replaces
          ? `Sent ${outcome.release} to ${outcome.clientName}. It replaces ${outcome.replaces} once it is downloaded.`
          : `Sent ${outcome.release} to ${outcome.clientName}.`)
        void load()
      }}
    />}
    {match && <ChangeMatchModal
      movie={{ id: movie.id, title: movie.title, year: movie.year, tmdbId: movie.tmdbId }}
      releases={[match]}
      onClose={() => setMatch(null)}
      onDone={(outcome) => {
        setMatch(null); setMessage(outcome.message)
        // This movie is gone: show the one the releases went to.
        if (outcome.sourceRemoved) navigate(`/movies/${outcome.movieId}`, { replace: true })
        else void load()
      }}
    />}
  </Page>
}
