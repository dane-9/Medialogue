// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { TitleBlocklistEntry } from '../types'
import { installLiveEvents, renderPage } from '../test/pageHarness'

const api = vi.hoisted(() => ({
  entries: vi.fn(), titles: vi.fn(), blockTitle: vi.fn(), unblockTitles: vi.fn(), lookupMovies: vi.fn(),
}))
vi.mock('../api/modules/blocklist', () => ({
  blocklistApi: { entries: api.entries, titles: api.titles, blockTitle: api.blockTitle, unblockTitles: api.unblockTitles, remove: vi.fn(), removeMany: vi.fn(), clear: vi.fn() },
}))
vi.mock('../api/modules/movies', () => ({ moviesApi: { lookupMovies: api.lookupMovies } }))
vi.mock('../api/modules/shows', () => ({ showsApi: { lookupShows: vi.fn().mockResolvedValue([]) } }))

import { BlocklistPage } from './blocklist'

const blocked = (overrides: Partial<TitleBlocklistEntry> = {}): TitleBlocklistEntry => ({
  id: 'tb-1', mediaType: 'movies', tmdbId: 27205, title: 'Inception', year: 2010, posterRef: '/inception.jpg',
  reason: 'Seen it', createdAt: '2026-12-01T10:00:00Z', ...overrides,
})

describe('BlocklistPage', () => {
  beforeEach(() => {
    installLiveEvents()
    api.entries.mockResolvedValue([])
    api.titles.mockImplementation(async (mediaType: string) => mediaType === 'movies' ? [blocked()] : [])
    api.blockTitle.mockResolvedValue({})
    api.unblockTitles.mockResolvedValue({ deleted: 1 })
    api.lookupMovies.mockResolvedValue([{ tmdbId: 603, title: 'The Matrix', year: 1999, posterRef: '/matrix.jpg' }])
  })
  afterEach(() => { cleanup(); vi.clearAllMocks() })

  it('shows blocked movies as poster cards, with tabs for shows and releases', async () => {
    renderPage(<BlocklistPage />, '/blocklist')
    expect(await screen.findByText('Inception')).toBeTruthy()
    expect(screen.getByAltText('Inception poster')).toBeTruthy()
    const tabs = screen.getByRole('tablist', { name: 'Blocklist section' })
    expect(within(tabs).getAllByRole('tab').map((tab) => tab.textContent)).toEqual(['Movies1', 'Shows0', 'Releases0'])
    fireEvent.click(within(tabs).getByRole('tab', { name: /Shows/ }))
    expect(await screen.findByText('No blocked shows')).toBeTruthy()
  })

  it('unblocks a movie from its card', async () => {
    renderPage(<BlocklistPage />, '/blocklist')
    fireEvent.click(await screen.findByRole('button', { name: 'Unblock Inception' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Unblock' }))
    await waitFor(() => expect(api.unblockTitles).toHaveBeenCalledWith(['tb-1']))
  })

  it('blocks a movie found on TMDB', async () => {
    renderPage(<BlocklistPage />, '/blocklist')
    await screen.findByText('Inception')
    fireEvent.click(screen.getByRole('button', { name: 'Add movie' }))
    fireEvent.change(screen.getByLabelText('Search TMDB for a movie'), { target: { value: 'The Matrix 1999' } })
    fireEvent.click(screen.getByRole('button', { name: 'Search' }))
    await waitFor(() => expect(api.lookupMovies).toHaveBeenCalledWith('The Matrix', 1999))
    fireEvent.click(await screen.findByRole('radio', { name: /The Matrix \(1999\)/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Add to Blocklist' }))
    await waitFor(() => expect(api.blockTitle).toHaveBeenCalledWith({
      mediaType: 'movies', tmdbId: 603, title: 'The Matrix', year: 1999, posterRef: '/matrix.jpg', reason: '' }))
  })
})
