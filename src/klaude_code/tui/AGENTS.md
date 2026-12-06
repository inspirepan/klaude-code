# TUI Rendering Notes

## Indentation & Left-Gutter Grid

Shared constants live in `tui/layout.py` and govern every transcript and prompt
surface on a 2-column step grid:

- **L0 (`Col 0` mark, `Col 2` content)**: top-level conversation backbone
  (welcome `▌`, user `❯`, assistant `●`, expanded thinking `∵`, compact
  thinking preview, compact sub-agent `▌` cards, fatal error `✘`, interrupt `●`,
  recap `※`, time marker `⏱`, Braille spinner / waiting `↳`, task footer
  `◈`, queue header, prompt input/placeholder/continuation, completion menu `→`,
  bottom footer).
- **L1 (`Col 2` mark, `Col 4` content)**: secondary execution rows (tool calls
  and callbacks, developer `+` attachments, retry errors, status-bar sub-agent
  `  ⣾ `/`  ● ` rows, block-level tool results, queue items and divider).
- **L2 (`Col 4` mark, `Col 6` / `Col 12` content)**: status-bar sub-agent tool
  continuations (`    → ` / `    $ ` / `    ↳ ` at Col 4) and aligned tool arguments/textual outputs
  (`TOOL_SUBJECT_INDENT = 12`).

## Keyboard Hints

- Use lowercase key names in user-visible hints: `enter`, `tab`, `esc`, `ctrl-c`, `pgup/pgdn`.
- Use `key to action` phrases separated by ` · `, for example:
  `↑/↓ to select · enter/tab to confirm · esc to quit`.
- Use arrow symbols for direction keys. Describe the actual binding; do not imply that
  `tab` confirms or `esc` quits where they perform another action.
- Split long hints into short lines grouped by action; do not pack every shortcut onto one line.
- Reuse shared selector hints instead of repeating them in panel titles.

## Current Interactive TUI Architecture

Normal CLI startup and history resume use `run_local()` with
`LocalRuntimeClient`. The process owns its Runtime, steering scheduler,
interactions, child agents and shells. Running tasks require exit confirmation;
confirmed exit stops owned work and flushes history. `/new`, `/fork-session`
and `/rewind` reject a switch while owned tasks run. `/exit` saves history and closes this process; `/detach` and `/reload` are removed.

`RuntimeClient` is the runner boundary; `LocalRuntimeClient` supplies execution,
state snapshots, interactions and ordered events within this process.

During interactive `run_local()` sessions, prompt-toolkit owns the bottom
dynamic UI in both busy and idle states:

- Rich prints stable scrollback content above the prompt.
- prompt-toolkit renders live output, running status, queued steering/follow-up block,
  and input editor in one bottom layout.
- Allocate bottom rows from one terminal-height budget, reserving the editor,
  footer, completion panel and picker before fitting status and queue previews.
  Show omission counts when previews are clipped. Keep spare space above the
  whole layout; do not accumulate per-window height reservations.
- `/copy`, `/rewind`, `/fork-session`, and `/tasks` use mutually exclusive inline
  overlays. Keep the editor and its draft in the same application. Rewind and
  fork highlight the selected boundary and dim the tail.
- `ctrl-r` searches full input history and restores the selected entry with undo.
  On empty input, `?` opens shortcut help and the next key only dismisses it.
  Two idle presses of `esc` within 0.8 s on an empty editor open rewind.
  During a turn, `esc` keeps its interrupt binding.
- `ctrl-g` hands the terminal to the external editor and resumes with an undoable
  draft. Save unsent drafts per session after edits and before leaving the
  prompt. Restore them on session switch or startup and clear them on submit.
- Transient feedback such as clipboard success uses the existing footer row.
  Copy uses the system clipboard with OSC 52 fallback.
- Interactive sessions default to compact transcript rendering: thinking is kept
  out of the scrollback entirely (the status line reports that the model is
  reasoning plus its char count, and the last few lines of the reasoning scroll
  through a transient preview window below it — see the renderer's thinking live
  tail) and sub-agent internals are represented
  by a batched status/summary view. `ctrl-o` toggles the process-local expanded
  view at any time — idle or mid-run — by clearing the screen and replaying the
  display's event tape; expanded mode preserves the full transcript rendering —
  a live markdown stream for the main agent and a complete thinking block per
  sub-agent once that block finishes.
- Transcript rebuilds (ctrl-o toggle, `/refresh`) replay `TUIDisplay._tape`
  (`control/event_tape.py`), NOT `Agent.replay_history()`. The tape
  records everything the display consumed — including the in-flight turn that
  persisted history does not cover — so a mid-run rebuild reproduces the screen
  and the machine state exactly. Rules:
  - Initial local replay is one `ReplayHistoryEvent`; each replay resets the
    machine and renderer, so do not split it across child lifecycle events.
  - Persisted replay includes the full active history. Compaction cuts the
    model context only; retractions and legacy rewind still remove entries.
    Child histories interleave by timestamp while preserving each session's
    lifecycle order and the parent launch before the child's first event.
  - The tape is the single re-render source. Do not add a second replay path
    from persisted history for anything the live display already consumed.
  - `DisplayStateMachine` handlers always run with live semantics; a rebuild
    goes through `transition_rebuild`, which only filters the transient-UI
    commands (`_REBUILD_SUPPRESSED_COMMANDS`: spinner/task-clock/title). Do not
    reintroduce per-handler `is_replay` branches — put state bookkeeping in the
    handler and let the filter drop the UI commands.
  - Toggle/refresh are bus events (`ToggleTranscriptDetailEvent`,
    `RefreshDisplayEvent`) handled inside `consume_envelope`. All display state
    changes, including Ctrl-C toast show/clear and synchronous prompt callbacks,
    reserve a FIFO display operation before they can change the machine or
    renderer. Keep machine transition and terminal commit in the same operation;
    do not call rebuild methods from outside the consumer.
  - A rebuild captures transcript output and bottom-layout updates while the
    old bottom view remains visible. Publish the final prompt snapshot through
    `write_scrollback_bulk(before_write=...)` in the same synchronized terminal
    cycle as the new transcript. Do not clear the live tail or publish replay
    status rows before that commit.
  - Mid-run rebuilds end with `renderer.flush_rebuild_tails()`: open
    assistant/thinking streams render their stabilized prefix and stay open so
    live deltas continue them; an active bash or compact-thinking tail is
    re-emitted.
  - Terminal width changes reuse the same path: `ResizeWatcher`
    (`input/resize_watcher.py`) chains onto the prompt-toolkit app's
    `_on_resize`, debounces the SIGWINCH burst, and emits a
    `RefreshDisplayEvent` only when the settled width actually changed
    (height-only resizes never rewrap scrollback). Do not register a separate
    SIGWINCH handler — prompt-toolkit owns the signal and re-binds it per app
    run.
  - The repaint erases scrollback (`2J 3J H`) and moves a scrolled-up reader
    to the bottom. Width repaints still run after the resize burst settles,
    but they are unconditional so the transcript always rewraps as soon as
    the new width is known.
- The detail level itself lives in `tui/transcript_detail.py`, not in a bool on
  each layer. Rules when touching compact/expanded behavior:
  - "Does this event print at all" belongs in the `_HIDDEN_IN` table there.
    `DisplayStateMachine._visible` and `TUICommandRenderer._visible` both ask it;
    do not add a fresh `if compact and is_sub_agent` guard beside a display method.
  - "How much does it print" is a `detail: Detail` keyword threaded into the
    component. Do not add a second `compact: bool` convention or a public
    `render_compact_*` twin of an existing renderer; `render_compact_*` is only
    for renderables that have no expanded counterpart at all.
  - `TranscriptDetail` is one object shared by the machine and the renderer;
    `TUIDisplay` owns it. Never give the two layers separate copies -- they would
    drift on toggle and paint a mixed transcript.
  - `compact` in `components/rich/status.py` is the terminal-*width* axis and is
    spelled `narrow`. Keep the two axes textually distinct.
- `MARKDOWN_STREAM_LIVE_REPAINT_ENABLED` is expected to stay `False` for this
  model; do not re-enable Markdown bottom Live to fix spacing or repaint bugs.
- prompt-toolkit must be the only runtime stdin reader. Do not add background
  `os.read(stdin)` monitors. Escape interrupt is implemented as a prompt-toolkit
  key binding, not as a background stdin reader.

### Running status flow

The status data still originates in the existing renderer/status pipeline:

1. `DisplayStateMachine` emits `SpinnerStart` / `SpinnerUpdate` /
   `SpinnerStop` commands.
2. `TUICommandRenderer` builds the Rich status renderable with
   `StackedStatusText` and renders it to styled snapshot fragments. Interactive
   snapshots disable Rich shimmer; prompt-toolkit owns the only status animation.
3. `TUICommandRenderer(status_sink=...)` sends those lines to
   `PromptToolkitInput.set_status_lines()`.
4. `PromptToolkitInput` displays those lines in a prompt-toolkit window and
   adds a Braille spinner with seven lit dots per frame. Active compact sub-agent
   rows use the same animation; their labels and static markers retain identity colors.
5. `PromptToolkitInput` periodically asks the renderer to refresh the status
   snapshot so elapsed-time metadata keeps updating while only the spinner is
   animating.

Do not bypass this pipeline with direct prompt-toolkit status strings unless you
also preserve sub-agent coloring/truncation semantics and metadata formatting.

### Shared background tasks and peer messages

- `/tasks` without arguments opens `TaskPanel` in the existing prompt-toolkit
  `TaskBrowser` overlay with status tabs, search, and live output preview;
  explicit `/tasks list/output/wait/stop` keeps text output.
  `LocalRuntimeClient.manage_tasks()` calls the owned task manager in process;
  panel queries do not enter the transcript or acknowledge model delivery.
- Status bar order: the main agent's spinner row (kept while background
  children run; hidden only while a blocking Agent call is pending), then the
  live tail (thinking preview / bash output), then compact child groups (type,
  description, model, tool count, up to the latest tool rows; attention first,
  under the height budget), then one `◈ N agents · N shells … /tasks …` footer
  (`MainTaskStatus`). Its category, execution, attention and active owned-task
  counts come from `SessionStatusEvent` / `session_info.status`, not local task
  boundaries. Show only attention labels and active background task counts with
  `/tasks`; omit category, execution, and completed-task counts from the footer.
  Queued/waiting-agents execution is a main-row fallback when no main turn is
  active. Transcript rebuilds retain the live snapshot; persisted history must
  not restore stale attention or pause state.
- Compact file diffs fold by size (`diffs.fold_limit`): up to 10 changed lines
  (30 for Markdown) show whole, larger edits preview 5 lines (15), a new or
  deleted code file shows only its header. A compact sub-agent's file changes
  print nothing as they happen; the run's `▌` block sums them up in one
  `± N files +a -r` total followed by per-file paths and line counts (each diff below them under ctrl-t). ctrl-t (`ToggleDiffDetailEvent`, `TranscriptDetail.diffs_expanded`)
  expands every diff and compaction summary without leaving compact mode;
  pressing it again folds both. Compact compaction summaries preview 15 rendered
  screen lines and append an omission count with `ctrl-t` when clipped. Summary
  wrapping and counts follow the panel's current width. Expanded mode never folds.
- A call the agent made keeps its tool mark (`$ Shell`, `◈ Tasks`); input the
  system fills back in later uses `MARK_CALLBACK` (`› Shell`, `› Task`).
  Peer messages use outgoing titles and incoming quote blocks.
  Compact shell/task reports join the open tool block: no blank line before or
  after them (`_CALLBACK_SOURCES`), and a report subject is clipped to two lines.
- The primary session changes only on `WelcomeEvent`. A TaskStart or user
  message from another top-level session (a peer's turn) is dropped, never
  promoted to the main transcript.
  `PromptBottomBar` splits status lines at the first row without the plain
  spinner so the live tail sits under the main row.
- Each background fact reaches the compact transcript once. Agent launches are
  `◈ Launch` rows with `in background` (multi-agent batches share a standalone header); a
  launch row carries the child's identity color as a foreground on the agent type and
  description only — the `◈` mark and `Launch` label stay neutral, and no identity color
  paints a background; waits are one
  `◈ Tasks  Waiting for <description>` row (repeats collapse) and still-running
  results print nothing; a finished agent prints only its `▌` batch block, whose
  rows use its identity background while retaining their foreground colors
  (`TaskDirectory.claim_summary` / `claim_report` dedupe the block against task
  reports and wait results, and a report builds the block when none printed);
  a finished Bash task owned by the main agent prints one `› Shell` row; a
  sub-agent's own shells never surface in the parent transcript. A compact
  `ManageShell wait`
  hides its call row: a finite result prints one `› Shell` row through the same
  `TaskDirectory.claim_task` claim as the automatic report, so whichever arrives
  first prints it; a still-running result prints nothing; a failed wait restores
  its call. Expanded mode always keeps the wait call and result. Background
  `TaskMetadataEvent` cost trees are full-mode only. Name tasks and peers by description through
  `TaskDirectory`, never by ID; IDs belong to `/tasks` and expanded mode.
- Every sub-agent line that does reach the transcript keeps the `▌` gutter:
  batch summaries, sourced peer messages, retry errors, interrupts, and
  compaction/handoff notices. Child tool calls/results, assistant text,
  thinking, shell completions, and peer sends/receives never print in compact;
  successful send receipts stay hidden.
- Interaction request/resolved/cancelled events join by child session and
  request ID. Pending requests are questions only; there is no approval surface.
  `pause_for_external_input()` dismisses open overlays before yielding stdin.
  Embedded overlays keep the editor in place. External modal pause restores
  both the current draft and its cursor exactly once.
- Task-panel messages require explicit confirmation and a running owned child.
  `send_task_message()` rechecks the task and sends external peer data with
  `expected_operation_id`; the local scheduler checks that operation immediately
  before enqueue. Labels confer no operator identity. A receipt is queued, not
  read; normal safe-boundary peer/steering semantics still apply after enqueue.
- `/stop` submits `StopAllTasksOperation` immediately, even while busy. It stops
  the root, owned descendant agents, background Bash, side questions, and queued
  steering messages. Peers and other owners are unchanged; Esc interrupts only the root.
  Render its actual `OperationFinishedEvent` outcome, never an optimistic success.
- `/tasks list/output/wait/stop` submits `ManageTasksOperation(TaskRequest)`.
  `TaskControlResultEvent` carries the typed response or error through the normal
  display/tape path. Queries never acknowledge model delivery. Long waits run
  outside the actor mailbox and do not occupy a root execution slot.
- `BackgroundTasksUpdatedEvent` is an authoritative full list per owner. It
  reconciles existing sub-agent rows and counts; legacy shell events must not
  override its counts. A running Agent tool reference is not child completion.
  Root completion/interruption does not end child rows or block the editor.
  Initial local snapshots use `restore_only` with `restore_before`: historical
  completions restore state without appending summaries. Completions after the
  initial replay boundary still print, including those arriving during initialization.
  Active children still print on later completion. Resume snapshots retain
  normal completion behavior.
- Peer and task reports are sourced messages, not operator input cards. Render
  `peer_message` fields directly; never parse `<agent-message>` body text.
  `render_message` renders outgoing `→ To X` titles in neutral grey, with a bold
  peer name and a body quoted with a muted `│ ` prefix indented two spaces. Incoming `X · Received`
  titles put the blue bold sender first and a neutral suffix after it. A blue
  `│ ` prefix spans the incoming title and body on `blue_sub_background`, filled
  by message-local expanding Padding. Keep the shared Quote unpadded.
  Outgoing bodies use `PEER_MESSAGE_BODY`; incoming bodies use `PEER_MESSAGE_INCOMING_BODY`
  for contrast on the tinted background. Both layouts keep `TOOL_GROUP_INDENT`.
  Do not add a Panel border or horizontal rules. Compact shows only the main agent's sends and receives,
  with at most two screen rows of body and an ellipsis on the last row when
  clipped. Expanded keeps all sends/receives, the whole body and incoming metadata.
  Message titles use `main` for the displayed root, task descriptions for its
  children, and peer names or titles for external sessions, without type prefixes.
  Status rows keep their existing typed labels. The main agent's
  incoming messages always keep their body; expanded always keeps both bodies.
- `TaskMetadataItem.background_task_id` identifies independent background costs.
  Replay it without synthesizing a parent turn finish, and deduplicate against
  typed task snapshots. Background completion never starts an assistant turn.

### Queued steering and follow-up input flow

- Busy-time Enter submits a `SteerAgentOperation` instead of interrupting or
  starting another task.
- Alt+Enter submits through the same input validation and command dispatch with
  `delivery="follow_up"`. While busy it submits `QueueFollowUpOperation`; while
  idle it starts a normal task. Follow-ups enter the same run when it would end.
- Legacy ESC+CR and kitty CSI-u Alt+Enter both submit follow-ups without firing
  Escape interrupt. Shift+Enter, ctrl-j, and existing backslash handling keep
  their newline behavior. Submission delivery resets after each validation.
- Follow-ups have a separate client snapshot/mirror and share the steering
  panel's height budget. The panel lists steering first, then a
  `── task end ──` divider, then follow-ups; a single-kind queue is named in
  the header.
- Queued messages are stored on `Agent` and are not immediately written to
  session history or emitted as normal user turns.
- The queue panel is prompt-toolkit dynamic UI, not scrollback. Do not emit
  queued-message `NoticeEvent`s for the queue panel.
- At safe step boundaries, the current task admits a FIFO batch of queued
  steering messages before its next request, including retries and final responses.
  Each batch reaches history in one confirmed write before its durable queue
  copy is cleared and its messages are rendered as normal user turns.
- Plain `Up` on an empty editor and `alt-up` / `Esc Up` dequeue both queues
  at once. Steering comes first, then follow-ups, joined with blank lines
  before any existing editor text. Enter or Alt+Enter selects the new delivery.
  Explicit `--- split ---` and standalone `---` queue-edit separators remain
  supported. The hint says `↑ to move messages to input`. Plain `Up` remains
  history navigation when both queues are empty. Escape still interrupts.

### `/btw` side question flow

A side question runs beside the task instead of inside it, so it deliberately
does not use the queue, the spinner phase, or an overlay:

- The runner intercepts `runs_in_background` commands before queue mode and
  submits `AskSideQuestionOperation` without waiting. The input is not echoed as
  a user turn; the answer panel carries the question instead.
- Pending requests are keyed by `request_id` in `DisplayStateMachine`, and each
  adds its own status row (`_side_question_status_lines`) *next to* the task's
  row, carrying its question ellipsized to one line. Do not express this as a
  `SpinnerPhase`: the phase belongs to the task, and a side question must not
  overwrite what the task reports.
- Task end goes through `_spinner_stop_commands()` so a pending answer keeps the
  spinner alive after the task it was asked during has finished. `Esc` keeps its
  meaning — interrupt the task — and does not cancel a side question.
- The answer prints into scrollback as a bordered panel, not into a
  prompt-toolkit window: terminal scrolling, selection, and links come for free,
  and tape rebuilds plus history replay reproduce it like any other block. It is
  persisted as a `SideQuestionEntry` sidecar, which never reaches LLM input. The
  panel's bottom border reports the forked request's cache hit rate, so the
  entry persists that rate too — replay renders the same panel.

### Live output flow

- Renderer live output, such as bash-mode live tail, should use
  `TUICommandRenderer(stream_sink=...)` while prompt-toolkit owns the bottom UI.
- `PromptToolkitInput.set_stream_lines()` renders the live-output block below
  status and above the queue and input.
- Do not reintroduce `CropAboveLive` for running prompt-owned live output.

### Spacing invariants for the prompt bottom layout

- Bottom-row stability belongs to the outer `HSplit(align=VerticalAlign.BOTTOM)`.
  Status and live-tail windows use their current content height; do not retain
  high-water heights, accumulate spacer debt, or schedule delayed collapse.
- Interactive render commands capture transcript output and defer prompt sinks
  until `write_scrollback_bulk` enters its synchronized terminal cycle. Publish
  layout updates after erase and before writing/redrawing, not when Rich merely
  queues output. Capture buffers are not TTYs: Rich styling is preserved by the
  Console, while the terminal writer alone owns DEC 2026 synchronization.
- A tool-block separator is emitted with the first stable Markdown content,
  never just because an assistant/thinking stream starts. Stream lifecycle
  events may precede visible content by an arbitrary interval.
- Keep one blank row between recent scrollback and the status block at all
  times; the status must never sit flush against transcript content.
- Keep the live-tail block (bash output, thinking preview) directly below
  status when visible.
- Keep status directly above the queue block / input editor.
- Keep one blank row above the queue block and none below it; the queue sits
  directly on the input's top rule.
- Status, queue, and input should be independent blocks; queue updates must not
  clear or replace running status.

## Legacy / Cleanup Notes

These paths are reduced or legacy in the current interactive model:

- `src/klaude_code/tui/components/rich/status.py`
  - Still used. `StackedStatusText`, `ResponsiveDynamicText`, metadata
    truncation, and status-line rendering are used by `TUICommandRenderer` to
    produce prompt-toolkit status snapshots.
  - The old Rich breathing spinner/shimmer is no longer what the user sees in
    the interactive bottom layout while prompt-toolkit owns status, but the file
    still owns important formatting logic.
- `MarkdownStream.live_sink` / `TUICommandRenderer.set_stream_renderable()`
  - Assistant Markdown still passes `set_stream_renderable` as a live sink, but
    normal interactive Markdown live repaint is disabled by
    `MARKDOWN_STREAM_LIVE_REPAINT_ENABLED = False`; stream renderables are
    snapshots for prompt-toolkit `stream_sink`, not Rich bottom Live updates.
  - This is still useful for bash live-tail and any future prompt-owned live
    output, but should not start terminal Live rendering.

Do not reintroduce `src/klaude_code/tui/components/rich/live.py`,
`CropAboveLive`, `_bottom_live`, `_bottom_renderable()`, or related bottom Live
height bookkeeping. The previous Rich bottom Live fallback has been removed;
new running output belongs in the prompt-toolkit bottom layout.

Interactive TUI output is sensitive to Rich version differences and terminal Live behavior. When changing spacing or streaming output, verify both the project environment and the globally installed `klaude` tool environment.

## Rich Version Differences

`uv run ...` and `klaude` may use different Python environments. The project `.venv` can have a different Rich version than the `uv tool install -e --force .` environment under `~/.local/share/uv/tools/klaude-code/`.

Do not assume reinstalling the editable tool also aligns dependency versions. In particular, Rich 14 and Rich 15 differ in how `Console.print(Text(...), end="\n")` handles `Text` values that already end with `\n`: Rich 15 emits the text newline plus the `end` newline, which can create double blank lines in streamed Markdown.

When printing pre-rendered Markdown chunks, keep trailing newlines out of the `Text` payload and pass them via `end` instead. This keeps Rich 14 and Rich 15 behavior consistent.

## Markdown Stream Spacing

`MarkdownStream` splits output into stable scrollback and a live suffix snapshot. Spacing bugs often appear only while streaming, not during replay, because replay renders the full Markdown in one pass.

Keep these invariants:

- Consecutive tools, agent launches, recoverable warnings, and peer-message
  sends/receives share one continuous block without blank rows between them.
  Hidden lifecycle events never add separators. Message panels keep their
  internal layout but do not add an outer blank row, including in child gutters.
- Main assistant/thinking streams belong to the primary session. Background
  tool calls, metadata, and file summaries must not finalize them. Test live
  deltas interleaved with child events; persisted replay hides this ordering.
- Markdown block spacing should produce one visible blank line between Markdown blocks, not two.
- The live suffix should not preserve standalone leading blank lines when the stable prefix already ended at a Markdown block boundary.
- Assistant/thinking message boundaries should still leave one visible blank line before the next rendered block, such as a tool call or metadata line.
- Prompt live output should not add an extra gap between Markdown live content and the status block; keep that separation only for bash live-tail output. The compact-thinking preview also sits flush against the status line, which reads as its header.

## Verification

For spacing changes, test both environments when possible:

```bash
uv run pytest tests/tui/test_markdown_stream.py tests/tui/test_renderer_bottom_live.py tests/tui/test_renderer_spacing.py -q --tb=short
uv run ruff check src/klaude_code/tui src/klaude_code/tui/components/rich tests/tui
```

Also run a real tmux smoke test with the globally installed command, because that exercises the `uv tool` dependency environment:

```bash
tmux new-session -d -s klaude-smoke 'cd /path/to/repo && klaude -m v4-flash:no-thinking'
```

Use prompts that force Markdown streaming boundaries, for example a paragraph followed by a list. Compare live output against `klaude -c` replay only after accounting for the fact that replay does not use the bottom Live stream.
