import css from './MessageText.module.css'

export function MessageText({ text }: { text: string }) {
  return <div className={css.text}>{text}</div>
}
