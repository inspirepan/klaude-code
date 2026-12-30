import { createRoot } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { expect, it, vi } from 'vitest'
import { t } from '../locale.ts'
import { TrajectoryTable } from './TrajectoryTable.tsx'

it.each([
  [false, null, '—'],
  [false, 0, t('unit.milliseconds', { value: '0' })],
  [true, null, '—'],
] as const)('shows compaction running=%s duration=%s in the selected record', (isRunning, timeSeconds, duration) => {
  const host = document.createElement('div')
  const root = createRoot(host)
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  try {
    act(() => root.render(<TrajectoryTable
      t={t}
      renderImages={() => null}
      turns={[{ turn: 1, groups: [{ title: 'Summary', cells: [
        { kind: 'compacted', index: 1, text: 'summary', isRunning, timeSeconds },
      ] }] }]}
      collapsedTurns={new Set()}
      collapsedAssistants={new Set()}
      onToggleTurn={vi.fn()}
      onToggleAssistant={vi.fn()}
    />))
    const row = host.querySelector<HTMLTableRowElement>('tr[data-record-index="1"]')!
    expect(row.hasAttribute('data-running')).toBe(isRunning)
    act(() => row.click())
    const details = new Map([...host.querySelectorAll('dt')].map(dt => [dt.textContent, dt.nextElementSibling?.textContent]))
    expect(details.get(t('details.status'))).toBe(t(isRunning ? 'status.pending' : 'status.completed'))
    expect(details.get(t('timing.duration'))).toBe(duration)
  } finally {
    act(() => root.unmount())
    vi.unstubAllGlobals()
  }
})
