import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useNavigationType } from 'react-router-dom'

// What a library page was showing, kept for this browser tab: its filter,
// sort and search, and how far down it was scrolled, so coming back from a
// title's page lands where you left. Session storage, so a new tab starts fresh.

const PREFIX = 'medialogue.view.'

function read<T>(key: string, fallback: T): T {
  try {
    const stored = window.sessionStorage.getItem(PREFIX + key)
    return stored === null ? fallback : JSON.parse(stored) as T
  } catch { return fallback }
}

function write(key: string, value: unknown) {
  try { window.sessionStorage.setItem(PREFIX + key, JSON.stringify(value)) } catch { /* storage full or off: nothing to keep */ }
}

/** useState that remembers its value for the tab under `key`. */
export function useRememberedState<T>(key: string, fallback: T) {
  const [value, setValue] = useState<T>(() => read(key, fallback))
  useEffect(() => { write(key, value) }, [key, value])
  return [value, setValue] as const
}

/** The element the app's pages scroll in (see Shell). */
export const pageScroller = () => document.querySelector<HTMLElement>('.page-scroll')

/**
 * Keeps the page's scroll position under `key`, and puts it back when you
 * return with Back (or Forward) once `ready`, that is once the list is on
 * screen at its full height. Arriving any other way starts at the top.
 */
export function useScrollMemory(key: string, ready: boolean) {
  const navigation = useNavigationType()
  const pending = useRef(navigation === 'POP')

  useEffect(() => {
    const scroller = pageScroller()
    if (!scroller) return
    let frame = 0
    const save = () => {
      if (frame) return
      frame = window.requestAnimationFrame(() => { frame = 0; write(`${key}.scroll`, scroller.scrollTop) })
    }
    scroller.addEventListener('scroll', save, { passive: true })
    return () => {
      scroller.removeEventListener('scroll', save)
      if (frame) window.cancelAnimationFrame(frame)
    }
  }, [key])

  useLayoutEffect(() => {
    if (!pending.current || !ready) return
    pending.current = false
    const top = read(`${key}.scroll`, 0)
    const scroller = pageScroller()
    if (!scroller || !top) return
    // A virtual list sizes its spacers from the rows it measures as they
    // render, so the page may take a few frames to reach its full height.
    // Keep putting it back until it holds, unless you scroll first.
    let frame = 0
    let tries = 0
    const stop = () => { window.cancelAnimationFrame(frame); frame = 0 }
    const settle = () => {
      scroller.scrollTop = top
      tries += 1
      frame = Math.abs(scroller.scrollTop - top) > 1 && tries < 60 ? window.requestAnimationFrame(settle) : 0
    }
    settle()
    scroller.addEventListener('wheel', stop, { passive: true, once: true })
    scroller.addEventListener('touchstart', stop, { passive: true, once: true })
    return () => {
      stop()
      scroller.removeEventListener('wheel', stop)
      scroller.removeEventListener('touchstart', stop)
    }
  }, [key, ready])
}
