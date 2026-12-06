"""OpenAI Responses API WebSocket v2 transport with incremental continuation and graceful interrupt."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import AsyncIterator, Callable
from typing import Any, cast
from urllib.parse import urlparse, urlunparse

from openai._models import construct_type_unchecked
from openai.types import responses
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus, WebSocketException

from klaude_code.const import LLM_HTTP_TIMEOUT_CONNECT
from klaude_code.llm.http import _create_ssl_context, is_openai_official_base_url
from klaude_code.log import DebugType, log_debug

RESPONSES_WEBSOCKETS_BETA_HEADER = "responses_websockets=2026-02-06"
_WS_CONNECT_ATTEMPT_LIMIT = 2


class WebSocketFallbackRequired(Exception):
    """Raised when WebSocket transport cannot serve a turn and caller should fall back to HTTP SSE."""

    def __init__(self, reason: str, *, permanent: bool = False) -> None:
        super().__init__(reason)
        self.permanent = permanent


def responses_websocket_enabled(base_url: str | None) -> bool:
    """Return True when Responses WebSocket v2 should be attempted for ``base_url``."""
    raw = os.environ.get("KLAUDE_OPENAI_WEBSOCKET")
    if raw is not None:
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return is_openai_official_base_url(base_url)


def build_responses_ws_url(base_url: str | None) -> str:
    """Convert an OpenAI Responses HTTP base URL to its ``wss://.../responses`` endpoint."""
    raw = (base_url or "https://api.openai.com/v1").rstrip("/")
    parsed = urlparse(raw)
    scheme = "wss" if parsed.scheme in {"https", "wss", ""} else "ws"
    path = parsed.path.rstrip("/")
    if not path.endswith("/responses"):
        path = f"{path}/responses"
    return urlunparse((scheme, parsed.netloc, path, "", parsed.query, ""))


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _request_signature(payload: dict[str, Any]) -> str:
    sig_fields = {
        key: value
        for key, value in payload.items()
        if key not in {"input", "previous_response_id", "stream", "generate"}
    }
    return _canonical_json(sig_fields)


def _compute_incremental_delta(
    previous_items: list[Any],
    current_items: list[Any],
) -> list[Any] | None:
    """Return trailing items when ``current_items`` is a strict prefix extension of ``previous_items``."""
    if not previous_items or len(current_items) <= len(previous_items):
        return None
    for old_item, new_item in zip(previous_items, current_items, strict=False):
        if _canonical_json(old_item) != _canonical_json(new_item):
            return None
    return current_items[len(previous_items) :]


def _order_ws_frame(frame: dict[str, Any]) -> dict[str, Any]:
    """Place routing fields first so gateways do not scan multi-MB input before routing."""
    ordered: dict[str, Any] = {}
    for key in ("type", "model", "service_tier", "store", "previous_response_id", "prompt_cache_key", "generate"):
        if key in frame:
            ordered[key] = frame[key]
    for key, value in frame.items():
        if key not in ordered:
            ordered[key] = value
    return ordered


def _parse_ws_event(raw_data: dict[str, Any]) -> responses.ResponseStreamEvent:
    return cast(
        responses.ResponseStreamEvent,
        construct_type_unchecked(value=raw_data, type_=cast(Any, responses.ResponseStreamEvent)),
    )


class ResponsesWebSocketStream:
    """Async iterable over Responses API events from a single WebSocket v2 turn."""

    def __init__(
        self,
        session: ResponsesWebSocketSession,
        conn: ClientConnection,
        *,
        full_input: list[Any],
        signature: str,
        initial_events: list[dict[str, Any]] | None = None,
    ) -> None:
        self._session = session
        self._conn = conn
        self._full_input = list(full_input)
        self._signature = signature
        self._initial_events = list(initial_events or ())
        self._response_id: str | None = None
        self._output_items: list[Any] = []
        self._closed = False
        self._interrupt_requested = False

    @property
    def supports_mid_stream_interrupt(self) -> bool:
        return True

    async def request_interrupt(self) -> bool:
        """Send ``response.interrupt`` to discard partial items cleanly without closing the socket."""
        if self._closed or self._interrupt_requested or not self._response_id:
            return False
        self._interrupt_requested = True
        frame = {
            "type": "response.interrupt",
            "response_id": self._response_id,
            "mode": "discard_partial_items",
        }
        try:
            log_debug("[ws.send]", json.dumps(frame), debug_type=DebugType.LLM_STREAM)
            await self._conn.send(json.dumps(frame, ensure_ascii=False))
            return True
        except (WebSocketException, OSError):
            return False

    async def close(self) -> None:
        self._closed = True

    def __aiter__(self) -> AsyncIterator[responses.ResponseStreamEvent]:
        return self._iterate()

    async def _next_raw_event(self) -> dict[str, Any] | None:
        if self._initial_events:
            return self._initial_events.pop(0)
        raw = await self._conn.recv()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return None
        return cast(dict[str, Any], parsed)

    async def _iterate(self) -> AsyncIterator[responses.ResponseStreamEvent]:
        completed_cleanly = False
        try:
            while not self._closed:
                try:
                    data = await self._next_raw_event()
                except (WebSocketException, OSError):
                    await self._session.invalidate_connection(self._conn)
                    raise
                if data is None:
                    continue

                event_type = data.get("type")
                if event_type == "response.created":
                    resp = data.get("response")
                    if isinstance(resp, dict) and isinstance(resp.get("id"), str):
                        self._response_id = resp["id"]
                elif event_type == "response.output_item.done":
                    item = data.get("item")
                    if isinstance(item, dict):
                        self._output_items.append(item)
                elif event_type in {"response.interrupt.accepted", "response.interrupt.failed"}:
                    log_debug(f"[{event_type}]", json.dumps(data, ensure_ascii=False), debug_type=DebugType.LLM_STREAM)
                    # Wait for the terminal response.incomplete/response.completed frame.
                    continue
                elif event_type in {"codex.rate_limits", "responsesapi.websocket_timing", "response.metadata"}:
                    log_debug(f"[{event_type}]", json.dumps(data, ensure_ascii=False), debug_type=DebugType.LLM_STREAM)
                    continue

                if event_type in {"response.completed", "response.incomplete"}:
                    completed_cleanly = True
                    resp = data.get("response")
                    if isinstance(resp, dict):
                        resp_id = resp.get("id") if isinstance(resp.get("id"), str) else self._response_id
                        output = resp.get("output")
                        output_items = list(output) if isinstance(output, list) else self._output_items
                        if resp_id:
                            self._session.record_turn_baseline(
                                self._conn,
                                response_id=resp_id,
                                signature=self._signature,
                                full_input=[*self._full_input, *output_items],
                            )
                    yield _parse_ws_event(data)
                    break

                if event_type in {"response.failed", "error"}:
                    error_obj = data.get("error") if isinstance(data.get("error"), dict) else data
                    code = error_obj.get("code") if isinstance(error_obj, dict) else None
                    if code in {"websocket_connection_limit_reached", "previous_response_not_found"}:
                        await self._session.invalidate_connection(self._conn)
                    yield _parse_ws_event(data)
                    break

                yield _parse_ws_event(data)
        finally:
            self._closed = True
            if not completed_cleanly:
                await self._session.invalidate_connection(self._conn)


class ResponsesWebSocketSession:
    """Manages one persistent WebSocket v2 connection with same-connection incremental state."""

    def __init__(
        self,
        *,
        base_url: str | None,
        get_headers: Callable[[dict[str, str] | None], dict[str, str]],
    ) -> None:
        self._ws_url = build_responses_ws_url(base_url)
        self._get_headers = get_headers
        self._lock = asyncio.Lock()
        self._conn: ClientConnection | None = None
        self._disabled: bool = False
        self._consecutive_failures: int = 0
        self._last_response_id: str | None = None
        self._last_signature: str | None = None
        self._last_full_input: list[Any] = []

    @property
    def is_disabled(self) -> bool:
        return self._disabled

    def disable(self) -> None:
        self._disabled = True
        self._clear_baseline()

    def _clear_baseline(self) -> None:
        self._last_response_id = None
        self._last_signature = None
        self._last_full_input = []

    def record_turn_baseline(
        self,
        conn: ClientConnection,
        *,
        response_id: str,
        signature: str,
        full_input: list[Any],
    ) -> None:
        if conn is not self._conn:
            return
        self._last_response_id = response_id
        self._last_signature = signature
        self._last_full_input = list(full_input)

    async def invalidate_connection(self, conn: ClientConnection | None = None) -> None:
        target = conn or self._conn
        if target is None:
            return
        if target is self._conn:
            self._conn = None
            self._clear_baseline()
        with contextlib.suppress(Exception):
            await target.close()

    async def _ensure_connected(self, extra_headers: dict[str, str] | None = None) -> ClientConnection:
        if self._conn is not None:
            state_name = getattr(getattr(self._conn, "state", None), "name", "")
            if state_name == "OPEN":
                return self._conn
            await self.invalidate_connection(self._conn)

        headers = self._get_headers(extra_headers)
        headers["OpenAI-Beta"] = RESPONSES_WEBSOCKETS_BETA_HEADER
        ssl_ctx = _create_ssl_context() if self._ws_url.startswith("wss://") else None
        try:
            conn = await connect(
                self._ws_url,
                additional_headers=headers,
                compression="deflate",
                open_timeout=LLM_HTTP_TIMEOUT_CONNECT,
                max_size=None,
                ssl=ssl_ctx,
            )
        except InvalidStatus as exc:
            status_code = getattr(exc.response, "status_code", None)
            if status_code in {400, 403, 404, 426}:
                self.disable()
                raise WebSocketFallbackRequired(
                    f"WebSocket handshake rejected with HTTP {status_code}",
                    permanent=True,
                ) from exc
            self._consecutive_failures += 1
            raise WebSocketFallbackRequired(
                f"WebSocket handshake failed with HTTP {status_code}",
                permanent=self._consecutive_failures >= _WS_CONNECT_ATTEMPT_LIMIT,
            ) from exc
        except (WebSocketException, OSError, TimeoutError) as exc:
            self._consecutive_failures += 1
            if self._consecutive_failures >= _WS_CONNECT_ATTEMPT_LIMIT:
                self.disable()
            raise WebSocketFallbackRequired(
                f"WebSocket connection failed: {exc}",
                permanent=self._disabled,
            ) from exc

        self._conn = conn
        self._consecutive_failures = 0
        self._clear_baseline()
        return conn

    async def prewarm(
        self,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> str | None:
        """Send a ``generate: false`` prewarm frame to prime the socket and return its response_id."""
        if self._disabled:
            return None
        async with self._lock:
            conn = await self._ensure_connected(extra_headers)
            full_input = list(payload.get("input") or [])
            signature = _request_signature(payload)
            frame = _order_ws_frame({"type": "response.create", **payload, "generate": False})
            frame.pop("stream", None)
            await conn.send(json.dumps(frame, ensure_ascii=False))
            while True:
                raw = await conn.recv()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    continue
                ev_type = data.get("type")
                if ev_type == "response.completed":
                    resp = data.get("response")
                    resp_id = resp.get("id") if isinstance(resp, dict) and isinstance(resp.get("id"), str) else None
                    if resp_id:
                        self.record_turn_baseline(
                            conn,
                            response_id=resp_id,
                            signature=signature,
                            full_input=full_input,
                        )
                    return resp_id
                if ev_type in {"response.failed", "error"}:
                    await self.invalidate_connection(conn)
                    return None

    async def start_turn(
        self,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> ResponsesWebSocketStream:
        """Send ``response.create`` (incremental if baseline matches) and return an event stream."""
        if self._disabled:
            raise WebSocketFallbackRequired("WebSocket disabled for this client", permanent=True)

        async with self._lock:
            full_input = list(payload.get("input") or [])
            signature = _request_signature(payload)

            for attempt in range(2):
                conn = await self._ensure_connected(extra_headers)
                incremental_delta: list[Any] | None = None
                if attempt == 0 and self._last_response_id is not None and self._last_signature == signature:
                    incremental_delta = _compute_incremental_delta(self._last_full_input, full_input)

                frame_body: dict[str, Any] = {key: value for key, value in payload.items() if key != "stream"}
                if incremental_delta is not None and self._last_response_id is not None:
                    frame_body["previous_response_id"] = self._last_response_id
                    frame_body["input"] = incremental_delta
                else:
                    frame_body.pop("previous_response_id", None)
                    frame_body["input"] = full_input

                frame = _order_ws_frame({"type": "response.create", **frame_body})
                try:
                    await conn.send(json.dumps(frame, ensure_ascii=False))
                    # Peek first frame to catch stale socket / previous_response_not_found before streaming starts.
                    raw = await asyncio.wait_for(conn.recv(), timeout=LLM_HTTP_TIMEOUT_CONNECT)
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8", errors="replace")
                    first = json.loads(raw)
                except (WebSocketException, OSError, TimeoutError, ValueError) as exc:
                    await self.invalidate_connection(conn)
                    if attempt == 0:
                        continue
                    self._consecutive_failures += 1
                    if self._consecutive_failures >= _WS_CONNECT_ATTEMPT_LIMIT:
                        self.disable()
                    raise WebSocketFallbackRequired(
                        f"WebSocket send/recv failed before first event: {exc}",
                        permanent=self._disabled,
                    ) from exc

                if isinstance(first, dict) and first.get("type") in {"error", "response.failed"}:
                    err_obj = first.get("error") if isinstance(first.get("error"), dict) else first
                    code = err_obj.get("code") if isinstance(err_obj, dict) else None
                    if attempt == 0 and code in {"previous_response_not_found", "websocket_connection_limit_reached"}:
                        await self.invalidate_connection(conn)
                        continue
                    if attempt == 0 and incremental_delta is not None:
                        await self.invalidate_connection(conn)
                        continue

                initial = [cast(dict[str, Any], first)] if isinstance(first, dict) else []
                return ResponsesWebSocketStream(
                    self,
                    conn,
                    full_input=full_input,
                    signature=signature,
                    initial_events=initial,
                )

        raise WebSocketFallbackRequired("WebSocket retries exhausted", permanent=False)
