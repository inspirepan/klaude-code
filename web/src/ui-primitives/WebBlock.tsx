import clsx from 'clsx'
import { MarkdownText, type MarkdownLabels } from './markdown/MarkdownText.tsx'
import css from './WebBlock.module.css'

export interface WebSourceView {
  url: string
  title?: string | undefined
  snippet?: string | undefined
  publishedAt?: string | undefined
}

export interface WebSearchBlockProps {
  kind: 'search'
  labels: WebBlockLabels
  answer?: string | undefined
  sources: WebSourceView[]
  truncated: boolean
  className?: string | undefined
}

export interface WebFetchBlockProps {
  kind: 'fetch'
  labels: WebBlockLabels
  url: string
  statusCode: number
  truncated: boolean
  className?: string | undefined
}

export type WebBlockProps = WebSearchBlockProps | WebFetchBlockProps

export interface WebBlockLabels {
  noResults: string
  sourcesTruncated: string
  http: string
  contentTruncated: string
  markdown: MarkdownLabels
}

function safeHref(url: string): string | undefined {
  try {
    const { protocol } = new URL(url)
    return protocol === 'http:' || protocol === 'https:' ? url : undefined
  } catch {
    return undefined
  }
}

function linkLabel(url: string, title: string | undefined): string {
  if (title !== undefined && title !== '') return title
  try {
    const { hostname } = new URL(url)
    return hostname === '' ? url : hostname
  } catch {
    return url
  }
}

function SafeLink({ url, label, className }: { url: string; label: string; className?: string | undefined }) {
  const href = safeHref(url)
  if (href === undefined) return <span className={className}>{label}</span>
  return (
    <a className={className} href={href} target="_blank" rel="noopener noreferrer">
      {label}
    </a>
  )
}

function SourceItem({ source, ordinal }: { source: WebSourceView; ordinal: number }) {
  return (
    <li className={css.source} value={ordinal}>
      <SafeLink url={source.url} label={linkLabel(source.url, source.title)} className={css.sourceLink} />
      {source.snippet !== undefined && source.snippet !== '' && (
        <div className={css.snippet}>{source.snippet}</div>
      )}
      {source.publishedAt !== undefined && source.publishedAt !== '' && (
        <div className={css.published}>{source.publishedAt}</div>
      )}
    </li>
  )
}

function WebSearchBlock({ answer, sources, truncated, labels, className }: WebSearchBlockProps) {
  const empty = (answer === undefined || answer === '') && sources.length === 0
  return (
    <div className={clsx(css.block, className)} data-web="search">
      {answer !== undefined && answer !== '' && (
        <div className={css.answer}><MarkdownText text={answer} labels={labels.markdown} /></div>
      )}
      {empty ? (
        <div className={css.empty}>{labels.noResults}</div>
      ) : (
        <ol className={css.sources}>
          {sources.map((source, index) => <SourceItem key={index} source={source} ordinal={index + 1} />)}
        </ol>
      )}
      {truncated && <div className={css.truncated}>{labels.sourcesTruncated}</div>}
    </div>
  )
}

function WebFetchBlock({ url, statusCode, truncated, labels, className }: WebFetchBlockProps) {
  return (
    <div className={clsx(css.block, css.fetch, className)} data-web="fetch">
      <SafeLink url={url} label={url} className={css.fetchUrl} />
      <div className={css.fetchMeta}>
        <span className={css.status}>{labels.http} {statusCode}</span>
        {truncated && <span className={css.truncated}>{labels.contentTruncated}</span>}
      </div>
    </div>
  )
}

export function WebBlock(props: WebBlockProps) {
  return props.kind === 'search' ? <WebSearchBlock {...props} /> : <WebFetchBlock {...props} />
}
