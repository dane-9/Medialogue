// @vitest-environment jsdom
import { fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { expect, it } from 'vitest'
import { ClearSearch, Input } from './ui'

function Field() {
  const [text, setText] = useState('')
  return <div className="search-field"><Input aria-label="Find" value={text} onChange={(event) => setText(event.target.value)} /><ClearSearch value={text} onClear={() => setText('')} /></div>
}

it('empties the search field and keeps the caret in it', () => {
  render(<Field />)
  expect(screen.queryByRole('button', { name: 'Clear search' })).toBeNull()
  const field = screen.getByLabelText('Find') as HTMLInputElement
  fireEvent.change(field, { target: { value: 'key' } })
  fireEvent.click(screen.getByRole('button', { name: 'Clear search' }))
  expect(field.value).toBe('')
  expect(document.activeElement).toBe(field)
  expect(screen.queryByRole('button', { name: 'Clear search' })).toBeNull()
})
