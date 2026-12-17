// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { MovieRelease } from '../types'

const update = vi.hoisted(() => vi.fn())
vi.mock('../api/modules/movies', () => ({ moviesApi: { updateMovieReleaseEditions: update } }))

import { ReleaseEdition } from './ReleaseEdition'

const release = (values: Partial<MovieRelease> = {}) => ({
  id: 'r1', name: 'Mr.and.Mrs.Smith.2005', editionOverrideActive: false, state: 'current', directories: [], ...values,
}) as unknown as MovieRelease
const saved = vi.fn()
const failed = vi.fn()
const show = (value: MovieRelease) => render(<ReleaseEdition movieId="m1" release={value} options={["Director's Cut", 'Theatrical Cut']} onSaved={saved} onError={failed} />)
const pick = (name: string) => {
  fireEvent.click(screen.getByLabelText(/^Edition for/))
  const option = screen.getByRole('option', { name })
  fireEvent.mouseDown(option)
  fireEvent.click(option)
}

afterEach(() => { cleanup(); vi.clearAllMocks() })

it('shows the edition and saves another one', async () => {
  update.mockResolvedValue({ releases: [{ releaseId: 'r1', effectiveEdition: "Director's Cut" }] })
  show(release())
  expect(screen.getByLabelText(/^Edition for/).textContent).toContain('Theatrical Cut')
  expect(screen.queryByText(/From the name/)).toBeNull()
  pick("Director's Cut")
  await waitFor(() => expect(saved).toHaveBeenCalledWith("Edition set to Director's Cut."))
  expect(update).toHaveBeenCalledWith('m1', [{ releaseId: 'r1', mode: 'named', edition: "Director's Cut" }])
})

it('goes back to what the release name says', async () => {
  update.mockResolvedValue({ releases: [{ releaseId: 'r1', effectiveEdition: "Director's Cut" }] })
  show(release({ edition: 'Fan Cut', parsedEdition: "Director's Cut", editionOverrideActive: true }))
  expect(screen.getByLabelText(/^Edition for/).textContent).toContain('Fan Cut')
  pick("From the name (Director's Cut)")
  await waitFor(() => expect(update).toHaveBeenCalledWith('m1', [{ releaseId: 'r1', mode: 'automatic' }]))
})

it('takes a custom edition, and reports a failure', async () => {
  update.mockRejectedValue(new Error('No longer present.'))
  show(release())
  pick('Other…')
  const input = screen.getByLabelText(/^Custom edition for/)
  fireEvent.change(input, { target: { value: 'Fan Cut' } })
  fireEvent.blur(input)
  await waitFor(() => expect(failed).toHaveBeenCalledWith('No longer present.'))
  expect(update).toHaveBeenCalledWith('m1', [{ releaseId: 'r1', mode: 'named', edition: 'Fan Cut' }])
})
