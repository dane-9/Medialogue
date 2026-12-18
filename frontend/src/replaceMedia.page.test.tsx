// @vitest-environment jsdom
import { act, cleanup, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReplacementItem } from './api/modules/replacements'
import { installLiveEvents, renderPage } from './test/pageHarness'

const { api, stub } = vi.hoisted(() => ({
  api: { queue: vi.fn(), currentSearch: vi.fn(), downloadClients: vi.fn() },
  // Every API call the test does not name resolves to nothing.
  stub: (known: Record<string, unknown>) => new Proxy(known, {
    get: (target, key) => (key in target ? target[key as string] : vi.fn().mockResolvedValue(undefined)),
  }),
}))
vi.mock('./api/modules/replacements', () => ({ replacementsApi: stub({ queue: api.queue, currentSearch: api.currentSearch }) }))
vi.mock('./api/modules/integrations', () => ({ integrationsApi: { downloadClients: api.downloadClients } }))
vi.mock('./api/modules/upgrades', () => ({ upgradesApi: stub({}) }))
vi.mock('./api/modules/system', () => ({ systemApi: stub({}) }))

import ReplaceMediaPage from './ReplaceMediaPage'
import { clearListCache } from './lib/listCache'
import { useSidebarCount } from './lib/sidebarCounts'

function item(overrides: Partial<ReplacementItem> = {}): ReplacementItem {
  return {
    target_key: 'movie:1', title: 'Inception', year: 2010, media_type: 'movies', movie_id: 'movie-1',
    reason: 'The tracker no longer lists this torrent.', reason_code: 'removed_from_tracker', tab: 'needs_search',
    dismissed: false, needs_attention: false, readdable: false, searching: false, same_file: false, link_failed: false, same_tracker: false,
    current_release: 'Inception.2010.1080p.BluRay-GRP', current_quality: 'Bluray-1080p',
    ...overrides,
  }
}

let live: ReturnType<typeof installLiveEvents>
const text = () => document.body.textContent ?? ''
const jobStatus = (status: string, percent?: number, jobType = 'search_media_replacements') => ({
  event: 'job.status', entity_type: 'job', entity_id: 'job-1', timestamp: '2026-11-07T10:00:00Z',
  data: {
    job_id: 'job-1', job_type: jobType, status, progress: percent === undefined ? {} : { percent }, error: null,
    cancellable: false, revision: 1, created_at: null, started_at: null, finished_at: null, updated_at: null,
  },
})

beforeEach(() => {
  live = installLiveEvents()
  try { window.localStorage.clear() } catch { /* jsdom always has storage */ }
  api.queue.mockResolvedValue({ items: [item()] })
  api.currentSearch.mockResolvedValue(null)
  api.downloadClients.mockResolvedValue([])
})
afterEach(() => { clearListCache(); cleanup(); live.uninstall(); vi.clearAllMocks() })

describe('Replace Media page', () => {
  it('gives the sidebar the number waiting in its own list', async () => {
    const Badge = () => <output data-testid="badge">{useSidebarCount('replace')}</output>
    api.queue.mockResolvedValue({ items: [item({ needs_attention: true }), item({ target_key: 'movie:2', tab: 'dismissed' })] })
    renderPage(<><ReplaceMediaPage /><Badge /></>, '/replace-media')
    await waitFor(() => expect(screen.getByTestId('badge').textContent).toBe('1'))
  })

  it('shows a search already running, and is not misled by a search for one title', async () => {
    api.currentSearch.mockResolvedValue({ percent: 30, current: 3, total: 10 })
    renderPage(<ReplaceMediaPage />, '/replace-media')
    expect(await screen.findByText(/Searching titles · 3 of 10/)).toBeTruthy()
    const one = jobStatus('running')
    act(() => live.emit('job.status', { ...one, data: { ...one.data, progress: { percent: 90, current: 1, total: 1, target_key: 'movie:1' } } }))
    expect(screen.getByText(/Searching titles · 3 of 10/)).toBeTruthy()
    const all = jobStatus('running')
    act(() => live.emit('job.status', { ...all, data: { ...all.data, progress: { percent: 40, current: 4, total: 10 } } }))
    expect(await screen.findByText(/Searching titles · 4 of 10/)).toBeTruthy()
  })

  it('lists a title whose source was lost', async () => {
    renderPage(<ReplaceMediaPage />, '/replace-media')
    await waitFor(() => expect(text()).toContain('Inception'))
    expect(api.queue).toHaveBeenCalledTimes(1)
  })

  it('shows rows while download clients are still loading', async () => {
    api.downloadClients.mockReturnValue(new Promise(() => {}))
    renderPage(<ReplaceMediaPage />, '/replace-media')
    await waitFor(() => expect(text()).toContain('Inception'))
  })

  it('tags a trumped title TRUMPED, and TRUMPED? when the tracker only says it is gone', async () => {
    api.queue.mockResolvedValue({ items: [
      item({ reason: 'Trumped', reason_code: 'trumped', lost_evidence: [{ torrent_name: 'A', tracker: 'alpha.example', message: 'Trumped by a newer upload', terminal_reason: 'trumped' }] }),
      item({ target_key: 'movie:2', title: 'Memento', reason: 'Trumped', reason_code: 'trumped', lost_evidence: [{ torrent_name: 'B', tracker: 'beta.example', message: 'Unregistered torrent', terminal_reason: 'unregistered' }] }),
    ] })
    renderPage(<ReplaceMediaPage />, '/replace-media')
    await waitFor(() => expect(text()).toContain('Memento'))
    expect(text()).toContain('TRUMPEDalpha.example')
    expect(text()).toContain('TRUMPED?beta.example')
  })

  const found = (key: string, title: string, overrides: Partial<ReplacementItem> = {}) => item({
    target_key: key, title, tab: 'found', candidate_id: `candidate-${key}`, candidate_title: `${title}.2160p`, needs_attention: true, ...overrides,
  })

  it('combines linking and downloading in one button, and labels what will happen', async () => {
    api.queue.mockResolvedValue({ items: [
      found('movie:1', 'Inception', { same_file: true }),
      found('movie:2', 'Memento'),
    ] })
    renderPage(<ReplaceMediaPage />, '/replace-media')
    expect(await screen.findByRole('button', { name: 'Link 1 · Download 1' })).toBeTruthy()
    expect(text()).toContain('Same file')
  })

  it('says Link when every ticked title is the same file', async () => {
    api.queue.mockResolvedValue({ items: [found('movie:1', 'Inception', { same_file: true }), found('movie:2', 'Memento', { same_file: true })] })
    renderPage(<ReplaceMediaPage />, '/replace-media')
    expect(await screen.findByRole('button', { name: 'Link 2 files' })).toBeTruthy()
  })

  it('leaves a release that failed its file check unticked', async () => {
    api.queue.mockResolvedValue({ items: [found('movie:1', 'Inception', { link_failed: true }), found('movie:2', 'Memento')] })
    renderPage(<ReplaceMediaPage />, '/replace-media')
    expect(await screen.findByRole('button', { name: 'Download 1 replacement' })).toBeTruthy()
    expect(text()).toContain('Same name, different file')
  })

  it('shows bulk search progress, then reloads once the search finishes', async () => {
    renderPage(<ReplaceMediaPage />, '/replace-media')
    await waitFor(() => expect(text()).toContain('Inception'))
    act(() => live.emit('job.status', jobStatus('running', 40)))
    expect(await screen.findByText(/Searching all titles · 40%/)).toBeTruthy()
    // Progress alone never reloads the list.
    expect(api.queue).toHaveBeenCalledTimes(1)
    act(() => live.emit('job.status', jobStatus('completed')))
    await waitFor(() => expect(screen.queryByText(/Searching all titles/)).toBeNull())
    await waitFor(() => expect(api.queue).toHaveBeenCalledTimes(2), { timeout: 3000 })
  })

  it('ignores other jobs', async () => {
    renderPage(<ReplaceMediaPage />, '/replace-media')
    await waitFor(() => expect(text()).toContain('Inception'))
    act(() => live.emit('job.status', jobStatus('completed', undefined, 'storage_root_scan')))
    await new Promise((resolve) => setTimeout(resolve, 1200))
    expect(api.queue).toHaveBeenCalledTimes(1)
    expect(screen.queryByText(/Searching all titles/)).toBeNull()
  })

  it('only reloads on download progress while something is downloading', async () => {
    renderPage(<ReplaceMediaPage />, '/replace-media')
    await waitFor(() => expect(text()).toContain('Inception'))
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      act(() => live.emit('download.progress', { data: { torrent_id: 't', progress: 0.5 } }))
      await act(async () => { await vi.advanceTimersByTimeAsync(6000) })
      expect(api.queue).toHaveBeenCalledTimes(1)
    } finally { vi.useRealTimers() }
  })
})
