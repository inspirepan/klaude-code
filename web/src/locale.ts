import { zh as trajectoryZh } from './trajectory/locales.ts'

export type TrajectoryTranslate = (key: string, params?: Record<string, unknown>) => string

const COMMON_ZH: Readonly<Record<string, string>> = {
  'copy': '复制',
  'copied': '复制成功',
  'copy.failed': '复制失败',
  'copy.value': '复制值',
  'copy.json': '复制 JSON',
  'copy.path': '复制属性路径',
  'copy.prettyJson': '复制格式化 JSON',
  'copy.compactJson': '复制紧凑 JSON',
  'copy.optionsHint': '{action}；右键点击可选择复制方式',
  'json.collapseNode': '收起 JSON 节点',
  'json.expandNode': '展开 JSON 节点',
  'markdown.footnotes': '脚注',
}

const KIND_OVERRIDES: Readonly<Record<string, string>> = {
  'kind.system': 'SYSTEM',
  'kind.user': 'USER',
  'kind.context': 'CONTEXT',
  'kind.compacted': 'COMPACTED',
  'kind.assistant': 'ASSISTANT',
  'kind.tool': 'TOOL',
  'kind.rewind': 'REWIND',
  'kind.btw': 'BTW',
  'kind.message': 'Message',
  'kind.sub': 'Sub',
}

const KLAUDE_KEYS: Readonly<Record<string, string>> = {
  'klaude.sessionPage.back': '返回会话列表',
  'klaude.sessionPage.backShort': '会话列表',
  'klaude.systemContext.rebuilt':
    '按今天的提示词文件与工具集重建，不是本会话当时发送的内容——会话运行时的提示词可能不同。',
  'klaude.search.aria': '服务端搜索',
  'klaude.search.unloaded': '更早历史中还有 {count} 条匹配（共 {total} 条）',
  'klaude.search.jump': '加载到最早匹配',
  'klaude.search.loading': '已加载到第 {line} 行…',
  'klaude.search.truncated': '服务端最多返回 {limit} 条，可能还有更多',
  'klaude.search.pages': '约 {pages} 页',
  'klaude.search.capped': '一次最多加载 {pages} 页，还没到最早匹配',
  'klaude.search.more': '继续加载',
  'klaude.sessionList.messages': '{count} 条',
  'klaude.sessionList.messagesTitle': '本会话记录了 {count} 条消息',
  'klaude.swarm.aria': 'Swarm 面板',
  'klaude.swarm.active': '进行中',
  'klaude.swarm.inactive': '已结束',
  'klaude.swarm.members': '成员',
  'klaude.swarm.board': '公告板',
  'klaude.swarm.goal': '目标',
  'klaude.swarm.monitor': '监控 {seconds}s',
  'klaude.swarm.posts': '{count} 条动态',
  'klaude.swarm.emptyMembers': '暂无成员',
  'klaude.swarm.emptyPosts': '暂无公告板消息',
  'klaude.swarm.expand': '展开 Swarm 面板',
  'klaude.swarm.collapse': '收起 Swarm 面板',
  'klaude.swarm.openSession': '打开子会话',
  'klaude.swarm.owner': '由 {owner} 创建',
}

const DICTIONARY: Readonly<Record<string, string>> = {
  ...COMMON_ZH,
  ...trajectoryZh,
  ...KIND_OVERRIDES,
  ...KLAUDE_KEYS,
}

export const t: TrajectoryTranslate = (key, params) => {
  const template = DICTIONARY[key] ?? key
  if (params === undefined) return template
  return template.replace(/\{(\w+)\}/g, (match: string, name: string) =>
    name in params ? String(params[name]) : match)
}
