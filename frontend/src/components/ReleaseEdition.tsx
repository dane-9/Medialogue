import { useEffect, useState } from 'react'
import { moviesApi } from '../api/modules/movies'
import { CUSTOM_EDITION, THEATRICAL_EDITION, editionChoices } from '../pages/shared'
import type { MovieEditionUpdate, MovieRelease } from '../types'
import { Dropdown } from './Dropdown'
import { Input } from './ui'

const FROM_NAME = '__automatic__'

/** The edition of one movie copy, changed in place. */
export function ReleaseEdition({ movieId, release, options, onSaved, onError }: {
  movieId: string
  release: MovieRelease
  options: string[]
  onSaved: (message: string) => void
  onError: (message: string) => void
}) {
  const current = release.edition || THEATRICAL_EDITION
  const [typing, setTyping] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  useEffect(() => setTyping(null), [release.id, release.edition])

  const save = async (update: Omit<MovieEditionUpdate, 'releaseId'>) => {
    setSaving(true)
    try {
      const result = await moviesApi.updateMovieReleaseEditions(movieId, [{ releaseId: release.id, ...update }])
      const saved = result.releases.find((item) => item.releaseId === release.id)
      setTyping(null)
      onSaved(`Edition set to ${saved?.effectiveEdition || THEATRICAL_EDITION}.`)
    } catch (reason) { onError(reason instanceof Error ? reason.message : 'Could not save the edition.') }
    finally { setSaving(false) }
  }
  const saveTyped = () => {
    const edition = typing?.trim()
    if (!edition || edition === current) setTyping(null)
    else void save({ mode: 'named', edition })
  }

  if (typing !== null) return <div className="release-edition">
    <Input autoFocus aria-label={`Custom edition for ${release.name}`} placeholder="Custom edition" maxLength={128} value={typing} disabled={saving}
      onChange={(event) => setTyping(event.target.value)}
      onBlur={saveTyped}
      onKeyDown={(event) => {
        if (event.key === 'Enter') event.currentTarget.blur()
        if (event.key === 'Escape') setTyping(null)
      }} />
  </div>

  const choices = editionChoices(options)
  return <div className="release-edition">
    <Dropdown
      ariaLabel={`Edition for ${release.name}`}
      value={current}
      disabled={saving}
      options={[
        ...(release.editionOverrideActive ? [{ value: FROM_NAME, label: `From the name (${release.parsedEdition || THEATRICAL_EDITION})` }] : []),
        ...(choices.includes(current) ? choices : [current, ...choices]).map((edition) => ({ value: edition, label: edition })),
        { value: CUSTOM_EDITION, label: 'Other…' },
      ]}
      onChange={(value) => {
        if (value === CUSTOM_EDITION) setTyping('')
        else if (value === FROM_NAME) void save({ mode: 'automatic' })
        else if (value !== current) void save({ mode: 'named', edition: value })
      }}
    />
  </div>
}
