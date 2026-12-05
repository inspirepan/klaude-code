"""Model switching and configuration change operations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import uuid4

from klaude_code.agent.agent import Agent
from klaude_code.agent.agent_profile import ModelProfileProvider
from klaude_code.agent.context_usage import analyze_context_usage
from klaude_code.agent.runtime.agent_ops import AgentOperationHandler
from klaude_code.agent.runtime.llm import FallbackLLMClient, create_llm_client_for_candidates
from klaude_code.agent.session_stats import build_session_stats_ui_extra
from klaude_code.config import load_config, prioritize_model_preference
from klaude_code.config.config import Config, ModelEntry
from klaude_code.config.model_catalog import build_model_catalog_entry
from klaude_code.config.model_matcher import match_model_from_config
from klaude_code.config.sub_agent_model import SubAgentModelResolver
from klaude_code.llm.registry import create_llm_client
from klaude_code.protocol import events, op, user_interaction
from klaude_code.protocol.llm_param import EffortLevel, LLMConfigParameter, Thinking, apply_effort_to_config
from klaude_code.protocol.sub_agent import get_sub_agent_profile


def _model_option(entry: ModelEntry) -> user_interaction.OperationSelectOption:
    return user_interaction.OperationSelectOption(
        id=entry.selector,
        label=entry.selector,
        description=f"{entry.provider} / {entry.model_id or entry.model_name}",
        model=build_model_catalog_entry(entry),
    )


async def _save_model_preferences_if_needed(
    config: Config, *, default_model: str | None, model_efforts: dict[str, EffortLevel] | None
) -> bool:
    previous_preference = config.main_model
    previous_efforts = config.model_efforts
    updated_preference = previous_preference
    if default_model is not None:
        updated_preference = prioritize_model_preference(previous_preference, default_model)
    efforts_changed = model_efforts and any(previous_efforts.get(k) != v for k, v in model_efforts.items())
    if previous_preference == updated_preference and not efforts_changed:
        return False

    config.main_model = updated_preference
    if model_efforts:
        config.model_efforts = previous_efforts | model_efforts
    try:
        await config.save()
    except Exception:
        config.main_model = previous_preference
        config.model_efforts = previous_efforts
        raise
    return True


class ModelSwitcher:
    """Apply model changes to an agent session."""

    def __init__(self, model_profile_provider: ModelProfileProvider) -> None:
        self._model_profile_provider = model_profile_provider

    async def change_model(
        self,
        agent: Agent,
        *,
        model_name: str,
        save_as_default: bool,
        model_efforts: dict[str, EffortLevel] | None = None,
    ) -> tuple[LLMConfigParameter, str]:
        config = load_config()
        candidates = config.iter_model_config_candidates_with_preference_fallback(model_name, config.main_model)
        if not candidates:
            _ = config.get_model_config(model_name)
            raise ValueError(f"Unknown model: {model_name}")
        llm_client = create_llm_client_for_candidates(candidates)
        llm_config = llm_client.get_llm_config()
        profile = self._model_profile_provider.build_profile(
            llm_client,
            work_dir=agent.session.work_dir,
            allow_user_interaction=not agent.session.unattended,
        )
        if save_as_default or model_efforts:
            await _save_model_preferences_if_needed(
                config, default_model=model_name if save_as_default else None, model_efforts=model_efforts
            )

        agent.set_model_profile(profile)
        agent.session.model_config_name = model_name
        agent.session.model_from_role = False
        agent.session.model_effort = llm_config.effective_effort
        agent.session.model_thinking = llm_config.thinking
        if hasattr(agent.session, "persist_model_state"):
            agent.session.persist_model_state()

        return llm_config, model_name

    def change_thinking(self, agent: Agent, *, thinking: Thinking) -> Thinking | None:
        """Apply thinking configuration to the agent's active LLM config and persisted session."""

        config = agent.profile.llm_client.get_llm_config()
        previous = config.thinking
        config.thinking = thinking
        agent.session.model_thinking = thinking
        agent.session.model_effort = config.effective_effort
        if hasattr(agent.session, "persist_model_state"):
            agent.session.persist_model_state()
        return previous

    def change_effort(
        self,
        agent: Agent,
        *,
        effort: EffortLevel,
    ) -> tuple[str | None, str | None, LLMConfigParameter]:
        """Apply logical effort level to the active LLM client and persisted session.

        Keeps ``session.model_config_name`` untouched so provider fallback chains remain
        intact and ``/new`` does not inherit a temporary session-only effort override.
        """
        llm_client = agent.profile.llm_client
        previous = llm_client.get_llm_config().effective_effort
        if isinstance(llm_client, FallbackLLMClient):
            new_cfg = llm_client.apply_effort(effort)
        else:
            new_cfg = apply_effort_to_config(llm_client.get_llm_config(), effort)
            llm_client.set_llm_config(new_cfg)
        agent.session.model_effort = new_cfg.effective_effort
        agent.session.model_thinking = new_cfg.thinking
        if hasattr(agent.session, "persist_model_state"):
            agent.session.persist_model_state()
        return previous, new_cfg.effective_effort, new_cfg


class ConfigHandler:
    def __init__(
        self,
        *,
        agent_operation_handler: AgentOperationHandler,
        model_switcher: ModelSwitcher,
        emit_event: Callable[[events.Event], Awaitable[None]],
        request_user_interaction: Callable[
            [str, str, user_interaction.UserInteractionSource, user_interaction.UserInteractionRequestPayload],
            Awaitable[user_interaction.UserInteractionResponse],
        ],
        current_session_id: Callable[[], str | None],
        on_model_change: Callable[[str], None] | None,
    ) -> None:
        self._agent_operation_handler = agent_operation_handler
        self._model_switcher = model_switcher
        self._emit_event = emit_event
        self._request_user_interaction = request_user_interaction
        self._current_session_id = current_session_id
        self._on_model_change = on_model_change

    @staticmethod
    def _format_thinking_for_display(thinking: Thinking | None) -> str:
        if thinking is None:
            return "not configured"
        if thinking.reasoning_effort:
            return f"reasoning_effort={thinking.reasoning_effort}"
        if thinking.type == "disabled":
            return "off"
        if thinking.type == "enabled":
            if thinking.budget_tokens is None:
                return "enabled"
            return f"enabled (budget_tokens={thinking.budget_tokens})"
        return "not set"

    async def handle_change_model(self, operation: op.ChangeModelOperation) -> None:
        self._agent_operation_handler.cancel_auto_away_summary(operation.session_id)
        agent = await self._agent_operation_handler.ensure_agent(operation.session_id)
        _, llm_client_name = await self._model_switcher.change_model(
            agent,
            model_name=operation.model_name,
            save_as_default=operation.save_as_default,
            model_efforts=operation.model_efforts,
        )
        self._agent_operation_handler.set_session_main_client(
            session_id=agent.session.id,
            client=agent.profile.llm_client,
            model_alias=llm_client_name,
        )

        if self._on_model_change is not None and self._current_session_id() == agent.session.id:
            self._on_model_change(llm_client_name)

    async def handle_change_thinking(self, operation: op.ChangeThinkingOperation) -> None:
        self._agent_operation_handler.cancel_auto_away_summary(operation.session_id)
        agent = await self._agent_operation_handler.ensure_agent(operation.session_id)

        previous = self._model_switcher.change_thinking(agent, thinking=operation.thinking)
        current = self._format_thinking_for_display(previous)
        new_status = self._format_thinking_for_display(operation.thinking)

        if operation.emit_switch_message:
            await self._emit_event(
                events.ThinkingChangedEvent(
                    session_id=agent.session.id,
                    previous=current,
                    current=new_status,
                )
            )

    async def handle_change_effort(self, operation: op.ChangeEffortOperation) -> None:
        self._agent_operation_handler.cancel_auto_away_summary(operation.session_id)
        agent = await self._agent_operation_handler.ensure_agent(operation.session_id)
        previous, current, _ = self._model_switcher.change_effort(agent, effort=operation.effort)

        if agent.session.model_config_name:
            self._agent_operation_handler.set_session_main_client(
                session_id=agent.session.id,
                client=agent.profile.llm_client,
                model_alias=agent.session.model_config_name,
            )

        if operation.emit_switch_message:
            await self._emit_event(
                events.ThinkingChangedEvent(
                    session_id=agent.session.id,
                    previous=previous or "not set",
                    current=current or "not set",
                )
            )

    async def handle_change_sub_agent_model(self, operation: op.ChangeSubAgentModelOperation) -> None:
        """Persist the sub-agent's model role to the config.

        There is no session-level override for sub-agents: the model each child
        session runs on is resolved from ``config.sub_agent_models`` at spawn
        time, so saving here takes effect for the next dispatch without a
        process restart.
        """
        self._agent_operation_handler.cancel_auto_away_summary(operation.session_id)
        agent = await self._agent_operation_handler.ensure_agent(operation.session_id)
        config = load_config()

        sub_agent_type = operation.sub_agent_type
        model_name = operation.model_name

        if model_name is None:
            display_model = "(inherit from main agent)"
        else:
            candidates = config.iter_model_config_candidates(model_name)
            if not candidates:
                _ = config.get_model_config(model_name)
                raise ValueError(f"Unknown model: {model_name}")
            display_model = candidates[0].model_label or candidates[0].model_name

        role_key = get_sub_agent_profile(sub_agent_type).name
        if model_name is None:
            config.sub_agent_models.pop(role_key, None)
        else:
            config.sub_agent_models[role_key] = model_name
        await config.save()

        await self._emit_event(
            events.SubAgentModelChangedEvent(
                session_id=agent.session.id,
                sub_agent_type=sub_agent_type,
                model_display=f"{display_model} (saved in ~/.klaude/klaude-config.yaml)",
                saved_as_default=True,
            )
        )

    async def handle_change_compact_model(self, operation: op.ChangeCompactModelOperation) -> None:
        self._agent_operation_handler.cancel_auto_away_summary(operation.session_id)
        agent = await self._agent_operation_handler.ensure_agent(operation.session_id)
        session_clients = self._agent_operation_handler.get_session_llm_clients(agent.session.id)
        config = load_config()

        model_name = operation.model_name
        if model_name is None:
            session_clients.compact = None
            agent.compact_llm_client = None
            display_model = "(inherit from main agent)"
        else:
            candidates = config.iter_model_config_candidates_with_preference_fallback(model_name, config.compact_model)
            if not candidates:
                _ = config.get_model_config(model_name)
                raise ValueError(f"Unknown model: {model_name}")
            new_client = create_llm_client_for_candidates(candidates)
            session_clients.compact = new_client
            agent.compact_llm_client = new_client
            display_model = new_client.model_name
            if operation.save_as_default and candidates[0].model_label:
                display_model = candidates[0].model_label

        if operation.save_as_default:
            config.compact_model = model_name
            await config.save()

        saved_note = " (saved in ~/.klaude/klaude-config.yaml)" if operation.save_as_default else ""
        await self._emit_event(
            events.CompactModelChangedEvent(
                session_id=agent.session.id,
                model_display=f"{display_model}{saved_note}",
                saved_as_default=operation.save_as_default,
            )
        )

    async def _ask_single_choice_response(
        self,
        *,
        session_id: str,
        source: user_interaction.UserInteractionSource,
        header: str,
        question: str,
        options: list[user_interaction.OperationSelectOption],
        input_placeholder: str | None = None,
        initial_search_text: str | None = None,
        initial_value: str | None = None,
        initial_effort: str | None = None,
        initial_speed: str | None = None,
        query_effort: str | None = None,
        model_efforts: dict[str, EffortLevel] | None = None,
        allow_save_default: bool = False,
    ) -> user_interaction.OperationSelectResponsePayload | None:
        payload = user_interaction.OperationSelectRequestPayload(
            header=header,
            question=question,
            options=options,
            input_placeholder=input_placeholder,
            initial_search_text=initial_search_text,
            initial_value=initial_value,
            initial_effort=initial_effort,
            initial_speed=initial_speed,
            query_effort=query_effort,
            model_efforts=model_efforts or {},
            allow_save_default=allow_save_default,
        )
        response = await self._request_user_interaction(session_id, uuid4().hex, source, payload)
        if response.status != "submitted" or response.payload is None:
            return None
        if not isinstance(response.payload, user_interaction.OperationSelectResponsePayload):
            return None
        return response.payload

    async def _ask_single_choice(
        self,
        *,
        session_id: str,
        source: user_interaction.UserInteractionSource,
        header: str,
        question: str,
        options: list[user_interaction.OperationSelectOption],
        input_placeholder: str | None = None,
        initial_search_text: str | None = None,
    ) -> str | None:
        response = await self._ask_single_choice_response(
            session_id=session_id,
            source=source,
            header=header,
            question=question,
            options=options,
            input_placeholder=input_placeholder,
            initial_search_text=initial_search_text,
        )
        return response.selected_option_id if response is not None else None

    async def handle_request_model(self, operation: op.RequestModelOperation) -> None:
        self._agent_operation_handler.cancel_auto_away_summary(operation.session_id)

        async def _runner() -> None:
            initial_search_text = operation.initial_search_text
            if initial_search_text is not None:
                initial_search_text = initial_search_text.strip() or None

            match = match_model_from_config(None)
            if match.error_message:
                await self._emit_event(
                    events.NoticeEvent(
                        session_id=operation.session_id,
                        content=match.error_message,
                        is_error=True,
                    )
                )
                return

            selected_model = match.matched_model
            save_as_default = operation.save_as_default
            model_efforts: dict[str, EffortLevel] | None = None
            if selected_model is None:
                if not match.filtered_models:
                    await self._emit_event(
                        events.NoticeEvent(
                            session_id=operation.session_id,
                            content="(no match)" if match.filter_hint else "No models available.",
                            is_error=match.filter_hint is None,
                        )
                    )
                    return

                agent_for_initial = await self._agent_operation_handler.ensure_agent(operation.session_id)
                config_for_initial = load_config()
                initial_value: str | None = None
                initial_effort: str | None = None
                initial_speed: str | None = None
                current_selector = agent_for_initial.session.model_config_name
                main_client = self._agent_operation_handler.get_session_llm_clients(operation.session_id).main
                if isinstance(main_client, FallbackLLMClient):
                    active = main_client.active_candidate
                    initial_value = f"{active.base_model_name or active.model_name}@{active.provider}"
                    active_config = main_client.get_llm_config()
                    initial_effort = active_config.effective_effort
                    initial_speed = active_config.effective_speed
                else:
                    if current_selector:
                        parsed = config_for_initial.parse_model_selector_modifiers(current_selector)
                        if parsed is not None:
                            initial_value, initial_effort, initial_speed = parsed
                    if agent_for_initial.session.model_effort is not None:
                        initial_effort = agent_for_initial.session.model_effort

                picker_search_text = initial_search_text
                query_effort: str | None = None
                if picker_search_text:
                    clean_query, query_effort, query_speed = config_for_initial.split_search_query_modifiers(
                        picker_search_text
                    )
                    picker_search_text = clean_query
                    if query_speed is not None:
                        initial_speed = query_speed

                options = [_model_option(entry) for entry in match.filtered_models]
                filter_suffix = f" (filtered by '{match.filter_hint}')" if match.filter_hint else ""
                choice = await self._ask_single_choice_response(
                    session_id=operation.session_id,
                    source="operation_model",
                    header="Model",
                    question=f"Switch Model ({len(options)}){filter_suffix}",
                    options=options,
                    initial_search_text=picker_search_text,
                    initial_value=initial_value,
                    initial_effort=initial_effort,
                    initial_speed=initial_speed,
                    query_effort=query_effort,
                    model_efforts=config_for_initial.model_efforts,
                    allow_save_default=True,
                )
                if choice is not None:
                    selected_model = choice.selected_option_id
                    model_efforts = choice.model_efforts
                    if choice.save_as_default is not None:
                        save_as_default = choice.save_as_default

            if selected_model is None:
                await self._emit_event(events.NoticeEvent(session_id=operation.session_id, content="(no change)"))
                return

            agent = await self._agent_operation_handler.ensure_agent(operation.session_id)
            same_as_current = selected_model == agent.session.model_config_name
            if same_as_current and agent.session.model_effort is not None:
                parsed_selected = load_config().parse_model_selector_modifiers(selected_model)
                if parsed_selected is not None and parsed_selected[1] != agent.session.model_effort:
                    same_as_current = False
            if same_as_current:
                if save_as_default or model_efforts:
                    config = load_config()
                    config.get_model_config(selected_model)
                    saved = await _save_model_preferences_if_needed(
                        config,
                        default_model=selected_model if save_as_default else None,
                        model_efforts=model_efforts,
                    )
                    if saved:
                        if save_as_default:
                            display_model = SubAgentModelResolver(config).format_model_preference_for_display(
                                config.main_model
                            )
                            await self._emit_event(
                                events.NoticeEvent(
                                    session_id=operation.session_id,
                                    content=(
                                        f"Main model: {display_model or selected_model} "
                                        "(saved in ~/.klaude/klaude-config.yaml)"
                                    ),
                                )
                            )
                        return
                await self._emit_event(events.NoticeEvent(session_id=operation.session_id, content="(no change)"))
                return

            await self.handle_change_model(
                op.ChangeModelOperation(
                    session_id=operation.session_id,
                    model_name=selected_model,
                    save_as_default=save_as_default,
                    model_efforts=model_efforts,
                )
            )
            if save_as_default:
                llm_client = agent.profile.llm_client
                model_label = (
                    llm_client.active_candidate.model_label if isinstance(llm_client, FallbackLLMClient) else None
                )
                await self._emit_event(
                    events.NoticeEvent(
                        session_id=operation.session_id, content=f"Saved default: {model_label or selected_model}"
                    )
                )

        await self._agent_operation_handler.run_background_operation(
            operation_id=operation.id,
            session_id=operation.session_id,
            runner=_runner,
        )

    async def handle_request_sub_agent_model(self, operation: op.RequestSubAgentModelOperation) -> None:
        self._agent_operation_handler.cancel_auto_away_summary(operation.session_id)

        async def _runner() -> None:
            agent = await self._agent_operation_handler.ensure_agent(operation.session_id)
            session_clients = self._agent_operation_handler.get_session_llm_clients(agent.session.id)
            config = load_config()
            helper = SubAgentModelResolver(config)
            main_client = session_clients.main
            main_model_name = main_client.model_name
            main_model_display = main_model_name
            if isinstance(main_client, FallbackLLMClient):
                active = main_client.active_candidate
                if active.model_label:
                    suffix = active.model_name.removeprefix(active.base_model_name or active.model_name)
                    main_model_display = f"{active.model_label}{suffix} ({active.provider_label or active.provider})"

            target_options: list[user_interaction.OperationSelectOption] = [
                user_interaction.OperationSelectOption(
                    id="__compact__",
                    label="compact",
                    description=helper.format_model_preference_for_display(config.compact_model)
                    or f"(inherit from main agent: {main_model_display})",
                ),
                user_interaction.OperationSelectOption(
                    id="__fast__",
                    label="fast",
                    description=helper.format_model_preference_for_display(config.fast_model)
                    or f"(inherit from main agent: {main_model_display})",
                ),
            ]
            for sub_agent in helper.get_available_sub_agents():
                if sub_agent.configured_model:
                    model_display = helper.format_model_preference_for_display(sub_agent.configured_model) or ""
                    if sub_agent.falls_back_to_main:
                        model_display = f"{model_display} (unavailable; inherits {main_model_display})"
                else:
                    behavior = helper.describe_empty_model_config_behavior(
                        sub_agent.profile.name,
                        main_model_name=main_model_name,
                        main_model_display=main_model_display,
                    )
                    model_display = f"({behavior.description})"
                target_options.append(
                    user_interaction.OperationSelectOption(
                        id=sub_agent.profile.name,
                        label=sub_agent.profile.name,
                        description=model_display,
                    )
                )

            target = await self._ask_single_choice(
                session_id=operation.session_id,
                source="operation_sub_agent_model",
                header="Sub-Agent",
                question="Select sub-agent to configure:",
                options=target_options,
            )
            if target is None:
                await self._emit_event(events.NoticeEvent(session_id=operation.session_id, content="(no change)"))
                return

            config = load_config()
            helper = SubAgentModelResolver(config)

            if target == "__compact__":
                compact_options = [
                    user_interaction.OperationSelectOption(
                        id="__default__",
                        label="(Use default behavior)",
                        description=f"inherit from main agent: {main_model_display}",
                    )
                ]
                for entry in config.iter_model_entries(only_available=True, include_disabled=False):
                    compact_options.append(_model_option(entry))

                selected_model = await self._ask_single_choice(
                    session_id=operation.session_id,
                    source="operation_model",
                    header="Compact",
                    question="Select model for Compact:",
                    options=compact_options,
                )
                if selected_model is None:
                    await self._emit_event(events.NoticeEvent(session_id=operation.session_id, content="(no change)"))
                    return

                await self.handle_change_compact_model(
                    op.ChangeCompactModelOperation(
                        session_id=operation.session_id,
                        model_name=None if selected_model == "__default__" else selected_model,
                        save_as_default=operation.save_as_default,
                    )
                )
                return

            if target == "__fast__":
                fast_options = [
                    user_interaction.OperationSelectOption(
                        id="__default__",
                        label="(Use default behavior)",
                        description=f"inherit from main agent: {main_model_display}",
                    )
                ]
                for entry in config.iter_model_entries(only_available=True, include_disabled=False):
                    fast_options.append(_model_option(entry))

                selected_model = await self._ask_single_choice(
                    session_id=operation.session_id,
                    source="operation_model",
                    header="Fast",
                    question="Select model for Fast:",
                    options=fast_options,
                )
                if selected_model is None:
                    await self._emit_event(events.NoticeEvent(session_id=operation.session_id, content="(no change)"))
                    return

                config = load_config()
                if selected_model == "__default__":
                    session_clients.fast = None
                    display_model = "(inherit from main agent)"
                    config_model: str | None = None
                else:
                    llm_config = config.get_model_config(selected_model)
                    new_client = create_llm_client(llm_config)
                    session_clients.fast = new_client
                    display_model = new_client.model_name
                    config_model = selected_model

                if operation.save_as_default:
                    config.fast_model = config_model
                    await config.save()
                    if config_model is not None:
                        display_model = config.format_model_selector_for_display(config_model)

                saved_note = " (saved in ~/.klaude/klaude-config.yaml)" if operation.save_as_default else ""
                await self._emit_event(
                    events.NoticeEvent(
                        session_id=operation.session_id,
                        content=f"Fast model: {display_model}{saved_note}",
                    )
                )
                return

            default_behavior = helper.describe_empty_model_config_behavior(
                target, main_model_name=main_model_name, main_model_display=main_model_display
            )
            sub_model_options = [
                user_interaction.OperationSelectOption(
                    id="__default__",
                    label="(Use default behavior)",
                    description=f"-> {default_behavior.description}",
                )
            ]
            for entry in helper.get_selectable_models(target):
                sub_model_options.append(_model_option(entry))

            selected_model = await self._ask_single_choice(
                session_id=operation.session_id,
                source="operation_model",
                header=target,
                question=f"Select model for {target}:",
                options=sub_model_options,
            )
            if selected_model is None:
                await self._emit_event(events.NoticeEvent(session_id=operation.session_id, content="(no change)"))
                return

            await self.handle_change_sub_agent_model(
                op.ChangeSubAgentModelOperation(
                    session_id=operation.session_id,
                    sub_agent_type=target,
                    model_name=None if selected_model == "__default__" else selected_model,
                )
            )

        await self._agent_operation_handler.run_background_operation(
            operation_id=operation.id,
            session_id=operation.session_id,
            runner=_runner,
        )

    async def handle_get_session_stats(self, operation: op.GetSessionStatsOperation) -> None:
        self._agent_operation_handler.cancel_auto_away_summary(operation.session_id)
        agent = await self._agent_operation_handler.ensure_agent(operation.session_id)
        await self._emit_event(
            events.SessionStatsEvent(
                session_id=agent.session.id,
                stats=build_session_stats_ui_extra(
                    agent.session, cache_warming=agent.cache_warmer.status if agent.cache_warmer is not None else None
                ),
            )
        )

    async def handle_get_context_usage(self, operation: op.GetContextUsageOperation) -> None:
        self._agent_operation_handler.cancel_auto_away_summary(operation.session_id)
        agent = await self._agent_operation_handler.ensure_agent(operation.session_id)
        profile = agent.profile
        llm_client = profile.llm_client
        model_label = llm_client.active_candidate.model_label if isinstance(llm_client, FallbackLLMClient) else None
        usage = await analyze_context_usage(
            session=agent.session,
            system_prompt=profile.system_prompt,
            tools=profile.tools,
            llm_config=llm_client.get_llm_config(),
            model_name=llm_client.model_name,
        )
        usage.model_label = model_label
        await self._emit_event(events.ContextUsageEvent(session_id=agent.session.id, usage=usage))
