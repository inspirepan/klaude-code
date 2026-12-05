from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.application.current import create_app_session
from prompt_toolkit.input import DummyInput
from prompt_toolkit.output import DummyOutput

from klaude_code.agent.runtime.llm import FallbackLLMClient, LLMClients
from klaude_code.config import Config
from klaude_code.config.loader import load_user_config_from_disk
from klaude_code.config.model_matcher import ModelMatchResult
from klaude_code.protocol import events, message, op, user_interaction
from klaude_code.protocol.message import UserInputPayload
from klaude_code.session import Session
from klaude_code.tui.client.base import SessionInfoSnapshot
from klaude_code.tui.client.local import LocalRuntimeClient
from klaude_code.tui.input.prompt_toolkit import PromptToolkitInput
from tests.fake_llm import FakeLLMClient


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> FakeLLMClient:
    client = FakeLLMClient()
    clients = LLMClients(main=client, main_model_alias="fake")
    monkeypatch.setattr("klaude_code.app.runtime.build_llm_clients", lambda *_args, **_kwargs: clients)
    monkeypatch.setattr("klaude_code.agent.runtime.agent_ops.build_llm_clients", lambda *_args, **_kwargs: clients)
    monkeypatch.setattr("klaude_code.agent.runtime.llm.clone_llm_client", lambda value: value)
    return client


def test_input_footer_tracks_active_fallback_labels_and_effort(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = Config.model_validate(
        {
            "provider_list": [
                {
                    "provider_name": "primary",
                    "api_key": "test-key",
                    "protocol": "openai",
                    "model_list": [{"model_id": "original-model"}],
                },
                {
                    "provider_name": "backup",
                    "provider_label": "ChatGPT",
                    "api_key": "test-key",
                    "protocol": "openai",
                    "model_list": [
                        {
                            "model_id": "gpt-6.2-sol",
                            "model_label": "GPT 6.2 Sol",
                            "supported_efforts": ["low", "high"],
                            "speeds": {"fast": {"fast_mode": True}},
                        }
                    ],
                },
            ]
        }
    )
    primary = "original-model@primary"
    llm_client = FallbackLLMClient(config.iter_model_config_candidates([primary, "gpt-6.2-sol:high:fast@backup"]))

    async def consume(_envelope: events.EventEnvelope) -> None:
        pass

    client = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path)
    session = SimpleNamespace(
        model_config_name=primary, work_dir=tmp_path, title=None, user_messages=[], conversation_history=[]
    )
    agent = SimpleNamespace(
        session=session,
        profile=SimpleNamespace(llm_client=llm_client),
        steering_snapshot=tuple,
        follow_up_snapshot=tuple,
    )
    actor = SimpleNamespace(get_agent=lambda: agent)
    registry = SimpleNamespace(get_session_actor=lambda _session_id: actor)
    monkeypatch.setattr(client, "_components", SimpleNamespace(runtime=SimpleNamespace(session_registry=registry)))

    with create_app_session(input=DummyInput(), output=DummyOutput()):
        prompt = PromptToolkitInput(
            get_current_model_config_name=lambda: client.session_info().model_config_name,
            get_active_model_name=lambda: client.session_info().active_model_name,
            get_current_model_provider_name=lambda: client.session_info().provider_name,
            get_current_model_effort=lambda: client.session_info().effort,
            get_current_model_speed=lambda: client.session_info().speed,
            get_model_label=lambda: client.session_info().model_label,
            get_provider_label=lambda: client.session_info().provider_label,
        )

    def footer_model() -> str:
        client._refresh_info()
        return "".join(fragment[1] for fragment in prompt._build_prompt_context_fragments()).split(" > ", 1)[1]

    assert footer_model() == "original-model via primary"
    assert llm_client.fallback_to_next() is not None
    assert footer_model() == "GPT 6.2 Sol high fast via ChatGPT"
    assert client.session_info().model_config_name == primary
    assert client.session_info().active_model_name == "gpt-6.2-sol"
    assert client.session_info().provider_name == "backup"

    llm_client.apply_effort("low")
    assert footer_model() == "GPT 6.2 Sol low fast via ChatGPT"


def test_local_turn_replay_and_shutdown(fake_llm: FakeLLMClient, tmp_path: Path) -> None:
    async def run() -> None:
        received: list[events.Event] = []

        async def consume(envelope: events.EventEnvelope) -> None:
            received.append(envelope.event)

        client = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        await client.start()
        assert not client.session_info().has_user_messages
        client.start_display()
        fake_llm.enqueue(message.AssistantMessage(parts=[message.TextPart(text="local answer")]))
        await client.submit_and_wait(
            op.RunAgentOperation(session_id=client.session_id, input=UserInputPayload(text="hello"))
        )
        await client.wait_for_display_idle()
        assert client.session_info().has_user_messages
        session_id = client.session_id
        await client.close()
        assert any(isinstance(event, events.WelcomeEvent) for event in received)
        assert any(isinstance(event, events.TaskFinishEvent) for event in received)
        assert Session.load(session_id, work_dir=tmp_path).messages_count > 0
        assert fake_llm.call_count >= 1

        replayed: list[events.Event] = []

        async def replay(envelope: events.EventEnvelope) -> None:
            replayed.append(envelope.event)

        resumed = LocalRuntimeClient(session_id, on_envelope=replay, work_dir=tmp_path, vanilla=True)
        await resumed.start()
        assert resumed.session_info().has_user_messages
        assert resumed.session_info().is_replay_snapshot
        resumed.start_display()
        await resumed.wait_for_display_idle()
        assert any(isinstance(event, events.ReplayHistoryEvent) for event in replayed)
        before = fake_llm.call_count
        await resumed.close()
        assert fake_llm.call_count == before

    asyncio.run(run())


@pytest.mark.parametrize("use_picker", [False, True], ids=["ctrl-l", "slash-model"])
def test_model_switch_remembers_effort_and_refreshes_snapshot_without_a_transcript_event(
    fake_llm: FakeLLMClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_picker: bool
) -> None:
    base_selector = "next-model@switch-test"
    selector = "next-model:high@switch-test"
    prior_default = "default-model@switch-test"
    config = Config.model_validate(
        {
            "main_model": prior_default,
            "provider_list": [
                {
                    "provider_name": "switch-test",
                    "provider_label": "Test Provider",
                    "protocol": "openai",
                    "api_key": "test-only-key",
                    "model_list": [
                        {"model_id": "default-model"},
                        {
                            "model_id": "next-model",
                            "model_label": "Next Model",
                            "effort": "medium",
                            "supported_efforts": ["medium", "high"],
                        },
                    ],
                }
            ],
        }
    )
    monkeypatch.setattr("klaude_code.agent.runtime.config_ops.load_config", lambda: config)
    monkeypatch.setattr("klaude_code.tui.client.local.load_config", lambda: config)
    monkeypatch.setattr(
        "klaude_code.agent.runtime.config_ops.match_model_from_config",
        lambda _: ModelMatchResult(matched_model=None, filtered_models=config.iter_model_entries(), filter_hint=None),
    )

    async def run() -> None:
        received: list[events.Event] = []
        snapshots: list[SessionInfoSnapshot] = []
        resume_display = asyncio.Event()

        async def consume(envelope: events.EventEnvelope) -> None:
            received.append(envelope.event)

        client = LocalRuntimeClient(
            None, on_envelope=consume, on_session_info=snapshots.append, work_dir=tmp_path, vanilla=True
        )
        await client.start()
        client.start_display()
        try:
            await client.wait_for_display_idle()
            assert any(isinstance(event, events.WelcomeEvent) for event in received)
            assert client.session_info().active_model_name == fake_llm.get_llm_config().model_id
            received.clear()
            consume_envelope = client.consume_envelope

            async def stalled_display(envelope: events.EventEnvelope) -> None:
                await resume_display.wait()
                await consume_envelope(envelope)

            if use_picker:

                async def select_in_modal() -> None:
                    request = await client.interaction_requests().get()
                    monkeypatch.setattr(client, "consume_envelope", stalled_display)
                    await client.submit(
                        op.UserInteractionRespondOperation(
                            session_id=client.session_id,
                            request_id=request.request_id,
                            response=user_interaction.UserInteractionResponse(
                                status="submitted",
                                payload=user_interaction.OperationSelectResponsePayload(
                                    selected_option_id=selector,
                                    save_as_default=False,
                                    model_efforts={base_selector: "high"},
                                ),
                            ),
                        )
                    )

                await asyncio.wait_for(
                    asyncio.gather(
                        client.submit_and_wait(op.RequestModelOperation(session_id=client.session_id)),
                        select_in_modal(),
                    ),
                    timeout=3,
                )
            else:
                monkeypatch.setattr(client, "consume_envelope", stalled_display)
                await asyncio.wait_for(
                    client.submit_and_wait(
                        op.ChangeModelOperation(
                            session_id=client.session_id, model_name=selector, model_efforts={base_selector: "high"}
                        )
                    ),
                    timeout=3,
                )
            assert client.session_info() == snapshots[-1]
            assert snapshots[-1].model_config_name == selector
            assert snapshots[-1].model_label == "Next Model"
            assert snapshots[-1].provider_label == "Test Provider"
            assert snapshots[-1].effort == "high"
            saved = load_user_config_from_disk()
            assert saved is not None
            assert saved.main_model == prior_default
            assert saved.model_efforts == {base_selector: "high"}
            assert (await client.get_model_catalog()).model_efforts == saved.model_efforts

            resume_display.set()
            await client.wait_for_display_idle()
            assert any(isinstance(event, events.OperationFinishedEvent) for event in received)
            assert not any(isinstance(event, events.WelcomeEvent | events.ModelChangedEvent) for event in received)
        finally:
            resume_display.set()
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "entry",
    [
        message.UserMessage(parts=message.text_parts_from_str("saved prompt")),
        message.ForkSummaryEntry(
            summary="summary of the whole conversation",
            source_session_id="original-session",
            source_pivot_index=-1,
            source_message_count=2,
        ),
    ],
    ids=["user-message", "fork-summary-only"],
)
def test_resume_publishes_only_snapshots_with_loaded_history(
    fake_llm: FakeLLMClient, tmp_path: Path, entry: message.HistoryEvent
) -> None:
    async def run() -> None:
        saved = Session.create(work_dir=tmp_path)
        saved.ensure_meta_exists()
        saved.append_history([entry])
        await saved.wait_for_flush()
        snapshots: list[SessionInfoSnapshot] = []

        async def consume(_envelope: events.EventEnvelope) -> None:
            pass

        client = LocalRuntimeClient(
            saved.id, on_envelope=consume, on_session_info=snapshots.append, work_dir=tmp_path, vanilla=True
        )
        await client.start()
        try:
            assert client.session_info().has_user_messages
            assert snapshots
            assert all(info.work_dir == str(tmp_path.resolve()) and info.has_user_messages for info in snapshots)
        finally:
            await client.close()

    asyncio.run(run())


def test_dequeue_pending_messages_flushes_both_queues_and_updates_mirrors(
    fake_llm: FakeLLMClient, tmp_path: Path
) -> None:
    async def run() -> None:
        received: list[events.Event] = []

        async def consume(envelope: events.EventEnvelope) -> None:
            received.append(envelope.event)

        client = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        await client.start()
        client.start_display()
        fake_llm.enqueue(message.AssistantTextDelta(content="slow"), delay_s=60)
        try:
            await client.submit(
                op.RunAgentOperation(session_id=client.session_id, input=UserInputPayload(text="already running"))
            )
            async with asyncio.timeout(3):
                while not fake_llm.call_count:
                    await asyncio.sleep(0.01)
            for index in range(2):
                await client.submit_and_wait(
                    op.QueueFollowUpOperation(
                        session_id=client.session_id,
                        input=UserInputPayload(text=f"follow {index}", delivery="follow_up"),
                    )
                )
                await client.submit_and_wait(
                    op.SteerAgentOperation(session_id=client.session_id, input=UserInputPayload(text=f"steer {index}"))
                )
            session = client.command_agent().session
            await session.wait_for_flush()
            await client.wait_for_display_idle()
            assert client.steering_texts() == ("steer 0", "steer 1")
            assert client.follow_up_texts() == ("follow 0", "follow 1")
            saved = Session.load(client.session_id, work_dir=tmp_path)
            assert len(saved.steering_queue) == len(saved.follow_up_queue) == 2
            received.clear()

            assert await client.dequeue_pending_messages() == ("steer 0", "steer 1", "follow 0", "follow 1")
            saved = Session.load(client.session_id, work_dir=tmp_path)
            assert saved.steering_queue == saved.follow_up_queue == []
            assert session.steering_queue == session.follow_up_queue == []
            await client.wait_for_display_idle()
            assert client.steering_texts() == client.follow_up_texts() == ()
            updates = [
                event
                for event in received
                if isinstance(event, (events.SteeringQueueUpdatedEvent, events.FollowUpQueueChangedEvent))
            ]
            assert [(type(event), event.session_id, event.texts) for event in updates] == [
                (events.SteeringQueueUpdatedEvent, client.session_id, []),
                (events.FollowUpQueueChangedEvent, client.session_id, []),
            ]
            assert client.is_running()
            assert await client.dequeue_pending_messages() == ()
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("follow_up", [False, True])
def test_dequeue_pending_messages_excludes_admitting_input(
    fake_llm: FakeLLMClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, follow_up: bool
) -> None:
    from klaude_code.agent import agent as agent_module

    async def run() -> None:
        async def consume(_envelope: events.EventEnvelope) -> None:
            pass

        client = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        await client.start()
        client.start_display()
        agent = client.command_agent()
        admitting = asyncio.Event()
        release = asyncio.Event()
        original_freeze = agent_module.freeze_user_input_for_history

        async def freeze(user_input: UserInputPayload, *, images_dir: Path) -> UserInputPayload:
            admitting.set()
            await release.wait()
            return await original_freeze(user_input, images_dir=images_dir)

        monkeypatch.setattr(agent_module, "freeze_user_input_for_history", freeze)
        enqueue = agent.follow_up if follow_up else agent.steer
        enqueue(UserInputPayload(text="already admitting"))

        async def inject() -> None:
            stream = agent.inject_follow_up() if follow_up else agent.inject_pending_inputs()
            async for _event in stream:
                pass

        task = asyncio.create_task(inject())
        try:
            await asyncio.wait_for(admitting.wait(), 3)
            agent.steer(UserInputPayload(text="pending steer"))
            agent.follow_up(UserInputPayload(text="pending follow"))
            assert await client.dequeue_pending_messages() == ("pending steer", "pending follow")
            await client.wait_for_display_idle()
            expected_steering = () if follow_up else ("already admitting",)
            expected_follow_ups = ("already admitting",) if follow_up else ()
            assert client.steering_texts() == expected_steering
            assert client.follow_up_texts() == expected_follow_ups
            saved = Session.load(client.session_id, work_dir=tmp_path)
            assert tuple(item.input.text for item in saved.steering_queue) == expected_steering
            assert tuple(item.input.text for item in saved.follow_up_queue) == expected_follow_ups
        finally:
            release.set()
            await asyncio.wait_for(task, 3)
            await client.close()

    asyncio.run(run())


def test_second_executor_rejected_and_lease_released(fake_llm: FakeLLMClient, tmp_path: Path) -> None:
    async def run() -> None:
        async def consume(_envelope: events.EventEnvelope) -> None:
            pass

        first = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        await first.start()
        second = LocalRuntimeClient(first.session_id, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        try:
            with pytest.raises(ValueError, match="active in another"):
                await second.start()
        finally:
            await first.close()
        third = LocalRuntimeClient(first.session_id, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        await third.start()
        await third.close()

    asyncio.run(run())


def test_initialization_failure_closes_components(
    fake_llm: FakeLLMClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(_self: LocalRuntimeClient) -> None:
        raise RuntimeError("init failed")

    async def run() -> None:
        async def consume(_envelope: events.EventEnvelope) -> None:
            pass

        monkeypatch.setattr(LocalRuntimeClient, "_initialize_session", fail)
        client = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path)
        with pytest.raises(RuntimeError, match="init failed"):
            await client.start()
        assert client._components is None
        await client.close()

    asyncio.run(run())


def test_local_tool_interaction_round_trip(
    fake_llm: FakeLLMClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from unittest.mock import AsyncMock

    from klaude_code.protocol import user_interaction

    monkeypatch.setattr("klaude_code.agent.runtime.agent_ops.generate_session_title", AsyncMock(return_value=None))

    async def run() -> None:
        async def consume(_envelope: events.EventEnvelope) -> None:
            pass

        client = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path)
        await client.start()
        client.start_display()
        try:
            fake_llm.enqueue(
                message.AssistantMessage(
                    parts=[
                        message.ToolCallPart(
                            call_id="ask",
                            tool_name="AskUserQuestion",
                            arguments_json=json.dumps(
                                {
                                    "questions": [
                                        {
                                            "header": "Pick",
                                            "question": "Which option?",
                                            "multiSelect": False,
                                            "options": [
                                                {"label": "A", "description": "First"},
                                                {"label": "B", "description": "Second"},
                                            ],
                                        }
                                    ]
                                }
                            ),
                        )
                    ],
                    stop_reason="tool_use",
                )
            )
            fake_llm.enqueue(message.AssistantMessage(parts=[message.TextPart(text="answered")]))
            operation = op.RunAgentOperation(session_id=client.session_id, input=UserInputPayload(text="ask me"))
            await client.submit(operation)
            request = await asyncio.wait_for(client.interaction_requests().get(), 3)
            assert isinstance(request.payload, user_interaction.AskUserQuestionRequestPayload)
            question = request.payload.questions[0]
            await client.submit_and_wait(
                op.UserInteractionRespondOperation(
                    session_id=request.session_id,
                    request_id=request.request_id,
                    response=user_interaction.UserInteractionResponse(
                        status="submitted",
                        payload=user_interaction.AskUserQuestionResponsePayload(
                            answers=[
                                user_interaction.AskUserQuestionAnswer(
                                    question_id=question.id, selected_option_ids=[question.options[0].id]
                                ),
                            ]
                        ),
                    ),
                )
            )
            await asyncio.wait_for(client.wait_for(operation.id), 3)
            await client.wait_for_display_idle()
            assert client.interaction_closed_event(request).is_set()
            assert "answered" in str(client.command_agent().session.conversation_history)
        finally:
            await client.close()

    asyncio.run(run())


def test_local_background_shell_blocks_switch_and_stops_on_exit(fake_llm: FakeLLMClient, tmp_path: Path) -> None:
    async def run() -> None:
        async def consume(_envelope: events.EventEnvelope) -> None:
            pass

        client = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        await client.start()
        client.start_display()
        manager = client.components.runtime.shell_task_manager
        task = await manager.start(
            session_id=client.session_id,
            work_dir=tmp_path,
            command="sleep 60",
            description="background",
            timeout_ms=None,
            env={},
            background=True,
        )
        try:
            assert client.has_running_tasks()
            with pytest.raises(ValueError, match="/stop"):
                await client.create_session()
        finally:
            await client.close()
        snapshots = await manager.list_tasks(client.session_id)
        assert next(item for item in snapshots if item.task_id == task.task_id).status == "stopped"
        assert not manager.has_running_tasks()

    asyncio.run(run())


def test_restore_interrupted_turn_preserves_queue_without_execution(fake_llm: FakeLLMClient, tmp_path: Path) -> None:
    from klaude_code.protocol.message import QueuedUserInput
    from klaude_code.protocol.models.session_status import SessionActiveTurn

    async def run() -> None:
        saved = Session.create(work_dir=tmp_path)
        saved.ensure_meta_exists()
        saved.runtime.active_turn = SessionActiveTurn(id="interrupted-turn", started=True)
        saved.persist_runtime()
        saved.set_steering_queue([QueuedUserInput(input=UserInputPayload(text="pending input"))])
        saved.set_follow_up_queue([QueuedUserInput(input=UserInputPayload(text="pending follow-up"))])

        async def consume(_envelope: events.EventEnvelope) -> None:
            pass

        client = LocalRuntimeClient(saved.id, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        await client.start()
        client.start_display()
        await client.wait_for_display_idle()
        try:
            session = client.command_agent().session
            assert session.runtime.active_turn is None
            assert session.runtime.last_turn is not None and session.runtime.last_turn.result == "interrupted"
            assert session.runtime.control.paused
            assert client.steering_texts() == ("pending input",)
            assert client.follow_up_texts() == ("pending follow-up",)
            client.optimistically_append_follow_ups(["duplicate", "retained", "duplicate"])
            client.remove_optimistic_follow_up("duplicate")
            assert client.follow_up_texts() == ("pending follow-up", "duplicate", "retained")
            assert client.steering_texts() == ("pending input",)
            await client.emit_local_event(
                events.FollowUpQueueChangedEvent(session_id=client.session_id, texts=["pending follow-up"])
            )
            await client.wait_for_display_idle()
            assert client.follow_up_texts() == ("pending follow-up",)
            assert fake_llm.call_count == 0
        finally:
            await client.close()

    asyncio.run(run())


def test_local_interrupt_retracts_input_and_finishes_operation(
    fake_llm: FakeLLMClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setattr("klaude_code.agent.runtime.agent_ops.generate_session_title", AsyncMock(return_value=None))

    async def run() -> None:
        async def consume(_envelope: events.EventEnvelope) -> None:
            pass

        client = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        await client.start()
        client.start_display()
        fake_llm.enqueue(message.AssistantTextDelta(content="slow"), delay_s=60)
        operation = op.RunAgentOperation(session_id=client.session_id, input=UserInputPayload(text="interrupt me"))
        try:
            await client.submit(operation)
            for _ in range(100):
                if fake_llm.call_count:
                    break
                await asyncio.sleep(0.01)
            assert fake_llm.call_count == 1
            await client.wait_for_display_idle()
            assert client.session_info().has_user_messages
            assert not client.session_info().is_replay_snapshot
            await client.submit_and_wait(
                op.InterruptOperation(
                    session_id=client.session_id,
                    expected_operation_id=operation.id,
                    retract_unanswered_input=True,
                )
            )
            await asyncio.wait_for(client.wait_for(operation.id), 3)
            await client.wait_for_display_idle()
            assert client.consume_interrupt_prefill() == "interrupt me"
            assert not client.is_running()
            assert not client.session_info().has_user_messages
        finally:
            await client.close()

    asyncio.run(run())


def test_cleanup_failure_still_stops_runtime_and_releases_lease(
    fake_llm: FakeLLMClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        async def consume(_envelope: events.EventEnvelope) -> None:
            pass

        client = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        await client.start()
        client.start_display()
        components = client.components
        original_stop = components.config_watcher.stop

        def broken_stop() -> None:
            original_stop()
            raise RuntimeError("watcher cleanup failed")

        monkeypatch.setattr(components.config_watcher, "stop", broken_stop)
        with pytest.raises(ExceptionGroup, match="cleanup failed"):
            await client.close()
        assert components.runtime._stopped
        assert not components.runtime._session_leases
        assert components.display_task.done()
        assert components.idle_reclaim_task.done()

    asyncio.run(run())


def test_buffered_initial_statuses_keep_replay_boundary_after_live_turn(
    fake_llm: FakeLLMClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from klaude_code.protocol.models.session_status import SessionTurnResult

    monkeypatch.setattr("klaude_code.agent.runtime.agent_ops.generate_session_title", AsyncMock(return_value=None))

    async def run() -> None:
        saved = Session.create(work_dir=tmp_path)
        saved.runtime.last_turn = SessionTurnResult(id="old-turn", result="succeeded")
        saved.ensure_meta_exists()
        saved.persist_runtime()
        await saved.wait_for_flush()
        seen: list[events.EventEnvelope] = []
        snapshots: list[SessionInfoSnapshot] = []

        async def consume(envelope: events.EventEnvelope) -> None:
            seen.append(envelope)

        client = LocalRuntimeClient(
            saved.id, on_envelope=consume, on_session_info=snapshots.append, work_dir=tmp_path, vanilla=True
        )
        await client.start()
        boundary = client.session_info().replay_through_event_seq
        assert boundary > 0 and client.session_info().is_replay_snapshot
        assert snapshots[-1].is_replay_snapshot
        try:
            fake_llm.enqueue(message.AssistantMessage(parts=message.text_parts_from_str("new result")))
            await client.submit_and_wait(
                op.RunAgentOperation(session_id=client.session_id, input=UserInputPayload(text="new turn"))
            )
            await client.components.wait_for_display_idle()
            assert not client.session_info().is_replay_snapshot
            assert client.session_info().replay_through_event_seq == boundary
            assert snapshots[-1].has_user_messages and not snapshots[-1].is_replay_snapshot
            snapshot_count = len(snapshots)
            await client.emit_local_event(events.NoticeEvent(session_id=client.session_id, content="unchanged"))
            await client.components.wait_for_display_idle()
            assert len(snapshots) == snapshot_count
            client.start_display()
            await client.wait_for_display_idle()
            statuses = [item for item in seen if isinstance(item.event, events.SessionStatusEvent)]
            initial = [item for item in statuses if item.event_seq <= boundary]
            live = [item for item in statuses if item.event_seq > boundary]
            assert initial and live
            assert all(
                isinstance(item.event, events.SessionStatusEvent)
                and (item.event.status.last_turn is None or item.event.status.last_turn.id == "old-turn")
                for item in initial
            )
            assert any(
                isinstance(item.event, events.SessionStatusEvent)
                and item.event.status.last_turn
                and item.event.status.last_turn.id != "old-turn"
                for item in live
            )
        finally:
            await client.close()

    asyncio.run(run())


def test_switch_to_preloaded_rewind_session_emits_welcome_and_replay_once(
    fake_llm: FakeLLMClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from klaude_code.app.session_lease import SessionLease

    monkeypatch.setattr("klaude_code.agent.runtime.agent_ops.get_startup_update_summary", lambda: None)

    async def run() -> None:
        seen: list[events.Event] = []

        async def consume(envelope: events.EventEnvelope) -> None:
            seen.append(envelope.event)

        client = LocalRuntimeClient(None, on_envelope=consume, work_dir=tmp_path, vanilla=True)
        await client.start()
        client.start_display()
        try:
            original_id = client.session_id
            target = Session.create(work_dir=tmp_path)
            target.vanilla = True
            target.ensure_meta_exists()
            target.append_history(
                [
                    message.UserMessage(parts=message.text_parts_from_str("kept prompt")),
                    message.AssistantMessage(parts=message.text_parts_from_str("kept answer")),
                ]
            )
            await target.wait_for_flush()
            await client.components.runtime.submit_and_wait(
                op.InitAgentOperation(
                    session_id=target.id,
                    work_dir=tmp_path,
                    suppress_welcome=True,
                    defer_replay=True,
                )
            )
            actor = client.components.runtime.session_registry.get_session_actor(target.id)
            assert actor is not None
            preloaded = actor.get_agent()
            await client.wait_for_display_idle()
            seen.clear()
            await client.switch_session(target.id)
            await client.wait_for_display_idle()
            assert client.session_info().has_user_messages
            assert client.session_info().is_replay_snapshot
            assert client.command_agent() is preloaded
            assert (
                len(
                    [
                        event
                        for event in seen
                        if isinstance(event, events.WelcomeEvent) and event.session_id == target.id
                    ]
                )
                == 1
            )
            replay = [
                event
                for event in seen
                if isinstance(event, events.ReplayHistoryEvent) and event.session_id == target.id
            ]
            assert len(replay) == 1
            assert "kept answer" in str(replay[0]) and "kept prompt" in str(replay[0])
            assert client.components.runtime.current_session_id() == target.id
            assert not SessionLease.is_active(original_id) and SessionLease.is_active(target.id)
            assert fake_llm.call_count == 0
        finally:
            await client.close()

    asyncio.run(run())
