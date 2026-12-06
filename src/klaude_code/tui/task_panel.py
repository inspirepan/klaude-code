"""Task management inside the prompt's existing selector overlay."""

import asyncio
from collections.abc import Callable
from typing import Protocol

from klaude_code.protocol.background_task import (
    ACTIVE_TASK_STATUSES,
    BackgroundTaskSnapshot,
    TaskRequest,
    TaskResponse,
)
from klaude_code.protocol.peer import PeerReceipt
from klaude_code.tui.input.prompt_toolkit import PromptToolkitInput
from klaude_code.tui.task_browser import TaskBrowser
from klaude_code.tui.terminal.selector import SelectItem


class TaskPanelClient(Protocol):
    async def manage_tasks(self, request: TaskRequest) -> TaskResponse: ...

    async def send_task_message(self, task_id: str, body: str) -> PeerReceipt: ...


def _item(label: str, value: str) -> SelectItem[str]:
    return SelectItem(title=[("", label + "\n")], value=value, search_text=label)


def task_label(task: BackgroundTaskSnapshot) -> str:
    return " ".join((task.description or (task.shell.command if task.shell else "") or "Agent task").split())


class TaskPanel:
    def __init__(
        self, client: TaskPanelClient, prompt: PromptToolkitInput, attention: Callable[[], dict[str, str]]
    ) -> None:
        self.client = client
        self.prompt = prompt
        self.attention = attention
        self._open = False
        self._task: asyncio.Task[None] | None = None

    def close(self) -> None:
        self.prompt.close_task_overlay()
        if self._task is not None:
            self._task.cancel()

    async def open(self) -> None:
        if self._open:
            return
        self._open = True
        self._task = asyncio.current_task()
        try:
            await self._list()
        finally:
            self._open = False
            self._task = None

    async def _list(self) -> None:
        notice = "Tasks"
        while True:
            try:
                response = await self.client.manage_tasks(TaskRequest(action="list"))
            except Exception as exc:
                await self.prompt.choose_task_action(f"Tasks failed: {exc}", [_item("Close", "close")])
                return
            attention = self.attention()
            tasks = sorted(
                response.tasks,
                key=lambda task: (
                    0
                    if task.ref.session_id in attention
                    else 1
                    if task.status in {"failed", "lost", "timed_out"}
                    else 2
                    if task.status in ACTIVE_TASK_STATUSES
                    else 3,
                    -task.started_at,
                ),
            )
            items = [
                _item(
                    f"{'Agent' if task.ref.kind == 'agent' else 'Bash'} · {attention.get(task.ref.session_id or '', task.status)} · {task_label(task)}",
                    task.ref.task_id,
                )
                for task in tasks
            ]
            items.append(_item("Refresh snapshot", "refresh"))
            selected = await self.prompt.choose_task_action(
                notice if tasks else "No background tasks", items, browser_refresh=self._refresh_browser
            )
            if selected is None:
                return
            if selected == "refresh":
                continue
            try:
                response = await self.client.manage_tasks(TaskRequest(action="list"))
            except Exception as exc:
                notice = f"Refresh failed: {exc}"
                continue
            task = next((task for task in response.tasks if task.ref.task_id == selected), None)
            if task is not None:
                await self._detail(task)

    async def _refresh_browser(self, browser: TaskBrowser) -> None:
        from prompt_toolkit.application import get_app

        previous_list: list[tuple[str, str, str | None, str, str]] | None = None
        while True:
            previous_preview = (browser.preview_id, browser.preview, browser.notice)
            try:
                response = await self.client.manage_tasks(TaskRequest(action="list"))
                attention = self.attention()
                tasks = sorted(
                    response.tasks,
                    key=lambda task: (
                        0
                        if task.ref.session_id in attention
                        else 1
                        if task.status in {"failed", "lost", "timed_out"}
                        else 2
                        if task.status in ACTIVE_TASK_STATUSES
                        else 3,
                        -task.started_at,
                    ),
                )
                list_view = [
                    (task.ref.kind, task.ref.task_id, task.ref.session_id, task.status, task_label(task))
                    for task in tasks
                ]
                if list_view != previous_list or attention != browser.attention:
                    browser.update(tasks, attention)
                    previous_list = list_view
                browser.notice = ""
                task_id = browser.selected_id
                if task_id:
                    response = await self.client.manage_tasks(
                        TaskRequest(action="output", task_id=task_id, limit=16384)
                    )
                    if browser.selected_id == task_id:
                        if browser.preview_id != task_id:
                            browser.detail_line = 0
                        browser.preview_id = task_id
                        task = next((task for task in tasks if task.ref.task_id == task_id), None)
                        heading = f"{task_label(task)[:120]} · {task.status}\n{task_id}\n\n" if task else ""
                        output = (
                            "Output expired or unavailable"
                            if response.output_unavailable
                            else response.output or "No output yet"
                        )
                        suffix = "\n\nMore output available: enter → View output" if response.truncated else ""
                        browser.preview = "".join(
                            char
                            for char in heading + output + suffix
                            if char in "\n\t" or (ord(char) >= 32 and ord(char) != 127)
                        )
            except Exception:
                browser.notice = "Refresh failed; showing last snapshot · esc to quit"
            if previous_preview != (browser.preview_id, browser.preview, browser.notice):
                get_app().invalidate()
            for _ in range(10):
                await asyncio.sleep(0.1)
                if browser.selected_id != browser.preview_id:
                    break

    async def _detail(self, task: BackgroundTaskSnapshot) -> None:
        notice = ""
        while True:
            items = [_item("View output", "output"), _item("Refresh task", "refresh")]
            if task.status in ACTIVE_TASK_STATUSES:
                items.append(_item("Stop this task", "stop"))
            if task.ref.kind == "agent" and task.ref.session_id and task.status == "running":
                items.append(_item("Message agent", "message"))
            items.extend(
                [_item(f"Task ID: {task.ref.task_id}", "id"), _item(f"Owner: {task.ref.owner_session_id}", "id")]
            )
            if task.ref.session_id:
                items.append(_item(f"Child session: {task.ref.session_id}", "id"))
            items.append(_item("Back to tasks", "back"))
            status = self.attention().get(task.ref.session_id or "", task.status)
            action = await self.prompt.choose_task_action(
                notice or f"{task_label(task)} · {task.ref.kind} · {status}", items
            )
            if action is None or action == "back":
                return
            try:
                if action == "output":
                    await self._output(task)
                elif action == "message":
                    notice = await self._message(task)
                elif action in {"stop", "refresh"}:
                    response = await self.client.manage_tasks(
                        TaskRequest(
                            action="stop" if action == "stop" else "list",
                            task_id=task.ref.task_id if action == "stop" else None,
                        )
                    )
                    updated = next((item for item in response.tasks if item.ref.task_id == task.ref.task_id), None)
                    if updated is None:
                        notice = "Task no longer available"
                    else:
                        task = updated
                        notice = f"Task status: {task.status}"
            except Exception as exc:
                notice = f"{action} failed: {exc}"

    async def _output(self, task: BackgroundTaskSnapshot) -> None:
        offsets = [0]
        while True:
            response = await self.client.manage_tasks(
                TaskRequest(action="output", task_id=task.ref.task_id, offset=offsets[-1], limit=4096)
            )
            items = [_item("Back to task", "back")]
            if response.truncated:
                items.append(_item("Next page", "next"))
            if len(offsets) > 1:
                items.append(_item("Previous page", "previous"))
            output = (
                "Output expired or unavailable" if response.output_unavailable else response.output or "No output yet"
            )
            items.extend(_item(line, "line") for line in output.splitlines())
            selected = await self.prompt.choose_task_action(f"{task_label(task)} · output offset {offsets[-1]}", items)
            if selected is None or selected == "back":
                return
            if selected == "next":
                offsets.append(response.next_offset)
            elif selected == "previous":
                offsets.pop()

    async def _message(self, task: BackgroundTaskSnapshot) -> str:
        label = task_label(task)
        body = await self.prompt.choose_task_action(
            f"Message {label}", [_item("Review message", "review")], text_entry=True
        )
        if body is None or not body.strip():
            return "Message not sent"
        confirmation = await self.prompt.choose_task_action(
            f"Send to {label} ({task.ref.session_id})?", [_item("Cancel", "cancel"), _item(f"Send: {body}", "send")]
        )
        if confirmation != "send":
            return "Message not sent"
        receipt = await self.client.send_task_message(task.ref.task_id, body)
        return "Message queued." if receipt.accepted else "Message not queued."
