// @vitest-environment jsdom
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Download, DownloadClient } from '../types'
import { installLiveEvents, renderPage } from '../test/pageHarness'
import { clearListCache } from '../lib/listCache'

const api = vi.hoisted(() => ({
  downloads: vi.fn(),
  downloadFacets: vi.fn(),
  applyDownloadAction: vi.fn(),
  downloadClients: vi.fn(),
  downloadClientCategories: vi.fn(),
}))
vi.mock('../api/modules/downloads', () => ({
  downloadsApi: { downloads: api.downloads, downloadFacets: api.downloadFacets, applyDownloadAction: api.applyDownloadAction },
}))
vi.mock('../api/modules/integrations', () => ({ integrationsApi: { downloadClients: api.downloadClients, downloadClientCategories: api.downloadClientCategories } }))

import { DownloadsPage } from './downloads'

const client: DownloadClient = {
  id: 'client-1', name: 'Main', url: 'http://qbit', password_configured: true, scope: 'movies', tags: [], enabled: true,
  health: 'healthy', revision: 1, pollIntervalSeconds: 5, recentPriority: 'first', olderPriority: 'last',
  sequentialOrder: false, firstLastFirst: false, contentLayout: 'default', completedDownloadHandling: true,
}

function download(overrides: Partial<Download> = {}): Download {
  return {
    id: 'dl-1', torrentId: 'torrent-1', name: 'Inception.2010.1080p.BluRay-GRP', client: 'Main', clientId: 'client-1',
    kind: 'Movie', state: 'Downloading', activity: 'downloading', progress: 42, size: '10 GB', eta: '5m',
    speed: '10 MB/s', path: '/downloads/movies', uploadSpeed: '0 B/s', downloadSpeedBytes: 10_000_000,
    uploadSpeedBytes: 0, sizeBytes: 10_000_000_000, etaSeconds: 300, archiveState: 'archived', trackerState: 'healthy',
    ...overrides,
  }
}

let live: ReturnType<typeof installLiveEvents>

beforeEach(() => {
  live = installLiveEvents()
  try { window.localStorage.clear() } catch { /* jsdom always has storage */ }
  api.downloadClients.mockResolvedValue([client])
  api.downloadFacets.mockResolvedValue({ counts: { all: 1, downloading: 1 }, categories: [], tags: [], trackers: [] })
  api.downloads.mockResolvedValue({ items: [download()], total: 1, pages: 1, page: 1 })
})
afterEach(() => { cleanup(); clearListCache(); live.uninstall(); vi.clearAllMocks(); vi.useRealTimers() })

describe('Downloads page', () => {
  it('lists the client\'s torrents with their progress', async () => {
    renderPage(<DownloadsPage />, '/downloads')
    expect(await screen.findByText('Inception.2010.1080p.BluRay-GRP')).toBeTruthy()
    expect(screen.getByText('42%')).toBeTruthy()
  })

  it('counts the payloads of every client, not only the one shown', async () => {
    api.downloadClients.mockResolvedValue([client, { ...client, id: 'client-2', name: 'Series', scope: 'shows' }])
    api.downloadFacets.mockResolvedValue({ counts: { all: 60 }, client_payloads: { 'client-1': 60, 'client-2': 214 }, categories: [], tags: [], trackers: [] })
    renderPage(<DownloadsPage />, '/downloads')
    expect(await screen.findByText('60 payloads')).toBeTruthy()
    expect(screen.getByText('214 payloads')).toBeTruthy()
  })

  it('updates the filter counts and the total together', async () => {
    api.downloads.mockResolvedValue({ items: [download()], total: 1, pages: 2, page: 1 })
    renderPage(<DownloadsPage />, '/downloads')
    await screen.findByText(/· 1 payload$/)
    let answer: (value: unknown) => void = () => undefined
    api.downloadFacets.mockReturnValue(new Promise((resolve) => { answer = resolve }))
    api.downloads.mockResolvedValue({ items: [download()], total: 7, pages: 2, page: 1 })
    const reads = api.downloads.mock.calls.length
    act(() => live.emit('torrent.detected'))
    await waitFor(() => expect(api.downloads.mock.calls.length).toBeGreaterThan(reads), { timeout: 3000 })
    await act(async () => { await Promise.resolve() })
    // The rows wait for the counts read with them.
    expect(screen.queryByText(/· 7 payloads$/)).toBeNull()
    await act(async () => { answer({ counts: { all: 7 }, categories: [], tags: [], trackers: [] }) })
    expect(await screen.findByText(/· 7 payloads$/)).toBeTruthy()
    expect(screen.getAllByText('7').length).toBeGreaterThan(0)
  })

  it('never shows one client\'s answer under another, however late it comes', async () => {
    api.downloadClients.mockResolvedValue([client, { ...client, id: 'client-2', name: 'Series', scope: 'shows' }])
    const waiting: Record<string, (() => void)[]> = { 'client-1': [], 'client-2': [] }
    const names: Record<string, string> = { 'client-1': 'A.Movie', 'client-2': 'A.Season' }
    api.downloads.mockImplementation(({ clientId }: { clientId: string }) => new Promise((resolve) => {
      waiting[clientId]?.push(() => resolve({ items: [download({ name: names[clientId], clientId })], total: 1, pages: 1, page: 1 }))
    }))
    api.downloadFacets.mockImplementation((clientId: string) => new Promise((resolve) => {
      waiting[clientId]?.push(() => resolve({ counts: { all: clientId === 'client-1' ? 2410 : 1265 }, client_payloads: {}, categories: [], tags: [], trackers: [] }))
    }))
    renderPage(<DownloadsPage />, '/downloads')
    fireEvent.click(await screen.findByText('Series'))
    await waitFor(() => expect(waiting['client-2'].length).toBeGreaterThan(1))
    await act(async () => { waiting['client-2'].forEach((answer) => answer()) })
    await screen.findByText('A.Season')
    await act(async () => { waiting['client-1'].forEach((answer) => answer()) })
    expect(screen.queryByText('A.Movie')).toBeNull()
    expect(screen.queryByText('2410')).toBeNull()
    expect(screen.getAllByText('1265').length).toBeGreaterThan(0)
  })

  it('patches progress from a live event without reloading the list', async () => {
    renderPage(<DownloadsPage />, '/downloads')
    await screen.findByText('42%')
    const reads = api.downloads.mock.calls.length
    act(() => live.emit('download.progress', { data: { torrent_id: 'torrent-1', client_id: 'client-1', progress: 0.75, state: 'downloading' } }))
    expect(await screen.findByText('75%')).toBeTruthy()
    expect(api.downloads.mock.calls.length).toBe(reads)
  })

  it('ignores progress for a torrent on another client', async () => {
    renderPage(<DownloadsPage />, '/downloads')
    await screen.findByText('42%')
    act(() => live.emit('download.progress', { data: { torrent_id: 'torrent-1', client_id: 'other-client', progress: 0.9 } }))
    expect(screen.queryByText('90%')).toBeNull()
    expect(screen.getByText('42%')).toBeTruthy()
  })

  it('reloads once after a burst of structural events', async () => {
    renderPage(<DownloadsPage />, '/downloads')
    await screen.findByText('42%')
    const reads = api.downloads.mock.calls.length
    api.downloads.mockResolvedValue({ items: [download({ progress: 100, state: 'Seeding', activity: 'seeding' })], total: 1, pages: 1, page: 1 })
    act(() => { live.emit('download.completed'); live.emit('torrent.detected'); live.emit('download.completed') })
    expect(await screen.findByText('100%', {}, { timeout: 3000 })).toBeTruthy()
    expect(api.downloads.mock.calls.length).toBe(reads + 1)
  })

  it('shows the rows it last loaded when returned to, before the server answers', async () => {
    renderPage(<DownloadsPage />, '/downloads')
    await screen.findByText('Inception.2010.1080p.BluRay-GRP')
    await waitFor(() => expect(api.downloads.mock.calls.at(-1)?.[0].clientId).toBe('client-1'))
    await act(async () => { await Promise.resolve() })
    cleanup()

    api.downloads.mockReturnValue(new Promise(() => undefined))
    api.downloadClients.mockReturnValue(new Promise(() => undefined))
    renderPage(<DownloadsPage />, '/downloads')
    expect(screen.getByText('Inception.2010.1080p.BluRay-GRP')).toBeTruthy()
  })

  it('sets the category of the selected torrents from the row menu', async () => {
    api.downloads.mockResolvedValue({ items: [download({ category: 'Movies' })], total: 1, pages: 1, page: 1 })
    api.downloadClientCategories.mockResolvedValue([{ name: 'Requested' }, { name: 'Movies' }])
    api.applyDownloadAction.mockResolvedValue({ applied: 1, clients: 1, skipped: 0, failures: [] })
    renderPage(<DownloadsPage />, '/downloads')
    fireEvent.contextMenu(await screen.findByText('Inception.2010.1080p.BluRay-GRP'))
    fireEvent.mouseEnter(screen.getByRole('button', { name: 'Category' }).parentElement!)
    const requested = await screen.findByRole('button', { name: 'Requested' }) as HTMLButtonElement
    expect((screen.getByRole('button', { name: 'Movies' }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(requested)
    await waitFor(() => expect(api.applyDownloadAction).toHaveBeenCalledWith(['dl-1'], 'set_category', undefined, 'Requested'))
  })

  it('says so when the list cannot be read, and retries', async () => {
    api.downloads.mockRejectedValue(new Error('qBittorrent is not answering'))
    renderPage(<DownloadsPage />, '/downloads')
    expect(await screen.findByText('qBittorrent is not answering')).toBeTruthy()
    api.downloads.mockResolvedValue({ items: [download()], total: 1, pages: 1, page: 1 })
    act(() => screen.getByRole('button', { name: /Try again/ }).click())
    await waitFor(() => expect(screen.getByText('42%')).toBeTruthy())
  })
})
