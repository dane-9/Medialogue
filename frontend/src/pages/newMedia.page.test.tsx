// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { MediaDiscovery, StorageRoot } from '../types'
import { installLiveEvents, renderPage } from '../test/pageHarness'

const api = vi.hoisted(() => ({ discoveries: vi.fn(), storageRoots: vi.fn(), startScan: vi.fn(), job: vi.fn() }))
vi.mock('../api/modules/discovery', () => ({
  discoveryApi: new Proxy({ discoveries: api.discoveries, currentAddJob: () => Promise.resolve(null) }, {
    get: (target, key) => (key in target ? target[key as keyof typeof target] : vi.fn().mockResolvedValue(undefined)),
  }),
}))
vi.mock('../api/modules/storage', () => ({ storageApi: { storageRoots: api.storageRoots, startScan: api.startScan } }))
vi.mock('../api/modules/system', () => ({ systemApi: { job: api.job } }))
vi.mock('../api/modules/movies', () => ({ moviesApi: { movieEditionOptions: () => Promise.resolve([]) } }))
vi.mock('../api/modules/settings', () => ({ settingsApi: { qualityProfiles: () => Promise.resolve([]) } }))

import { NewMediaPage } from './newMedia'
import { clearListCache } from '../lib/listCache'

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
