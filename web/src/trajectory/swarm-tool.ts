function readRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null
}

function readString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function readNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function compactSnippet(text: string, limit = 80): string {
  const oneLine = text.replace(/\s+/g, ' ').trim()
  if (oneLine.length <= limit) return oneLine
  return `${oneLine.slice(0, limit - 1).trimEnd()}…`
}

export function formatSwarmToolCall(argsRaw: string): string | null {
  const trimmed = argsRaw.trim()
  if (trimmed === '') return null
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    return null
  }
  const args = readRecord(parsed)
  if (args === null) return null
  const action = readString(args.action)
  if (action === '') return null

  const name = readString(args.name)
  const model = readString(args.model)
  const workspace = readString(args.workspace)
  const fork = readString(args.fork)
  const brief = readString(args.brief)
  const body = readString(args.body)
  const title = readString(args.title)
  const goal = readString(args.goal)

  switch (action) {
    case 'add': {
      const tasks = Array.isArray(args.tasks) ? args.tasks.filter(item => typeof item === 'string') : []
      const count = tasks.length > 0 ? tasks.length : (readNumber(args.n) ?? 1)
      const target = name !== ''
        ? (count > 1 ? `${name} ×${count}` : name)
        : (count > 1 ? `×${count}` : '')
      const details: string[] = []
      if (model !== '') details.push(model)
      if (workspace !== '') details.push(workspace)
      if (fork !== '') details.push(`fork:${fork}`)
      const head = [
        'add',
        target,
        details.length > 0 ? `(${details.join(', ')})` : '',
      ].filter(Boolean).join(' ')
      return brief !== '' ? `${head} — ${compactSnippet(brief)}` : head
    }
    case 'post':
      return body !== '' ? `post — ${compactSnippet(body, 96)}` : 'post'
    case 'board': {
      const parts = ['board']
      const after = readNumber(args.after)
      const limit = readNumber(args.limit)
      if (after !== null) parts.push(`after #${after}`)
      if (limit !== null) parts.push(`limit ${limit}`)
      return parts.join(' ')
    }
    case 'status':
      return 'status'
    case 'models':
      return args.all === true ? 'models (all)' : 'models'
    case 'model': {
      const target = name !== '' ? name : 'self'
      const nextModel = model !== '' ? model : 'default'
      return `model ${target} → ${nextModel}`
    }
    case 'kill':
      return name !== '' ? `kill ${name}` : 'kill'
    case 'title': {
      const parts = ['title']
      if (title !== '') parts.push(`"${compactSnippet(title, 60)}"`)
      if (goal !== '') parts.push(`— ${compactSnippet(goal, 60)}`)
      return parts.join(' ')
    }
    case 'monitor': {
      const interval = readNumber(args.interval_s)
      if (interval === null) return 'monitor'
      return interval === 0 ? 'monitor off' : `monitor ${interval}s`
    }
    default: {
      const extra = name || title || compactSnippet(body || brief, 60)
      return extra !== '' ? `${action} ${extra}` : action
    }
  }
}
