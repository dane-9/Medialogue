import type { MouseEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { Icon } from './Icon'
import { Tooltip } from './Tooltip'
import { replaceMediaLink } from '../lib/replaceTargets'

/**
 * Corner marks on a library card for what needs a look: open problems, and a
 * place in Replace Media, which opens it there. Nothing shows when all is well.
 */
export function TitleMarks({ title, problems, replaceKey }: { title: string; problems: number; replaceKey?: string }) {
  const navigate = useNavigate()
  const openReplace = (event: MouseEvent) => {
    // The card around it is a link to the title.
    event.preventDefault()
    event.stopPropagation()
    if (replaceKey) navigate(replaceMediaLink(replaceKey))
  }
  return <>
    {replaceKey && <Tooltip asChild content="In Replace Media · open it there">
      <button type="button" className="title-mark title-mark-replace" aria-label={`Open ${title} in Replace Media`} onClick={openReplace}><Icon name="refresh" size={13} /></button>
    </Tooltip>}
    {problems > 0 && <Tooltip asChild content={`${problems} ${problems === 1 ? 'problem' : 'problems'} · open the title to see ${problems === 1 ? 'it' : 'them'}`}>
      <span className="title-mark title-mark-problem" aria-label={`${title} has ${problems} ${problems === 1 ? 'problem' : 'problems'}`}><Icon name="alert" size={12} /></span>
    </Tooltip>}
  </>
}
