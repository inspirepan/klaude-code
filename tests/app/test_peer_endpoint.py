from __future__ import annotations

import asyncio
import multiprocessing
import threading
from multiprocessing.connection import Connection
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from klaude_code.app.peer_endpoint import EndpointRecord, PeerEndpoint, call_endpoint, registered_endpoints
from klaude_code.app.session_lease import SessionInUseError, SessionLease
from klaude_code.protocol.models.sub_agent import SubAgentState
from klaude_code.protocol.peer import PeerMessage
from klaude_code.session.session import Session


@pytest.mark.parametrize(
    ("task_description", "title", "expected"),
    [
        ("Review changes", None, "Review changes"),
        ("Review changes", "Inherited title", "Review changes"),
        ("", "Session title", "Session title"),
        (None, "Session title", "Session title"),
        (None, None, ""),
    ],
)
def test_peer_discovery_publishes_subagent_task_description(
    tmp_path: Path, task_description: str | None, title: str | None, expected: str
) -> None:
    session = Session(work_dir=tmp_path, title=title)
    if task_description is not None:
        session.sub_agent_state = SubAgentState(
            sub_agent_type="general-purpose", sub_agent_desc=task_description, sub_agent_prompt="Review the changes."
        )
    actor = Mock()
    actor.get_agent.return_value.session = session
    runtime = Mock()
    runtime.session_registry.list_session_actors.return_value = [actor]
    scheduler = Mock()
    scheduler.session_status.return_value.category = "idle"
    endpoint = PeerEndpoint(runtime, scheduler)

    endpoint.refresh()

    records = registered_endpoints()
    assert len(records) == 1
    peer = records[0].sessions[0]
    assert peer.session_id == session.id
    assert peer.description == expected
    assert peer.state == "idle"


def test_locate_timeout_includes_endpoint_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    from klaude_code.app import peer_endpoint

    release = threading.Event()

    def blocked_discovery() -> list[EndpointRecord]:
        release.wait(timeout=5)
        return []

    monkeypatch.setattr(peer_endpoint, "registered_endpoints", blocked_discovery)

    async def run() -> None:
        try:
            async with asyncio.timeout(2):
                await peer_endpoint.locate_session("busy")
        finally:
            release.set()

    asyncio.run(run())


def _worker(connection: Connection, work_dir: str, home: str, identity: str) -> None:
    import os
    import sys

    os.environ["HOME"] = home
    os.environ["KLAUDE_PROCESS_ENV"] = identity
    os.environ[f"KLAUDE_PROCESS_{identity.upper()}_KEY"] = "dummy-test-key"

    from klaude_code.agent.runtime.llm import LLMClients
    from klaude_code.config import Config
    from klaude_code.config.config import ModelConfig, ProviderConfig
    from klaude_code.protocol import events, llm_param, message, op
    from klaude_code.protocol.message import UserInputPayload
    from klaude_code.protocol.models.session_status import SessionControl
    from klaude_code.tui.client.local import LocalRuntimeClient
    from tests.fake_llm import FakeLLMClient

    async def run() -> None:
        located: list[bool] = []

        async def consume(_event: events.EventEnvelope) -> None:
            pass

        model = FakeLLMClient()
        clients = LLMClients(main=model, main_model_alias="fake")
        config = Config(
            provider_list=[
                ProviderConfig(
                    provider_name=f"env-{name}",
                    protocol=llm_param.LLMClientProtocol.OPENAI,
                    api_key=f"${{KLAUDE_PROCESS_{name.upper()}_KEY}}",
                    model_list=[ModelConfig(model_name=name, model_id=name)],
                )
                for name in ("alpha", "beta")
            ]
        )
        with (
            patch("klaude_code.app.runtime.build_llm_clients", return_value=clients),
            patch("klaude_code.agent.runtime.agent_ops.build_llm_clients", return_value=clients),
            patch("klaude_code.agent.runtime.llm.clone_llm_client", side_effect=lambda value: value),
            patch("klaude_code.tui.client.local.load_config", return_value=config),
        ):
            client = LocalRuntimeClient(
                None, on_envelope=consume, on_locate=lambda: located.append(True), work_dir=Path(work_dir), vanilla=True
            )
            await client.start()
            client.start_display()
            agent = client.command_agent()
            agent.session.runtime.control = SessionControl(paused=True, reason="test_pause")
            agent.session.persist_runtime()
            endpoint = client._endpoint
            assert endpoint is not None
            endpoint.refresh()
            connection.send(endpoint.record.model_dump())
            try:
                while True:
                    command = await asyncio.to_thread(connection.recv)
                    if command[0] == "stop":
                        break
                    if command[0] == "list":
                        peers = await endpoint.list_peers(client.session_id, Path(work_dir))
                        connection.send([peer.model_dump() for peer in peers])
                    elif command[0] == "send":
                        receipt = await endpoint.send_peer(client.session_id, command[1], command[2], None)
                        connection.send(receipt.model_dump())
                    elif command[0] == "queue":
                        connection.send([item.model_dump() for item in agent.steering_snapshot()])
                    elif command[0] == "located":
                        connection.send(
                            (located, model.call_count, agent.session.runtime.control.paused, client.is_running())
                        )
                    elif command[0] == "run":
                        agent.session.runtime.control.paused = False
                        model.enqueue(message.AssistantTextDelta(content="working"), delay_s=60)
                        await client.submit(
                            op.RunAgentOperation(
                                session_id=client.session_id, input=UserInputPayload(text="keep working")
                            )
                        )
                        async with asyncio.timeout(3):
                            while not model.call_count:
                                await asyncio.sleep(0.01)
                        connection.send(True)
                    elif command[0] == "environment":
                        catalog = await client.get_model_catalog()
                        shell = await asyncio.create_subprocess_exec(
                            sys.executable,
                            "-c",
                            "import os; print(os.environ['KLAUDE_PROCESS_ENV'])",
                            stdout=asyncio.subprocess.PIPE,
                        )
                        output, _ = await shell.communicate()
                        connection.send(([item.model_name for item in catalog.models], output.decode().strip()))
            finally:
                await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("endpoint_state", ["online", "missing", "broken", "timeout"])
def test_resume_conflict_locates_original_process(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, endpoint_state: str
) -> None:
    from klaude_code.agent.runtime.llm import LLMClients
    from klaude_code.app import peer_endpoint
    from klaude_code.protocol import events
    from klaude_code.tui.client.local import LocalRuntimeClient
    from tests.fake_llm import FakeLLMClient

    clients = LLMClients(main=FakeLLMClient(), main_model_alias="fake")
    monkeypatch.setattr("klaude_code.app.runtime.build_llm_clients", lambda *_args, **_kwargs: clients)
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_worker, args=(child, str(tmp_path), str(isolated_home), "alpha"))
    process.start()
    child.close()
    try:
        assert parent.poll(15), "Worker failed to publish its endpoint"
        record = EndpointRecord.model_validate(parent.recv())
        session_id = record.sessions[0].session_id
        if endpoint_state == "online":
            parent.send(("run",))
            assert parent.poll(5)
            assert parent.recv() is True
        if endpoint_state == "missing":
            monkeypatch.setattr(peer_endpoint, "registered_endpoints", lambda: [])
        elif endpoint_state in {"broken", "timeout"}:

            async def failed_call(*_args: object, **_kwargs: object) -> None:
                if endpoint_state == "timeout":
                    await asyncio.Event().wait()
                raise OSError("socket failed")

            monkeypatch.setattr(peer_endpoint, "call_endpoint", failed_call)

        async def resume() -> None:
            async def consume(_envelope: events.EventEnvelope) -> None:
                pass

            if endpoint_state == "online":
                with pytest.raises(ValueError, match="Session is offline"):
                    await call_endpoint(record, "locate-session", session_id="unknown")
            client = LocalRuntimeClient(session_id, on_envelope=consume, work_dir=tmp_path, vanilla=True)
            async with asyncio.timeout(3):
                with pytest.raises(SessionInUseError, match=f"Session {session_id} is active in another"):
                    await client.start()
            assert client._components is None

        asyncio.run(resume())
        parent.send(("located",))
        assert parent.poll(5)
        assert parent.recv() == (([True], 1, False, True) if endpoint_state == "online" else ([], 0, True, False))
        parent.send(("queue",))
        assert parent.poll(5)
        assert parent.recv() == []
    finally:
        if process.is_alive():
            parent.send(("stop",))
            process.join(10)
        if process.is_alive():
            process.terminate()
            process.join(5)
        parent.close()
    assert process.exitcode == 0


def test_real_process_discovery_delivery_deduplication_and_shutdown(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    context = multiprocessing.get_context("spawn")
    channels = []
    processes = []
    records = []
    try:
        for identity in ("alpha", "beta"):
            parent, child = context.Pipe()
            process = context.Process(target=_worker, args=(child, str(work), str(home), identity))
            process.start()
            child.close()
            channels.append(parent)
            processes.append(process)
            assert parent.poll(15), "Worker failed to publish its endpoint"
            records.append(EndpointRecord.model_validate(parent.recv()))

        first, second = records
        for channel, identity in zip(channels, ("alpha", "beta"), strict=True):
            channel.send(("environment",))
            assert channel.poll(10)
            assert channel.recv() == ([identity], identity)
        sender = first.sessions[0].session_id
        receiver = second.sessions[0].session_id
        channels[0].send(("list",))
        assert channels[0].poll(10)
        assert [peer["session_id"] for peer in channels[0].recv()] == [receiver]
        channels[0].send(("send", receiver, "hello from another process"))
        assert channels[0].poll(10)
        receipt = channels[0].recv()
        assert receipt["mode"] == "queued"
        channels[1].send(("queue",))
        assert channels[1].poll(10)
        queued = channels[1].recv()
        assert len(queued) == 1
        peer = PeerMessage.model_validate(queued[0]["peer_message"])
        assert peer.sender_session_id == sender

        async def retry() -> None:
            payload = peer.model_dump(mode="json")
            result = await call_endpoint(
                second, "deliver", message=payload, origin={"endpoint": first.id, "token": first.token}
            )
            assert result["message_id"] == receipt["message_id"]
            spoofed = PeerMessage(
                recipient=receiver, sender_session_id=sender, sender_label="fake parent", body="external"
            )
            await call_endpoint(second, "deliver", message=spoofed.model_dump(mode="json"))

        asyncio.run(retry())
        channels[1].send(("queue",))
        assert channels[1].poll(10)
        queued = channels[1].recv()
        assert len(queued) == 2
        assert queued[1]["peer_message"]["sender_session_id"] is None
        channels[0].send(("stop",))
        processes[0].join(10)
        assert processes[0].exitcode == 0
        assert not Path(first.socket_path).exists()
        assert processes[1].is_alive()
    finally:
        for channel, process in zip(channels, processes, strict=True):
            if process.is_alive():
                channel.send(("stop",))
                process.join(10)
            if process.is_alive():
                process.terminate()
                process.join(5)
            channel.close()


def test_discovery_ignores_dead_process_registration(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("klaude_code.app.peer_endpoint.endpoint_directory", lambda: tmp_path)
    record = EndpointRecord(id="stale", pid=99999999, socket_path="/tmp/missing", token="stale", sessions=[])
    (tmp_path / "stale.json").write_text(record.model_dump_json())
    assert registered_endpoints() == []


def test_crash_releases_execution_lock_and_stale_endpoint_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=_worker, args=(child, str(tmp_path), str(home), "alpha"))
    process.start()
    child.close()
    try:
        assert parent.poll(15)
        record = EndpointRecord.model_validate(parent.recv())
        session_id = record.sessions[0].session_id
        monkeypatch.setattr(Path, "home", lambda: home)
        with pytest.raises(ValueError, match="active in another"):
            SessionLease(session_id)
        process.kill()
        process.join(10)
        assert process.exitcode is not None and process.exitcode != 0
        assert (home / ".klaude" / "run" / "peers" / f"{record.id}.json").exists()
        assert registered_endpoints() == []
        with pytest.raises(OSError):
            asyncio.run(call_endpoint(record, "info"))
        lease = SessionLease(session_id)
        lease.close()
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        parent.close()


def test_pending_requests_in_tree_preserves_actor_registration_order() -> None:
    from types import SimpleNamespace
    from typing import Any, cast

    from klaude_code.app.session_state import pending_requests_in_tree
    from klaude_code.protocol.user_interaction import (
        OperationSelectOption,
        OperationSelectRequestPayload,
        PendingUserInteractionRequest,
    )

    def _req(session_id: str, request_id: str) -> PendingUserInteractionRequest:
        return PendingUserInteractionRequest(
            request_id=request_id,
            session_id=session_id,
            source="operation_model",
            tool_call_id=None,
            payload=OperationSelectRequestPayload(
                header="Choose",
                question="pick",
                options=[OperationSelectOption(id="opt1", label="One", description="First option")],
            ),
        )

    def _actor(session_id: str, parent_id: str | None, reqs: list[PendingUserInteractionRequest]) -> Any:
        agent = SimpleNamespace(session=SimpleNamespace(parent_session_id=parent_id))
        return SimpleNamespace(
            session_id=session_id,
            get_agent=lambda: agent,
            pending_requests_snapshot=lambda: list(reqs),
        )

    # Child "b" was registered before child "a"; lexicographic sorting must not reorder them.
    actors = [
        _actor("root", None, []),
        _actor("b-child", "root", [_req("b-child", "req-b")]),
        _actor("a-child", "root", [_req("a-child", "req-a")]),
    ]
    registry = cast(Any, SimpleNamespace(list_session_actors=lambda: actors))

    pending = pending_requests_in_tree(registry, "root")
    assert [(item.session_id, item.request_id) for item in pending] == [
        ("b-child", "req-b"),
        ("a-child", "req-a"),
    ]


def test_peer_endpoint_respond_matches_explicit_request_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from typing import Any, cast

    from klaude_code.app.peer_endpoint import PeerEndpoint
    from klaude_code.protocol import op
    from klaude_code.protocol.user_interaction import (
        OperationSelectOption,
        OperationSelectRequestPayload,
        PendingUserInteractionRequest,
    )

    req_b = PendingUserInteractionRequest(
        request_id="req-b",
        session_id="b-child",
        source="operation_model",
        tool_call_id=None,
        payload=OperationSelectRequestPayload(
            header="Choose",
            question="pick b",
            options=[OperationSelectOption(id="b-opt", label="B", description="B option")],
        ),
    )
    req_a = PendingUserInteractionRequest(
        request_id="req-a",
        session_id="a-child",
        source="operation_model",
        tool_call_id=None,
        payload=OperationSelectRequestPayload(
            header="Choose",
            question="pick a",
            options=[OperationSelectOption(id="a-opt", label="A", description="A option")],
        ),
    )

    root_session = SimpleNamespace(
        id="root",
        work_dir=tmp_path,
        parent_session_id=None,
        title=None,
        model_name=None,
        model_config_name=None,
        created_at=1.0,
        updated_at=1.0,
        messages_count=0,
        conversation_history=[],
        todos=[],
        file_change_summary=None,
        runtime=SimpleNamespace(error=None, last_turn=None, active_turn=None),
        steering_queue=[],
        follow_up_queue=[],
        headless_queued_turn=None,
        name=None,
        group=None,
        agent_type=None,
        spawn_kind=None,
    )
    actors = {
        "root": SimpleNamespace(
            session_id="root",
            get_agent=lambda: SimpleNamespace(session=root_session),
            pending_requests_snapshot=lambda: [],
        ),
        "b-child": SimpleNamespace(
            session_id="b-child",
            get_agent=lambda: SimpleNamespace(session=SimpleNamespace(parent_session_id="root")),
            pending_requests_snapshot=lambda: [req_b],
        ),
        "a-child": SimpleNamespace(
            session_id="a-child",
            get_agent=lambda: SimpleNamespace(session=SimpleNamespace(parent_session_id="root")),
            pending_requests_snapshot=lambda: [req_a],
        ),
    }
    submitted: list[op.Operation] = []

    class _FakeRuntime:
        session_registry = SimpleNamespace(
            get_session_actor=lambda sid: actors.get(sid),
            list_session_actors=lambda: list(actors.values()),
        )

        async def submit(self, operation: op.Operation) -> str:
            submitted.append(operation)
            return "op-1"

        async def wait_for(self, _operation_id: str) -> str:
            return "completed"

    endpoint = PeerEndpoint.__new__(PeerEndpoint)
    endpoint.runtime = cast(Any, _FakeRuntime())
    endpoint.scheduler = cast(
        Any,
        SimpleNamespace(
            session_status=lambda _sid: SimpleNamespace(
                category="idle",
                model_dump=lambda mode="json": {"category": "idle"},
            ),
            has_pending=lambda _sid: False,
        ),
    )
    endpoint._turn_text = {}

    async def _run() -> None:
        from klaude_code.app import peer_endpoint as pe_mod

        monkeypatch.setattr(pe_mod, "session_snapshot", lambda *_args, **_kwargs: {"id": "root", "state": "idle"})
        await endpoint._control(
            {
                "session_id": "root",
                "method": "respond",
                "response": {"action": "option", "option": 1, "request_id": "req-a"},
            }
        )
        with pytest.raises(ValueError, match="Pending interaction request not found: missing"):
            await endpoint._control(
                {
                    "session_id": "root",
                    "method": "respond",
                    "response": {"action": "option", "option": 1, "request_id": "missing"},
                }
            )

    asyncio.run(_run())
    assert len(submitted) == 1
    assert isinstance(submitted[0], op.UserInteractionRespondOperation)
    assert submitted[0].session_id == "a-child"
    assert submitted[0].request_id == "req-a"
