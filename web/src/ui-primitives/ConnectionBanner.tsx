import css from './ConnectionBanner.module.css'

export function ConnectionBanner({ reconnecting, label }: {
  reconnecting: boolean
  label: string
}) {
  if (!reconnecting) return null
  return <div className={css.banner}>{label}</div>
}
