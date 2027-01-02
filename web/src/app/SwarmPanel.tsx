import { useMemo, useState } from 'react'
import type { SessionSwarm, SwarmMemberState } from '../adapter/index.ts'
import { countSwarmStates, hasSwarmData } from '../adapter/index.ts'
import type { TrajectoryTranslate } from '../locale.ts'
import css from './SwarmPanel.module.css'

export interface SwarmPanelProps {
  readonly swarm: SessionSwarm | null
  readonly knownSessionIds?: ReadonlySet<string>
  readonly t: TrajectoryTranslate
}

const MEMBER_STATES: readonly SwarmMemberState[] = ['working', 'waiting', 'stopped', 'killed']

function formatTimestamp(iso: string): string {
  if (iso === '') return ''
  const date = new Date(iso)
  if (!Number.isFinite(date.getTime())) return iso
  const two = (n: number) => String(n).padStart(2, '0')
  return `${two(date.getMonth() + 1)}-${two(date.getDate())} ${two(date.getHours())}:${two(date.getMinutes())}:${two(date.getSeconds())}`
}

export function SwarmPanel({ swarm, knownSessionIds, t }: SwarmPanelProps) {
  const [expanded, setExpanded] = useState(true)
  const counts = useMemo(
    () => countSwarmStates(swarm?.members ?? []),
    [swarm?.members],
  )

  if (!hasSwarmData(swarm) || swarm === null) return null

  const heading = swarm.title !== '' ? swarm.title : 'Swarm'

  return (
    <section className={css.panel} aria-label={t('klaude.swarm.aria')}>
      <button
        type="button"
        className={css.summaryBar}
        aria-expanded={expanded}
        aria-label={expanded ? t('klaude.swarm.collapse') : t('klaude.swarm.expand')}
        onClick={() => { setExpanded(current => !current) }}
      >
        <span className={css.chevron} data-open={expanded ? 'true' : undefined}>›</span>
        <span className={css.swarmTag} data-active={swarm.active ? 'true' : undefined}>
          swarm · {swarm.active ? t('klaude.swarm.active') : t('klaude.swarm.inactive')}
        </span>
        <span className={css.title}>{heading}</span>
        <span className={css.counts}>
          {MEMBER_STATES.map((state) => {
            const count = counts[state]
            return (
              <span
                key={state}
                className={css.stateCount}
                data-state={state}
                data-zero={count === 0 ? 'true' : undefined}
              >
                {state === 'working' && count > 0 && <span className={css.dot} />}
                {state} {count}
              </span>
            )
          })}
        </span>
        <span className={css.spacer} />
        {swarm.monitor_interval_s > 0 && (
          <span className={css.metaPill}>
            {t('klaude.swarm.monitor', { seconds: swarm.monitor_interval_s })}
          </span>
        )}
        <span className={css.metaPill}>
          {t('klaude.swarm.posts', { count: swarm.posts.length })}
        </span>
      </button>

      {expanded && (
        <div className={css.content}>
          {swarm.goal !== '' && (
            <div className={css.goalBar}>
              <span className={css.goalLabel}>{t('klaude.swarm.goal')}</span>
              <p className={css.goalText}>{swarm.goal}</p>
            </div>
          )}
          <div className={css.columns}>
            <div className={css.column}>
              <div className={css.columnHeader}>
                <span>{t('klaude.swarm.members')}</span>
                <span className={css.columnCount}>{swarm.members.length}</span>
              </div>
              {swarm.members.length === 0
                ? <p className={css.empty}>{t('klaude.swarm.emptyMembers')}</p>
                : (
                  <ul className={css.list}>
                    {swarm.members.map((member) => {
                      const linked = member.session_id !== ''
                        && knownSessionIds?.has(member.session_id) === true
                      const href = `#/s/${encodeURIComponent(member.session_id)}`
                      return (
                        <li
                          key={member.name}
                          className={css.memberCard}
                          data-state={member.state}
                        >
                          <div className={css.rowHead}>
                            {linked
                              ? (
                                <a className={css.memberLink} href={href}>
                                  {member.name}
                                </a>
                              )
                              : <span className={css.memberName}>{member.name}</span>}
                            <span className={css.stateBadge} data-state={member.state}>
                              {member.state === 'working' && <span className={css.dot} />}
                              {member.state}
                            </span>
                            <span className={css.codeBadge}>{member.workspace}</span>
                            {member.model !== '' && (
                              <span className={css.codeBadge}>{member.model}</span>
                            )}
                            {member.owner !== '' && (
                              <span className={css.owner}>
                                {t('klaude.swarm.owner', { owner: member.owner })}
                              </span>
                            )}
                            {linked && (
                              <a
                                className={css.sessionArrow}
                                href={href}
                                title={t('klaude.swarm.openSession')}
                              >
                                ↗ {member.session_id.slice(0, 8)}
                              </a>
                            )}
                          </div>
                          {member.brief !== '' && (
                            <p className={css.brief}>{member.brief}</p>
                          )}
                        </li>
                      )
                    })}
                  </ul>
                )}
            </div>

            <div className={css.column}>
              <div className={css.columnHeader}>
                <span>{t('klaude.swarm.board')}</span>
                <span className={css.columnCount}>{swarm.posts.length}</span>
              </div>
              {swarm.posts.length === 0
                ? <p className={css.empty}>{t('klaude.swarm.emptyPosts')}</p>
                : (
                  <ul className={css.list}>
                    {swarm.posts.map((post) => (
                      <li key={post.id} className={css.postCard}>
                        <div className={css.rowHead}>
                          <span className={css.postId}>#{post.id}</span>
                          <span className={css.sender}>{post.sender}</span>
                          <span className={css.kindBadge} data-kind={post.kind}>
                            {post.kind}
                          </span>
                          {post.mentions.map(mention => (
                            <span key={mention} className={css.mention}>@{mention}</span>
                          ))}
                          {post.created_at !== '' && (
                            <span className={css.time} title={post.created_at}>
                              {formatTimestamp(post.created_at)}
                            </span>
                          )}
                        </div>
                        {post.body !== '' && (
                          <p className={css.postBody}>{post.body}</p>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
            </div>
          </div>
        </div>
      )}
    </section>
  )
}
