// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { UpgradeCheckButton, type UpgradeCheckOutcome } from './UpgradeCheckButton'
import { upgradeTargetsOf } from '../lib/upgradeTargets'
import type { UpgradeCandidate } from '../types'

afterEach(() => { cleanup(); vi.useRealTimers() })

function Where() {
  const location = useLocation()
  return <output data-testid="where">{location.pathname + location.search}</output>
}

const renderButton = (candidateId: string | undefined, check: () => Promise<UpgradeCheckOutcome>) => render(
  <MemoryRouter initialEntries={['/movies']}>
    <Routes><Route path="*" element={<><UpgradeCheckButton title="Dune" candidateId={candidateId} check={check} /><Where /></>} /></Routes>
  </MemoryRouter>,
)

describe('UpgradeCheckButton', () => {
  it('is green while an upgrade waits, and opens it in Upgrade Media instead of checking', () => {
    const check = vi.fn()
    renderButton('cand-1', check)
    const button = screen.getByRole('button', { name: 'Open the upgrade for Dune in Upgrade Media' })
    expect(button.className).toContain('has-upgrade')
    fireEvent.click(button)
    expect(check).not.toHaveBeenCalled()
    expect(screen.getByTestId('where').textContent).toBe('/upgrade-media?focus=cand-1')
  })

  it('traces its outline while checking, then turns red for a moment when nothing is found', async () => {
    vi.useFakeTimers()
    let finish: (outcome: UpgradeCheckOutcome) => void = () => undefined
    renderButton(undefined, () => new Promise((resolve) => { finish = resolve }))
    const button = screen.getByRole('button', { name: 'Check Dune for an upgrade' })
    expect(button.className).not.toContain('has-upgrade')
    fireEvent.click(button)
    expect(button.className).toContain('checking')
    expect(button.getAttribute('aria-busy')).toBe('true')
    await act(async () => { finish('none') })
    expect(button.className).toContain('nothing-found')
    expect(button.className).not.toContain('checking')
    act(() => { vi.advanceTimersByTime(1200) })
    expect(button.className).not.toContain('nothing-found')
  })

  it('turns red as well when the check fails', async () => {
    renderButton(undefined, async () => 'failed')
    const button = screen.getByRole('button', { name: 'Check Dune for an upgrade' })
    await act(async () => { fireEvent.click(button) })
    expect(button.className).toContain('nothing-found')
  })

  it('goes green once a check finds an upgrade', async () => {
    let finish: (outcome: UpgradeCheckOutcome) => void = () => undefined
    const view = renderButton(undefined, () => new Promise((resolve) => { finish = resolve }))
    fireEvent.click(screen.getByRole('button', { name: 'Check Dune for an upgrade' }))
    await act(async () => { finish('found') })
    // The page reloads its targets before reporting found, so the id arrives with it.
    view.rerender(
      <MemoryRouter><UpgradeCheckButton title="Dune" candidateId="cand-2" check={async () => 'found'} /></MemoryRouter>,
    )
    const button = screen.getByRole('button', { name: 'Open the upgrade for Dune in Upgrade Media' })
    expect(button.className).toContain('has-upgrade')
    expect(button.className).not.toContain('nothing-found')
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

  it('leaves out upgrades that already finished', () => {
    const rows = [candidate({ id: 'm1', movieId: 'movie-a', executionState: 'completed' })]
    expect(upgradeTargetsOf(rows, 'movies').size).toBe(0)
  })
})
