# pyright: reportUnusedFunction=false
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar, cast
from unittest.mock import AsyncMock, Mock

import pytest

from klaude_code.agent.agent import Agent
from klaude_code.agent.agent_profile import VanillaModelProfileProvider
from klaude_code.agent.runtime import config_ops as runtime_mod
from klaude_code.agent.runtime.llm import FallbackLLMClient, clone_llm_client
from klaude_code.config.config import Config, ModelEntry
from klaude_code.config.model_matcher import ModelMatchResult
from klaude_code.protocol import events, llm_param, op, user_interaction
from klaude_code.session.session import Session
from klaude_code.session.store_registry import get_store_for_path

T = TypeVar("T")


def arun[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _isolate_home(isolated_home: Path) -> Path:  # pyright: ignore[reportUnusedFunction]
    return isolated_home


class _FakeAgentOperationHandler:
    def __init__(self, session: Session) -> None:
        self._agent = SimpleNamespace(session=session)
        self._llm_clients = SimpleNamespace(
            main=SimpleNamespace(
                model_name="main-model",
                get_llm_config=lambda: llm_param.LLMConfigParameter(
                    protocol=llm_param.LLMClientProtocol.OPENAI,
                    model_id="main-model",
                ),
            ),
            fast=None,
            compact=None,
        )

    async def ensure_agent(self, session_id: str) -> Any:
        assert session_id == self._agent.session.id
        return self._agent

    async def run_background_operation(
        self,
        *,
        operation_id: str,
        session_id: str,
        runner: Callable[[], Awaitable[None]],
    ) -> None:
        del operation_id
        assert session_id == self._agent.session.id
        await runner()

    def get_session_llm_clients(self, session_id: str) -> Any:
        assert session_id == self._agent.session.id
        return self._llm_clients

    def cancel_auto_away_summary(self, session_id: str) -> None:
        assert session_id == self._agent.session.id


def _build_handler(
    *,
    session: Session,
    emitted: list[events.Event],
    interaction_response: user_interaction.UserInteractionResponse,
    runner: _FakeAgentOperationHandler | None = None,
) -> runtime_mod.ConfigHandler:
    async def _emit_event(event: events.Event) -> None:
        emitted.append(event)

    async def _request_user_interaction(
        _session_id: str,
        _request_id: str,
        _source: user_interaction.UserInteractionSource,
        _payload: user_interaction.UserInteractionRequestPayload,
    ) -> user_interaction.UserInteractionResponse:
        return interaction_response

    return runtime_mod.ConfigHandler(
        agent_operation_handler=cast(Any, runner or _FakeAgentOperationHandler(session)),
        model_switcher=cast(Any, object()),
        emit_event=_emit_event,
        request_user_interaction=_request_user_interaction,
        current_session_id=lambda: session.id,
        on_model_change=None,
    )


@pytest.mark.parametrize("save_as_default", [True, False])
def test_request_model_operation_single_match_dispatches_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, save_as_default: bool
) -> None:
    async def _test() -> None:
        session = Session(work_dir=tmp_path)
        session.model_config_name = "old-model"
        emitted: list[events.Event] = []
        runner = _FakeAgentOperationHandler(session)
        handler = _build_handler(
            session=session,
            emitted=emitted,
            interaction_response=user_interaction.UserInteractionResponse(status="cancelled", payload=None),
            runner=runner,
        )

        def _match_model(_preferred: str | None) -> ModelMatchResult:
            return ModelMatchResult(
                matched_model="new-model",
                filtered_models=[],
                filter_hint=None,
            )

        monkeypatch.setattr(runtime_mod, "match_model_from_config", _match_model)

        config = Config.model_validate(
            {
                "provider_list": [
                    {
                        "provider_name": "test",
                        "protocol": "openai",
                        "api_key": "test-key",
                        "model_list": [{"model_name": "new-model", "model_label": "New Model", "model_id": "api-id"}],
                    }
                ]
            }
        )
        captured: list[op.ChangeModelOperation] = []

        async def _capture_change(change_op: op.ChangeModelOperation) -> None:
            captured.append(change_op)
            agent = await runner.ensure_agent(session.id)
            agent.profile = SimpleNamespace(
                llm_client=FallbackLLMClient(config.iter_model_config_candidates(change_op.model_name))
            )

        monkeypatch.setattr(handler, "handle_change_model", _capture_change)

        await handler.handle_request_model(
            op.RequestModelOperation(session_id=session.id, save_as_default=save_as_default)
        )
        assert len(captured) == 1
        assert captured[0].model_name == "new-model"
        assert captured[0].save_as_default == save_as_default
        if save_as_default:
            assert len(emitted) == 1
            assert isinstance(emitted[0], events.NoticeEvent)
            assert emitted[0].content == "Saved default: New Model"
        else:
            assert emitted == []

    arun(_test())


def test_context_usage_reports_active_fallback_model(tmp_path: Path) -> None:
    async def _test() -> None:
        session = Session(work_dir=tmp_path, model_config_name="primary@test")
        config = Config.model_validate(
            {
                "provider_list": [
                    {
                        "provider_name": "test",
                        "protocol": "openai",
                        "api_key": "test-key",
                        "model_list": [
                            {"model_id": "primary", "model_label": "Primary Model"},
                            {
                                "model_name": "backup",
                                "model_id": "backup-upstream",
                                "model_label": "Backup Model",
                                "context_limit": 80_000,
                            },
                        ],
                    }
                ]
            }
        )
        client = FallbackLLMClient(config.iter_model_config_candidates(["primary@test", "backup@test"]))
        assert client.fallback_to_next() is not None

        runner = _FakeAgentOperationHandler(session)
        agent = await runner.ensure_agent(session.id)
        agent.profile = SimpleNamespace(llm_client=client, system_prompt="Test system prompt", tools=[])
        emitted: list[events.Event] = []
        handler = _build_handler(
            session=session,
            emitted=emitted,
            interaction_response=user_interaction.UserInteractionResponse(status="cancelled", payload=None),
            runner=runner,
        )

        await handler.handle_get_context_usage(op.GetContextUsageOperation(session_id=session.id))

        (event,) = emitted
        assert isinstance(event, events.ContextUsageEvent)
        assert event.usage.model_label == "Backup Model"
        assert event.usage.model_id == "backup-upstream"
        assert event.usage.context_limit == 80_000
        assert event.usage.used_tokens > 0

    arun(_test())


@pytest.mark.parametrize("target", ["main", "__compact__", "__fast__", "finder", "same-main"])
def test_model_picker_rejects_model_disabled_before_submission(target: str, isolated_home: Path) -> None:
    config_path = isolated_home / ".klaude" / "klaude-config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    model = {"model_name": "choice", "model_id": "upstream", "model_alias": ["alias"], "disabled": False}
    config = {
        "provider_list": [
            {
                "provider_name": "catalog-test",
                "protocol": "openai",
                "api_key": "test-only-key",
                "model_list": [model, {"model_name": "other"}],
            }
        ]
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")

    async def _test() -> None:
        session = Session(work_dir=isolated_home)
        if target == "same-main":
            session.model_config_name = "choice@catalog-test"
        runner = _FakeAgentOperationHandler(session)
        emitted: list[events.Event] = []
        payloads: list[user_interaction.OperationSelectRequestPayload] = []

        async def _emit(event: events.Event) -> None:
            emitted.append(event)

        async def _request(
            _session_id: str,
            _request_id: str,
            source: user_interaction.UserInteractionSource,
            payload: user_interaction.UserInteractionRequestPayload,
        ) -> user_interaction.UserInteractionResponse:
            assert isinstance(payload, user_interaction.OperationSelectRequestPayload)
            if source == "operation_sub_agent_model":
                selection = target
            else:
                payloads.append(payload)
                choice = next(option for option in payload.options if option.id == "choice@catalog-test")
                assert choice.model is not None
                assert choice.model.model_dump() == {
                    "selector": "choice@catalog-test",
                    "model_name": "choice",
                    "model_label": None,
                    "provider": "catalog-test",
                    "provider_label": None,
                    "model_id": "upstream",
                    "model_alias": ["alias"],
                    "params": [],
                    "supported_efforts": [],
                    "default_effort": None,
                    "supported_speeds": [],
                }
                if target not in {"main", "same-main"}:
                    assert payload.options[0].id == "__default__"
                    assert payload.options[0].model is None
                model["disabled"] = True
                config_path.write_text(json.dumps(config), encoding="utf-8")
                selection = choice.id
            return user_interaction.UserInteractionResponse(
                status="submitted",
                payload=user_interaction.OperationSelectResponsePayload(selected_option_id=selection),
            )

        handler = runtime_mod.ConfigHandler(
            agent_operation_handler=cast(Any, runner),
            model_switcher=runtime_mod.ModelSwitcher(cast(Any, object())),
            emit_event=_emit,
            request_user_interaction=_request,
            current_session_id=lambda: session.id,
            on_model_change=None,
        )
        with pytest.raises(ValueError, match="disabled"):
            if target in {"main", "same-main"}:
                await handler.handle_request_model(op.RequestModelOperation(session_id=session.id))
            else:
                await handler.handle_request_sub_agent_model(op.RequestSubAgentModelOperation(session_id=session.id))
        assert len(payloads) == 1
        assert runner.get_session_llm_clients(session.id).fast is None
        assert runner.get_session_llm_clients(session.id).compact is None
        assert emitted == []
        assert json.loads(config_path.read_text(encoding="utf-8")) == config

    arun(_test())


def test_request_model_operation_cancelled_emits_no_change(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _test() -> None:
        session = Session(work_dir=tmp_path)
        emitted: list[events.Event] = []
        handler = _build_handler(
            session=session,
            emitted=emitted,
            interaction_response=user_interaction.UserInteractionResponse(status="cancelled", payload=None),
        )

        model_entry = ModelEntry(
            provider="openai",
            model_id="gpt-5.2",
            model_name="gpt-5.2",
        )

        def _match_model(_preferred: str | None) -> ModelMatchResult:
            return ModelMatchResult(
                matched_model=None,
                filtered_models=cast(Any, [model_entry]),
                filter_hint=None,
            )

        monkeypatch.setattr(runtime_mod, "match_model_from_config", _match_model)

        await handler.handle_request_model(op.RequestModelOperation(session_id=session.id))
        assert len(emitted) == 1
        assert isinstance(emitted[0], events.NoticeEvent)
        assert emitted[0].content == "(no change)"

    arun(_test())


def test_request_model_operation_no_match_emits_notice(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _test() -> None:
        session = Session(work_dir=tmp_path)
        emitted: list[events.Event] = []
        handler = _build_handler(
            session=session,
            emitted=emitted,
            interaction_response=user_interaction.UserInteractionResponse(status="cancelled", payload=None),
        )

        def _match_model(_preferred: str | None) -> ModelMatchResult:
            return ModelMatchResult(
                matched_model=None,
                filtered_models=[],
                filter_hint="does-not-exist",
            )

        monkeypatch.setattr(runtime_mod, "match_model_from_config", _match_model)

        await handler.handle_request_model(op.RequestModelOperation(session_id=session.id))
        assert len(emitted) == 1
        assert isinstance(emitted[0], events.NoticeEvent)
        assert emitted[0].content == "(no match)"
        assert emitted[0].is_error is False

    arun(_test())


def test_request_model_operation_uses_initial_search_text_for_picker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _test() -> None:
        session = Session(work_dir=tmp_path)
        emitted: list[events.Event] = []
        runner = _FakeAgentOperationHandler(session)
        request_payloads: list[user_interaction.UserInteractionRequestPayload] = []
        match_calls: list[str | None] = []

        model_entries = [
            ModelEntry(
                provider="openai",
                model_id="gpt-5.4",
                model_name="gpt-5.4",
            ),
            ModelEntry(
                provider="anthropic",
                model_id="claude-sonnet-4-6",
                model_name="sonnet",
            ),
        ]

        async def _emit_event(event: events.Event) -> None:
            emitted.append(event)

        async def _request_user_interaction(
            _session_id: str,
            _request_id: str,
            _source: user_interaction.UserInteractionSource,
            payload: user_interaction.UserInteractionRequestPayload,
        ) -> user_interaction.UserInteractionResponse:
            request_payloads.append(payload)
            return user_interaction.UserInteractionResponse(status="cancelled", payload=None)

        def _match_model(preferred: str | None) -> ModelMatchResult:
            match_calls.append(preferred)
            return ModelMatchResult(
                matched_model=None,
                filtered_models=cast(Any, model_entries),
                filter_hint=None,
            )

        monkeypatch.setattr(runtime_mod, "match_model_from_config", _match_model)

        handler = runtime_mod.ConfigHandler(
            agent_operation_handler=cast(Any, runner),
            model_switcher=cast(Any, object()),
            emit_event=_emit_event,
            request_user_interaction=_request_user_interaction,
            current_session_id=lambda: session.id,
            on_model_change=None,
        )

        await handler.handle_request_model(
            op.RequestModelOperation(session_id=session.id, initial_search_text=" sonnet ")
        )

        assert match_calls == [None]
        assert len(request_payloads) == 1
        payload = cast(user_interaction.OperationSelectRequestPayload, request_payloads[0])
        assert payload.initial_search_text == "sonnet"
        assert len(payload.options) == 2
        assert [option.model for option in payload.options] == [
            runtime_mod.build_model_catalog_entry(entry) for entry in model_entries
        ]

        assert len(emitted) == 1
        assert isinstance(emitted[0], events.NoticeEvent)
        assert emitted[0].content == "(no change)"

    arun(_test())


def test_request_model_operation_same_runtime_model_still_saves_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def _test() -> None:
        session = Session(work_dir=tmp_path)
        session.model_config_name = "gpt@openai"
        emitted: list[events.Event] = []
        handler = _build_handler(
            session=session,
            emitted=emitted,
            interaction_response=user_interaction.UserInteractionResponse(status="cancelled", payload=None),
        )

        def _match_model(_preferred: str | None) -> ModelMatchResult:
            return ModelMatchResult(
                matched_model="gpt@openai",
                filtered_models=[],
                filter_hint=None,
            )

        config = Config.model_validate(
            {
                "main_model": "opus@anthropic",
                "provider_list": [
                    {
                        "provider_name": "openai",
                        "provider_label": "OpenAI",
                        "protocol": "openai",
                        "api_key": "test-key",
                        "model_list": [{"model_id": "gpt", "model_label": "GPT"}],
                    }
                ],
            }
        )
        monkeypatch.setattr(runtime_mod, "match_model_from_config", _match_model)
        monkeypatch.setattr(runtime_mod, "load_config", lambda: config)

        async def _unexpected_change(_change_op: op.ChangeModelOperation) -> None:
            raise AssertionError("should not reapply the current model when only saving default")

        monkeypatch.setattr(handler, "handle_change_model", _unexpected_change)

        await handler.handle_request_model(op.RequestModelOperation(session_id=session.id))

        assert config.main_model == ["gpt@openai", "opus@anthropic"]
        assert len(emitted) == 1
        assert isinstance(emitted[0], events.NoticeEvent)
        assert emitted[0].content == "Main model: GPT (OpenAI) > opus@anthropic (saved in ~/.klaude/klaude-config.yaml)"

    arun(_test())


@pytest.mark.parametrize("save_as_default", [True, False])
def test_request_model_persists_effort_edits_when_selecting_current_model(
    save_as_default: bool, isolated_home: Path
) -> None:
    from klaude_code.config.loader import load_user_config_from_disk

    config_path = isolated_home / ".klaude" / "klaude-config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    primary = "primary@effort-test"
    other = "other@effort-test"
    config = {
        "main_model": other,
        "model_efforts": {primary: "medium", "untouched@effort-test": "high"},
        "provider_list": [
            {
                "provider_name": "effort-test",
                "protocol": "openai",
                "api_key": "test-only-key",
                "model_list": [
                    {"model_id": model, "effort": "medium", "supported_efforts": ["medium", "high"]}
                    for model in ("primary", "other", "untouched")
                ],
            }
        ],
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")

    async def _test() -> None:
        session = Session(work_dir=isolated_home, model_config_name=primary, model_effort="medium")
        emitted: list[events.Event] = []

        async def _emit(event: events.Event) -> None:
            emitted.append(event)

        async def _request(
            _session_id: str,
            _request_id: str,
            _source: user_interaction.UserInteractionSource,
            payload: user_interaction.UserInteractionRequestPayload,
        ) -> user_interaction.UserInteractionResponse:
            assert isinstance(payload, user_interaction.OperationSelectRequestPayload)
            assert payload.initial_value == primary
            assert payload.initial_effort == "medium"
            assert payload.initial_search_text == other
            assert payload.query_effort == "high"
            assert payload.model_efforts == config["model_efforts"]
            return user_interaction.UserInteractionResponse(
                status="submitted",
                payload=user_interaction.OperationSelectResponsePayload(
                    selected_option_id=primary,
                    save_as_default=save_as_default,
                    model_efforts={primary: "medium", other: "high"},
                ),
            )

        handler = runtime_mod.ConfigHandler(
            agent_operation_handler=cast(Any, _FakeAgentOperationHandler(session)),
            model_switcher=cast(Any, object()),
            emit_event=_emit,
            request_user_interaction=_request,
            current_session_id=lambda: session.id,
            on_model_change=None,
        )
        await handler.handle_request_model(
            op.RequestModelOperation(session_id=session.id, initial_search_text="other:high@effort-test")
        )
        if save_as_default:
            (notice,) = emitted
            assert isinstance(notice, events.NoticeEvent)
            assert "saved" in notice.content
        else:
            assert emitted == []
        user_config = load_user_config_from_disk()
        assert user_config is not None
        assert user_config.main_model == ([primary, other] if save_as_default else other)
        assert user_config.model_efforts == {primary: "medium", other: "high", "untouched@effort-test": "high"}
        runtime_mod.load_config.cache_clear()
        reloaded_config = runtime_mod.load_config()
        assert reloaded_config.model_efforts == user_config.model_efforts
        assert reloaded_config.get_model_config(other).effective_effort == "medium"

    arun(_test())


def test_save_model_preferences_retries_after_write_failure(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path
) -> None:
    from klaude_code.config.loader import load_user_config_from_disk

    primary = "primary@effort-test"
    backup = "backup@effort-test"
    config_path = isolated_home / ".klaude" / "klaude-config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"main_model": primary, "model_efforts": {primary: "medium"}}), encoding="utf-8")
    config = runtime_mod.load_config()

    def deny_replace(_path: Path, target: Path) -> Path:
        assert target == config_path
        raise PermissionError("config directory is not writable")

    async def _test() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "replace", deny_replace)
            with pytest.raises(PermissionError, match="config directory is not writable"):
                await runtime_mod._save_model_preferences_if_needed(
                    config, default_model=backup, model_efforts={primary: "high", backup: "low"}
                )

        assert config.main_model == primary
        assert config.model_efforts == {primary: "medium"}
        assert await runtime_mod._save_model_preferences_if_needed(
            config, default_model=backup, model_efforts={primary: "high", backup: "low"}
        )
        saved = load_user_config_from_disk()
        assert saved is not None
        assert saved.main_model == [backup, primary]
        assert saved.model_efforts == {primary: "high", backup: "low"}

    arun(_test())


def test_change_model_keeps_session_when_config_save_fails(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path, tmp_path: Path
) -> None:
    primary = "primary@save-test"
    backup = "backup@save-test"
    config_path = isolated_home / ".klaude" / "klaude-config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    original_config = json.dumps(
        {
            "main_model": primary,
            "model_efforts": {primary: "medium"},
            "provider_list": [
                {
                    "provider_name": "save-test",
                    "protocol": "openai",
                    "api_key": "test-only-key",
                    "model_list": [{"model_id": "primary"}, {"model_id": "backup"}],
                }
            ],
        }
    )
    config_path.write_text(original_config, encoding="utf-8")
    config = runtime_mod.load_config()

    session = Session(
        work_dir=tmp_path,
        model_config_name=primary,
        model_from_role=True,
        model_effort="medium",
        model_thinking=llm_param.Thinking(type="enabled", reasoning_effort="medium"),
    )
    provider = VanillaModelProfileProvider()
    client = FallbackLLMClient(config.iter_model_config_candidates(primary))
    profile = provider.build_profile(client, work_dir=tmp_path, allow_user_interaction=True)
    agent = Agent(session=session, profile=profile)
    session.persist_model_state()
    original_session = session.model_dump()
    store = get_store_for_path(tmp_path)
    original_meta = store.load_meta(session.id)
    assert original_meta is not None

    runner = Mock(spec=runtime_mod.AgentOperationHandler)
    runner.ensure_agent.return_value = agent
    handler = runtime_mod.ConfigHandler(
        agent_operation_handler=runner,
        model_switcher=runtime_mod.ModelSwitcher(provider),
        emit_event=AsyncMock(),
        request_user_interaction=AsyncMock(),
        current_session_id=lambda: session.id,
        on_model_change=None,
    )

    replace = Path.replace

    def deny_config_replace(path: Path, target: Path) -> Path:
        if target == config_path:
            raise PermissionError("config directory is not writable")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", deny_config_replace)
    with pytest.raises(PermissionError, match="config directory is not writable"):
        arun(
            handler.handle_change_model(
                op.ChangeModelOperation(
                    session_id=session.id, model_name=backup, save_as_default=True, model_efforts={backup: "high"}
                )
            )
        )

    assert config.main_model == primary
    assert config.model_efforts == {primary: "medium"}
    assert config_path.read_text(encoding="utf-8") == original_config
    assert agent.profile is profile
    assert session.model_dump() == original_session
    assert store.load_meta(session.id) == original_meta
    runner.set_session_main_client.assert_not_called()


@pytest.mark.parametrize("selector", [None, "primary:fast@speed-test"])
def test_request_model_prefills_standard_speed_from_active_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selector: str | None
) -> None:
    primary = "primary:fast@speed-test"
    config = Config.model_validate(
        {
            "main_model": [primary, "backup:high@speed-test"],
            "provider_list": [
                {
                    "provider_name": "speed-test",
                    "api_key": "test-only-key",
                    "protocol": "openai",
                    "model_list": [
                        {
                            "model_name": model,
                            "model_id": f"upstream-{model}",
                            "effort": "medium",
                            "supported_efforts": ["medium", "high"],
                            "speeds": {"fast": {"fast_mode": True}},
                        }
                        for model in ("primary", "backup")
                    ],
                }
            ],
        }
    )
    candidates = config.iter_model_config_candidates(config.main_model)
    client = clone_llm_client(FallbackLLMClient(candidates))
    assert isinstance(client, FallbackLLMClient)
    assert client.get_llm_config().effective_speed == "fast"
    assert client.fallback_to_next() is not None
    assert client.active_candidate.default_effort == "medium"
    assert client.active_candidate.llm_config is not candidates[1].llm_config
    monkeypatch.setattr(runtime_mod, "load_config", lambda: config)
    monkeypatch.setattr(
        runtime_mod,
        "match_model_from_config",
        lambda _: ModelMatchResult(matched_model=None, filtered_models=config.iter_model_entries(), filter_hint=None),
    )

    async def _test() -> None:
        session = Session(work_dir=tmp_path, model_config_name=selector, model_effort="medium")
        runner = _FakeAgentOperationHandler(session)
        runner.get_session_llm_clients(session.id).main = client
        emitted: list[events.Event] = []

        async def _emit(event: events.Event) -> None:
            emitted.append(event)

        async def _request(
            _session_id: str,
            _request_id: str,
            _source: user_interaction.UserInteractionSource,
            payload: user_interaction.UserInteractionRequestPayload,
        ) -> user_interaction.UserInteractionResponse:
            assert isinstance(payload, user_interaction.OperationSelectRequestPayload)
            assert payload.initial_value == "backup@speed-test"
            assert payload.initial_effort == "high"
            assert payload.initial_speed is None
            return user_interaction.UserInteractionResponse(status="cancelled", payload=None)

        handler = runtime_mod.ConfigHandler(
            agent_operation_handler=cast(Any, runner),
            model_switcher=runtime_mod.ModelSwitcher(cast(Any, object())),
            emit_event=_emit,
            request_user_interaction=_request,
            current_session_id=lambda: session.id,
            on_model_change=None,
        )
        await handler.handle_request_model(op.RequestModelOperation(session_id=session.id))
        (notice,) = emitted
        assert isinstance(notice, events.NoticeEvent)
        assert notice.content == "(no change)"

    arun(_test())


def test_request_sub_agent_model_operation_selects_fast_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _test() -> None:
        session = Session(work_dir=tmp_path)
        emitted: list[events.Event] = []
        runner = _FakeAgentOperationHandler(session)
        request_payloads: list[user_interaction.UserInteractionRequestPayload] = []
        selected_option_ids = iter(["__fast__", "fast-model@openai"])

        config = Config.model_validate(
            {
                "provider_list": [
                    {
                        "provider_name": "openai",
                        "provider_label": "OpenAI",
                        "protocol": "openai",
                        "api_key": "test-key",
                        "model_list": [
                            {"model_id": "fast-model-id", "model_name": "fast-model", "model_label": "Fast Model"}
                        ],
                    }
                ],
            }
        )

        async def _emit_event(event: events.Event) -> None:
            emitted.append(event)

        async def _request_user_interaction(
            _session_id: str,
            _request_id: str,
            _source: user_interaction.UserInteractionSource,
            payload: user_interaction.UserInteractionRequestPayload,
        ) -> user_interaction.UserInteractionResponse:
            request_payloads.append(payload)
            return user_interaction.UserInteractionResponse(
                status="submitted",
                payload=user_interaction.OperationSelectResponsePayload(
                    selected_option_id=next(selected_option_ids),
                ),
            )

        monkeypatch.setattr(runtime_mod, "load_config", lambda: config)
        monkeypatch.setattr(
            runtime_mod, "create_llm_client", lambda llm_config: SimpleNamespace(model_name=llm_config.model_id)
        )

        handler = runtime_mod.ConfigHandler(
            agent_operation_handler=cast(Any, runner),
            model_switcher=cast(Any, object()),
            emit_event=_emit_event,
            request_user_interaction=_request_user_interaction,
            current_session_id=lambda: session.id,
            on_model_change=None,
        )

        await handler.handle_request_sub_agent_model(
            op.RequestSubAgentModelOperation(session_id=session.id, save_as_default=True)
        )

        assert len(request_payloads) == 2
        top_level_payload = cast(user_interaction.OperationSelectRequestPayload, request_payloads[0])
        top_level_ids = [item.id for item in top_level_payload.options]
        assert "__fast__" in top_level_ids

        fast_payload = cast(user_interaction.OperationSelectRequestPayload, request_payloads[1])
        assert fast_payload.header == "Fast"
        assert fast_payload.options[0].id == "__default__"
        assert fast_payload.options[0].description == "inherit from main agent: main-model"
        assert fast_payload.options[0].model is None
        assert fast_payload.options[1].model == runtime_mod.build_model_catalog_entry(
            config.iter_model_entries(only_available=True, include_disabled=False)[0]
        )
        assert all(option.model is None for option in top_level_payload.options)

        assert runner.get_session_llm_clients(session.id).fast is not None
        assert runner.get_session_llm_clients(session.id).fast.model_name == "fast-model-id"
        assert config.fast_model == "fast-model@openai"

        assert len(emitted) == 1
        assert isinstance(emitted[0], events.NoticeEvent)
        assert emitted[0].content == "Fast model: Fast Model (OpenAI) (saved in ~/.klaude/klaude-config.yaml)"

    arun(_test())


@pytest.mark.parametrize("target", ["__compact__", "__fast__", "general-purpose", "code-reviewer"])
def test_sub_agent_model_picker_displays_labels_in_summaries_and_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, target: str
) -> None:
    model = {
        "model_name": "shared",
        "model_label": "Shared Model",
        "model_alias": ["alias"],
        "model_id": "upstream-id",
        "supported_efforts": ["medium", "high"],
        "speeds": {"fast": {"fast_mode": True}},
    }
    chain = ["alias:max:fast", "shared@second", "plain@second", "missing@second"]
    config = Config.model_validate(
        {
            "main_model": ["shared@first", "shared:high:fast@second"],
            "compact_model": chain,
            "fast_model": chain,
            "sub_agent_models": {"code-reviewer": chain, "finder": "missing@second"},
            "provider_list": [
                {
                    "provider_name": "first",
                    "provider_label": "First Cloud",
                    "protocol": "openai",
                    "api_key": "test-key",
                    "model_list": [model],
                },
                {
                    "provider_name": "second",
                    "provider_label": "Second Cloud",
                    "protocol": "openai",
                    "api_key": "test-key",
                    "model_list": [model, {"model_name": "plain"}],
                },
            ],
        }
    )
    monkeypatch.setattr(runtime_mod, "load_config", lambda: config)
    session = Session(work_dir=tmp_path)
    runner = _FakeAgentOperationHandler(session)
    main = FallbackLLMClient(config.iter_model_config_candidates(config.main_model))
    assert main.fallback_to_next() is not None
    runner.get_session_llm_clients(session.id).main = main
    payloads: list[user_interaction.OperationSelectRequestPayload] = []

    async def _emit(_event: events.Event) -> None:
        pass

    async def _request(
        _session_id: str,
        _request_id: str,
        source: user_interaction.UserInteractionSource,
        payload: user_interaction.UserInteractionRequestPayload,
    ) -> user_interaction.UserInteractionResponse:
        assert isinstance(payload, user_interaction.OperationSelectRequestPayload)
        payloads.append(payload)
        if source == "operation_sub_agent_model":
            return user_interaction.UserInteractionResponse(
                status="submitted",
                payload=user_interaction.OperationSelectResponsePayload(selected_option_id=target),
            )
        return user_interaction.UserInteractionResponse(status="cancelled", payload=None)

    handler = runtime_mod.ConfigHandler(
        agent_operation_handler=cast(Any, runner),
        model_switcher=cast(Any, object()),
        emit_event=_emit,
        request_user_interaction=_request,
        current_session_id=lambda: session.id,
        on_model_change=None,
    )
    arun(handler.handle_request_sub_agent_model(op.RequestSubAgentModelOperation(session_id=session.id)))

    display_chain = "Shared Model:max:fast > Shared Model (Second Cloud) > plain@second > missing@second"
    active_display = "Shared Model:high:fast (Second Cloud)"
    summaries = {option.id: option.description for option in payloads[0].options}
    assert summaries["__compact__"] == summaries["__fast__"] == summaries["code-reviewer"] == display_chain
    assert summaries["general-purpose"] == f"(use default behavior: {active_display})"
    assert summaries["finder"] == f"missing@second (unavailable; inherits {active_display})"

    default = payloads[1].options[0]
    assert default.id == "__default__"
    assert (
        default.description
        == {
            "__compact__": f"inherit from main agent: {active_display}",
            "__fast__": f"inherit from main agent: {active_display}",
            "general-purpose": f"-> use default behavior: {active_display}",
            "code-reviewer": f"-> use default behavior: {display_chain}",
        }[target]
    )
    assert [option.id for option in payloads[1].options[1:]] == ["shared@first", "shared@second", "plain@second"]


def test_request_sub_agent_model_operation_selects_compact_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The picker's compact branch must persist the choice, like the fast branch."""

    async def _test() -> None:
        session = Session(work_dir=tmp_path)
        emitted: list[events.Event] = []
        runner = _FakeAgentOperationHandler(session)
        selected_option_ids = iter(["__compact__", "compact-model@openai"])

        class _FakeConfig:
            def __init__(self) -> None:
                self.main_model = "main-model"
                self.fast_model: str | list[str] | None = None
                self.compact_model: str | list[str] | None = None
                self.sub_agent_models: dict[str, str] = {}
                self.saved = False

            def iter_model_entries(self, *, only_available: bool, include_disabled: bool) -> list[Any]:
                assert only_available is True
                assert include_disabled is False
                return [
                    ModelEntry(
                        provider="openai",
                        model_id="compact-model-id",
                        model_name="compact-model",
                    )
                ]

            def iter_model_config_candidates_with_preference_fallback(
                self, model_selector: str, fallback_preference: Any
            ) -> list[Any]:
                assert model_selector == "compact-model@openai"
                return [SimpleNamespace(selector=model_selector, model_label="Compact Model")]

            async def save(self) -> None:
                self.saved = True

        fake_config = _FakeConfig()

        async def _emit_event(event: events.Event) -> None:
            emitted.append(event)

        async def _request_user_interaction(
            _session_id: str,
            _request_id: str,
            _source: user_interaction.UserInteractionSource,
            _payload: user_interaction.UserInteractionRequestPayload,
        ) -> user_interaction.UserInteractionResponse:
            return user_interaction.UserInteractionResponse(
                status="submitted",
                payload=user_interaction.OperationSelectResponsePayload(
                    selected_option_id=next(selected_option_ids),
                ),
            )

        monkeypatch.setattr(runtime_mod, "load_config", lambda: cast(Any, fake_config))
        monkeypatch.setattr(
            runtime_mod,
            "create_llm_client_for_candidates",
            lambda _candidates: SimpleNamespace(model_name="compact-model-id"),
        )

        handler = runtime_mod.ConfigHandler(
            agent_operation_handler=cast(Any, runner),
            model_switcher=cast(Any, object()),
            emit_event=_emit_event,
            request_user_interaction=_request_user_interaction,
            current_session_id=lambda: session.id,
            on_model_change=None,
        )

        await handler.handle_request_sub_agent_model(
            op.RequestSubAgentModelOperation(session_id=session.id, save_as_default=True)
        )

        assert runner.get_session_llm_clients(session.id).compact is not None
        assert fake_config.compact_model == "compact-model@openai"
        assert fake_config.saved is True

        assert len(emitted) == 1
        assert isinstance(emitted[0], events.CompactModelChangedEvent)
        assert emitted[0].saved_as_default is True
        assert emitted[0].model_display == "Compact Model (saved in ~/.klaude/klaude-config.yaml)"

    asyncio.run(_test())


@pytest.mark.parametrize("initial_sub_agent_models", [{"finder": "old-model"}, {}], ids=["set", "unset"])
def test_change_sub_agent_model_always_persists_to_config(
    initial_sub_agent_models: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def _test() -> None:
        session = Session(work_dir=tmp_path)
        emitted: list[events.Event] = []
        runner = _FakeAgentOperationHandler(session)

        class _FakeConfig:
            def __init__(self) -> None:
                self.sub_agent_models = dict(initial_sub_agent_models)
                self.saved = False

            def iter_model_config_candidates(self, model_name: str) -> list[Any]:
                assert model_name == "new-model@openai"
                return [SimpleNamespace(model_name="new-model", model_label="New Model", selector="new-model@openai")]

            async def save(self) -> None:
                self.saved = True

        fake_config = _FakeConfig()

        async def _emit_event(event: events.Event) -> None:
            emitted.append(event)

        async def _unexpected_request(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("changing a sub-agent model must not ask the user anything")

        monkeypatch.setattr(runtime_mod, "load_config", lambda: cast(Any, fake_config))

        handler = runtime_mod.ConfigHandler(
            agent_operation_handler=cast(Any, runner),
            model_switcher=cast(Any, object()),
            emit_event=_emit_event,
            request_user_interaction=_unexpected_request,
            current_session_id=lambda: session.id,
            on_model_change=None,
        )

        await handler.handle_change_sub_agent_model(
            op.ChangeSubAgentModelOperation(
                session_id=session.id,
                sub_agent_type="finder",
                model_name="new-model@openai",
            )
        )

        assert fake_config.sub_agent_models["finder"] == "new-model@openai"
        assert fake_config.saved is True
        assert len(emitted) == 1
        assert isinstance(emitted[0], events.SubAgentModelChangedEvent)
        assert emitted[0].model_display == "New Model (saved in ~/.klaude/klaude-config.yaml)"
        assert emitted[0].saved_as_default is True

    arun(_test())


def test_change_sub_agent_model_clears_config_on_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _test() -> None:
        session = Session(work_dir=tmp_path)
        emitted: list[events.Event] = []
        runner = _FakeAgentOperationHandler(session)

        class _FakeConfig:
            def __init__(self) -> None:
                self.sub_agent_models = {"finder": "old-model"}
                self.saved = False

            async def save(self) -> None:
                self.saved = True

        fake_config = _FakeConfig()

        async def _emit_event(event: events.Event) -> None:
            emitted.append(event)

        monkeypatch.setattr(runtime_mod, "load_config", lambda: cast(Any, fake_config))

        handler = runtime_mod.ConfigHandler(
            agent_operation_handler=cast(Any, runner),
            model_switcher=cast(Any, object()),
            emit_event=_emit_event,
            request_user_interaction=cast(Any, object()),
            current_session_id=lambda: session.id,
            on_model_change=None,
        )

        await handler.handle_change_sub_agent_model(
            op.ChangeSubAgentModelOperation(
                session_id=session.id,
                sub_agent_type="finder",
                model_name=None,
            )
        )

        assert fake_config.sub_agent_models == {}
        assert fake_config.saved is True
        assert len(emitted) == 1
        assert isinstance(emitted[0], events.SubAgentModelChangedEvent)
        assert emitted[0].model_display == "(inherit from main agent) (saved in ~/.klaude/klaude-config.yaml)"

    arun(_test())
