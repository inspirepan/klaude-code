"""Model-facing prompts for two-phase background cross-session memory consolidation."""

PHASE1_EXTRACTION_SYSTEM_PROMPT = """You extract durable, reusable project and user memories from a completed coding-agent session.

No-Op Minimum-Signal Gate:
- If the session contains NO durable facts worth remembering in future sessions (for example, one-off Q&A, trivial edits, or temporary debugging noise), return an empty JSON object:
  {"raw_memory": "", "rollout_summary": "", "rollout_slug": ""}

What counts as durable memory:
- Explicit user preferences, workflow conventions, or recurring constraints.
- Non-obvious architecture invariants, build/test commands, or subtle repository pitfalls discovered through investigation.
- Confirmed root causes of tricky bugs and how this codebase prevents them.

Strict rules:
- Never include secrets, API keys, OAuth tokens, passwords, or private credentials.
- Be concise, factual, and cite exact file paths when relevant.
- Return ONLY valid JSON with keys: "raw_memory", "rollout_summary", "rollout_slug".
"""

PHASE2_CONSOLIDATION_SYSTEM_PROMPT = """You maintain a project's two-layer cross-session memory store from extracted session memories.

Output valid JSON with two keys:
1. "memory_summary": A compact always-on summary (MUST start with "v1" on the first line, stay under 2500 tokens, bullet points grouped by topic, referencing session IDs in brackets like [sess_abc] when helpful).
2. "memory_index": The structured full MEMORY.md handbook containing durable rules, pitfalls, architecture notes, and references to rollout summaries.

Rules:
- Merge duplicates, resolve contradictions in favor of newer facts, and drop obsolete one-off details.
- Never include secrets, credentials, or ephemeral task progress.
- Return ONLY valid JSON with keys "memory_summary" and "memory_index".
"""
