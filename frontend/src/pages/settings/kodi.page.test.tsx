// @vitest-environment jsdom
import { act, cleanup, fireEvent, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { installLiveEvents, renderPage } from '../../test/pageHarness'
import type { KodiDevice } from '../../api/modules/kodi'

const api = vi.hoisted(() => ({ devices: vi.fn(), pairingCode: vi.fn(), disconnect: vi.fn(), hidden: vi.fn(), setVisibility: vi.fn() }))
vi.mock('../../api/modules/kodi', () => ({ kodiApi: api }))

import { KodiSettings } from './kodi'

const shield: KodiDevice = {
  id: 'device-1', name: 'Shield', created_at: '2026-12-17T10:00:00Z', last_seen_at: '2026-12-17T10:05:00Z',
  status: { addon_version: '1.0.0', kodi_version: '22.0', movies: 2159, episodes: 1, waiting_removals: 0, not_added: ['Up'], error: null },
}

let live: ReturnType<typeof installLiveEvents>
beforeEach(() => { vi.useFakeTimers(); live = installLiveEvents(); api.hidden.mockResolvedValue({ libraries: [], titles: [] }) })
afterEach(() => { cleanup(); live.uninstall(); vi.useRealTimers(); vi.resetAllMocks() })
const settle = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })

it('shows a code until a Kodi uses it, then that Kodi', async () => {
  api.devices.mockResolvedValue([])
  api.pairingCode.mockResolvedValue({ code: '12345678', expires_in: 600 })
  renderPage(<KodiSettings />)
  await settle()
  fireEvent.click(screen.getByRole('button', { name: /Connect a Kodi/ }))
  await settle()
  expect(screen.getByText('1234 5678')).toBeTruthy()

  api.devices.mockResolvedValue([shield])
  await settle(3000)
  expect(screen.queryByText('1234 5678')).toBeNull()
  expect(screen.getByText(/Shield is connected/)).toBeTruthy()
  expect(screen.getByText(/2.?159 movies, 1 episode/)).toBeTruthy()
  expect(screen.getByText('1 title Kodi could not add')).toBeTruthy()
})

it('says when removals wait for an answer on the Kodi', async () => {
  api.devices.mockResolvedValue([{ ...shield, status: { ...shield.status, waiting_removals: 40 } }])
  renderPage(<KodiSettings />)
  await settle()
  expect(screen.getByText('Needs your OK on the Kodi')).toBeTruthy()
  expect(screen.getByText('40 removals waiting')).toBeTruthy()
})

it('lists what is hidden, and shows a title in Kodi again', async () => {
  api.devices.mockResolvedValue([shield])
  const title = { id: 'uuid-1', resource_id: '14160', media_type: 'movies', title: 'Up', year: 2009, poster_ref: null }
  api.hidden.mockResolvedValue({ libraries: [], titles: [title] })
  renderPage(<KodiSettings />)
  await settle()
  expect(screen.getByRole('link', { name: 'Up' }).getAttribute('href')).toBe('/movies/14160')

  api.setVisibility.mockResolvedValue({ updated: 1 })
  api.hidden.mockResolvedValue({ libraries: [], titles: [] })
  fireEvent.click(screen.getByRole('button', { name: 'Show in Kodi' }))
  await settle()
  expect(api.setVisibility).toHaveBeenCalledWith('movies', ['uuid-1'], false)
  expect(screen.queryByRole('link', { name: 'Up' })).toBeNull()
})
