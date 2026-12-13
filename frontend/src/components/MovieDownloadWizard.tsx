import { useEffect, useState } from 'react'
import { integrationsApi } from '../api/modules/integrations'
import { moviesApi } from '../api/modules/movies'
import { searchApi } from '../api/modules/search'
import { settingsApi } from '../api/modules/settings'
import type { DownloadClient, DownloadClientCategory, InteractiveSearchJob, QualityProfile } from '../types'
import { Icon } from './Icon'
import { Button, Segmented, Select } from './ui'
import { SearchIndexerStatus } from './SearchIndexerStatus'
import { ReleaseResults, formatBytes } from './ReleaseResults'
import { DownloadClientField } from './DownloadClientField'
import { MediaFolderStep, useMediaFolderChoice } from './MediaFolderStep'
import imdbLogo from '../assets/imdb.svg'

type MovieChoice = {
  tmdbId: number
  title: string
  year?: number
  poster?: string
  overview?: string
  imdbId?: string
  imdbRating?: number
  imdbVotes?: number
}

function posterUrl(reference?: string) {
  if (!reference) return undefined
  if (reference.startsWith('http')) return reference
  return `https://image.tmdb.org/t/p/w185${reference.startsWith('/') ? reference : `/${reference}`}`
}

/** A movie already in the library: it is searched with its own Quality Profile,
 * a grab attaches to it, and a release of the same edition can replace its file. */
type ExistingMovie = {
  id: string
  /** The category of the movie's media folder, picked first when the client has it. */
  folderCategory?: string
  /** The movie's current files, named for the replace choice. */
  currentReleases: string[]
}

export type MovieDownloadOutcome = {
  movieId: string
  release: string
  clientName: string
  /** The current release the download replaces once it is in. */
  replaces?: string | null
}

export function MovieDownloadWizard({ movie, existing, onBack, onClose, onComplete }: {
  movie: MovieChoice
  existing?: ExistingMovie
  onBack: () => void
  onClose: () => void
  onComplete: (movieId: string, outcome: MovieDownloadOutcome) => void
}) {
  const [profiles, setProfiles] = useState<QualityProfile[]>([])
  const [clients, setClients] = useState<DownloadClient[]>([])
  const [profileId, setProfileId] = useState('')
  const [clientId, setClientId] = useState('')
  const [categories, setCategories] = useState<DownloadClientCategory[]>([])
  const [category, setCategory] = useState('')
  const [setupLoading, setSetupLoading] = useState(true)
  const [categoryLoading, setCategoryLoading] = useState(false)
  const [clientReload, setClientReload] = useState(0)
  const [step, setStep] = useState<'folder' | 'setup' | 'search'>(existing ? 'setup' : 'folder')
  const folderChoice = useMediaFolderChoice('movies')
  // A movie in the library stays in the folder its files are in.
  const folders = existing ? { ...folderChoice, choosable: false, folder: undefined } : folderChoice
  const [replaceSameEdition, setReplaceSameEdition] = useState(false)
  const [jobId, setJobId] = useState('')
  const [searchedProfileId, setSearchedProfileId] = useState('')
  const [job, setJob] = useState<InteractiveSearchJob | null>(null)
  const [selectedResultId, setSelectedResultId] = useState('')
  const [error, setError] = useState('')
  const [starting, setStarting] = useState(false)

  useEffect(() => {
    let alive = true
    setSetupLoading(true)
    Promise.all([settingsApi.qualityProfiles(), integrationsApi.downloadClients()])
      .then(([profileRows, clientRows]) => {
        if (!alive) return
        const movieClients = clientRows.filter((client) => client.enabled && client.scope === 'movies')
        setProfiles(profileRows)
        setClients(movieClients)
        setProfileId((current) => current || profileRows[0]?.id || '')
        setClientId((current) => current || movieClients[0]?.id || '')
        setError(profileRows.length || existing ? (movieClients.length ? '' : 'Configure an enabled Movies qBittorrent client before downloading a movie.') : 'Create a Movie Quality Profile before downloading a movie.')
      })
      .catch((reason) => setError(reason instanceof Error ? reason.message : 'Could not load download settings.'))
      .finally(() => { if (alive) setSetupLoading(false) })
    return () => { alive = false }
  }, [])

  const selectedClient = clients.find((client) => client.id === clientId)
  const selectedCategory = categories.find((item) => item.name === category)
  const folderCategory = existing ? existing.folderCategory : folders.folder?.category

  // With one media folder (or none) there is nothing to pick.
  useEffect(() => {
    if (!folders.loading && !folders.choosable) setStep((current) => current === 'folder' ? 'setup' : current)
  }, [folders.loading, folders.choosable])

  useEffect(() => {
    if (!clientId) { setCategories([]); setCategory(''); return }
    let alive = true
    setCategoryLoading(true)
    setError('')
    integrationsApi.downloadClientCategories(clientId)
      .then((rows) => {
        if (!alive) return
        setCategories(rows)
        // The folder's category first, then the client's own default.
        const next = [folderCategory, selectedClient?.category].find((name) => name && rows.some((item) => item.name === name))
          || rows.find((item) => item.isDefault)?.name || rows[0]?.name || ''
        setCategory(next)
        if (!rows.length) setError('This qBittorrent instance has no categories. Create a category in qBittorrent before continuing.')
      })
      .catch((reason) => {
        if (!alive) return
        setCategories([]); setCategory('')
        setError(reason instanceof Error ? reason.message : 'Could not load qBittorrent categories.')
      })
      .finally(() => { if (alive) setCategoryLoading(false) })
    return () => { alive = false }
  }, [clientId, selectedClient?.category, folderCategory, clientReload])

  useEffect(() => {
    if (!jobId || step !== 'search') return
    let alive = true
    let timer = 0
    const refresh = async () => {
      try {
        const value = await searchApi.searchJob(jobId)
        if (!alive) return
        setJob(value)
        if (value.status === 'failed') setError(String(value.error?.message ?? 'Interactive search failed.'))
        if (!['completed', 'failed', 'cancelled', 'interrupted'].includes(value.status)) timer = window.setTimeout(() => void refresh(), 700)
      } catch (reason) {
        if (alive) setError(reason instanceof Error ? reason.message : 'Could not refresh search results.')
      }
    }
    void refresh()
    return () => { alive = false; if (timer) window.clearTimeout(timer) }
  }, [jobId, step])

  // An existing movie is searched with its own profile, not the one picked here.
  const searchProfile = existing ? 'existing' : profileId

  const search = async (force = false) => {
    if (!searchProfile || !clientId || !category) return
    if (!force && jobId && searchedProfileId === searchProfile) {
      setError('')
      setStep('search')
      return
    }
    setStarting(true); setError(''); setJob(null); setSelectedResultId('')
    try {
      const accepted = existing
        ? await moviesApi.startMovieSearch(existing.id)
        : await moviesApi.startUnattachedMovieSearch(movie.tmdbId, profileId)
      setJobId(String(accepted.job_id))
      setSearchedProfileId(searchProfile)
      setStep('search')
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not start interactive search.')
    } finally { setStarting(false) }
  }

  useEffect(() => {
    if (step !== 'search' || !searchProfile || searchedProfileId === searchProfile) return
    void search()
  }, [searchProfile, step, searchedProfileId])

  const selectedResult = job?.results.find((result) => result.id === selectedResultId)
  const canSearch = Boolean(searchProfile && clientId && category && !setupLoading && !categoryLoading)

  const startDownload = async () => {
    if (!selectedResult || !clientId || !category || !selectedResult.qualityAllowed) return
    setStarting(true); setError('')
    try {
      const response = await searchApi.downloadSearchResult(selectedResult.id, existing
        ? { download_client_id: clientId, category, replace_same_edition: replaceSameEdition }
        : { download_client_id: clientId, category, storage_root_id: folders.folder?.id ?? null })
      if (!response.movie_id) throw new Error('qBittorrent accepted the release, but no movie was created.')
      onComplete(response.movie_id, {
        movieId: response.movie_id,
        release: selectedResult.title,
        clientName: response.client_name || selectedClient?.name || 'qBittorrent',
        replaces: response.replaces_release,
      })
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not start this download.')
    } finally { setStarting(false) }
  }

  return <div className="modal-backdrop" onClick={onClose}>
    <div className="wizard-modal" role="dialog" aria-modal="true" aria-label={`${existing ? 'Search for' : 'Acquire'} ${movie.title}`} onClick={(event) => event.stopPropagation()}>
      <header className="wizard-head">
        <div className="wizard-title-block">
          <h2>{movie.title}{movie.year ? <span> ({movie.year})</span> : null}</h2>
        </div>
        {step === 'search' && !existing && <label className="wizard-profile">
          <span>Quality Profile</span>
          <Select
            value={profileId}
            aria-label="Quality Profile"
            disabled={starting}
            onChange={(event) => setProfileId(event.target.value)}
          >{profiles.map((profile) => <option key={profile.id} value={profile.id}>{profile.name}</option>)}</Select>
        </label>}
        <nav className="wizard-steps" aria-label="Download steps">
          {folders.choosable && <button
            type="button"
            className={step === 'folder' ? 'active' : ''}
            aria-current={step === 'folder' ? 'step' : undefined}
            onClick={() => { setStep('folder'); setError('') }}
          ><i>1</i>Media folder</button>}
          <button
            type="button"
            className={step === 'setup' ? 'active' : ''}
            aria-current={step === 'setup' ? 'step' : undefined}
            onClick={() => { setStep('setup'); setError('') }}
          ><i>{folders.choosable ? 2 : 1}</i>Setup</button>
          <button
            type="button"
            className={step === 'search' ? 'active' : ''}
            aria-current={step === 'search' ? 'step' : undefined}
            disabled={!canSearch || starting}
            onClick={() => void search()}
          ><i>{folders.choosable ? 3 : 2}</i>Select release</button>
        </nav>
        <button className="icon-button" type="button" onClick={onClose} aria-label="Close"><Icon name="close" size={18} /></button>
      </header>

      {step !== 'search' ? <div className="wizard-setup">
        <aside className="wizard-movie-card">
          <div className="wizard-poster">{posterUrl(movie.poster) ? <img src={posterUrl(movie.poster)} alt="" /> : <Icon name="clapper" size={28} />}</div>
          <div><strong className="wizard-title-line">{movie.title}{movie.imdbRating != null && <span className="wizard-imdb-rating"><img src={imdbLogo} alt="IMDb" /> {movie.imdbRating.toFixed(1)}{movie.imdbVotes != null ? ` · ${movie.imdbVotes.toLocaleString()} Ratings` : ''}</span>}</strong><span>{movie.year || 'Year unknown'}{movie.tmdbId ? ` · TMDB ${movie.tmdbId}` : ''}</span>{movie.overview && <p>{movie.overview}</p>}</div>
        </aside>
        {step === 'folder' ? <section className="wizard-form">
          <MediaFolderStep groups={folders.groups} loading={folders.loading} value={folders.folderId} onChange={folders.setFolderId} />
        </section> : <section className="wizard-form">
          {!existing && <div className="wizard-box"><label><span className="field-label">Quality Profile</span><Select value={profileId} onChange={(event) => setProfileId(event.target.value)} disabled={setupLoading}>{profiles.map((profile) => <option key={profile.id} value={profile.id}>{profile.name}</option>)}</Select><small>Controls quality ordering and Custom Format scoring for this search.</small></label></div>}
          <div className="wizard-destination"><DownloadClientField
            clients={clients}
            clientId={clientId}
            scope="movies"
            disabled={setupLoading}
            onChange={setClientId}
            onRefreshed={(rows) => { setClients(rows); setClientReload((value) => value + 1) }}
          /><label><span className="field-label">Category</span><Select value={category} onChange={(event) => setCategory(event.target.value)} disabled={!clientId || categoryLoading}>{categoryLoading && <option value="">Loading categories…</option>}{!categoryLoading && categories.map((item) => <option key={item.name} value={item.name}>{item.name}{item.isDefault ? ' · default' : ''}</option>)}</Select></label><div className="wizard-destination-path"><span>Save path</span><strong>{selectedCategory?.resolvedSavePath || (categoryLoading ? 'Loading…' : 'Unavailable')}</strong>{selectedCategory && !selectedCategory.savePath && <small>Uses the qBittorrent default download directory because this category has no explicit path.</small>}</div></div>
          {existing && <div className="wizard-box"><div className="wizard-field">
            <span className="field-label">Replace current file</span>
            <Segmented ariaLabel="Replace current file" value={replaceSameEdition ? 'on' : 'off'} disabled={starting} onChange={(next) => setReplaceSameEdition(next === 'on')} options={[{ value: 'off', label: 'Off' }, { value: 'on', label: 'On' }]} />
            <small>{existing.currentReleases.length
              ? <>When the release is the same edition as {existing.currentReleases.length === 1 ? <strong>{existing.currentReleases[0]}</strong> : 'a current file'}, that file is deleted once the new one is downloaded, as an upgrade does. Another edition is downloaded beside it.</>
              : 'This movie has no file yet, so there is nothing to replace.'}</small>
          </div></div>}
          {error && <div className="settings-note error-note"><Icon name="alert" size={15} /><span>{error}</span></div>}
        </section>}
      </div> : <div className="wizard-search">
        {error && <div className="settings-note error-note"><Icon name="alert" size={15} /><span>{error}</span></div>}
        <SearchIndexerStatus job={job} />
        <ReleaseResults
          results={job?.results ?? []}
          selectedId={selectedResultId}
          onSelect={setSelectedResultId}
          label="Torrent search results"
          onRefresh={() => void search(true)}
          refreshing={starting}
          empty={job && ['completed', 'failed'].includes(job.status) ? 'No releases were returned.' : 'Searching configured indexers…'}
        />
      </div>}

      <footer className="wizard-foot">
        {step === 'search' && job
          ? <span className="wizard-foot-count">{job.resultTotal} Torrent{job.resultTotal === 1 ? '' : 's'} found</span>
          : null}
        <span>{step === 'folder'
          ? folders.folder ? <>Adds the movie to <strong>{folders.folder.library_name}</strong></> : null
          : step === 'setup'
          ? existing ? (replaceSameEdition ? 'A release of the same edition replaces the current file.' : 'The download sits beside the current file.') : 'Nothing is added to your library until the download starts.'
          : selectedResult
            ? <>Downloading to <strong>{selectedClient?.name} / {category}</strong> · {formatBytes(selectedResult.size)}{existing && replaceSameEdition ? ' · replaces the same edition' : ''}</>
            : job?.status === 'completed' ? null : 'Results appear as each indexer finishes.'}</span>
        <div>{step === 'folder' ? <><Button variant="secondary" type="button" onClick={onBack}>Back</Button><Button variant="primary" type="button" disabled={folders.loading || !folders.folder} onClick={() => setStep('setup')}>Continue</Button></>
          : step === 'setup' ? <><Button variant="secondary" type="button" onClick={folders.choosable ? () => setStep('folder') : onBack}>Back</Button><Button variant="primary" type="button" disabled={!canSearch || starting} onClick={() => void search()}>{starting ? 'Starting…' : (jobId && searchedProfileId === searchProfile ? 'Return to results' : 'Search releases')}</Button></> : <><Button variant="secondary" type="button" onClick={() => { setStep('setup'); setError('') }}>Back</Button><Button variant="primary" type="button" disabled={!selectedResult || !selectedResult.qualityAllowed || starting} onClick={() => void startDownload()}>{starting ? 'Starting download…' : existing && replaceSameEdition ? 'Download and replace' : 'Start Download'}</Button></>}</div>
      </footer>
    </div>
  </div>
}
