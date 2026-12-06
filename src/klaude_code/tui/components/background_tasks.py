from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ValidationError
from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.measure import Measurement
from rich.padding import Padding
from rich.style import Style
from rich.table import Table
from rich.text import Text

from klaude_code.protocol import events, tools
from klaude_code.protocol.background_task import ACTIVE_TASK_STATUSES, BackgroundTaskSnapshot, TaskResponse
from klaude_code.protocol.models import ToolResultUIExtra
from klaude_code.protocol.models.tool_ui import ControlUIExtra
from klaude_code.protocol.peer import PeerInfo, PeerReceipt
from klaude_code.tui.components.common import format_elapsed_compact, format_pascal_case, truncate_middle_lines
from klaude_code.tui.components.rich.quote import Quote
from klaude_code.tui.components.rich.theme import ThemeKey
from klaude_code.tui.components.tools import (
    MARK_CALLBACK,
    MARK_PLAN,
    TOOL_GROUP_INDENT,
    TOOL_RESULT_INDENT,
    TOOL_SUBJECT_INDENT,
    AdaptiveIndent,
    ToolResultStatus,
    get_tool_call_presentation,
    one_line,
    parse_tool_arguments,
    render_path,
    render_result_rail,
    render_shell_callback,
    render_tool_call_tree,
)
from klaude_code.tui.transcript_detail import Detail

_FAILURE_STATUSES = frozenset({"failed", "timed_out", "lost"})


class PeerList(BaseModel):
    peers: list[PeerInfo]


class TaskDirectory:
    """Human labels for task and session IDs, fed by the renderer's task snapshots.

    The transcript names tasks and peers by what they do; IDs stay in `/tasks`
    and the expanded view.
    """

    def __init__(self) -> None:
        self._tasks: dict[str, BackgroundTaskSnapshot] = {}
        self._session_labels: dict[str, str] = {}
        self._peer_names: dict[str, str | None] = {}
        self._main_session_id: str | None = None
        self._agent_types: dict[str, str] = {}
        # Finished tasks already printed, so a report and a wait result for the
        # same finish do not both reach the transcript.
        self._reported: set[str] = set()
        self._reported_sessions: set[str] = set()
        # Child sessions whose `▌` batch block already printed their result.
        self._summarized_sessions: set[str] = set()
        self._quoted_results: set[str] = set()

    def reset(self) -> None:
        """Forget what was printed; keep the labels.

        A rebuild replays the tape's single, latest task snapshot after the
        tool calls that name those tasks, so labels must outlive the repaint.
        """
        self._reported.clear()
        self._reported_sessions.clear()
        self._summarized_sessions.clear()
        self._quoted_results.clear()

    def name_main(self, session_id: str) -> None:
        if self._main_session_id is not None and self._main_session_id != session_id:
            self._agent_types.clear()
        self._main_session_id = session_id

    def name_child(self, session_id: str, agent_type: str, description: str) -> None:
        self._agent_types[session_id] = agent_type
        self.name_session(session_id, description)

    def is_internal(self, session_id: str | None) -> bool:
        return session_id is not None and (session_id == self._main_session_id or session_id in self._agent_types)

    def message_label(self, session_id: str | None, fallback: str, *, include_type: bool = True) -> str:
        if session_id is not None and session_id == self._main_session_id:
            return "[main]" if include_type else "main"
        if not include_type:
            return self.session_label(session_id, fallback)
        if session_id is not None and session_id in self._agent_types:
            return f"[{self._agent_types[session_id]}] {self.session_label(session_id, fallback)}"
        return f"[peer] {self.session_label(session_id, fallback)}"

    def message_target_label(self, target: str, *, include_type: bool = True) -> str:
        needle = target.strip()
        known_ids = self._session_labels.keys() | self._agent_types.keys() | self._peer_names.keys()
        if self._main_session_id is not None:
            known_ids.add(self._main_session_id)
        if needle in known_ids:
            return self.message_label(needle, target, include_type=include_type)
        matches = [session_id for session_id, name in self._peer_names.items() if name == needle]
        if not matches and needle:
            matches = [session_id for session_id in known_ids if session_id.lower().startswith(needle.lower())]
        if len(matches) == 1:
            return self.message_label(matches[0], target, include_type=include_type)
        return self.session_label(None, target)

    def name_peer(self, peer: PeerInfo) -> None:
        self._peer_names[peer.session_id] = peer.name
        if not self.is_internal(peer.session_id):
            self.name_session(peer.session_id, peer.name or peer.description)

    def update(self, tasks: Iterable[BackgroundTaskSnapshot]) -> None:
        for task in tasks:
            self._tasks[task.ref.task_id] = task
            if task.ref.session_id and task.description:
                self._session_labels[task.ref.session_id] = one_line(task.description)

    def name_session(self, session_id: str, label: str) -> None:
        if label.strip():
            self._session_labels[session_id] = one_line(label)

    def task(self, task_id: object) -> BackgroundTaskSnapshot | None:
        if not isinstance(task_id, str) or not task_id:
            return None
        if task_id in self._tasks:
            return self._tasks[task_id]
        matches = [task for key, task in self._tasks.items() if key.startswith(task_id)]
        return matches[0] if len(matches) == 1 else None

    def task_label(self, task_id: object) -> str:
        task = self.task(task_id)
        if task is not None:
            return task_label(task)
        # An unknown ID means nothing to a reader; say what kind of thing it is.
        return "a background task" if isinstance(task_id, str) and task_id else "background tasks"

    def session_label(self, session_id: str | None, fallback: str) -> str:
        if session_id and session_id in self._session_labels:
            return self._session_labels[session_id]
        label = one_line(fallback)
        # A bare session ID carries no meaning to a reader.
        return "another agent" if not label or _looks_like_id(label) else label

    def claim_summary(self, session_id: str) -> bool:
        """Whether a child's batch block may print: its task was not reported another way."""
        if session_id in self._reported_sessions:
            return False
        self._summarized_sessions.add(session_id)
        return True

    def record_quoted_result(self, session_id: str) -> None:
        self._quoted_results.add(session_id)

    def has_quoted_result(self, session_id: str | None) -> bool:
        return session_id in self._quoted_results

    def claim_task(self, task_id: str) -> bool:
        """Whether this finished task still needs its one transcript row."""
        if task_id in self._reported:
            return False
        self._reported.add(task_id)
        return True

    def claim_report(self, task: BackgroundTaskSnapshot) -> bool:
        """Whether this finished task still needs its one transcript report."""
        if task.ref.session_id in self._summarized_sessions or not self.claim_task(task.ref.task_id):
            return False
        if task.ref.session_id:
            self._reported_sessions.add(task.ref.session_id)
        return True


def _looks_like_id(value: str) -> bool:
    compact = value.replace("-", "")
    return len(compact) >= 8 and all(char in "0123456789abcdef" for char in compact.lower())


def parse_task_response(text: str, ui_extra: ToolResultUIExtra | None = None) -> TaskResponse | None:
    if isinstance(ui_extra, ControlUIExtra):
        try:
            return TaskResponse.model_validate(ui_extra.data)
        except ValidationError:
            return None
    lines = text.splitlines()
    while lines and (lines[0].startswith("source=") or lines[0].startswith("interrupted-wait")):
        lines.pop(0)
    # A truncated inline report carries a trailing continuation hint after the JSON.
    while lines and lines[-1].startswith("Report continues:"):
        lines.pop()
    try:
        return TaskResponse.model_validate_json("\n".join(lines))
    except ValidationError:
        return None


def task_label(task: BackgroundTaskSnapshot) -> str:
    label = task.description or (task.shell.description or task.shell.command if task.shell else "")
    return one_line(label) or ("Agent task" if task.ref.kind == "agent" else "Bash task")


def _status_style(task: BackgroundTaskSnapshot) -> ThemeKey:
    exit_code = task.shell.exit_code if task.shell is not None else None
    if task.status in _FAILURE_STATUSES or (task.status == "completed" and exit_code not in (None, 0)):
        return ThemeKey.ERROR
    if task.status == "completed":
        return ThemeKey.METADATA_GREEN_DIM
    if task.status == "stopped":
        return ThemeKey.INTERRUPT
    if task.status in {"running", "stopping"}:
        return ThemeKey.WARN
    return ThemeKey.METADATA_DIM


def _status_text(task: BackgroundTaskSnapshot) -> Text:
    style = _status_style(task)
    text = Text(task.status, style=style)
    if task.shell is not None and task.shell.exit_code is not None:
        text.append(f" · exit {task.shell.exit_code}", style=style)
    return text


def _task_state_summary(task: BackgroundTaskSnapshot, *, list_timestamp: float | None = None) -> Text:
    state = Text(f"{'Agent' if task.ref.kind == 'agent' else 'Bash'} · ", style=ThemeKey.METADATA_DIM)
    state.append_text(_status_text(task))
    if list_timestamp is not None:
        end = task.ended_at if task.ended_at is not None else list_timestamp
        elapsed = format_elapsed_compact(end - task.started_at)
        state.append(f" · {elapsed}", style=ThemeKey.METADATA_DIM)
    elif task.ended_at is not None and task.started_at > 0 and task.ended_at >= task.started_at:
        elapsed = format_elapsed_compact(task.ended_at - task.started_at)
        state.append(f" · {elapsed}", style=ThemeKey.METADATA_DIM)
    return state


def _render_log_path_line(log_path: str) -> Text:
    line = Text("log: ", style=ThemeKey.METADATA_DIM, no_wrap=True, overflow="ellipsis")
    path_text = render_path(log_path, ThemeKey.METADATA_DIM)
    path_text.no_wrap = True
    path_text.overflow = "ellipsis"
    line.append_text(path_text)
    return line


def render_task_response(
    response: TaskResponse,
    *,
    detail: Detail,
    show_output: bool = True,
    max_lines: int | None = None,
    list_timestamp: float | None = None,
    skip_single_task_header: bool = False,
) -> RenderableType | None:
    rows: list[RenderableType] = []
    limit = 8 if detail.is_compact else len(response.tasks)
    if max_lines is not None:
        limit = min(limit, max(1, max_lines))
    tasks = sorted(
        response.tasks,
        key=lambda task: 0 if task.status in _FAILURE_STATUSES else 1 if task.status in ACTIVE_TASK_STATUSES else 2,
    )
    selected = tasks[:limit]
    hide_header = skip_single_task_header and len(response.tasks) == 1
    if hide_header:
        only = response.tasks[0]
        if (
            not detail.is_compact
            and only.shell is not None
            and only.shell.output_path
            and (response.output or only.status not in ACTIVE_TASK_STATUSES)
        ):
            rows.append(_render_log_path_line(only.shell.output_path))
    else:
        task_rows = Table.grid(padding=(0, 2), expand=True)
        task_rows.add_column(ratio=1, overflow="ellipsis", no_wrap=detail.is_compact)
        task_rows.add_column(justify="right", no_wrap=True)
        for task in selected:
            name = Text(task_label(task), style=ThemeKey.TOOL_RESULT)
            if not detail.is_compact:
                name.append(f" · {task.ref.task_id[:8]}", style=ThemeKey.METADATA_DIM)
                if task.ref.session_id:
                    name.append(f" ({task.ref.session_id[:8]})", style=ThemeKey.METADATA_DIM)
            state = _task_state_summary(task, list_timestamp=list_timestamp)
            task_rows.add_row(name, state)
            if not detail.is_compact and task.shell is not None and task.shell.output_path:
                task_rows.add_row(_render_log_path_line(task.shell.output_path), Text(""))
        if selected:
            rows.append(task_rows)
        if not response.tasks:
            rows.append(Text("No background tasks.", style=ThemeKey.METADATA_DIM))
        if len(selected) < len(response.tasks):
            rows.append(
                Text(
                    f"… {len(response.tasks) - len(selected)} more tasks · /tasks",
                    style=ThemeKey.TOOL_RESULT_TRUNCATED,
                )
            )
    if response.interrupted_wait and not detail.is_compact:
        rows.append(Text("Wait interrupted; no task was stopped.", style=ThemeKey.WARN))
    if response.output_unavailable:
        rows.append(Text("Output expired or unavailable.", style=ThemeKey.ERROR))
    elif response.output and show_output:
        lines = response.output.splitlines()
        visible = response.output[:2000].splitlines()[:8] if detail.is_compact else lines
        output = (
            truncate_middle_lines("\n".join(visible), max_lines=max(1, max_lines), base_style=ThemeKey.TOOL_RESULT)
            if max_lines is not None
            else Text("\n".join(visible), style=ThemeKey.TOOL_RESULT)
        )
        output.no_wrap = detail.is_compact
        output.overflow = "ellipsis" if detail.is_compact else "fold"
        rows.append(output)
        if len(visible) < len(lines) or (detail.is_compact and len(response.output) > 2000):
            rows.append(Text("… full page: ctrl-o", style=ThemeKey.TOOL_RESULT_TRUNCATED))
    if response.truncated:
        task_id = response.tasks[0].ref.task_id if response.tasks else "TASK_ID"
        rows.append(Text(f"More output: /tasks output {task_id} {response.next_offset}", style=ThemeKey.METADATA_DIM))
    if not rows:
        return None
    return Group(*rows)


def render_task_outcome(task: BackgroundTaskSnapshot) -> RenderableType:
    """One report row for a finished Bash task: `› Shell  <what it did>  <status>`."""
    if task.shell is not None:
        return render_shell_callback(task.shell)
    details = Text(task_label(task), style=ThemeKey.BASH_TOOL_DESCRIPTION)
    details.append(" · ", style=ThemeKey.METADATA_DIM)
    details.append_text(_status_text(task))
    return render_tool_call_tree(mark=MARK_CALLBACK, tool_name="Shell", details=details)


def unreported_finished_tasks(response: TaskResponse, directory: TaskDirectory) -> list[BackgroundTaskSnapshot]:
    """Finished tasks in `response` the transcript has not reported yet.

    Running tasks belong to the status bar, and an agent whose batch block
    already printed is not reported again.
    """
    return [task for task in response.tasks if task.status not in ACTIVE_TASK_STATUSES and directory.claim_report(task)]


def render_task_outcomes(response: TaskResponse, directory: TaskDirectory) -> RenderableType | None:
    """Compact transcript lines for newly finished Bash tasks."""
    rows = [
        render_task_outcome(task) for task in unreported_finished_tasks(response, directory) if task.ref.kind == "shell"
    ]
    return Group(*rows) if rows else None


def render_manage_tasks_call(
    arguments: str,
    directory: TaskDirectory,
    *,
    detail: Detail = Detail.COMPACT,
    inline_task: BackgroundTaskSnapshot | None = None,
) -> RenderableType:
    args = parse_tool_arguments(arguments)
    action = one_line(args.get("action", ""))
    task_id = args.get("task_id")
    label = task_label(inline_task) if inline_task is not None else directory.task_label(task_id)
    overflow = "ellipsis" if detail.is_compact else "fold"
    subject = Text(overflow=overflow, no_wrap=detail.is_compact)
    if action == "wait":
        subject.append("Waiting for ", style=ThemeKey.TOOL_PARAM)
        subject.append(label, style=ThemeKey.BASH_TOOL_DESCRIPTION)
    elif action in {"output", "stop", "send"} and (task_id or inline_task is not None):
        subject.append(action.title(), style=ThemeKey.TOOL_PARAM)
        subject.append(f" {label}", style=ThemeKey.BASH_TOOL_DESCRIPTION)
    else:
        subject.append(action.title() or "List", style=ThemeKey.TOOL_PARAM)
    resolved_id = inline_task.ref.task_id if inline_task is not None else task_id
    if detail is Detail.FULL and isinstance(resolved_id, str) and resolved_id and action != "list":
        subject.append(f" · {resolved_id[:8]}", style=ThemeKey.METADATA_DIM)
    if inline_task is not None and action != "list":
        subject.append(" · ", style=ThemeKey.METADATA_DIM)
        subject.append_text(_task_state_summary(inline_task))
    return render_tool_call_tree(mark=MARK_PLAN, tool_name="Tasks", details=subject, overflow=overflow)


def render_manage_tasks_result(
    result: str,
    *,
    detail: Detail,
    action: str = "",
    directory: TaskDirectory | None = None,
    max_lines: int | None = None,
    status: ToolResultStatus = "success",
    ui_extra: ToolResultUIExtra | None = None,
    skip_single_task_header: bool = False,
) -> RenderableType | None:
    response = parse_task_response(result, ui_extra)
    if status == "success" and response is not None:
        if directory is not None:
            directory.update(response.tasks)
        if detail.is_compact and action != "list":
            return render_task_outcomes(response, directory or TaskDirectory())
        return render_task_response(
            response,
            detail=detail,
            max_lines=max_lines,
            skip_single_task_header=skip_single_task_header,
        )
    style = ThemeKey.INTERRUPT if status == "aborted" else ThemeKey.ERROR
    heading = "Task control interrupted" if status == "aborted" else "Task control failed"
    if status == "success":
        heading = "Task response could not be read"
    limit = min(8, max(1, max_lines or 8)) if detail.is_compact else max(1, max_lines or 10)
    body = truncate_middle_lines(result or "No result details.", max_lines=limit, base_style=style)
    body.no_wrap = detail.is_compact
    body.overflow = "ellipsis" if detail.is_compact else "fold"
    return Group(Text(heading, style=style), body)


def render_task_control(event: events.TaskControlResultEvent, *, detail: Detail) -> RenderableType:
    if event.error is not None:
        return Text(f"Tasks {event.request.action} failed: {event.error}", style=ThemeKey.ERROR)
    if event.response is None:
        return Text("Task control returned no result.", style=ThemeKey.ERROR)
    rendered = render_task_response(
        event.response,
        detail=detail,
        list_timestamp=event.timestamp if event.request.action == "list" else None,
    )
    return rendered if rendered is not None else Text("No background tasks.", style=ThemeKey.METADATA_DIM)


_COMPACT_MESSAGE_MAX_LINES = 2


class _CompactPeerBody:
    _EXPAND_HINT = "ctrl-o to expand"

    def __init__(self, text: Text) -> None:
        self.text = text

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        lines = self.text.wrap(console, options.max_width, overflow="fold")
        visible = list(lines)[:_COMPACT_MESSAGE_MAX_LINES]
        if len(lines) > len(visible):
            last = visible[-1]
            last.truncate(max(0, options.max_width - 1), overflow="crop")
            last.append("…", style=ThemeKey.TOOL_RESULT_TRUNCATED)
            hint = Text(self._EXPAND_HINT, style=ThemeKey.TOOL_RESULT_TRUNCATED)
            if hint.cell_len > options.max_width:
                hint.plain = "ctrl-o"
                hint.truncate(options.max_width, overflow="crop")
            visible.append(hint)
        yield from console.render(Text("\n").join(visible), options.update(overflow="fold"))

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        measured = Measurement.get(console, options, self.text)
        if len(self.text.wrap(console, options.max_width, overflow="fold")) <= _COMPACT_MESSAGE_MAX_LINES:
            return measured
        hint_width = min(options.max_width, len(self._EXPAND_HINT))
        return Measurement(measured.minimum, max(measured.maximum, hint_width))


def render_message(
    direction: Literal["to", "from"], peer: str, body: str, *, detail: Detail, metadata: Text | None = None
) -> RenderableType:
    """Distinguish outgoing notes from incoming message blocks."""
    body_style = ThemeKey.PEER_MESSAGE_BODY if direction == "to" else ThemeKey.PEER_MESSAGE_INCOMING_BODY
    message = Text(body.strip(), style=body_style, overflow="fold")
    text = _CompactPeerBody(message) if detail.is_compact else message
    if direction == "to":
        header = Text("→ To ", style=ThemeKey.METADATA, overflow="ellipsis", no_wrap=True)
        header.append(peer, style=ThemeKey.METADATA_BOLD)
        quote = Padding(Quote(text, prefix="│ ", style=ThemeKey.LINES), (0, 0, 0, 2), expand=False)
        content: RenderableType = Group(header, quote)
    else:
        header = Text(style=ThemeKey.METADATA, overflow="ellipsis", no_wrap=True)
        header.append(peer, style=ThemeKey.PEER_MESSAGE_HEADING)
        header.append(" · Received")
        rows: list[RenderableType] = [header, text]
        if metadata is not None and detail is Detail.FULL:
            rows.append(metadata)
        content = Padding(
            Quote(Group(*rows, fit=False), prefix="│ ", style=ThemeKey.PEER_MESSAGE_HEADING),
            0,
            style=ThemeKey.PEER_MESSAGE_BACKGROUND,
            expand=True,
        )
    return AdaptiveIndent(content, TOOL_GROUP_INDENT)


def render_peer_message(event: events.UserMessageEvent, *, detail: Detail, directory: TaskDirectory) -> RenderableType:
    peer = event.peer_message
    if peer is None:
        return Text("Peer message metadata unavailable.", style=ThemeKey.METADATA_DIM)
    sender = directory.message_label(peer.sender_session_id, peer.sender_label, include_type=False)
    meta = Text(
        f"sender: {peer.sender_session_id or peer.sender_label} · recipient: {peer.recipient}\n"
        f"id: {peer.id} · reply_to: {peer.reply_to or '-'}",
        style=ThemeKey.METADATA_DIM,
        overflow="fold",
    )
    return render_message("from", sender, peer.body, detail=detail, metadata=meta)


def render_sourced_message(
    event: events.UserMessageEvent,
    *,
    detail: Detail,
    directory: TaskDirectory | None = None,
    drop_shell_tasks: bool = False,
) -> RenderableType | None:
    directory = directory or TaskDirectory()
    if event.source == "peer_message":
        return render_peer_message(event, detail=detail, directory=directory)
    response = event.task_response or parse_task_response(event.content)
    if response is not None and drop_shell_tasks:
        remaining = [task for task in response.tasks if task.ref.kind != "shell"]
        if not remaining:
            return None
        response = response.model_copy(update={"tasks": remaining})
    if detail.is_compact:
        # Compact task reports go through `TUICommandRenderer`, which owns the batch blocks.
        return render_task_outcomes(response, directory) if response is not None else None
    if response is None:
        return _report_row(
            Text("Background report", style=ThemeKey.METADATA),
            Text("Result: /tasks output TASK_ID", style=ThemeKey.METADATA_DIM),
        )
    directory.update(response.tasks)
    if response.tasks:
        # Deduplicate automatic completion callbacks when a preceding wait already reported every finished task.
        unreported = [
            task for task in response.tasks if task.status in ACTIVE_TASK_STATUSES or directory.claim_report(task)
        ]
        if not unreported:
            return None
        if len(unreported) != len(response.tasks):
            response = response.model_copy(update={"tasks": unreported})
    single_task = response.tasks[0] if len(response.tasks) == 1 else None
    if single_task is not None:
        heading = Text(overflow="fold")
        heading.append(task_label(single_task), style=ThemeKey.BASH_TOOL_DESCRIPTION)
        heading.append(f" · {single_task.ref.task_id[:8]} · ", style=ThemeKey.METADATA_DIM)
        heading.append_text(_task_state_summary(single_task))
    else:
        heading = Text(f"Background report ({len(response.tasks)} tasks)", style=ThemeKey.METADATA)
    skip_header = single_task is not None
    if response.tasks and all(
        task.ref.kind == "agent" and directory.has_quoted_result(task.ref.session_id) for task in response.tasks
    ):
        body = render_task_response(response, detail=detail, show_output=False, skip_single_task_header=skip_header)
    elif response.truncated or len(response.output) > 8192:
        task_id = response.tasks[0].ref.task_id if response.tasks else "TASK_ID"
        summary_body = render_task_response(
            response, detail=detail, show_output=False, skip_single_task_header=skip_header
        )
        hint = Text(f"Result: /tasks output {task_id}", style=ThemeKey.METADATA_DIM)
        body = Group(summary_body, hint) if summary_body is not None else hint
    else:
        body = render_task_response(response, detail=detail, skip_single_task_header=skip_header)
    return _report_row(heading, body, rail=detail is Detail.FULL)


def _report_row(heading: Text, body: RenderableType | None, *, rail: bool = False) -> RenderableType:
    """A background report as a callback row, its body aligned under the subject column."""
    row = render_tool_call_tree(mark=MARK_CALLBACK, tool_name="Task", details=heading, overflow="fold")
    if body is None:
        return row
    indented = (
        render_result_rail(body, indent=TOOL_SUBJECT_INDENT) if rail else AdaptiveIndent(body, TOOL_SUBJECT_INDENT)
    )
    return Group(row, indented)


def render_collaboration_result(
    tool_name: str,
    result: str,
    *,
    detail: Detail,
    max_lines: int | None = None,
    directory: TaskDirectory | None = None,
    ui_extra: ToolResultUIExtra | None = None,
) -> RenderableType | None:
    try:
        if tool_name == tools.MANAGE_TASKS:
            return render_manage_tasks_result(
                result, detail=detail, action="list", max_lines=max_lines, ui_extra=ui_extra
            )
        if tool_name == tools.LIST_PEERS:
            peers = (
                PeerList.model_validate(ui_extra.data)
                if isinstance(ui_extra, ControlUIExtra)
                else PeerList.model_validate_json(result)
            ).peers
            if directory is not None:
                for peer in peers:
                    directory.name_peer(peer)
            selected = peers[:8] if detail.is_compact else peers
            lines = [
                " · ".join(
                    part
                    for part in (
                        peer.name or peer.description or "unnamed agent",
                        peer.state,
                        peer.description if peer.name and peer.description != peer.name else "",
                    )
                    if part
                )
                for peer in selected
            ]
            body = Text("\n".join(lines) or "No active peers.", style=ThemeKey.TOOL_RESULT, overflow="fold")
            if len(selected) < len(peers):
                if lines:
                    body.append("\n")
                body.append(
                    f"… {len(peers) - len(selected)} more peers · ctrl-o",
                    style=ThemeKey.TOOL_RESULT_TRUNCATED,
                )
            return body
        if tool_name == tools.MESSAGE_PEER:
            receipt = parse_peer_receipt(result, ui_extra)
            if receipt is None:
                return None
            return Text(
                f"{'queued' if receipt.accepted else 'not accepted'} · id: {receipt.message_id} "
                "(transport receipt, not read)",
                style=ThemeKey.METADATA_DIM if receipt.accepted else ThemeKey.ERROR,
            )
    except ValidationError:
        return None
    return None


def parse_peer_receipt(result: str, ui_extra: ToolResultUIExtra | None = None) -> PeerReceipt | None:
    try:
        if isinstance(ui_extra, ControlUIExtra):
            return PeerReceipt.model_validate(ui_extra.data)
        return PeerReceipt.model_validate_json(result)
    except ValidationError:
        return None


def is_accepted_peer_receipt(result: str, ui_extra: ToolResultUIExtra | None = None) -> bool:
    """Delivery is the expected outcome of MessagePeer; compact mode prints only refusals."""
    receipt = parse_peer_receipt(result, ui_extra)
    return receipt is not None and receipt.accepted


def render_collaboration_call(
    tool_name: str,
    arguments: str,
    directory: TaskDirectory | None = None,
    *,
    detail: Detail = Detail.COMPACT,
    inline_task: BackgroundTaskSnapshot | None = None,
) -> RenderableType:
    directory = directory or TaskDirectory()
    if tool_name == tools.MANAGE_TASKS:
        return render_manage_tasks_call(arguments, directory, detail=detail, inline_task=inline_task)
    if tool_name == tools.MESSAGE_PEER:
        args = parse_tool_arguments(arguments)
        target = directory.message_target_label(str(args.get("target", "")), include_type=False)
        return render_message("to", target, str(args.get("body", "")), detail=detail)
    presentation = get_tool_call_presentation(tool_name, arguments)
    return render_tool_call_tree(
        mark=MARK_PLAN,
        tool_name=presentation.name,
        details=Text(presentation.subject, style=ThemeKey.TOOL_PARAM),
    )


def render_agent_launch(
    arguments: str, *, first: bool, multiple: bool = False, color: Style | None = None
) -> RenderableType:
    """Inline one launch; group a batch under a shared background heading."""
    args = parse_tool_arguments(arguments)
    agent_type = format_pascal_case(one_line(args.get("type", "")) or "general-purpose")
    # The identity color marks the child only, as foreground: the `Launch` chrome stays
    # neutral and no identity color paints a background.
    identity = Style(color=color.color) if color is not None else None
    row = Text(no_wrap=True, overflow="ellipsis")
    if multiple:
        row.append(" " * TOOL_RESULT_INDENT)
        row.append("↳ ", style=identity if identity is not None else ThemeKey.TOOL_RESULT_TREE_PREFIX)
    row.append(agent_type, style=identity + Style(bold=True) if identity is not None else ThemeKey.TOOL_NAME)
    if description := one_line(args.get("description", "")):
        row.append(" ", style=identity if identity is not None else ThemeKey.TOOL_PARAM)
        row.append(description, style=identity + Style(italic=True) if identity is not None else ThemeKey.TOOL_PARAM)
    if multiple:
        if not first:
            return row
        return Group(
            render_tool_call_tree(
                mark=MARK_PLAN,
                tool_name="Launch",
                details=Text("in background", style=ThemeKey.METADATA_DIM),
            ),
            row,
        )
    row.append(" · in background", style=ThemeKey.METADATA_DIM)
    return render_tool_call_tree(mark=MARK_PLAN, tool_name="Launch", details=row)
