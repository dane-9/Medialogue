// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { MediaDiscovery, StorageRoot } from '../types'
import { installLiveEvents, renderPage } from '../test/pageHarness'

const api = vi.hoisted(() => ({ discoveries: vi.fn(), storageRoots: vi.fn(), startScan: vi.fn(), job: vi.fn(), currentAddJob: vi.fn() }))
vi.mock('../api/modules/discovery', () => ({
  discoveryApi: new Proxy({ discoveries: api.discoveries, currentAddJob: api.currentAddJob }, {
    get: (target, key) => (key in target ? target[key as keyof typeof target] : vi.fn().mockResolvedValue(undefined)),
  }),
}))
vi.mock('../api/modules/storage', () => ({ storageApi: { storageRoots: api.storageRoots, startScan: api.startScan } }))
vi.mock('../api/modules/system', () => ({ systemApi: { job: api.job } }))
vi.mock('../api/modules/movies', () => ({ moviesApi: { movieEditionOptions: () => Promise.resolve([]) } }))
vi.mock('../api/modules/settings', () => ({ settingsApi: { qualityProfiles: () => Promise.resolve([]) } }))

import { NewMediaPage } from './newMedia'
import { clearListCache } from '../lib/listCache'
import { readSidebarCount, useSidebarCount } from '../lib/sidebarCounts'

const discovery = (id: string): MediaDiscovery => ({
  id, directoryId: `d-${id}`, path: `/media/movies/${id}`, rootName: 'Movies', exists: true, mediaType: 'movies',
  newMediaState: 'pending', editionOverrideActive: false, libraryEditionConflict: false, hdr: [], candidates: [],
  files: [], fileCount: 1, videoCount: 1,
})
const root = { id: 'root-1', name: 'Movies', media_type: 'movies', library_id: 'lib-1', enabled: true } as StorageRoot

describe('NewMediaPage rescan', () => {
  beforeEach(() => {
    clearListCache()
    installLiveEvents()
    api.currentAddJob.mockResolvedValue(null)
    api.discoveries.mockResolvedValue([discovery('One')])
    api.storageRoots.mockResolvedValue([root, { ...root, id: 'root-2', name: 'Off', enabled: false }])
    api.startScan.mockResolvedValue({ job_id: 'job-1' })
    api.job.mockResolvedValue({ id: 'job-1', state: 'completed', summary: { review: 2 } })
  })
  afterEach(() => { cleanup(); vi.clearAllMocks() })

  it('rescans one media folder from its chip and reloads the list', async () => {
    renderPage(<NewMediaPage />, '/new-media')
    fireEvent.click(await screen.findByRole('button', { name: 'Rescan Movies' }))
    await waitFor(() => expect(api.startScan).toHaveBeenCalledWith('root-1'))
    expect(await screen.findByText('Rescanned Movies. 2 folders need confirming.', undefined, { timeout: 3000 })).toBeTruthy()
    expect(api.discoveries.mock.calls.length).toBeGreaterThan(1)
  })

  it('moves the sidebar count, the folder chip and the add progress together', async () => {
    const adding = (done: number) => ({ id: 'add-1', state: 'running', summary: { done, total: 3 } })
    const state = { done: 0, left: ['One', 'Two', 'Three'] }
    api.currentAddJob.mockImplementation(async () => adding(state.done))
    api.job.mockImplementation(async () => adding(state.done))
    api.discoveries.mockImplementation(async () => state.left.map(discovery))
    const Badge = () => <output data-testid="badge">{useSidebarCount('newMedia')}</output>
    const live = installLiveEvents()
    renderPage(<><NewMediaPage /><Badge /></>, '/new-media')
    expect(await screen.findByText('Adding 0 of 3…')).toBeTruthy()
    expect(screen.getByText('3 folders')).toBeTruthy()
    expect(screen.getByTestId('badge').textContent).toBe('3')

    Object.assign(state, { done: 1, left: ['Two', 'Three'] })
    // The server's own count says nothing while the page shows the list.
    await readSidebarCount('newMedia', async () => 99)
    live.emit('job.status', {
      event: 'job.status', entity_type: 'job', entity_id: 'add-1', timestamp: '2026-12-18T12:00:00Z',
      data: { job_id: 'add-1', job_type: 'new_media_add', status: 'running', progress: {}, error: null, cancellable: true, revision: 2,
        created_at: null, started_at: null, finished_at: null, updated_at: null },
    })
    expect(await screen.findByText('Adding 1 of 3…', undefined, { timeout: 1500 })).toBeTruthy()
    expect(screen.getByText('2 folders')).toBeTruthy()
    expect(screen.getByTestId('badge').textContent).toBe('2')
  })

  it('rescans every enabled media folder, even with nothing to confirm', async () => {
    api.discoveries.mockResolvedValue([])
    renderPage(<NewMediaPage />, '/new-media')
    const button = await screen.findByRole('button', { name: 'Rescan media folders' }) as HTMLButtonElement
    await waitFor(() => expect(button.disabled).toBe(false))
    fireEvent.click(button)
    await waitFor(() => expect(api.startScan).toHaveBeenCalledTimes(1))
    expect(api.startScan).toHaveBeenCalledWith('root-1')
  })
})
