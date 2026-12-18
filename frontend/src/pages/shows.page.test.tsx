// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { installLiveEvents, renderPage } from '../test/pageHarness'

const api = vi.hoisted(() => ({ show: vi.fn(), updateSeason: vi.fn() }))
vi.mock('../api/modules/shows', () => ({ showsApi: api }))
vi.mock('../api/modules/settings', () => ({ settingsApi: {
  showProfileSettings: () => Promise.resolve({ revision: 1, customFormatScores: [] }), qualityProfiles: () => Promise.resolve([]), qualityDefinitions: () => Promise.resolve([]),
} }))
vi.mock('../lib/libraries', () => ({ useLibraries: () => ({ libraries: [] }), useCurrentLibrary: () => {} }))
vi.mock('../components/Shell', async (original) => ({ ...await original<typeof import('../components/Shell')>(), usePlexAvailable: () => true }))

import { ShowDetailPage } from './shows'

const media = (id: string) => ({
  mediaFileId: id, showReleaseId: 'pack', path: `/shows/Andor/${id}.mkv`, exists: true, releaseName: 'Andor.S01.2160p.REMUX-FraMeSToR', releaseScope: 'season_pack',
  mappedEpisodeNumbers: [1], manualMapping: false, torrentStatus: { state: 'tracked_backed_up', trackerState: 'healthy' },
})
const episode = (season: number, number: number, title: string, files: unknown[]) => ({
  id: `e${season}-${number}`, seasonNumber: season, episodeNumber: number, title, airDate: '2022-09-21', revision: 1,
  status: files.length ? 'Present' : 'Missing', quality: files.length ? '2160p BluRay REMUX' : undefined, media: files,
})
const season = (number: number, episodes: { media: unknown[] }[]) => {
  const present = episodes.filter((item) => item.media.length).length
  return { id: `s${number}`, seasonNumber: number, monitored: number !== 0, counted: true, revision: 1, episodeCount: episodes.length, presentCount: present, missingCount: episodes.length - present, episodes }
}
const andor = {
  id: 'andor', title: 'Andor', year: 2022, seasons: 3, episodesPresent: 2, episodesTotal: 4, episodesMissing: 2, status: 'Missing', plex: 'Verified', monitored: true, revision: 1,
  seasonDetail: [season(0, [episode(0, 1, 'Extra', [])]), season(1, [episode(1, 1, 'Kassa', [media('a')]), episode(1, 2, 'That Would Be Me', [media('b'), media('c')])]), season(2, [episode(2, 1, 'One Year Later', [])])],
}

let live: ReturnType<typeof installLiveEvents>
beforeEach(() => {
  live = installLiveEvents()
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  api.show.mockResolvedValue(andor)
  api.updateSeason.mockResolvedValue({})
})
afterEach(() => { cleanup(); live.uninstall(); vi.clearAllMocks(); vi.unstubAllGlobals() })

describe('Show page', () => {
  it('monitors a season from its tab without opening it', async () => {
    renderPage(<ShowDetailPage id="andor" />)
    fireEvent.click(await screen.findByRole('tab', { name: /Season 1/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Stop monitoring Season 2' }))
    await waitFor(() => expect(api.updateSeason).toHaveBeenCalledWith('s2', { monitored: false }))
    expect(screen.getByRole('tab', { name: /Season 1/ }).getAttribute('aria-selected')).toBe('true')
  })

  it('shows Plex for the show only, and episodes with more than one file as problems', async () => {
    const { container } = renderPage(<ShowDetailPage id="andor" />)
    fireEvent.click(await screen.findByRole('tab', { name: /Season 1/ }))
    expect(screen.getAllByText(/^Plex /)).toHaveLength(1)
    expect(container.querySelector('.episode-table .monitor-mark')).toBeNull()
    const bar = container.querySelector('.season-bar') as HTMLElement
    expect([...bar.querySelectorAll('button, input')].map((item) => item.textContent || 'Counted')).toEqual(['Search season', 'Counted', 'All', 'Missing', 'Problems'])
    fireEvent.click(within(bar).getByText('Problems'))
    expect(screen.getByText('That Would Be Me')).toBeTruthy()
    expect(screen.queryByText('Kassa')).toBeNull()
  })

  it('lists each episode with its release date and the file name above the title', async () => {
    const { container } = renderPage(<ShowDetailPage id="andor" />)
    fireEvent.click(await screen.findByRole('tab', { name: /Season 1/ }))
    const cells = container.querySelectorAll('.episode-table tr:first-child td')
    expect(cells[0].textContent).toMatch(/2022/)
    expect([...cells[1].querySelectorAll('.episode-file-name, strong')].map((item) => item.textContent)).toEqual(['a', 'E01Kassa'])
    fireEvent.click(screen.getByRole('tab', { name: /Season 2/ }))
    expect(container.querySelector('.episode-file-name')).toBeNull()
  })

  it('names seasons by their number, not their own title', async () => {
    api.show.mockResolvedValue({ ...andor, seasonDetail: [{ ...season(4, [episode(4, 1, 'Monsters Among Us', [])]), title: 'Freak Show' }] })
    renderPage(<ShowDetailPage id="andor" />)
    expect(await screen.findByRole('tab', { name: /^Season 4/ })).toBeTruthy()
    expect(screen.queryByText(/Freak Show/)).toBeNull()
  })

  it('does not call episodes that are not out yet missing', async () => {
    const soon = { ...episode(3, 1, 'TBA', []), airDate: undefined, status: 'Unreleased' }
    api.show.mockResolvedValue({ ...andor, seasonDetail: [...andor.seasonDetail, { ...season(3, [soon]), episodeCount: 0, missingCount: 0, unreleasedCount: 1 }] })
    const { container } = renderPage(<ShowDetailPage id="andor" />)
    fireEvent.click(await screen.findByRole('tab', { name: 'Season 3 Unreleased' }))
    expect(container.querySelector('.episode-date-cell')?.textContent).toBe('No date yet')
    expect(screen.getByText('1 not released yet')).toBeTruthy()
    fireEvent.click(within(container.querySelector('.season-bar') as HTMLElement).getByText('Missing'))
    expect(screen.getByText('No episodes match this filter.')).toBeTruthy()
  })
})
