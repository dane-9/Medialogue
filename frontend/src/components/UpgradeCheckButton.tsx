import { useEffect, useRef, useState } from 'react'
import type { MouseEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { Icon } from './Icon'
import { Tooltip } from './Tooltip'
import { upgradeMediaLink } from '../lib/upgradeTargets'

export type UpgradeCheckOutcome = 'found' | 'none' | 'failed'

/** How long a check that found nothing stays red. */
const NOTHING_FOUND_MS = 1200

/**
 * A title's upgrade button on its library card. Green while Upgrade Media
 * holds an upgrade for it, and then it opens that upgrade there; otherwise it
 * checks the trackers, tracing its outline while it does, and turns red for a
 * moment when nothing turned up.
 */
export function UpgradeCheckButton({ title, candidateId, check }: {
  title: string
  /** The title's candidate in Upgrade Media, when it has one. */
  candidateId?: string
  check: () => Promise<UpgradeCheckOutcome>
}) {
  const navigate = useNavigate()
  const [state, setState] = useState<'idle' | 'checking' | 'nothing'>('idle')
  const timer = useRef(0)
  useEffect(() => () => window.clearTimeout(timer.current), [])

  const has = Boolean(candidateId) && state === 'idle'
  const onClick = async (event: MouseEvent) => {
    // The card around it is a link to the title.
    event.preventDefault()
    event.stopPropagation()
    if (state === 'checking') return
    if (candidateId) { navigate(upgradeMediaLink(candidateId)); return }
    window.clearTimeout(timer.current)
    setState('checking')
    const outcome = await check()
    if (outcome === 'found') { setState('idle'); return }
    setState('nothing')
    timer.current = window.setTimeout(() => setState('idle'), NOTHING_FOUND_MS)
  }

  const tip = state === 'checking' ? 'Checking for an upgrade…'
    : state === 'nothing' ? 'No upgrade found'
      : has ? 'Upgrade available · open it in Upgrade Media'
        : 'Check for Upgrade'
  const label = state === 'checking' ? `Checking ${title} for an upgrade`
    : has ? `Open the upgrade for ${title} in Upgrade Media`
      : `Check ${title} for an upgrade`
  return <Tooltip asChild content={tip}>
    <button
      type="button"
      className={`icon-button upgrade-check ${has ? 'has-upgrade' : ''} ${state === 'checking' ? 'checking' : ''} ${state === 'nothing' ? 'nothing-found' : ''}`}
      aria-label={label}
      aria-busy={state === 'checking'}
      onClick={(event) => void onClick(event)}
    ><Icon name="upgrade-media" size={13} /></button>
  </Tooltip>
}
