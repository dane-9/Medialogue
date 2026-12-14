import type { MouseEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { Icon } from './Icon'
import { Tooltip } from './Tooltip'
import { upgradeMediaLink } from '../lib/upgradeTargets'
import type { UpgradeCheckState } from '../lib/upgradeChecks'

/**
 * A title's upgrade button on its library card. Green while Upgrade Media
 * holds an upgrade for it, and then it opens that upgrade there; otherwise it
 * checks the trackers, tracing its outline while it does, and turns red for a
 * moment when nothing turned up. The page runs the checks (useUpgradeChecks),
 * so a check started for a whole selection shows on every card.
 */
export function UpgradeCheckButton({ title, candidateId, state, onCheck }: {
  title: string
  /** The title's candidate in Upgrade Media, when it has one. */
  candidateId?: string
  state?: UpgradeCheckState
  onCheck: () => void
}) {
  const navigate = useNavigate()
  const has = Boolean(candidateId) && !state
  const onClick = (event: MouseEvent) => {
    // The card around it is a link to the title.
    event.preventDefault()
    event.stopPropagation()
    if (state === 'checking') return
    if (candidateId) navigate(upgradeMediaLink(candidateId))
    else onCheck()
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
      onClick={onClick}
    ><Icon name="upgrade-media" size={13} /></button>
  </Tooltip>
}
