import { createContext, useCallback, useContext, useRef } from 'react'
import type { Dispatch, SetStateAction } from 'react'
import { kodiApi } from '../api/modules/kodi'
import type { Movie, Show } from '../types'

/** Whether a Kodi is connected; without one there is nothing to hide titles from. */
export const KodiConnectedContext = createContext(false)
export const useKodiConnected = () => useContext(KodiConnectedContext)

export const KODI_HIDDEN_FILTER = 'Hidden from Kodi'

/** Hide titles from Kodi, or show them again. The list changes at once and is saved behind. */
export function useKodiVisibility<T extends Movie | Show>(
  mediaType: 'movies' | 'shows', setItems: Dispatch<SetStateAction<T[]>>, reload: () => void, onFailure: (message: string) => void,
) {
  const latest = useRef({ reload, onFailure })
  latest.current = { reload, onFailure }
  return useCallback(async (titles: T[], hidden: boolean) => {
    const changing = new Set(titles.filter((title) => Boolean(title.kodiHidden) !== hidden).map((title) => title.id))
    if (!changing.size) return
    const mark = (value: boolean) => setItems((current) => current.map((item) => changing.has(item.id) ? { ...item, kodiHidden: value } : item))
    mark(hidden)
    try {
      await kodiApi.setVisibility(mediaType, titles.filter((title) => changing.has(title.id)).map((title) => title.internalId ?? title.id), hidden)
    } catch (reason) {
      mark(!hidden)
      latest.current.onFailure(reason instanceof Error ? reason.message : 'Could not change what Kodi shows.')
    }
    latest.current.reload()
  }, [mediaType, setItems])
}
