import { useEffect, useLayoutEffect, useState } from 'react'
import type { CSSProperties, ReactNode } from 'react'
import { createPortal } from 'react-dom'
import css from './Toast.module.css'

const HOLD_MS = 3000
const FADE_MS = 1000

export function Toast({ text, icon, anchor, holdMs = HOLD_MS, onDone }: {
  text: string
  icon?: ReactNode
  anchor?: HTMLElement | null
  holdMs?: number
  onDone: () => void
}) {
  useEffect(() => {
    const timer = setTimeout(onDone, holdMs + FADE_MS)
    return () => { clearTimeout(timer) }
  }, [holdMs, onDone])
  const [left, setLeft] = useState<number | null>(null)
  useLayoutEffect(() => {
    if (anchor == null) return
    const measure = (): void => {
      const rect = anchor.getBoundingClientRect()
      setLeft(rect.left + rect.width / 2)
    }
    measure()
    window.addEventListener('resize', measure)
    return () => { window.removeEventListener('resize', measure) }
  }, [anchor])
  return createPortal(
    <div
      className={css.toast}
      role="alert"
      style={{
        ...left === null ? {} : { left },
        '--dsh-toast-hold': `${String(holdMs)}ms`,
      } as CSSProperties}
    >
      {icon !== undefined && <span className={css.icon} aria-hidden>{icon}</span>}
      <span className={css.text}>{text}</span>
    </div>,
    document.body,
  )
}
