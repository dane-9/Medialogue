

export const UNKNOWN_LANGUAGE = 'Unknown'

/** The languages to show on a release: only when its name states them (a
 *  language or MULTI tag). Otherwise the list is a guess from the indexer or
 *  the movie's original language, and a pill on every row says nothing. */
export function releaseLanguages(parser: Record<string, unknown> | undefined): string[] {
  if (parser?.languages_in_title !== true) return []
  const raw = parser?.languages
  if (!Array.isArray(raw)) return []
  const seen = new Set<string>()
  const names: string[] = []
  for (const item of raw) {
    if (typeof item !== 'string') continue
    const name = item.trim()
    if (!name || seen.has(name.toLowerCase())) continue
    seen.add(name.toLowerCase())
    names.push(name)
  }
  return names
}

export function languageLabel(names: string[]): string | null {
  if (!names.length) return null
  return names.length === 1 ? names[0] : 'Multi-Language'
}
