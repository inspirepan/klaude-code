---
name: klaude-visuals
description: Explain architecture, control flow or a code change with a diagram, tree or short diff.
---

Choose the smallest view that answers the question. Use names and relationships verified in the workspace. Identify proposed changes and distinguish them from existing behavior. Match the viewer to the user's environment.

- Use a call tree for execution order and a file tree for ownership. A short diff shows what changes.
- Use pseudocode to explain a decision. Use a sequence diagram when the order of interactions matters.
- For a requested standalone artifact, save it where the user can access it and provide the path. Launch a viewer only when requested and available.

These examples are illustrative. Adapt the structure to the question.

- Logic or an algorithm: pseudocode.

```text
on(save)
  if content is unchanged
    return cached result
  write new content
  return fresh result
```

- Runtime control flow: a call tree.

```text
submitForm
  createSession
    persistPrompt
    launchAgent
  navigateToSession
```

- UI structure: a component tree, including the state and module boundaries that matter.

```tsx
<SessionPage> (apps/example/src/routes/session.tsx)
  useSessionEvents()
  <SessionToolbar>
    <RunSkillButton> (packages/ui)
```

- File responsibility or a broad refactor: a shallow file tree.

```text
src/
├── commands/       # parses user actions
├── sessions/       # owns session state
└── transport/      # sends API requests
```

- Component interaction or data flow: Mermaid.

```mermaid
sequenceDiagram
    participant User
    participant UI
    participant Runtime
    User->>UI: choose command
    UI->>Runtime: send expanded prompt
    Runtime-->>UI: stream result
```

- What changes, when the surrounding shape already exists: a `diff`. Match the diff shape to the topic -- diff the file tree for a layout change, the call tree for a flow change, the pseudocode for a state change.

```diff
 src/
 ├── commands/
+│   └── show-me.ts       # expands the slash command
 ├── sessions/
-└── transport.ts
+└── transport/
+    ├── client.ts
+    └── stream.ts
```

```diff
 on(save)
-  write content
+  if content is unchanged
+    return cached result
+  write new content
+  invalidate cache
```
