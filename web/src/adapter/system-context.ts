import type { ConversationPromptSnapshot, AssistantRequestConfig, ToolSchema } from '../contract/index.ts'
import type { SystemContext, SystemContextModel } from './wire.ts'

export const REBUILT_CAVEAT_KEY = 'klaude.systemContext.rebuilt'

function text(value: string | null | undefined): string | undefined {
  return typeof value === 'string' && value !== '' ? value : undefined
}

function finite(value: number | null | undefined): number | undefined {
  return typeof value === 'number' && Number.isFinite(value) ? value : undefined
}

export function promptConfig(model: SystemContextModel | null | undefined): AssistantRequestConfig {
  const thinking = model?.thinking
  const effort = text(model?.effort)
  const temperature = finite(model?.temperature)
  const maxTokens = finite(model?.max_tokens)
  return {
    provider: text(model?.provider) ?? '',
    model: text(model?.model) ?? text(model?.model_config_name) ?? '',
    ...(effort === undefined ? {} : { reasoningEffort: effort }),
    ...(temperature === undefined ? {} : { temperature }),
    ...(maxTokens === undefined ? {} : { maxTokens }),
    ...(thinking === undefined || thinking === null
      ? {}
      : { thinking: JSON.stringify(thinking) }),
  }
}

export function promptTools(context: SystemContext | undefined): readonly ToolSchema[] {
  const tools = context?.tools
  if (tools === undefined || tools === null) return []
  return tools.map(tool => ({
    name: tool.name,
    description: tool.description,
    parameters: tool.parameters,
  }))
}

export function promptSnapshot(
  context: SystemContext | undefined,
  translate?: (key: string) => string,
): ConversationPromptSnapshot | undefined {
  if (context === undefined || !context.available) return undefined
  const caveat = context.source === 'rebuilt'
    ? translate?.(REBUILT_CAVEAT_KEY) ?? REBUILT_CAVEAT_KEY
    : undefined
  return {
    config: promptConfig(context.model),
    system: context.system_prompt ?? '',
    tools: promptTools(context),
    ...(caveat === undefined ? {} : { caveat }),
  }
}

export function toolSchemasByName(
  context: SystemContext | undefined,
): ReadonlyMap<string, ToolSchema> {
  const byName = new Map<string, ToolSchema>()
  if (context === undefined || !context.available) return byName
  for (const tool of promptTools(context)) byName.set(tool.name, tool)
  return byName
}
