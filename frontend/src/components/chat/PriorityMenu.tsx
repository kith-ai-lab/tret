/** Cohort composer's bottom-right controls: the Priority menu (the router
 *  objective, in words — R27) and the model label beside it. Sized and placed
 *  like a chat app's model picker: a quiet text button next to Send that opens
 *  a small menu upward, with a tooltip on hover. */
import { type KeyboardEvent, useEffect, useRef, useState } from 'react'

import type { ModelPolicy } from '../../api/client'
import { modelDisplayName } from './modelNames'
import './chat-thread.css'
import './session-folders.css'

/** R27: cohort wording for the routing objective, with a one-line reason each
 *  (the backend objectives in plain words — router_llm/objectives.py). */
export const PRIORITY_OPTIONS: { value: string; label: string; desc: string }[] = [
  { value: 'balanced', label: 'Balanced', desc: 'A capable model at a sensible cost' },
  { value: 'eco', label: 'Lower climate impact', desc: 'Lowest estimated energy use first' },
  { value: 'token_conservation', label: 'Lower cost', desc: 'Smaller models that are enough for the task' },
  { value: 'quality', label: 'Best quality', desc: 'The most capable model, at a higher cost' },
]

export function priorityLabel(objective: string): string {
  return PRIORITY_OPTIONS.find((o) => o.value === objective)?.label ?? 'Balanced'
}

export function PriorityMenu({
  objective,
  onChange,
}: {
  /** Empty means the default (balanced), same as the stored value's default. */
  objective: string
  onChange: (v: string) => void
}) {
  const value = objective || 'balanced'
  const current = PRIORITY_OPTIONS.find((o) => o.value === value) ?? PRIORITY_OPTIONS[0]
  const [open, setOpen] = useState(false)
  // After a pick the pointer is still over the button: keep the tooltip down
  // until it leaves (or focus moves away), so it does not pop up over the
  // choice just made.
  const [quiet, setQuiet] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (!wrapRef.current?.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [open])

  // Focus the selected item on open.
  useEffect(() => {
    if (open) wrapRef.current?.querySelector<HTMLElement>('[aria-checked="true"]')?.focus()
  }, [open])

  const close = (restoreFocus: boolean) => {
    setOpen(false)
    setQuiet(true)
    if (restoreFocus) triggerRef.current?.focus()
  }

  const onMenuKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const items = Array.from(e.currentTarget.querySelectorAll<HTMLElement>('[role="menuitemradio"]'))
    const index = items.indexOf(document.activeElement as HTMLElement)
    if (e.key === 'Escape') {
      e.preventDefault()
      e.stopPropagation()
      close(true)
    } else if (e.key === 'Tab') {
      setOpen(false)
    } else if (e.key === 'ArrowDown') {
      e.preventDefault()
      items[(index + 1) % items.length]?.focus()
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      items[(index - 1 + items.length) % items.length]?.focus()
    } else if (e.key === 'Home') {
      e.preventDefault()
      items[0]?.focus()
    } else if (e.key === 'End') {
      e.preventDefault()
      items[items.length - 1]?.focus()
    }
  }

  return (
    <div
      className={`chat-priority-wrap chat-tip${open || quiet ? ' open' : ''}`}
      ref={wrapRef}
      onMouseLeave={() => setQuiet(false)}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setQuiet(false)
      }}
      data-tip={`Priority: ${current.label}. ${current.desc}. Tret picks the model for each message to suit it.`}
    >
      <button
        type="button"
        ref={triggerRef}
        className="chat-priority-btn"
        aria-label={`Priority: ${current.label}`}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        onKeyDown={(e) => {
          if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && !open) {
            e.preventDefault()
            setOpen(true)
          }
        }}
      >
        {current.label}
        <CaretDown />
      </button>
      {open && (
        <div className="chat-plus-menu chat-priority-menu" role="menu" aria-label="Priority" onKeyDown={onMenuKeyDown}>
          <div className="chat-priority-menu-head">Priority — Tret picks the model for each message to suit it</div>
          {PRIORITY_OPTIONS.map((o) => (
            <button
              key={o.value}
              type="button"
              role="menuitemradio"
              aria-checked={o.value === value}
              className="chat-plus-item chat-priority-item"
              onClick={() => {
                onChange(o.value)
                close(true)
              }}
            >
              <span className="chat-priority-item-label">
                {o.label}
                {o.value === value && <CheckIcon />}
              </span>
              <span className="desc">{o.desc}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

/** The model beside Priority: the harness's pinned model if it has one, else
 *  the model that answered the latest reply in this session, else "Auto" (a
 *  new session, before the router has picked anything). It never guesses the
 *  next pick: the router decides that per message. */
export function ModelLabel({
  lastModel,
  policy,
  models,
}: {
  lastModel?: string | null
  policy?: ModelPolicy
  models?: readonly { id: string; display_name?: string | null }[]
}) {
  const pinned = policy?.mode === 'pinned' && policy.model ? policy.model : null
  let label: string
  let tip: string
  if (pinned) {
    label = modelDisplayName(pinned, models)
    tip = `This session always uses ${pinned}.`
  } else if (lastModel) {
    label = modelDisplayName(lastModel, models)
    tip = `The last reply used ${lastModel}. Tret picks the model for each message to suit your Priority, so the next one may differ.`
  } else {
    label = 'Auto'
    tip = 'Tret picks the model for each message to suit your Priority.'
  }
  return (
    <span className="chat-model-wrap chat-tip" data-tip={tip}>
      <span className="chat-model-label" tabIndex={0} aria-label={`Model: ${label}. ${tip}`}>
        {label}
      </span>
    </span>
  )
}

function CaretDown() {
  return (
    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M6 9l6 6 6-6" />
    </svg>
  )
}

function CheckIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M20 6L9 17l-5-5" />
    </svg>
  )
}
