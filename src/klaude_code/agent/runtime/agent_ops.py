"""Agent lifecycle, task execution, and session management operations."""

from __future__ import annotations

import asyncio
import contextlib
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from klaude_code.agent.agent import Agent
from klaude_code.agent.agent_profile import ModelProfileProvider
from klaude_code.agent.attachments.memory import get_existing_memory_paths_by_location
from klaude_code.agent.attachments.state import reset_attachment_loaded_flags
from klaude_code.agent.away_summary import generate_away_summary
from klaude_code.agent.bash_mode import run_bash_command
from klaude_code.agent.compaction import CompactionReason, get_last_context_tokens, run_compaction
from klaude_code.agent.llm_request import LLMRequestLog, append_request_records
from klaude_code.agent.model_fallback import (
    build_fallback_model_config_warn,
    build_model_config_warn,
    fallback_llm_client,
)
from klaude_code.agent.prompt_suggestion import run_prompt_suggestion, should_suggest
from klaude_code.agent.rewind.summary import run_rewind_summary
from klaude_code.agent.runtime.llm import (
    FallbackLLMClient,
    LLMClients,
    build_llm_clients,
    clone_llm_clients,
    create_llm_client_for_candidates,
    model_resolution_error_detail,
)
from klaude_code.agent.runtime.peers import PeerControl
from klaude_code.agent.runtime.sub_agent import SubAgentLauncher
from klaude_code.agent.runtime.task_manager import TaskManager
from klaude_code.agent.session_title import generate_session_title
from klaude_code.agent.side_question import run_side_question
from klaude_code.agent.skill_inventory import (
    get_skill_names_by_location,
    get_skill_warnings_by_location,
)
from klaude_code.agent.user_input import freeze_user_input_for_history
from klaude_code.agent.welcome_context import build_welcome_context_event
from klaude_code.config import format_model_preference, load_config
from klaude_code.config.config import Config, ModelConfigCandidate, ModelPreference
from klaude_code.control.event_bus import detached_context, event_publish_context
from klaude_code.control.runtime.actor import SessionActor
from klaude_code.control.user_interaction import PendingUserInteractionRequest
from klaude_code.llm.client import LLMClientABC
from klaude_code.log import DebugType, log_debug
from klaude_code.protocol import events, llm_param, message, op, user_interaction
from klaude_code.protocol.models import SubAgentState
from klaude_code.protocol.models.session_status import SessionControl, SessionError
from klaude_code.protocol.sub_agent import SubAgentResult, get_sub_agent_profile
from klaude_code.session.session import Session
from klaude_code.tool.shell.task_manager import ShellTaskManager
from klaude_code.update import get_startup_update_summary


def _has_summary_since_last_user_turn(session: Session) -> bool:
    """Return True if an AwaySummaryEntry appears before the most recent
    UserMessage (ignoring bash-mode user entries) in the session history.
    Used to dedup repeated recaps when no new user turn has occurred.
    """
    for item in reversed(session.conversation_history):
        if isinstance(item, message.UserMessage) and item.source != "bash_mode":
            return False
        if isinstance(item, message.AwaySummaryEntry):
            return True
    return False


def _with_fallback_tail(
    candidates: list[ModelConfigCandidate],
    tail: list[ModelConfigCandidate],
) -> list[ModelConfigCandidate]:
    """Append the ``tail`` candidates that ``candidates`` does not already cover."""
    seen = {candidate.selector for candidate in candidates}
    return [*candidates, *(candidate for candidate in tail if candidate.selector not in seen)]


def _selector_parts(model_selector: str) -> tuple[str, str | None]:
    """Split ``model@provider`` for display, mirroring ``Config``'s selector syntax."""
    model_name, _, provider = model_selector.rpartition("@")
    if not model_name:
        return model_selector, None
    return model_name, provider or None


def _client_model_identity(client: LLMClientABC) -> tuple[str, str | None]:
    """The model name and provider a client calls, as a notice should name them."""
    if isinstance(client, FallbackLLMClient):
        candidate = client.active_candidate
        return candidate.model_name, candidate.provider
    return client.model_name, client.get_llm_config().provider_name or None


def _session_agent_type(session: Session) -> str | None:
    """The sub-agent role a session runs as, for labelling user-facing notices."""
    state = session.sub_agent_state
    if state is not None:
        return state.sub_agent_type
    agent_type = session.agent_type
    return agent_type if agent_type not in (None, "main") else None


def _sub_agent_role_chain(session: Session, config: Config) -> ModelPreference | None:
    """The role preference chain a session should run on, if any.

    A fork-context child and a per-invocation `model` override each name their own
    model, so both keep the plain selector path.
    """
    if not session.model_from_role:
        return None
    state = session.sub_agent_state
    if state is not None:
        if state.fork_context or (state.model or "").strip():
            return None
        preference = config.sub_agent_models.get(state.sub_agent_type)
        return preference if isinstance(preference, list) else None

    # No state: sub_agent_state is not persisted, so a session restored from disk or
    # started with `klaude run --agent TYPE` carries its role in agent_type instead.
    # Only an explicit source marker can distinguish role selection from an
    # identical --model selector. Legacy metadata keeps the stored selector.
    agent_type = session.agent_type
    if agent_type is None or agent_type == "main":
        return None
    try:
        # A fork-context profile owns the parent's model, whether or not its state
        # survived the reload.
        if get_sub_agent_profile(agent_type).fork_context:
            return None
    except KeyError:
        return None
    preference = config.sub_agent_models.get(agent_type)
    if not isinstance(preference, list):
        return None
    return preference


def _session_model_candidates(session: Session, config: Config) -> SessionModelResolution:
    """Model candidates for a session, preferring a sub-agent's whole role chain.

    ``sub_agent.py::_resolve_child_model`` stores only the chain's first available
    selector in ``model_config_name``, which drops the rest of the chain. A provider
    that accepts the request can still fail it -- an OpenRouter account that permits
    none of the upstream providers answers 404 -- and the child then has nothing to
    fall back to. Keeping the whole chain, with the main model as the last resort,
    lets the runtime advance instead of failing the task.

    A session model that resolves to nothing is reported through
    ``unresolved_reason`` instead of being dropped: the caller keeps running the
    config default, but the user gets to hear about it.
    """
    chain = _sub_agent_role_chain(session, config)
    if chain is not None:
        with contextlib.suppress(ValueError):
            candidates = config.iter_model_config_candidates(chain)
            if candidates:
                return SessionModelResolution(
                    candidates=_with_fallback_tail(candidates, config.iter_model_config_candidates(config.main_model))
                )

    model_config_name = (session.model_config_name or "").strip()
    if not model_config_name:
        # A blank selector is how `PUT /model/config` clears the override, so it
        # means "inherit the config default", not "a model that does not resolve".
        return SessionModelResolution(candidates=[])
    try:
        candidates = config.iter_model_config_candidates_with_preference_fallback(
            model_config_name,
            config.main_model,
        )
    except ValueError:
        candidates = []
    if candidates:
        return SessionModelResolution(candidates=candidates)
    return SessionModelResolution(
        candidates=[],
        unresolved_reason=model_resolution_error_detail(config, model_config_name),
    )


@dataclass(frozen=True)
class SessionModelResolution:
    """A session's own model resolved into candidates, or the reason it has none.

    ``unresolved_reason`` is set only when the session names a model that no
    longer resolves. A session without its own model inherits the config
    default, which is normal and reports nothing.
    """

    candidates: list[ModelConfigCandidate]
    unresolved_reason: str | None = None


@dataclass(frozen=True)
class SessionLLMClients:
    """The clients installed on a session's actor, plus the notice they raised.

    ``model_fallback_warn`` is set only by the call that actually built the
    clients; a call that reuses the actor's cached clients gets None, so one
    actor reports a session-model fallback exactly once.
    """

    clients: LLMClients
    model_fallback_warn: events.FallbackModelConfigWarnEvent | None = None


@dataclass
class _PendingSideQuestion:
    """An in-flight `/btw` answer, tracked outside the session's task handles."""

    session_id: str
    question: str
    task: asyncio.Task[None]
    stop_reported: bool = False


@dataclass
class ActiveTask:
    """Track an in-flight runtime task."""

    task_id: str
    operation_id: str
    task: asyncio.Task[None]
    session_id: str


class AgentOperationHandler:
    """Coordinate agent lifecycle and in-flight tasks for operation execution."""

    def __init__(
        self,
        *,
        emit_event: Callable[[events.Event], Awaitable[None]],
        llm_clients: LLMClients,
        model_profile_provider: ModelProfileProvider,
        on_child_task_state_change: Callable[[str, str, bool], None],
        ensure_session_actor: Callable[[str], SessionActor],
        get_session_actor: Callable[[str], SessionActor | None],
        get_session_actor_for_operation: Callable[[str], SessionActor | None],
        list_session_actors: Callable[[], list[SessionActor]],
        register_task: Callable[[str, str, str, asyncio.Task[None]], None],
        remove_task: Callable[[str, str], None],
        request_user_interaction: Callable[
            [PendingUserInteractionRequest],
            Awaitable[user_interaction.UserInteractionResponse],
        ],
        shell_task_manager: ShellTaskManager | None = None,
        task_manager: TaskManager | None = None,
        peer_control: PeerControl | None = None,
    ) -> None:
        self._emit_event = emit_event
        self._shell_task_manager = shell_task_manager
        self._task_manager = task_manager
        self._peer_control = peer_control
        self._llm_clients_template = llm_clients
        self._model_profile_provider = model_profile_provider
        self._sub_agent_launcher: SubAgentLauncher | None = None
        self._on_child_task_state_change = on_child_task_state_change
        self._ensure_session_actor = ensure_session_actor
        self._get_session_actor = get_session_actor
        self._get_session_actor_for_operation = get_session_actor_for_operation
        self._list_session_actors = list_session_actors
        self._register_runtime_task = register_task
        self._remove_runtime_task = remove_task
        self._request_user_interaction_callback = request_user_interaction
        self._primary_session_id: str | None = None
        self._title_refresh_tasks: dict[str, asyncio.Task[None]] = {}
        self._welcome_context_tasks: dict[str, asyncio.Task[None]] = {}
        self._prompt_suggestion_tasks: dict[str, asyncio.Task[None]] = {}
        self._auto_away_summary_tasks: dict[str, asyncio.Task[None]] = {}
        self._side_question_tasks: dict[str, _PendingSideQuestion] = {}

    def set_sub_agent_launcher(self, launcher: SubAgentLauncher) -> None:
        self._sub_agent_launcher = launcher

    async def _request_user_interaction(
        self,
        session_id: str,
        request_id: str,
        source: user_interaction.UserInteractionSource,
        payload: user_interaction.UserInteractionRequestPayload,
        tool_call_id: str | None,
    ) -> user_interaction.UserInteractionResponse:
        runtime = self._get_session_actor(session_id)
        if runtime is None:
            raise RuntimeError("No active runtime session")
        agent = runtime.get_agent()
        if agent is None:
            raise RuntimeError("No active agent session")
        return await self._request_user_interaction_callback(
            PendingUserInteractionRequest(
                request_id=request_id,
                session_id=session_id,
                source=source,
                tool_call_id=tool_call_id,
                payload=payload,
            )
        )

    def _build_request_user_interaction_callback(
        self,
        *,
        session_id: str,
    ) -> Callable[
        [
            str,
            user_interaction.UserInteractionSource,
            user_interaction.UserInteractionRequestPayload,
            str | None,
        ],
        Awaitable[user_interaction.UserInteractionResponse],
    ]:
        async def _callback(
            request_id: str,
            source: user_interaction.UserInteractionSource,
            payload: user_interaction.UserInteractionRequestPayload,
            tool_call_id: str | None,
        ) -> user_interaction.UserInteractionResponse:
            return await self._request_user_interaction(
                session_id,
                request_id,
                source,
                payload,
                tool_call_id,
            )

        return _callback

    def _build_default_llm_clients(self) -> LLMClients:
        """Build a session's default clients from the current config.

        The startup template pins whatever the config held when the process
        booted, so reusing it would keep /model, /sub-agent-model and provider
        changes out of every session created afterwards until the process
        restarts. The template stays as a fallback for a config that no longer
        resolves (e.g. the model a provider toggle just made unavailable).
        """
        try:
            return build_llm_clients(load_config())
        except Exception as exc:
            log_debug(
                f"Falling back to the startup LLM clients: {exc}",
                debug_type=DebugType.LLM_CONFIG,
            )
            return clone_llm_clients(self._llm_clients_template)

    def _ensure_session_llm_clients(self, session: Session) -> SessionLLMClients:
        runtime = self._ensure_session_actor(session.id)
        existing = runtime.get_llm_clients()
        if existing is not None:
            # Cached clients were built (and reported) once for this actor.
            return SessionLLMClients(clients=existing)

        clients = self._build_default_llm_clients()
        config = load_config()

        model_fallback_warn: events.FallbackModelConfigWarnEvent | None = None
        resolution = _session_model_candidates(session, config)
        if resolution.candidates:
            candidates = self._prefer_parent_provider(session, session.model_config_name or "", resolution.candidates)
            clients.main = create_llm_client_for_candidates(candidates)
            clients.main_model_alias = (
                format_model_preference([candidate.selector for candidate in candidates])
                or session.model_config_name
                or clients.main_model_alias
            )
        elif resolution.unresolved_reason is not None:
            model_fallback_warn = self._build_session_model_fallback_warn(
                session,
                clients,
                reason=resolution.unresolved_reason,
            )

        if session.model_thinking is not None:
            clients.main.get_llm_config().thinking = session.model_thinking.model_copy(deep=True)
        if session.model_effort is not None and clients.main.get_llm_config().effective_effort != session.model_effort:
            if isinstance(clients.main, FallbackLLMClient):
                clients.main.apply_effort(session.model_effort)
            else:
                clients.main.set_llm_config(
                    llm_param.apply_effort_to_config(clients.main.get_llm_config(), session.model_effort)
                )

        runtime.set_llm_clients(clients)
        return SessionLLMClients(clients=clients, model_fallback_warn=model_fallback_warn)

    def _build_session_model_fallback_warn(
        self,
        session: Session,
        clients: LLMClients,
        *,
        reason: str,
    ) -> events.FallbackModelConfigWarnEvent:
        """The notice for a session model that did not resolve and was replaced.

        Only the live event is raised. Every actor rebuild re-resolves the
        session model, so persisting an entry would pile up one duplicate per
        rebuild and print again inside the history replay that follows a fresh
        actor -- the client is told while the fallback is in effect instead.
        """
        from_model, from_provider = _selector_parts(session.model_config_name or "")
        to_model, to_provider = _client_model_identity(clients.main)
        _entry, event = build_model_config_warn(
            session_id=session.id,
            from_model=from_model,
            from_provider=from_provider,
            to_model=to_model,
            to_provider=to_provider,
            reason=reason,
            sub_agent_type=_session_agent_type(session),
        )
        return event

    def _prefer_parent_provider(
        self,
        session: Session,
        model_config_name: str,
        candidates: list[ModelConfigCandidate],
    ) -> list[ModelConfigCandidate]:
        """Try the parent's provider first for an unqualified sub-agent model.

        The parent's provider is known to work right now, while provider_list
        order may put an exhausted one first. Other candidates stay as fallbacks.
        Only the leading model is reordered: a role chain names its models in
        priority order, and swapping whole models would change that choice.
        """
        if session.parent_session_id is None or "@" in model_config_name:
            return candidates
        parent = self._get_session_actor(session.parent_session_id)
        parent_clients = parent.get_llm_clients() if parent is not None else None
        if parent_clients is None:
            return candidates
        parent_provider = parent_clients.main.get_llm_config().provider_name
        leading_model = candidates[0].model_name
        leading = [candidate for candidate in candidates if candidate.model_name == leading_model]
        rest = [candidate for candidate in candidates if candidate.model_name != leading_model]
        return [*sorted(leading, key=lambda candidate: candidate.provider != parent_provider), *rest]

    def get_session_llm_clients(self, session_id: str) -> LLMClients:
        runtime = self._get_session_actor(session_id)
        if runtime is None:
            raise RuntimeError(f"Missing runtime for session {session_id}")
        clients = runtime.get_llm_clients()
        if clients is None:
            raise RuntimeError(f"Missing session llm clients for session {session_id}")
        return clients

    def set_session_main_client(self, *, session_id: str, client: LLMClientABC, model_alias: str) -> None:
        clients = self.get_session_llm_clients(session_id)
        clients.main = client
        clients.main_model_alias = model_alias

    def get_active_task(self, operation_id: str) -> ActiveTask | None:
        runtime = self._get_session_actor_for_operation(operation_id)
        if runtime is None:
            return None
        handle = runtime.get_active_task(operation_id)
        if handle is None:
            return None
        return ActiveTask(
            task_id=handle.task_id,
            operation_id=handle.operation_id,
            task=handle.task,
            session_id=runtime.session_id,
        )

    def list_active_tasks(self) -> list[ActiveTask]:
        active_tasks: list[ActiveTask] = []
        for runtime in self._list_session_actors():
            for handle in runtime.list_active_tasks():
                active_tasks.append(
                    ActiveTask(
                        task_id=handle.task_id,
                        operation_id=handle.operation_id,
                        task=handle.task,
                        session_id=runtime.session_id,
                    )
                )
        return active_tasks

    def clear_active_tasks(self) -> None:
        self._cancel_side_questions(None)
        for runtime in self._list_session_actors():
            for _, task in runtime.cancel_active_tasks():
                if not task.done():
                    task.cancel()

    async def stop_auxiliary_tasks(self, session_id: str | None = None) -> None:
        tasks = [
            task
            for group in (
                self._title_refresh_tasks,
                self._welcome_context_tasks,
                self._prompt_suggestion_tasks,
                self._auto_away_summary_tasks,
            )
            for owner, task in group.items()
            if session_id is None or owner == session_id
        ]
        tasks.extend(
            pending.task
            for pending in self._side_question_tasks.values()
            if session_id is None or pending.session_id == session_id
        )
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _register_task(self, *, operation_id: str, task_id: str, task: asyncio.Task[None], session_id: str) -> None:
        self._register_runtime_task(session_id, operation_id, task_id, task)

    def _remove_task(self, *, session_id: str, task_id: str) -> None:
        self._remove_runtime_task(session_id, task_id)

    def _cancel_tasks_for_sessions(self, session_ids: set[str]) -> list[tuple[str, asyncio.Task[None]]]:
        tasks_to_cancel: list[tuple[str, asyncio.Task[None]]] = []
        for session_id in session_ids:
            runtime = self._get_session_actor(session_id)
            if runtime is None:
                continue
            tasks_to_cancel.extend(runtime.cancel_active_tasks())
        return tasks_to_cancel

    def current_session_id(self) -> str | None:
        session_id = self._primary_session_id
        if session_id is None:
            return None
        runtime = self._get_session_actor(session_id)
        if runtime is None or runtime.get_agent() is None:
            self._primary_session_id = None
            return None
        return session_id

    @property
    def current_agent(self) -> Agent | None:
        session_id = self.current_session_id()
        if session_id is None:
            return None
        runtime = self._get_session_actor(session_id)
        if runtime is None:
            return None
        return runtime.get_agent()

    async def ensure_agent(
        self,
        session_id: str | None = None,
        *,
        work_dir: Path | None = None,
        defer_welcome_context: bool = False,
        defer_replay: bool = False,
        suppress_welcome: bool = False,
    ) -> Agent:
        """Return the agent for a session, creating or loading as needed.

        work_dir is required when the session needs to be created or loaded from disk.
        It can be omitted when the agent is already initialized in memory.
        """

        if session_id is not None:
            runtime = self._get_session_actor(session_id)
            if runtime is not None:
                existing = runtime.get_agent()
                if existing is not None:
                    return existing

        if work_dir is None:
            raise ValueError(
                "work_dir is required to create or load a session; "
                "the agent must be initialized via InitAgentOperation first"
            )

        if session_id is None:
            session = Session.create(work_dir=work_dir)
        else:
            # Keep a long history parse off the event loop so input remains responsive.
            session = await asyncio.to_thread(Session.load, session_id, work_dir=work_dir)

        runtime = self._ensure_session_actor(session.id)
        existing = runtime.get_agent()
        if existing is not None:
            return existing

        session_llm = self._ensure_session_llm_clients(session)
        session_clients = session_llm.clients
        if session_llm.model_fallback_warn is not None:
            await self._emit_event(session_llm.model_fallback_warn)

        # Top-level sessions created via `klaude run --agent TYPE` carry the
        # agent type in meta; build the matching profile (prompt + tool set).
        profile_agent_type: str | None = None
        if session.agent_type is not None and session.agent_type != "main":
            profile_agent_type = session.agent_type
        # Vanilla is a per-session flag, including newly created sessions.
        profile_provider: ModelProfileProvider = self._model_profile_provider
        if session.vanilla:
            from klaude_code.agent.agent_profile import VanillaModelProfileProvider

            profile_provider = VanillaModelProfileProvider()
        # System-prompt assembly scans skills and memory files on disk;
        # keep it off the Runtime's event loop.
        profile = await asyncio.to_thread(
            profile_provider.build_profile,
            session_clients.main,
            profile_agent_type,
            work_dir=session.work_dir,
            allow_user_interaction=not session.unattended,
        )
        agent = Agent(
            session=session,
            profile=profile,
            compact_llm_client=session_clients.compact,
            request_user_interaction=self._build_request_user_interaction_callback(session_id=session.id),
            model_profile_provider=profile_provider,
            shell_task_manager=self._shell_task_manager,
            task_manager=self._task_manager,
            peer_control=self._peer_control,
        )

        # Another initializer may have completed while this one built the
        # profile in a worker thread. Reuse it before emitting setup events.
        existing = runtime.get_agent()
        if existing is not None:
            return existing

        if not suppress_welcome:
            await self._emit_session_welcome(agent, defer_welcome_context=defer_welcome_context)

        if defer_replay:
            existing = runtime.get_agent()
            if existing is not None:
                return existing
            runtime.set_agent(agent)
            if self._primary_session_id is None:
                self._primary_session_id = session.id
        else:
            async for evt in agent.replay_history():
                await self._emit_event(evt)
            existing = runtime.get_agent()
            if existing is not None:
                return existing
            runtime.set_agent(agent)
            if self._primary_session_id is None:
                self._primary_session_id = session.id
        log_debug(
            f"Initialized agent for session: {session.id}",
            debug_type=DebugType.EXECUTION,
        )
        return agent

    async def init_sub_agent_session(self, session: Session) -> Agent:
        """Register a prepared sub-agent session on its own actor.

        Mirrors ``ensure_agent`` without the welcome event, history replay,
        or primary-session bookkeeping: the child renders inside the parent's
        transcript, so none of those apply.
        """
        runtime = self._ensure_session_actor(session.id)
        existing = runtime.get_agent()
        if existing is not None:
            return existing

        session_llm = self._ensure_session_llm_clients(session)
        session_clients = session_llm.clients
        if session_llm.model_fallback_warn is not None:
            # The parent socket discovers this child through its first TaskStart.
            runtime.set_pending_model_fallback_warn(session_llm.model_fallback_warn)

        profile_agent_type: str | None = None
        if session.agent_type is not None and session.agent_type != "main":
            profile_agent_type = session.agent_type
        profile_provider: ModelProfileProvider = self._model_profile_provider
        if session.vanilla:
            from klaude_code.agent.agent_profile import VanillaModelProfileProvider

            profile_provider = VanillaModelProfileProvider()
        # Every sub-agent spawn rebuilds a profile (skills/memory disk scan);
        # on the loop it froze all clients for the duration of each spawn.
        profile = await asyncio.to_thread(
            profile_provider.build_profile,
            session_clients.main,
            profile_agent_type,
            work_dir=session.work_dir,
            allow_user_interaction=not session.unattended,
        )
        session.model_name = session_clients.main.model_name
        agent = Agent(
            session=session,
            profile=profile,
            compact_llm_client=session_clients.compact,
            request_user_interaction=self._build_request_user_interaction_callback(session_id=session.id),
            model_profile_provider=profile_provider,
            shell_task_manager=self._shell_task_manager,
            task_manager=self._task_manager,
            peer_control=self._peer_control,
        )
        runtime.set_agent(agent)
        return agent

    async def _emit_session_welcome(self, agent: Agent, *, defer_welcome_context: bool) -> None:
        session = agent.session
        startup_update = get_startup_update_summary()

        await self._emit_event(
            events.WelcomeEvent(
                session_id=session.id,
                work_dir=str(session.work_dir),
                llm_config=agent.profile.llm_client.get_llm_config(),
                title=session.title,
                startup_info=events.WelcomeStartupInfo(
                    update_info=(
                        events.WelcomeUpdateInfo(
                            message=startup_update.message,
                            level=startup_update.level,
                        )
                        if startup_update is not None
                        else None
                    )
                ),
            )
        )
        if not defer_welcome_context:
            previous = self._welcome_context_tasks.get(session.id)
            if previous is not None:
                previous.cancel()
            task = asyncio.create_task(self._emit_welcome_context(session), context=detached_context())
            self._welcome_context_tasks[session.id] = task

            def _cleanup(completed: asyncio.Task[None]) -> None:
                if self._welcome_context_tasks.get(session.id) is completed:
                    self._welcome_context_tasks.pop(session.id, None)

            task.add_done_callback(_cleanup)

    async def _emit_welcome_context(self, session: Session) -> None:
        try:
            event = await asyncio.to_thread(
                build_welcome_context_event, session_id=session.id, work_dir=session.work_dir
            )
            await self._emit_event(event)
        except Exception as exc:
            log_debug(f"Failed to load welcome context for {session.id}: {exc}", debug_type=DebugType.EXECUTION)

    async def init_agent(
        self,
        session_id: str,
        *,
        work_dir: Path,
        defer_welcome_context: bool = False,
        defer_replay: bool = False,
        suppress_welcome: bool = False,
    ) -> None:
        agent = await self.ensure_agent(
            session_id,
            work_dir=work_dir,
            suppress_welcome=True,
            defer_replay=True,
        )
        # Initialization owns display setup even when another task preloaded the actor.
        if not suppress_welcome:
            await self._emit_session_welcome(agent, defer_welcome_context=defer_welcome_context)
        if not defer_replay:
            await self._replay_session_history(session_id)
        if not suppress_welcome:
            self._primary_session_id = agent.session.id

    async def _replay_session_history(self, session_id: str) -> None:
        runtime = self._get_session_actor(session_id)
        agent = runtime.get_agent() if runtime is not None else None
        if agent is None:
            raise ValueError(f"Session is not initialized: {session_id}")
        async for evt in agent.replay_history():
            await self._emit_event(evt)

    async def _refresh_session_title(
        self,
        session: Session,
        *,
        user_messages_snapshot: list[str],
        previous_title_snapshot: str | None,
    ) -> None:
        session_clients = self.get_session_llm_clients(session.id)
        title_client = session_clients.fast or session_clients.main
        if session_clients.fast is None:
            log_debug(
                f"[SessionTitle] fast client unavailable; falling back to main model for session {session.id}",
                debug_type=DebugType.RESPONSE,
            )

        try:
            title = await generate_session_title(
                llm_client=title_client,
                user_messages=user_messages_snapshot,
                previous_title=previous_title_snapshot,
            )
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log_debug(f"[SessionTitle] generation failed: {exc!s}", debug_type=DebugType.EXECUTION)
            return

        if session.user_messages != user_messages_snapshot:
            log_debug(f"[SessionTitle] stale result skipped for session {session.id}", debug_type=DebugType.RESPONSE)
            return
        if title is None:
            return
        if not session.update_title(title):
            return
        await self._emit_event(events.SessionTitleChangedEvent(session_id=session.id, title=title))

    def _schedule_session_title_refresh(self, session: Session) -> None:
        # Sub-agent sessions render inside the parent transcript; skip the
        # per-spawn title LLM call.
        if session.parent_session_id is not None:
            return
        user_messages_snapshot = list(session.user_messages)
        previous_title_snapshot = session.title if len(user_messages_snapshot) > 1 else None
        existing = self._title_refresh_tasks.get(session.id)
        if existing is not None and not existing.done():
            existing.cancel()

        task = asyncio.create_task(
            self._refresh_session_title(
                session,
                user_messages_snapshot=user_messages_snapshot,
                previous_title_snapshot=previous_title_snapshot,
            )
        )
        self._title_refresh_tasks[session.id] = task

        def _cleanup(completed: asyncio.Task[None]) -> None:
            if self._title_refresh_tasks.get(session.id) is completed:
                self._title_refresh_tasks.pop(session.id, None)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                _ = completed.exception()

        task.add_done_callback(_cleanup)

    def _should_refresh_session_title_during_task(self, session_id: str) -> bool:
        return self.get_session_llm_clients(session_id).fast is not None

    def _cancel_prompt_suggestion(self, session_id: str) -> None:
        task = self._prompt_suggestion_tasks.pop(session_id, None)
        if task is not None and not task.done():
            log_debug(
                f"[PromptSuggestion] cancel pending session={session_id}",
                debug_type=DebugType.EXECUTION,
            )
            task.cancel()

    def _cancel_auto_away_summary(self, session_id: str) -> None:
        task = self._auto_away_summary_tasks.pop(session_id, None)
        if task is None or task.done():
            return
        log_debug(
            f"[AwaySummary] cancel stale auto task session={session_id}",
            debug_type=DebugType.EXECUTION,
        )
        task.cancel()

    def cancel_auto_away_summary(self, session_id: str) -> None:
        self._cancel_auto_away_summary(session_id)

    def _schedule_prompt_suggestion(self, agent: Agent) -> None:
        """Fire-and-forget a cache-shared fork to predict the user's next prompt.

        Runs only after a task finishes cleanly (no error/abort). The result is
        persisted as a PromptSuggestionEntry in the session and emitted as a
        PromptSuggestionReadyEvent so the TUI can pre-fill the input placeholder.
        A new turn cancels any pending generation via ``_cancel_prompt_suggestion``.
        """
        session_id = agent.session.id
        # Sub-agent sessions don't surface a prompt to the user; the leader
        # session is the only one that benefits from a suggestion.
        if agent.session.sub_agent_state is not None or agent.session.parent_session_id is not None:
            return
        if agent.steering_count() > 0 or agent.follow_up_count() > 0:
            log_debug(
                f"[PromptSuggestion] skip session={session_id} reason=follow-up queue pending",
                debug_type=DebugType.EXECUTION,
            )
            return
        if self._task_manager is not None and session_id in self._task_manager.active_owner_ids():
            return
        suppress = should_suggest(agent.session)
        if suppress is not None:
            log_debug(
                f"[PromptSuggestion] skip session={session_id} reason={suppress}",
                debug_type=DebugType.EXECUTION,
            )
            return

        log_debug(
            f"[PromptSuggestion] schedule session={session_id}",
            debug_type=DebugType.EXECUTION,
        )
        self._cancel_prompt_suggestion(session_id)
        task = asyncio.create_task(self._generate_prompt_suggestion(agent))
        self._prompt_suggestion_tasks[session_id] = task

        def _cleanup(completed: asyncio.Task[None]) -> None:
            if self._prompt_suggestion_tasks.get(session_id) is completed:
                self._prompt_suggestion_tasks.pop(session_id, None)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                _ = completed.exception()

        task.add_done_callback(_cleanup)

    async def _generate_prompt_suggestion(self, agent: Agent) -> None:
        session = agent.session
        try:
            result = await run_prompt_suggestion(
                session=session,
                main_profile=agent.profile,
                hygiene_state=agent.hygiene_state,
            )
        except asyncio.CancelledError:
            log_debug(
                f"[PromptSuggestion] cancelled session={session.id}",
                debug_type=DebugType.EXECUTION,
            )
            raise
        except Exception as exc:
            log_debug(
                f"[PromptSuggestion] generation failed session={session.id}: {exc}",
                debug_type=DebugType.EXECUTION,
            )
            return
        if result is None:
            log_debug(
                f"[PromptSuggestion] no suggestion session={session.id} (generation failed before a response was produced)",
                debug_type=DebugType.EXECUTION,
            )
            return
        if result.suggestion is None:
            log_debug(
                f"[PromptSuggestion] no suggestion session={session.id} reason={result.drop_reason} raw={result.raw!r}",
                debug_type=DebugType.EXECUTION,
            )
            return
        suggestion = result.suggestion
        log_debug(
            f"[PromptSuggestion] ready session={session.id}",
            suggestion,
            debug_type=DebugType.EXECUTION,
        )
        entry = message.PromptSuggestionEntry(text=suggestion)
        session.append_history([entry])
        await self._emit_event(
            events.PromptSuggestionReadyEvent(session_id=session.id, text=suggestion),
        )

    async def _freeze_user_input_for_history(
        self,
        user_input: message.UserInputPayload,
        *,
        images_dir: Path,
    ) -> message.UserInputPayload:
        return await freeze_user_input_for_history(user_input, images_dir=images_dir)

    async def run_agent(self, operation: op.RunAgentOperation) -> None:
        agent = await self.ensure_agent(operation.session_id)
        if operation.queued_input and agent.steering_count() == 0 and agent.follow_up_count() == 0:
            return
        if operation.queued_input and agent.steering_count() == 0:
            async for event in agent.inject_follow_up():
                await self._emit_event(event)
        # New user turn invalidates any pending suggestion for this session.
        self._cancel_prompt_suggestion(operation.session_id)
        self._cancel_auto_away_summary(operation.session_id)
        await self._emit_event(events.PromptSuggestionClearedEvent(session_id=operation.session_id))
        user_message_exists = any(
            isinstance(item, message.UserMessage) and item.id == operation.id
            for item in agent.session.conversation_history
        )
        frozen_input = operation.input
        if not user_message_exists and not operation.queued_input:
            frozen_input = await self._freeze_user_input_for_history(
                operation.input,
                images_dir=Session.paths(agent.session.work_dir).images_dir(agent.session.id),
            )
            agent.session.append_history(
                [
                    message.UserMessage(
                        id=operation.id,
                        parts=message.parts_from_text_and_images(
                            frozen_input.text,
                            frozen_input.images,
                        ),
                        source=frozen_input.source,
                        peer_message=frozen_input.peer_message,
                        shell_tasks=frozen_input.shell_tasks,
                    )
                ]
            )
        if self._should_refresh_session_title_during_task(agent.session.id):
            self._schedule_session_title_refresh(agent.session)

        existing_active = self.get_active_task(operation.id)
        if existing_active is not None and not existing_active.task.done():
            raise RuntimeError(f"Active task already registered for operation {operation.id}")

        actor = self._get_session_actor(operation.session_id)
        if actor is not None and actor.run_was_cancelled(operation.id):
            return

        task_id = uuid4().hex

        async def _run_with_event_context() -> None:
            with event_publish_context(task_id=task_id):
                if frozen_input.source in (None, "user", "bash_mode"):
                    agent.session.resume()
                agent.session.begin_turn(operation.id)
                await self._run_agent_task(
                    agent,
                    frozen_input,
                    task_id,
                    operation.session_id,
                )

        task: asyncio.Task[None] = asyncio.create_task(_run_with_event_context())
        self._register_task(
            operation_id=operation.id,
            task_id=task_id,
            task=task,
            session_id=operation.session_id,
        )

    async def steer_agent(self, operation: op.SteerAgentOperation) -> None:
        agent = await self.ensure_agent(operation.session_id)
        agent.steer(operation.input)
        self._cancel_prompt_suggestion(operation.session_id)
        self._cancel_auto_away_summary(operation.session_id)
        await self._emit_event(
            events.SteeringQueueUpdatedEvent(
                session_id=operation.session_id, texts=[item.text for item in agent.steering_snapshot()]
            )
        )

    async def queue_follow_up(self, operation: op.QueueFollowUpOperation) -> None:
        agent = await self.ensure_agent(operation.session_id)
        agent.follow_up(operation.input)
        self._cancel_prompt_suggestion(operation.session_id)
        self._cancel_auto_away_summary(operation.session_id)
        await self._emit_event(
            events.FollowUpQueueChangedEvent(
                session_id=operation.session_id, texts=[item.text for item in agent.follow_up_snapshot()]
            )
        )

    async def run_bash(self, operation: op.RunBashOperation) -> None:
        self._cancel_auto_away_summary(operation.session_id)
        agent = await self.ensure_agent(operation.session_id)
        actor = self._get_session_actor(operation.session_id)
        if actor is not None and actor.run_was_cancelled(operation.id):
            return

        existing_active = self.get_active_task(operation.id)
        if existing_active is not None and not existing_active.task.done():
            raise RuntimeError(f"Active task already registered for operation {operation.id}")

        task_id = uuid4().hex

        async def _run_with_event_context() -> None:
            with event_publish_context(task_id=task_id):
                agent.session.resume()
                agent.session.begin_turn(operation.id)
                await self._run_bash_task(
                    session=agent.session,
                    command=operation.command,
                    task_id=task_id,
                    session_id=operation.session_id,
                )

        task: asyncio.Task[None] = asyncio.create_task(_run_with_event_context())
        self._register_task(
            operation_id=operation.id,
            task_id=task_id,
            task=task,
            session_id=operation.session_id,
        )

    async def run_background_operation(
        self,
        *,
        operation_id: str,
        session_id: str,
        runner: Callable[[], Awaitable[None]],
    ) -> None:
        await self.ensure_agent(session_id)

        existing_active = self.get_active_task(operation_id)
        if existing_active is not None and not existing_active.task.done():
            raise RuntimeError(f"Active task already registered for operation {operation_id}")

        task_id = uuid4().hex

        async def _run_with_event_context() -> None:
            with event_publish_context(task_id=task_id):
                try:
                    await runner()
                finally:
                    self._remove_task(session_id=session_id, task_id=task_id)

        task: asyncio.Task[None] = asyncio.create_task(_run_with_event_context())
        self._register_task(
            operation_id=operation_id,
            task_id=task_id,
            task=task,
            session_id=session_id,
        )

    async def continue_agent(self, operation: op.ContinueAgentOperation) -> None:
        """Continue agent execution without adding a new user message."""
        self._cancel_auto_away_summary(operation.session_id)
        agent = await self.ensure_agent(operation.session_id)
        actor = self._get_session_actor(operation.session_id)
        if actor is not None and actor.run_was_cancelled(operation.id):
            return

        existing_active = self.get_active_task(operation.id)
        if existing_active is not None and not existing_active.task.done():
            raise RuntimeError(f"Active task already registered for operation {operation.id}")

        # Use empty input since we're continuing from existing history
        empty_input = message.UserInputPayload(text="")
        task_id = uuid4().hex

        async def _run_with_event_context() -> None:
            with event_publish_context(task_id=task_id):
                agent.session.begin_turn(operation.id)
                await self._run_agent_task(agent, empty_input, task_id, operation.session_id)

        task: asyncio.Task[None] = asyncio.create_task(_run_with_event_context())
        self._register_task(
            operation_id=operation.id,
            task_id=task_id,
            task=task,
            session_id=operation.session_id,
        )

    async def compact_session(self, operation: op.CompactSessionOperation) -> None:
        self._cancel_auto_away_summary(operation.session_id)
        agent = await self.ensure_agent(operation.session_id)

        if self._cancel_tasks_for_sessions({operation.session_id}):
            await self.interrupt(operation.session_id)

        existing_active = self.get_active_task(operation.id)
        if existing_active is not None and not existing_active.task.done():
            raise RuntimeError(f"Active task already registered for operation {operation.id}")

        task_id = uuid4().hex

        async def _run_with_event_context() -> None:
            with event_publish_context(task_id=task_id):
                await self._run_compaction_task(agent, operation, task_id, operation.session_id)

        task: asyncio.Task[None] = asyncio.create_task(_run_with_event_context())
        self._register_task(
            operation_id=operation.id,
            task_id=task_id,
            task=task,
            session_id=operation.session_id,
        )

    async def generate_away_summary(self, operation: op.GenerateAwaySummaryOperation) -> None:
        """Produce a 'while you were away' recap and emit AwaySummaryEvent.

        Dedup: skip if a recap was already appended since the last user turn —
        avoids back-to-back recaps when blur/focus cycles repeat or when
        /recap is run multiple times without new user input.

        Skipped silently when the session is missing or has no content yet.
        Uses the session's fast LLM client; runs non-streaming.
        """
        agent = await self.ensure_agent(operation.session_id)

        if _has_summary_since_last_user_turn(agent.session):
            log_debug(
                f"[AwaySummary] skip (dedup, source={operation.source})",
                debug_type=DebugType.EXECUTION,
            )
            return

        user_messages_snapshot = tuple(agent.session.user_messages)

        async def _runner() -> None:
            await self._run_away_summary_task(operation, user_messages_snapshot=user_messages_snapshot)

        await self.run_background_operation(
            operation_id=operation.id,
            session_id=operation.session_id,
            runner=_runner,
        )

        if operation.source == "auto":
            active = self.get_active_task(operation.id)
            if active is not None:
                self._auto_away_summary_tasks[operation.session_id] = active.task

                def _cleanup(completed: asyncio.Task[None]) -> None:
                    if self._auto_away_summary_tasks.get(operation.session_id) is completed:
                        self._auto_away_summary_tasks.pop(operation.session_id, None)

                active.task.add_done_callback(_cleanup)

    async def _run_away_summary_task(
        self,
        operation: op.GenerateAwaySummaryOperation,
        *,
        user_messages_snapshot: tuple[str, ...],
    ) -> None:
        agent = await self.ensure_agent(operation.session_id)
        clients = self.get_session_llm_clients(operation.session_id)
        fast_client = clients.get_fast_client()

        show_spinner = operation.source == "manual"
        if show_spinner:
            await self._emit_event(events.AwaySummaryStartEvent(session_id=agent.session.id))
        try:
            text = await generate_away_summary(llm_client=fast_client, session=agent.session)
            if not text:
                log_debug(
                    f"[AwaySummary] skip (empty result, source={operation.source})",
                    debug_type=DebugType.EXECUTION,
                )
                return

            if operation.source == "auto" and tuple(agent.session.user_messages) != user_messages_snapshot:
                log_debug(
                    f"[AwaySummary] skip (stale auto result, source={operation.source})",
                    debug_type=DebugType.EXECUTION,
                )
                return
            if _has_summary_since_last_user_turn(agent.session):
                log_debug(
                    f"[AwaySummary] skip (dedup after generation, source={operation.source})",
                    debug_type=DebugType.EXECUTION,
                )
                return

            entry = message.AwaySummaryEntry(text=text, source=operation.source)
            agent.session.append_history([entry])
            await self._emit_event(
                events.AwaySummaryEvent(session_id=agent.session.id, text=text),
            )
        finally:
            if show_spinner:
                await self._emit_event(events.AwaySummaryEndEvent(session_id=agent.session.id))

    async def ask_side_question(self, operation: op.AskSideQuestionOperation) -> None:
        """Answer a `/btw` side question beside whatever the session is doing.

        The answer runs in a bare asyncio task rather than a registered runtime
        task on purpose: a side question must not make the session look busy
        (which would reject the next root operation) and must not be cancelled
        by the Esc interrupt that stops the main task.
        """
        question = operation.question.strip()
        if not question:
            # Guard here, not only in the TUI: any frontend can submit this op.
            await self._emit_event(
                events.NoticeEvent(
                    session_id=operation.session_id,
                    content="/btw needs a question, e.g. `/btw why is this cached?`",
                    is_error=True,
                )
            )
            return

        agent = await self.ensure_agent(operation.session_id)
        request_id = operation.id
        await self._emit_event(
            events.SideQuestionStartEvent(
                session_id=agent.session.id,
                request_id=request_id,
                question=question,
            )
        )
        task = asyncio.create_task(self._run_side_question(agent, question=question, request_id=request_id))
        self._side_question_tasks[request_id] = _PendingSideQuestion(
            session_id=agent.session.id, question=question, task=task
        )

        def _cleanup(completed: asyncio.Task[None]) -> None:
            pending = self._side_question_tasks.get(request_id)
            if pending is not None and pending.task is completed:
                self._side_question_tasks.pop(request_id, None)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                _ = completed.exception()

        task.add_done_callback(_cleanup)

    async def _run_side_question(self, agent: Agent, *, question: str, request_id: str) -> None:
        session = agent.session
        # Owned here so the request record survives a failed call: the viewer
        # still gets a dot showing what went wrong.
        request_log = LLMRequestLog()
        try:
            result = await run_side_question(
                session=session,
                main_profile=agent.profile,
                question=question,
                request_log=request_log,
                hygiene_state=agent.hygiene_state,
            )
        except asyncio.CancelledError:
            # The session was cleared or the runtime is shutting down; whatever
            # owns the pending indicator is going away with it.
            raise
        except Exception as exc:
            log_debug(f"[SideQuestion] failed session={session.id}: {exc}", debug_type=DebugType.EXECUTION)
            append_request_records(session, request_log)
            await self._emit_event(
                events.SideQuestionFailedEvent(
                    session_id=session.id,
                    request_id=request_id,
                    question=question,
                    error=str(exc) or exc.__class__.__name__,
                )
            )
            return

        session.append_history(
            [
                *request_log.ordered_entries,
                message.SideQuestionEntry(
                    question=question,
                    answer=result.answer,
                    cache_hit_rate=result.cache_hit_rate,
                    request_id=result.request_id,
                ),
            ]
        )
        await self._emit_event(
            events.SideQuestionEvent(
                session_id=session.id,
                request_id=request_id,
                question=question,
                answer=result.answer,
                cache_hit_rate=result.cache_hit_rate,
            )
        )

    def cancel_side_questions(self, session_id: str) -> None:
        """Drop a session's pending answers. Called when the session goes away.

        A side question keeps no runtime task, so closing or clearing a session
        would otherwise leave one writing history for a session nobody owns.
        """
        self._cancel_side_questions(session_id)

    def has_running_side_questions(self) -> bool:
        return any(not pending.task.done() for pending in self._side_question_tasks.values())

    async def stop_side_questions(self, session_id: str) -> None:
        pending = {
            request_id: item for request_id, item in self._side_question_tasks.items() if item.session_id == session_id
        }
        self.cancel_side_questions(session_id)
        tasks = [item.task for item in pending.values()]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for (request_id, item), result in zip(pending.items(), results, strict=True):
            if isinstance(result, asyncio.CancelledError) and not item.stop_reported:
                item.stop_reported = True
                await self._emit_event(
                    events.SideQuestionFailedEvent(
                        session_id=session_id, request_id=request_id, question=item.question, error="Cancelled by /stop"
                    )
                )
        failures = [result for result in results if isinstance(result, Exception)]
        if failures:
            raise RuntimeError("Stopping side questions failed: " + "; ".join(str(exc) for exc in failures))

    def _cancel_side_questions(self, session_id: str | None) -> None:
        for pending in list(self._side_question_tasks.values()):
            if session_id is not None and pending.session_id != session_id:
                continue
            if not pending.task.done() and not pending.task.cancelling():
                log_debug(
                    f"[SideQuestion] cancel pending session={pending.session_id}",
                    debug_type=DebugType.EXECUTION,
                )
                pending.task.cancel()

    async def clear_session(self, session_id: str) -> None:
        agent = await self.ensure_agent(session_id)
        await agent.stop_cache_warming("conversation context changed")
        old_session_id = agent.session.id
        self._cancel_prompt_suggestion(old_session_id)
        self._cancel_auto_away_summary(old_session_id)
        self._cancel_side_questions(old_session_id)
        old_runtime = self._get_session_actor(old_session_id)
        if old_runtime is None:
            raise RuntimeError(f"Missing runtime for session {old_session_id}")
        session_clients = self.get_session_llm_clients(old_session_id)
        new_session = Session.create(work_dir=agent.session.work_dir)
        new_session.model_name = agent.session.model_name
        new_session.model_config_name = agent.session.model_config_name
        new_session.model_thinking = agent.session.model_thinking
        new_session.unattended = agent.session.unattended

        new_agent = Agent(
            session=new_session,
            profile=self._model_profile_provider.build_profile(
                session_clients.main,
                work_dir=new_session.work_dir,
                allow_user_interaction=not new_session.unattended,
            ),
            compact_llm_client=session_clients.compact,
            request_user_interaction=self._build_request_user_interaction_callback(session_id=new_session.id),
            model_profile_provider=self._model_profile_provider,
            shell_task_manager=self._shell_task_manager,
            task_manager=self._task_manager,
            peer_control=self._peer_control,
        )

        if not old_runtime.has_lifecycle_pins():
            old_runtime.clear_execution_state()
        new_runtime = self._ensure_session_actor(new_session.id)
        new_runtime.set_llm_clients(session_clients)
        new_runtime.set_agent(new_agent)
        if self._primary_session_id == old_session_id:
            self._primary_session_id = new_session.id

        await self._emit_event(
            events.NoticeEvent(
                session_id=new_agent.session.id,
                content="started new conversation",
            )
        )
        await self._emit_event(
            events.WelcomeEvent(
                session_id=new_agent.session.id,
                work_dir=str(new_agent.session.work_dir),
                llm_config=session_clients.main.get_llm_config(),
                title=new_agent.session.title,
                loaded_skills=get_skill_names_by_location(new_agent.session.work_dir),
                loaded_skill_warnings=get_skill_warnings_by_location(new_agent.session.work_dir),
                loaded_memories=get_existing_memory_paths_by_location(work_dir=new_agent.session.work_dir),
            )
        )

    async def fork_and_switch_session(
        self, session_id: str, new_session_id: str, original_session_short_id: str
    ) -> None:
        """Switch the active session to an already-forked session and replay its history."""
        agent = await self.ensure_agent(session_id)
        await agent.stop_cache_warming("conversation context changed")
        old_session_id = agent.session.id
        self._cancel_auto_away_summary(old_session_id)
        self._cancel_side_questions(old_session_id)
        old_runtime = self._get_session_actor(old_session_id)
        if old_runtime is None:
            raise RuntimeError(f"Missing runtime for session {old_session_id}")
        session_clients = self.get_session_llm_clients(old_session_id)

        new_session = Session.load(new_session_id, work_dir=agent.session.work_dir)

        new_agent = Agent(
            session=new_session,
            profile=self._model_profile_provider.build_profile(
                session_clients.main,
                work_dir=new_session.work_dir,
                allow_user_interaction=not new_session.unattended,
            ),
            compact_llm_client=session_clients.compact,
            request_user_interaction=self._build_request_user_interaction_callback(session_id=new_session.id),
            model_profile_provider=self._model_profile_provider,
            shell_task_manager=self._shell_task_manager,
            task_manager=self._task_manager,
            peer_control=self._peer_control,
        )

        if not old_runtime.has_lifecycle_pins():
            old_runtime.clear_execution_state()
        new_runtime = self._ensure_session_actor(new_session.id)
        new_runtime.set_llm_clients(session_clients)
        new_runtime.set_agent(new_agent)
        if self._primary_session_id == old_session_id:
            self._primary_session_id = new_session.id

        await self._emit_event(
            events.WelcomeEvent(
                session_id=new_agent.session.id,
                work_dir=str(new_agent.session.work_dir),
                llm_config=session_clients.main.get_llm_config(),
                title=new_agent.session.title,
                loaded_skills=get_skill_names_by_location(new_agent.session.work_dir),
                loaded_skill_warnings=get_skill_warnings_by_location(new_agent.session.work_dir),
                loaded_memories=get_existing_memory_paths_by_location(work_dir=new_agent.session.work_dir),
            )
        )

        async for evt in new_agent.replay_history():
            await self._emit_event(evt)

        await self._emit_event(
            events.NoticeEvent(
                session_id=new_agent.session.id,
                content=f"Forked session active. To switch back: `klaude -r {original_session_short_id}`",
                style="fork.notice",
            )
        )

    async def rewind_with_summary(self, operation: op.RewindWithSummaryOperation) -> None:
        """User-facing `/rewind`: summarize the tail into a forked session.

        The summary generation runs as a registered task (it can take a while);
        completion is delivered via ForkSummaryReadyEvent on the CURRENT
        session's stream, and frontends switch themselves over. The session is
        only forked after the summary succeeds, so failures leave nothing
        behind. See ``agent/rewind/AGENTS.md``.
        """
        agent = await self.ensure_agent(operation.session_id)

        task_id = uuid4().hex

        async def _run_with_event_context() -> None:
            with event_publish_context(task_id=task_id):
                try:
                    await self._run_rewind_task(agent, operation, task_id)
                finally:
                    self._remove_task(session_id=operation.session_id, task_id=task_id)

        task: asyncio.Task[None] = asyncio.create_task(_run_with_event_context())
        self._register_task(
            operation_id=operation.id,
            task_id=task_id,
            task=task,
            session_id=operation.session_id,
        )

    @staticmethod
    def _pivot_matches(pivot_item: message.HistoryEvent | None, operation: op.RewindWithSummaryOperation) -> bool:
        """Anchor check: pivots are UserMessages, matched by exact text."""
        return (
            isinstance(pivot_item, message.UserMessage)
            and operation.pivot_text is not None
            and message.join_text_parts(pivot_item.parts) == operation.pivot_text
        )

    async def _run_rewind_task(self, agent: Agent, operation: op.RewindWithSummaryOperation, task_id: str) -> None:
        session_id = operation.session_id
        session = agent.session
        pivot_index = operation.pivot_index
        # Reject up front: queued steering messages would start draining on this
        # session the moment the rewind op finishes — right as the client
        # switches away — and a mid-summary queue drain would mutate the
        # history the summary request reads.
        if agent.steering_count() > 0 or agent.follow_up_count() > 0:
            await self._emit_event(
                events.NoticeEvent(
                    session_id=session_id,
                    content="Rewind unavailable: messages are queued in this session. Drain or clear the queue first.",
                    is_error=True,
                )
            )
            return
        # Resolve the pivot in the SAME view the client's picker indexed: a
        # fresh Session.load off the append-only disk stream. Rebuilding the
        # LIVE list is wrong — rewind truncates and retract drops messages in
        # place, so rebuild is not idempotent on it.
        await session.wait_for_flush()
        loaded = await asyncio.to_thread(Session.load, session.id, work_dir=session.work_dir)
        loaded_view = loaded.conversation_history
        pivot_item = loaded_view[pivot_index] if 0 <= pivot_index < len(loaded_view) else None
        if pivot_index >= 0 and not self._pivot_matches(pivot_item, operation):
            await self._emit_event(
                events.NoticeEvent(
                    session_id=session_id,
                    content="Rewind failed: the selected message no longer matches the session history.",
                    is_error=True,
                )
            )
            return

        await agent.stop_cache_warming("conversation context changed")
        tokens_before = get_last_context_tokens(session)
        request_log = LLMRequestLog()
        try:
            session_clients = self.get_session_llm_clients(session_id)
            result = await run_rewind_summary(
                session=session,
                active_view=loaded_view,
                pivot_index=pivot_index,
                llm_client=session_clients.get_compact_client(),
                main_profile=agent.profile,
                tokens_before=tokens_before,
                request_log=request_log,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_debug(f"[Rewind] summary failed session={session_id}: {exc}", debug_type=DebugType.EXECUTION)
            # No forked session was created, so the record lands in the source
            # session: a failed request still deserves a dot.
            append_request_records(session, request_log)
            await self._emit_event(
                events.NoticeEvent(
                    session_id=session_id,
                    content=f"Rewind failed: {exc}",
                    is_error=True,
                )
            )
            return

        # Copy the kept prefix from the loaded view (fork(until_index=0) only
        # clones metadata); the live list would drag in content the client's
        # picker never saw (compacted-away history).
        new_session = session.fork(until_index=0)
        kept = loaded.copy_history_prefix(until_index=max(0, pivot_index))
        new_session.append_history(
            [
                *kept,
                # The request landed in the NEW session, right before the entry
                # it describes: that is where the viewer draws the dot.
                *request_log.ordered_entries,
                message.ForkSummaryEntry(
                    summary=result.text,
                    source_session_id=session.id,
                    source_pivot_index=pivot_index,
                    source_message_count=result.message_count,
                    tokens_before=result.tokens_before,
                    cache_hit_rate=result.cache_hit_rate,
                    request_id=result.request_id,
                ),
            ]
        )
        await new_session.wait_for_flush()

        if agent.steering_count() > 0 or agent.follow_up_count() > 0:
            await self._emit_event(
                events.NoticeEvent(
                    session_id=session_id,
                    content="Note: messages queued during the rewind will run in the original session. "
                    "Switch back with `klaude -r` to follow them.",
                )
            )

        await self._emit_event(
            events.ForkSummaryReadyEvent(
                session_id=session_id,
                operation_id=operation.id,
                new_session_id=new_session.id,
                original_session_short_id=Session.shortest_unique_prefix(session.id, work_dir=session.work_dir),
            )
        )

        # Suggested next prompt for the landed session. Deliberately bypasses
        # should_suggest()'s early-conversation gate: the new session has no
        # assistant turns yet, but the summary gives the predictor plenty to
        # work with. The event rides the new session's stream; if the TUI
        # switches after it was published, replay restores it from the entry.
        task = asyncio.create_task(
            self._generate_rewind_prompt_suggestion(session_id=new_session.id, work_dir=new_session.work_dir)
        )
        self._prompt_suggestion_tasks[new_session.id] = task

        def _cleanup(completed: asyncio.Task[None]) -> None:
            if self._prompt_suggestion_tasks.get(new_session.id) is completed:
                self._prompt_suggestion_tasks.pop(new_session.id, None)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                _ = completed.exception()

        task.add_done_callback(_cleanup)

    async def _generate_rewind_prompt_suggestion(self, *, session_id: str, work_dir: Path) -> None:
        # Resolve through the runtime so the entry lands on the SAME Session
        # object the live agent uses — fork()'s in-memory copy goes stale once
        # the TUI switches and ensure_agent loads its own instance.
        agent = await self.ensure_agent(session_id, work_dir=work_dir, suppress_welcome=True, defer_replay=True)
        session = agent.session
        try:
            result = await run_prompt_suggestion(session=session, main_profile=agent.profile)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_debug(
                f"[PromptSuggestion] generation failed session={session.id}: {exc}",
                debug_type=DebugType.EXECUTION,
            )
            return
        if result is None or result.suggestion is None:
            return
        session.append_history([message.PromptSuggestionEntry(text=result.suggestion)])
        # Flush before the ready event: the TUI may switch sessions and replay
        # immediately, and replay must include this entry.
        await session.wait_for_flush()
        await self._emit_event(
            events.PromptSuggestionReadyEvent(session_id=session.id, text=result.suggestion),
        )

    async def interrupt(
        self,
        session_id: str,
        *,
        expected_operation_id: str | None = None,
        retract_unanswered_input: bool = False,
        resume_steering: bool = False,
    ) -> bool:
        runtime = self._get_session_actor(session_id)
        if runtime is None:
            return False
        active_root = runtime.snapshot().active_root_task
        if expected_operation_id is not None and (
            active_root is None or active_root.operation_id != expected_operation_id
        ):
            log_debug(
                f"Ignoring stale interrupt for {session_id}: "
                f"expected operation {expected_operation_id}, "
                f"active operation {active_root.operation_id if active_root is not None else None}",
                debug_type=DebugType.EXECUTION,
            )
            return False
        if active_root is not None:
            runtime.cancel_queued_run(active_root.operation_id)
        agent = runtime.get_agent()
        show_notice = True
        retracted_text: str | None = None
        if agent is not None:
            agent.session.finish_turn("interrupted", reason="user_interrupt")
            if not resume_steering:
                agent.session.runtime.control = SessionControl(paused=True, reason="user_interrupt")
                agent.session.persist_runtime()
            for evt in agent.on_interrupt():
                await self._emit_event(evt)
            show_notice = agent.last_interrupt_show_notice
            if retract_unanswered_input:
                retracted_text = agent.retract_interrupted_user_message()

        await self._emit_event(
            events.InterruptEvent(session_id=session_id, show_notice=show_notice, resume_follow_ups=resume_steering)
        )
        if retracted_text is not None:
            # After InterruptEvent so the display's tape filter can hide the
            # whole turn (user message through interrupt) in one contiguous span.
            await self._emit_event(events.UserMessageRetractedEvent(session_id=session_id, content=retracted_text))

        tasks_to_cancel = self._cancel_tasks_for_sessions({session_id})

        log_debug(
            f"Interrupting {len(tasks_to_cancel)} task(s) for: {session_id}",
            debug_type=DebugType.EXECUTION,
        )

        for _task_id, task in tasks_to_cancel:
            task.cancel()
        pending_tasks = [task for _task_id, task in tasks_to_cancel if not task.done()]
        if not pending_tasks:
            return True
        try:
            _ = await asyncio.wait_for(
                asyncio.gather(*pending_tasks, return_exceptions=True),
                timeout=2.0,
            )
        except TimeoutError:
            log_debug(
                f"Interrupt timeout while waiting task cancellation for: {session_id}",
                debug_type=DebugType.EXECUTION,
            )
        return True

    async def _run_agent_task(
        self,
        agent: Agent,
        user_input: message.UserInputPayload,
        task_id: str,
        session_id: str,
    ) -> None:
        try:
            log_debug(
                f"Starting agent task {task_id} for session {session_id}",
                debug_type=DebugType.EXECUTION,
            )

            async def _runner(
                state: SubAgentState,
                record_session_id: Callable[[str], None] | None,
            ) -> SubAgentResult:
                if agent.session.sub_agent_state is not None or agent.session.parent_session_id is not None:
                    raise RuntimeError("Sub-agents cannot spawn nested sub-agents")
                launcher = self._sub_agent_launcher
                if launcher is None:
                    raise RuntimeError("Sub-agent launcher is not wired")
                task = await launcher.start_sub_agent(agent, state, record_session_id=record_session_id)
                return SubAgentResult(
                    task_result=f"Agent task_id={task.ref.task_id}; session_id={task.ref.session_id}; status={task.status}. Use ManageTasks wait/output for the final report.",
                    session_id=task.ref.session_id or "",
                    task_id=task.ref.task_id,
                )

            partial = False
            async for event in agent.run_task(user_input, run_subtask=_runner):
                if isinstance(event, events.ErrorEvent) and not event.can_retry:
                    agent.session.runtime.error = SessionError(message=event.error_message)
                    agent.session.finish_turn("failed")
                elif isinstance(event, events.TaskMetadataEvent):
                    partial = event.is_partial
                elif isinstance(event, events.TaskFinishEvent):
                    if partial:
                        agent.session.finish_turn("interrupted", reason="input_cancelled")
                    else:
                        agent.session.finish_turn(
                            "interrupted" if events.is_cancelled_task_result(event.task_result) else "succeeded"
                        )
                await self._emit_event(event)
                if isinstance(event, events.TaskStartEvent):
                    actor = self._get_session_actor(session_id)
                    if actor is not None:
                        warn = actor.consume_pending_model_fallback_warn()
                        if warn is not None:
                            await self._emit_event(warn)

            # Task completed normally — predict the user's next prompt in the
            # background. Cancelled implicitly when the next user turn starts.
            if agent.session.runtime.error is None:
                self._schedule_prompt_suggestion(agent)

        except asyncio.CancelledError:
            agent.session.finish_turn("interrupted", reason="user_interrupt")
            log_debug(
                f"Agent task {task_id} was cancelled",
                debug_type=DebugType.EXECUTION,
            )
            await self._emit_event(events.TaskFinishEvent(session_id=session_id, task_result="task cancelled"))

        except Exception as e:
            agent.session.runtime.error = SessionError(message=str(e))
            agent.session.finish_turn("failed")
            log_debug(
                f"Agent task {task_id} failed: {e!s}",
                debug_type=DebugType.EXECUTION,
            )
            log_debug(traceback.format_exc(), debug_type=DebugType.EXECUTION)
            await self._emit_event(
                events.ErrorEvent(
                    error_message=f"Agent task failed: [{e.__class__.__name__}] {e!s} {traceback.format_exc()}",
                    can_retry=False,
                    session_id=session_id,
                )
            )
        finally:
            self._remove_task(session_id=session_id, task_id=task_id)
            if not self._should_refresh_session_title_during_task(session_id):
                self._schedule_session_title_refresh(agent.session)
            log_debug(
                f"Cleaned up agent task {task_id}",
                debug_type=DebugType.EXECUTION,
            )

    async def _run_bash_task(self, *, session: Session, command: str, task_id: str, session_id: str) -> None:
        try:
            await run_bash_command(
                emit_event=self._emit_event,
                session=session,
                session_id=session_id,
                command=command,
            )
            session.finish_turn("succeeded")
        except asyncio.CancelledError:
            session.finish_turn("interrupted", reason="user_interrupt")
            raise
        except Exception as exc:
            session.runtime.error = SessionError(message=str(exc))
            session.finish_turn("failed")
            raise
        finally:
            self._remove_task(session_id=session_id, task_id=task_id)

    async def _run_compaction_task(
        self,
        agent: Agent,
        operation: op.CompactSessionOperation,
        task_id: str,
        session_id: str,
    ) -> None:
        cancel_event = asyncio.Event()
        reason = operation.reason
        # One log across the fallback retries: every attempt gets a record, and
        # the records outlive a failure so the viewer can still show the dot.
        request_log = LLMRequestLog()
        try:
            await agent.stop_cache_warming("conversation context changed")
            await self._emit_event(events.CompactionStartEvent(session_id=session_id, reason=reason))
            log_debug(f"[Compact:{reason}] start", debug_type=DebugType.RESPONSE)
            session_clients = self.get_session_llm_clients(session_id)
            while True:
                compact_client = session_clients.get_compact_client()
                try:
                    result = await run_compaction(
                        session=agent.session,
                        reason=CompactionReason(reason),
                        focus=operation.focus,
                        llm_client=compact_client,
                        llm_config=compact_client.get_llm_config(),
                        cancel=cancel_event,
                        main_profile=agent.profile,
                        request_log=request_log,
                        hygiene_state=agent.hygiene_state,
                    )
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    fallback = fallback_llm_client(compact_client, str(exc))
                    if fallback is None:
                        raise
                    entry, fallback_event = build_fallback_model_config_warn(
                        session_id=session_id,
                        fallback=fallback,
                        error_message=str(exc),
                    )
                    agent.session.append_history([entry])
                    if session_clients.compact is None and compact_client is session_clients.main:
                        agent.set_model_profile(
                            self._model_profile_provider.build_profile(
                                compact_client,
                                work_dir=agent.session.work_dir,
                                allow_user_interaction=not agent.session.unattended,
                            )
                        )
                    await self._emit_event(fallback_event)
            compaction_entry = result.to_entry(
                first_kept_line=agent.session.line_index_of(result.first_kept_index),
            )
            log_debug(f"[Compact:{reason}] result", str(compaction_entry), debug_type=DebugType.RESPONSE)
            reset_attachment_loaded_flags(agent.session.file_tracker)
            agent.session.append_history([*request_log.ordered_entries, compaction_entry])
            await self._emit_event(
                events.CompactionEndEvent(
                    session_id=session_id,
                    reason=reason,
                    aborted=False,
                    will_retry=operation.will_retry,
                    tokens_before=result.tokens_before,
                    kept_from_index=result.first_kept_index,
                    summary=result.summary,
                    kept_items_brief=result.kept_items_brief,
                )
            )
            if result.fork_event is not None:
                await self._emit_event(result.fork_event)
        except asyncio.CancelledError:
            cancel_event.set()
            append_request_records(agent.session, request_log)
            await self._emit_event(
                events.CompactionEndEvent(
                    session_id=session_id,
                    reason=reason,
                    aborted=True,
                    will_retry=operation.will_retry,
                )
            )
            raise
        except Exception as exc:
            log_debug(
                f"[Compact:{reason}] error",
                str(exc.__class__.__name__),
                str(exc),
                traceback.format_exc(),
                debug_type=DebugType.RESPONSE,
            )
            append_request_records(agent.session, request_log)
            await self._emit_event(
                events.CompactionEndEvent(
                    session_id=session_id,
                    reason=reason,
                    aborted=True,
                    will_retry=operation.will_retry,
                )
            )
            await self._emit_event(
                events.ErrorEvent(
                    error_message=f"Compaction failed: {exc!s}",
                    can_retry=False,
                    session_id=session_id,
                )
            )
        finally:
            self._remove_task(session_id=session_id, task_id=task_id)
