import { useEffect, useState } from 'react'
import { integrationsApi } from '../api/modules/integrations'
import { searchApi } from '../api/modules/search'
import { showsApi } from '../api/modules/shows'
import type { DownloadClient, DownloadClientCategory, InteractiveSearchJob } from '../types'
import { Icon } from './Icon'
import { Button, Segmented, Select } from './ui'
import { SearchIndexerStatus } from './SearchIndexerStatus'
import { ReleaseResults, formatBytes } from './ReleaseResults'
import { DownloadClientField } from './DownloadClientField'

function posterUrl(reference?: string) {
  if (!reference) return undefined
  if (reference.startsWith('http')) return reference
  return `https://image.tmdb.org/t/p/w185${reference.startsWith('/') ? reference : `/${reference}`}`
}

export type SeasonDownloadOutcome = {
  release: string
  clientName: string
  /** Set when the pack replaces the season's current files once it is in. */
  replaces?: string | null
}

/** Interactive search for one season of a show in the library: Setup, then
 * Select release, the same two steps as the other download windows. A season
 * pack can replace the season's current files, as an Upgrade Media action does. */
export function SeasonDownloadWizard({ show, season, onClose, onComplete }: {
  show: { title: string; year?: number; poster?: string; overview?: string; tmdbId?: number; folderCategory?: string }
  season: { id: string; label: string; episodeCount: number; presentCount: number; currentReleases: string[] }
  onClose: () => void
  onComplete: (outcome: SeasonDownloadOutcome) => void
}) {
  const [clients, setClients] = useState<DownloadClient[]>([])
  const [clientId, setClientId] = useState('')
  const [categories, setCategories] = useState<DownloadClientCategory[]>([])
  const [category, setCategory] = useState('')
  const [setupLoading, setSetupLoading] = useState(true)
  const [categoryLoading, setCategoryLoading] = useState(false)
  const [clientReload, setClientReload] = useState(0)
  const [step, setStep] = useState<'setup' | 'search'>('setup')
  const [replace, setReplace] = useState(false)
  const [jobId, setJobId] = useState('')
  const [job, setJob] = useState<InteractiveSearchJob | null>(null)
  const [selectedResultId, setSelectedResultId] = useState('')
  const [error, setError] = useState('')
  const [starting, setStarting] = useState(false)
  const hasFiles = season.currentReleases.length > 0

  useEffect(() => {
    let alive = true
    setSetupLoading(true)
    integrationsApi.downloadClients()
      .then((rows) => {
        if (!alive) return
        const showClients = rows.filter((client) => client.enabled && client.scope === 'shows')
        setClients(showClients)
        setClientId((current) => current || showClients[0]?.id || '')
        setError(showClients.length ? '' : 'Configure an enabled Shows qBittorrent client before downloading a season.')
      })
      .catch((reason) => setError(reason instanceof Error ? reason.message : 'Could not load download settings.'))
      .finally(() => { if (alive) setSetupLoading(false) })
    return () => { alive = false }
  }, [])

  const selectedClient = clients.find((client) => client.id === clientId)
  const selectedCategory = categories.find((item) => item.name === category)

  useEffect(() => {
    if (!clientId) { setCategories([]); setCategory(''); return }
    let alive = true
    setCategoryLoading(true)
    setError('')
    integrationsApi.downloadClientCategories(clientId)
      .then((rows) => {
        if (!alive) return
        setCategories(rows)
        // The show folder's category first, then the client's own default.
        const next = [show.folderCategory, selectedClient?.category].find((name) => name && rows.some((item) => item.name === name))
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
  }, [clientId, selectedClient?.category, show.folderCategory, clientReload])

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

  const search = async (force = false) => {
    if (!clientId || !category) return
    if (!force && jobId) { setError(''); setStep('search'); return }
    setStarting(true); setError(''); setJob(null); setSelectedResultId('')
    try {
      const accepted = await showsApi.startSeasonSearch(season.id)
      setJobId(String(accepted.job_id))
      setStep('search')
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not start interactive search.')
    } finally { setStarting(false) }
  }

  const selectedResult = job?.results.find((result) => result.id === selectedResultId)
  const canSearch = Boolean(clientId && category && !setupLoading && !categoryLoading)
  const replacing = replace && hasFiles

  const startDownload = async () => {
    if (!selectedResult || !clientId || !category || !selectedResult.qualityAllowed) return
    setStarting(true); setError('')
    try {
      const response = await searchApi.downloadSearchResult(selectedResult.id, { download_client_id: clientId, category, replace_current_season: replacing })
      onComplete({
        release: selectedResult.title,
        clientName: response.client_name || selectedClient?.name || 'qBittorrent',
        replaces: response.replaces_release,
      })
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not start this download.')
    } finally { setStarting(false) }
  }

  const title = `${show.title} · ${season.label}`
  return <div className="modal-backdrop" onClick={onClose}>
    <div className="wizard-modal" role="dialog" aria-modal="true" aria-label={`Search for ${title}`} onClick={(event) => event.stopPropagation()}>
      <header className="wizard-head">
        <div className="wizard-title-block">
          <h2>{show.title}{show.year ? <span> ({show.year})</span> : null}<span> · {season.label}</span></h2>
        </div>
        <nav className="wizard-steps" aria-label="Download steps">
          <button type="button" className={step === 'setup' ? 'active' : ''} aria-current={step === 'setup' ? 'step' : undefined}
            onClick={() => { setStep('setup'); setError('') }}><i>1</i>Setup</button>
          <button type="button" className={step === 'search' ? 'active' : ''} aria-current={step === 'search' ? 'step' : undefined}
            disabled={!canSearch || starting} onClick={() => void search()}><i>2</i>Select release</button>
        </nav>
        <button className="icon-button" type="button" onClick={onClose} aria-label="Close"><Icon name="close" size={18} /></button>
      </header>

      {step !== 'search' ? <div className="wizard-setup">
        <aside className="wizard-movie-card">
          <div className="wizard-poster">{posterUrl(show.poster) ? <img src={posterUrl(show.poster)} alt="" /> : <Icon name="tv-screen" size={28} />}</div>
          <div><strong className="wizard-title-line">{show.title}</strong><span>{season.label} · {season.presentCount} of {season.episodeCount} episodes{show.tmdbId ? ` · TMDB ${show.tmdbId}` : ''}</span>{show.overview && <p>{show.overview}</p>}</div>
        </aside>
        <section className="wizard-form">
          <div className="wizard-destination"><DownloadClientField
            clients={clients}
            clientId={clientId}
            scope="shows"
            disabled={setupLoading}
            onChange={setClientId}
            onRefreshed={(rows) => { setClients(rows); setClientReload((value) => value + 1) }}
          /><label><span className="field-label">Category</span><Select value={category} onChange={(event) => setCategory(event.target.value)} disabled={!clientId || categoryLoading}>{categoryLoading && <option value="">Loading categories…</option>}{!categoryLoading && categories.map((item) => <option key={item.name} value={item.name}>{item.name}{item.isDefault ? ' · default' : ''}</option>)}</Select></label><div className="wizard-destination-path"><span>Save path</span><strong>{selectedCategory?.resolvedSavePath || (categoryLoading ? 'Loading…' : 'Unavailable')}</strong>{selectedCategory && !selectedCategory.savePath && <small>Uses the qBittorrent default download directory because this category has no explicit path.</small>}</div></div>
          <div className="wizard-box"><div className="wizard-field">
            <span className="field-label">Replace current season</span>
            <Segmented ariaLabel="Replace current season" value={replacing ? 'on' : 'off'} disabled={starting || !hasFiles} onChange={(next) => setReplace(next === 'on')} options={[{ value: 'off', label: 'Off' }, { value: 'on', label: 'On' }]} />
            <small>{hasFiles
              ? <>A pack of exactly {season.label} replaces the season's {season.currentReleases.length === 1 ? <strong>{season.currentReleases[0]}</strong> : `${season.currentReleases.length} current releases`}: once every monitored episode is in the new pack, the old files are deleted, as an upgrade does.</>
              : 'This season has no files yet, so there is nothing to replace.'}</small>
          </div></div>
          {error && <div className="settings-note error-note"><Icon name="alert" size={15} /><span>{error}</span></div>}
        </section>
      </div> : <div className="wizard-search">
        {error && <div className="settings-note error-note"><Icon name="alert" size={15} /><span>{error}</span></div>}
        <SearchIndexerStatus job={job} onRefresh={() => void search(true)} refreshing={starting} />
        <ReleaseResults
          results={job?.results ?? []}
          selectedId={selectedResultId}
          onSelect={setSelectedResultId}
          label={`${season.label} search results`}
          empty={job && ['completed', 'failed'].includes(job.status) ? 'No releases were returned.' : 'Searching configured indexers…'}
        />
      </div>}

      <footer className="wizard-foot">
        {step === 'search' && job
          ? <span className="wizard-foot-count">{job.resultTotal} Torrent{job.resultTotal === 1 ? '' : 's'} found</span>
          : null}
        <span>{step === 'setup'
          ? replacing ? 'A pack of this season replaces its current files.' : hasFiles ? 'The download sits beside the current files.' : null
          : selectedResult
            ? <>Downloading to <strong>{selectedClient?.name} / {category}</strong> · {formatBytes(selectedResult.size)}{replacing ? ' · replaces the season' : ''}</>
            : job?.status === 'completed' ? null : 'Results appear as each indexer finishes.'}</span>
        <div>{step === 'setup'
          ? <><Button variant="secondary" type="button" onClick={onClose}>Cancel</Button><Button variant="primary" type="button" disabled={!canSearch || starting} onClick={() => void search()}>{starting ? 'Starting…' : jobId ? 'Return to results' : 'Search releases'}</Button></>
          : <><Button variant="secondary" type="button" onClick={() => { setStep('setup'); setError('') }}>Back</Button><Button variant="primary" type="button" disabled={!selectedResult || !selectedResult.qualityAllowed || starting} onClick={() => void startDownload()}>{starting ? 'Starting download…' : replacing ? 'Download and replace' : 'Start Download'}</Button></>}</div>
      </footer>
    </div>
  </div>
}
