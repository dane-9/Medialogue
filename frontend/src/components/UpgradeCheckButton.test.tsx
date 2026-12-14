// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({ searchUpgrades: vi.fn(), waitForJobs: vi.fn() }))
vi.mock('../api/modules/upgrades', () => ({ upgradesApi: { searchUpgrades: api.searchUpgrades } }))
vi.mock('../api/modules/system', () => ({ systemApi: { waitForJobs: api.waitForJobs } }))

import { UpgradeCheckButton } from './UpgradeCheckButton'
import { NOTHING_FOUND_MS, useUpgradeChecks, type UpgradeCheckState } from '../lib/upgradeChecks'
import { upgradeSnoozed, upgradeTargetsOf } from '../lib/upgradeTargets'
import type { UpgradeCandidate } from '../types'

afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks() })

function Where() {
  const location = useLocation()
  return <output data-testid="where">{location.pathname + location.search}</output>
}

const renderButton = (candidateId: string | undefined, state: UpgradeCheckState | undefined, onCheck = vi.fn()) => render(
  <MemoryRouter initialEntries={['/movies']}>
    <Routes><Route path="*" element={<><UpgradeCheckButton title="Dune" candidateId={candidateId} state={state} onCheck={onCheck} /><Where /></>} /></Routes>
  </MemoryRouter>,
)

describe('UpgradeCheckButton', () => {
  it('is green while an upgrade waits, and opens it in Upgrade Media instead of checking', () => {
    const onCheck = vi.fn()
    renderButton('cand-1', undefined, onCheck)
    const button = screen.getByRole('button', { name: 'Open the upgrade for Dune in Upgrade Media' })
    expect(button.className).toContain('has-upgrade')
    fireEvent.click(button)
    expect(onCheck).not.toHaveBeenCalled()
    expect(screen.getByTestId('where').textContent).toBe('/upgrade-media?focus=cand-1')
  })

  it('checks when there is no upgrade, and ignores clicks while checking', () => {
    const onCheck = vi.fn()
    const view = renderButton(undefined, undefined, onCheck)
    fireEvent.click(screen.getByRole('button', { name: 'Check Dune for an upgrade' }))
    expect(onCheck).toHaveBeenCalledTimes(1)
    view.unmount()
    renderButton(undefined, 'checking', onCheck)
    const busy = screen.getByRole('button', { name: 'Checking Dune for an upgrade' })
    expect(busy.className).toContain('checking')
    expect(busy.getAttribute('aria-busy')).toBe('true')
    fireEvent.click(busy)
    expect(onCheck).toHaveBeenCalledTimes(1)
  })

  it('is red when the check found nothing', () => {
    renderButton(undefined, 'nothing')
    expect(screen.getByRole('button', { name: 'Check Dune for an upgrade' }).className).toContain('nothing-found')
  })
})

describe('useUpgradeChecks', () => {
  const titles = [
    { key: 'a', resource: '1', title: 'Alien' },
    { key: 'b', resource: '2', title: 'Heat' },
  ]

  it('marks every title checking at once, then green where an upgrade turned up and red where none did', async () => {
    vi.useFakeTimers()
    let release: () => void = () => undefined
    const gate = new Promise<void>((resolve) => { release = resolve })
    api.searchUpgrades.mockImplementation(async ({ movieId }: { movieId: string }) => ({ jobId: `job-${movieId}` }))
    api.waitForJobs.mockImplementation(async () => { await gate; return [{ state: 'completed' }] })
    const reloadTargets = vi.fn(async () => new Map([['a', 'cand-a']]))
    const onFailure = vi.fn()
    const { result } = renderHook(() => useUpgradeChecks({ mediaType: 'movies', reloadTargets, onFailure }))

    let done: Promise<void> = Promise.resolve()
    act(() => { done = result.current.check(titles) })
    expect([...result.current.states]).toEqual([['a', 'checking'], ['b', 'checking']])
    expect(api.searchUpgrades).toHaveBeenCalledWith({ movieId: '1' })

    await act(async () => { release(); await done })
    expect(result.current.states.get('a')).toBeUndefined()
    expect(result.current.states.get('b')).toBe('nothing')
    expect(onFailure).not.toHaveBeenCalled()
    act(() => { vi.advanceTimersByTime(NOTHING_FOUND_MS) })
    expect(result.current.states.size).toBe(0)
  })

  it('reports the titles whose check failed, and turns them red', async () => {
    api.searchUpgrades.mockResolvedValue({ jobId: 'job' })
    api.waitForJobs.mockResolvedValue([{ state: 'failed' }])
    const onFailure = vi.fn()
    const { result } = renderHook(() => useUpgradeChecks({ mediaType: 'shows', reloadTargets: async () => new Map(), onFailure }))
    await act(async () => { await result.current.check([titles[1]]) })
    expect(api.searchUpgrades).toHaveBeenCalledWith({ showId: '2' })
    expect(result.current.states.get('b')).toBe('nothing')
    expect(onFailure).toHaveBeenCalledWith(expect.stringContaining('Heat (failed)'))
  })
})

describe('upgradeTargetsOf', () => {
  const candidate = (over: Partial<UpgradeCandidate>) => ({ id: 'c', mediaType: 'movies', ...over }) as UpgradeCandidate

  it('maps movies by movie id and shows by show id, first candidate winning', () => {
    const rows = [
      candidate({ id: 'm1', mediaType: 'movies', movieId: 'movie-a' }),
      candidate({ id: 's1', mediaType: 'shows', seasonId: 'season-1', showId: 'show-a' }),
      candidate({ id: 's2', mediaType: 'shows', seasonId: 'season-2', showId: 'show-a' }),
    ]
    expect([...upgradeTargetsOf(rows, 'movies')]).toEqual([['movie-a', 'm1']])
    expect([...upgradeTargetsOf(rows, 'shows')]).toEqual([['show-a', 's1']])
  })

  it('leaves out upgrades that already finished, and snoozed ones', () => {
    const later = new Date(Date.now() + 86_400_000).toISOString()
    const rows = [
      candidate({ id: 'm1', movieId: 'movie-a', executionState: 'completed' }),
      candidate({ id: 'm2', movieId: 'movie-b', snoozedUntil: later }),
    ]
    expect(upgradeTargetsOf(rows, 'movies').size).toBe(0)
  })

  it('counts a snooze only while it runs and the upgrade has not started', () => {
    const now = Date.parse('2026-12-14T12:00:00Z')
    expect(upgradeSnoozed({ snoozedUntil: '2026-12-15T00:00:00Z' }, now)).toBe(true)
    expect(upgradeSnoozed({ snoozedUntil: '2026-12-13T00:00:00Z' }, now)).toBe(false)
    expect(upgradeSnoozed({ snoozedUntil: '2026-12-15T00:00:00Z', executionState: 'downloading' }, now)).toBe(false)
  })
})
