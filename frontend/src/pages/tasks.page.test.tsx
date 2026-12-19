// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({ scheduledTasks: vi.fn(), jobHistory: vi.fn(), job: vi.fn() }))
vi.mock('../api/modules/system', () => ({ systemApi: api }))
vi.mock('../lib/liveRefresh', () => ({ useLiveRefresh: () => undefined }))

import { TasksPage } from './tasks'

beforeEach(() => {
  vi.useFakeTimers()
  api.scheduledTasks.mockResolvedValue([])
  api.jobHistory.mockImplementation(async ({ page }: { page: number }) => ({ items: [], total: 200, pages: 4, page }))
})
afterEach(() => { cleanup(); vi.useRealTimers(); vi.clearAllMocks() })

const lastSearch = () => api.jobHistory.mock.lastCall?.[0] as { search: string; page: number }

it('searches from the first page, and the x brings the whole history back', async () => {
  render(<MemoryRouter initialEntries={['/tasks?page=3']}><TasksPage /></MemoryRouter>)
  await act(async () => { await vi.advanceTimersByTimeAsync(10) })
  expect(lastSearch()).toMatchObject({ search: '', page: 3 })
  const field = screen.getByLabelText('Search history') as HTMLInputElement
  fireEvent.change(field, { target: { value: 'web' } })
  await act(async () => { await vi.advanceTimersByTimeAsync(350) })
  expect(lastSearch()).toMatchObject({ search: 'web', page: 1 })
  fireEvent.click(screen.getByRole('button', { name: 'Clear search' }))
  await act(async () => { await vi.advanceTimersByTimeAsync(350) })
  expect(field.value).toBe('')
  expect(lastSearch()).toMatchObject({ search: '', page: 1 })
})
