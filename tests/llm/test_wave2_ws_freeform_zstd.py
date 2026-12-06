from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import httpx
import websockets
import zstandard as zstd
from openai._models import construct_type_unchecked
from openai.types import responses

from klaude_code.llm.http import _ZstdRequestTransport
from klaude_code.llm.openai_responses.client import ResponsesLLMStream, build_payload
from klaude_code.llm.openai_responses.input import convert_history_to_input, convert_tool_schema
from klaude_code.llm.openai_responses.websocket import (
    RESPONSES_WEBSOCKETS_BETA_HEADER,
    ResponsesWebSocketSession,
    WebSocketFallbackRequired,
    build_responses_ws_url,
)
from klaude_code.llm.usage import MetadataTracker
from klaude_code.protocol import llm_param, message, tools
from klaude_code.tool.core.context import TodoContext, ToolContext
from klaude_code.tool.file.apply_patch_tool import ApplyPatchTool


def test_freeform_apply_patch_schema_and_round_trip(tmp_path) -> None:
    schema = ApplyPatchTool.schema()
    assert schema.freeform_format is not None
    assert schema.freeform_format.syntax == "lark"

    custom_wire = convert_tool_schema([schema], enable_freeform=True)
    assert len(custom_wire) == 1
    assert cast(dict[str, Any], custom_wire[0])["type"] == "custom"
    assert cast(dict[str, Any], custom_wire[0])["format"]["syntax"] == "lark"

    fn_wire = convert_tool_schema([schema], enable_freeform=False)
    assert cast(dict[str, Any], fn_wire[0])["type"] == "function"

    # Parse a ResponseCustomToolCall stream event -> dual JSON + custom_input storage
    raw_patch = "*** Begin Patch\n*** Add File: hi.txt\n+hello\n*** End Patch\n"
    events = [
        cast(
            responses.ResponseStreamEvent,
            construct_type_unchecked(
                value={
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "sequence_number": 1,
                    "item": {
                        "type": "custom_tool_call",
                        "id": "ct_1",
                        "call_id": "call_1",
                        "name": tools.APPLY_PATCH,
                        "input": raw_patch,
                    },
                },
                type_=cast(Any, responses.ResponseStreamEvent),
            ),
        ),
        cast(
            responses.ResponseStreamEvent,
            construct_type_unchecked(
                value={
                    "type": "response.completed",
                    "sequence_number": 2,
                    "response": {"id": "resp_1", "created_at": 0, "status": "completed", "output": []},
                },
                type_=cast(Any, responses.ResponseStreamEvent),
            ),
        ),
    ]

    async def _collect() -> list[message.LLMStreamItem]:
        async def _iter() -> Any:
            for ev in events:
                yield ev

        stream = ResponsesLLMStream(
            _iter(),
            param=llm_param.LLMCallParameter(input=[], model_id="gpt-5.4", tools=[schema]),
            metadata_tracker=MetadataTracker(),
        )
        return [item async for item in stream]

    items = asyncio.run(_collect())
    assistant = next(item for item in items if isinstance(item, message.AssistantMessage))
    call_part = next(part for part in assistant.parts if isinstance(part, message.ToolCallPart))
    assert call_part.custom_input == raw_patch
    assert json.loads(call_part.arguments_json) == {"patch": raw_patch}

    # Replay back to Responses wire input uses custom_tool_call + custom_tool_call_output
    history: list[message.Message] = [
        assistant,
        message.ToolResultMessage(call_id="call_1", tool_name=tools.APPLY_PATCH, status="success", output_text="Done"),
    ]
    wire_history = cast(
        list[dict[str, Any]], convert_history_to_input(history, model_name="gpt-5.4", enable_freeform=True)
    )
    assert wire_history[0]["type"] == "custom_tool_call"
    assert wire_history[0]["input"] == raw_patch
    assert wire_history[1]["type"] == "custom_tool_call_output"
    assert wire_history[1]["output"] == "Done"

    # ApplyPatchTool directly accepts raw freeform patch text
    ctx = ToolContext(
        file_tracker={},
        todo_context=TodoContext(get_todos=lambda: [], set_todos=lambda _todos: None),
        session_id="s1",
        work_dir=tmp_path,
    )
    res = asyncio.run(ApplyPatchTool.call(raw_patch, ctx))
    assert res.status == "success"
    assert (tmp_path / "hi.txt").read_text(encoding="utf-8") == "hello"


def test_routing_fields_ordered_first_and_zstd_request_compression() -> None:
    payload = build_payload(
        llm_param.LLMCallParameter(
            input=[message.UserMessage(parts=[message.TextPart(text="hello")])],
            model_id="gpt-5.4",
            service_tier="priority",
            session_id="s1",
            tools=[ApplyPatchTool.schema()],
        )
    )
    keys = list(payload.keys())
    assert keys.index("model") < keys.index("input")
    assert keys.index("service_tier") < keys.index("input")
    assert keys.index("tools") < keys.index("input")

    captured: list[httpx.Request] = []

    class _MockTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"ok": True})

    transport = _ZstdRequestTransport(_MockTransport())
    big_json = json.dumps({"model": "gpt-5.4", "input": "x" * 4096}).encode("utf-8")
    req = httpx.Request("POST", "https://api.openai.com/v1/responses", content=big_json)
    asyncio.run(transport.handle_async_request(req))
    assert len(captured) == 1
    assert captured[0].headers.get("content-encoding") == "zstd"
    decompressed = zstd.ZstdDecompressor().decompress(captured[0].content)
    assert decompressed == big_json


def test_responses_websocket_incremental_prewarm_and_interrupt() -> None:
    assert build_responses_ws_url("https://api.openai.com/v1") == "wss://api.openai.com/v1/responses"
    assert build_responses_ws_url("http://127.0.0.1:9999/v1") == "ws://127.0.0.1:9999/v1/responses"

    received_frames: list[dict[str, Any]] = []
    received_headers: dict[str, str] = {}

    async def _run() -> None:
        async def _handler(ws: Any) -> None:
            req_headers = ws.request.headers
            received_headers["beta"] = req_headers.get("OpenAI-Beta", "")
            received_headers["auth"] = req_headers.get("Authorization", "")
            async for raw in ws:
                frame = json.loads(raw)
                received_frames.append(frame)
                if frame["type"] == "response.create" and frame.get("generate") is False:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "response.completed",
                                "sequence_number": 1,
                                "response": {
                                    "id": "resp_prewarm",
                                    "created_at": 0,
                                    "status": "completed",
                                    "output": [],
                                },
                            }
                        )
                    )
                elif frame["type"] == "response.create":
                    resp_id = "resp_turn1" if len(received_frames) == 2 else "resp_turn2"
                    await ws.send(
                        json.dumps(
                            {
                                "type": "response.created",
                                "sequence_number": 1,
                                "response": {"id": resp_id, "created_at": 0, "status": "in_progress", "output": []},
                            }
                        )
                    )
                    if resp_id == "resp_turn1":
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "response.output_text.delta",
                                    "output_index": 0,
                                    "content_index": 0,
                                    "sequence_number": 2,
                                    "delta": "hi",
                                }
                            )
                        )
                        out_item = {
                            "type": "message",
                            "id": "msg_1",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "hi", "annotations": []}],
                        }
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "response.output_item.done",
                                    "output_index": 0,
                                    "sequence_number": 3,
                                    "item": out_item,
                                }
                            )
                        )
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "response.completed",
                                    "sequence_number": 4,
                                    "response": {
                                        "id": resp_id,
                                        "created_at": 0,
                                        "status": "completed",
                                        "output": [out_item],
                                    },
                                }
                            )
                        )
                    else:
                        # Turn 2 waits for response.interrupt
                        interrupt_raw = await ws.recv()
                        interrupt_frame = json.loads(interrupt_raw)
                        received_frames.append(interrupt_frame)
                        await ws.send(json.dumps({"type": "response.interrupt.accepted", "response_id": resp_id}))
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "response.incomplete",
                                    "sequence_number": 2,
                                    "response": {
                                        "id": resp_id,
                                        "created_at": 0,
                                        "status": "incomplete",
                                        "incomplete_details": {"reason": "cancelled"},
                                        "output": [],
                                    },
                                }
                            )
                        )

        async with websockets.serve(_handler, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            ws_session = ResponsesWebSocketSession(
                base_url=f"http://127.0.0.1:{port}/v1",
                get_headers=lambda extra: {"Authorization": "Bearer tok_test", **(extra or {})},
            )
            base_payload = {
                "model": "gpt-5.4",
                "store": False,
                "instructions": "sys",
                "tools": [],
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "p0"}]}],
            }
            prewarm_id = await ws_session.prewarm(base_payload)
            assert prewarm_id == "resp_prewarm"
            assert received_headers["beta"] == RESPONSES_WEBSOCKETS_BETA_HEADER
            assert received_headers["auth"] == "Bearer tok_test"

            # Turn 1 extends prewarm input -> should send incremental delta + previous_response_id
            turn1_payload = {
                **base_payload,
                "input": [
                    *base_payload["input"],
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "p1"}]},
                ],
            }
            stream1 = await ws_session.start_turn(turn1_payload)
            events1 = [ev async for ev in stream1]
            assert any(ev.type == "response.completed" for ev in events1)
            assert received_frames[1]["previous_response_id"] == "resp_prewarm"
            assert len(received_frames[1]["input"]) == 1

            # Turn 2 triggers mid-stream response.interrupt cleanly
            turn2_payload = {
                **base_payload,
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fresh"}]}],
            }
            stream2 = await ws_session.start_turn(turn2_payload)
            it = aiter(stream2)
            first = await anext(it)
            assert first.type == "response.created"
            assert await stream2.request_interrupt() is True
            rest = [ev async for ev in it]
            assert any(ev.type == "response.incomplete" for ev in rest)
            assert received_frames[-1] == {
                "type": "response.interrupt",
                "response_id": "resp_turn2",
                "mode": "discard_partial_items",
            }
            await ws_session.invalidate_connection()

    asyncio.run(_run())


def test_responses_websocket_426_triggers_permanent_http_fallback() -> None:
    async def _run() -> None:
        async def _reject_426(_connection: Any, _request: Any) -> Any:
            return websockets.http11.Response(426, "Upgrade Required", websockets.Headers())

        async def _noop(_ws: Any) -> None:
            return None

        async with websockets.serve(_noop, "127.0.0.1", 0, process_request=_reject_426) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            ws_session = ResponsesWebSocketSession(
                base_url=f"http://127.0.0.1:{port}/v1",
                get_headers=lambda extra: dict(extra or {}),
            )
            try:
                await ws_session.start_turn({"model": "gpt-5.4", "input": []})
                raise AssertionError("expected WebSocketFallbackRequired")
            except WebSocketFallbackRequired as exc:
                assert exc.permanent is True
                assert ws_session.is_disabled is True

    asyncio.run(_run())


def test_ws_busy_lease_falls_back_to_sse_and_normal_text_hits_incremental() -> None:
    from klaude_code.llm.openai_responses.websocket import _compute_incremental_delta

    # Server raw output includes id/status/annotations; client replay omits them.
    prev = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "hello", "annotations": []}],
        },
    ]
    curr = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hello"}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "next"}]},
    ]
    delta = _compute_incremental_delta(prev, curr)
    assert delta == [curr[-1]]

    async def _run() -> None:
        async def _handler(ws: Any) -> None:
            raw = await ws.recv()
            assert raw
            await ws.send(json.dumps({"type": "response.created", "response": {"id": "resp_busy", "output": []}}))
            await asyncio.sleep(0.05)
            await ws.send(json.dumps({"type": "response.completed", "response": {"id": "resp_busy", "output": []}}))

        async with websockets.serve(_handler, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            ws_session = ResponsesWebSocketSession(
                base_url=f"http://127.0.0.1:{port}/v1",
                get_headers=lambda extra: dict(extra or {}),
            )
            stream1 = await ws_session.start_turn({"model": "gpt-5.4", "input": []})
            # Concurrent caller must immediately get non-permanent SSE fallback while stream1 holds lease.
            try:
                await ws_session.start_turn({"model": "gpt-5.4", "input": []})
                raise AssertionError("expected busy fallback")
            except WebSocketFallbackRequired as exc:
                assert exc.permanent is False
                assert ws_session.is_disabled is False
            events = [ev async for ev in stream1]
            assert any(ev.type == "response.completed" for ev in events)
            await ws_session.aclose()

    asyncio.run(_run())


def test_openai_base_url_env_disables_official_ws(monkeypatch: Any) -> None:
    from klaude_code.llm.openai_responses.client import ResponsesClient

    monkeypatch.delenv("KLAUDE_OPENAI_WEBSOCKET", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://enterprise-gateway.internal/v1")
    client = ResponsesClient(
        llm_param.LLMConfigParameter(
            protocol=llm_param.LLMClientProtocol.RESPONSES,
            model_id="gpt-5.4",
            api_key="sk-test",
            base_url=None,
        )
    )
    assert client._ws_session is None


def test_parse_responses_stream_interrupted_discards_partial_text_without_error() -> None:
    from openai._models import construct_type_unchecked
    from openai.types import responses as oai_responses

    from klaude_code.llm.openai_responses.client import ResponsesStreamStateManager, parse_responses_stream
    from klaude_code.llm.usage import MetadataTracker

    raw_events = [
        {"type": "response.created", "response": {"id": "resp_int", "status": "in_progress", "output": []}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"id": "msg_0", "type": "message", "role": "assistant", "status": "in_progress", "content": []},
        },
        {
            "type": "response.output_text.delta",
            "item_id": "msg_0",
            "output_index": 0,
            "content_index": 0,
            "delta": "partial discarded",
        },
        {
            "type": "response.incomplete",
            "response": {
                "id": "resp_int",
                "status": "incomplete",
                "incomplete_details": {"reason": "interrupted"},
                "output": [],
            },
        },
    ]

    async def _gen() -> Any:
        for ev in raw_events:
            yield construct_type_unchecked(value=ev, type_=cast(Any, oai_responses.ResponseStreamEvent))

    async def _collect() -> list[message.LLMStreamItem]:
        state = ResponsesStreamStateManager("gpt-5.4")
        param = llm_param.LLMCallParameter(input=[], model_id="gpt-5.4")
        return [
            item
            async for item in parse_responses_stream(
                _gen(),
                state=state,
                param=param,
                metadata_tracker=MetadataTracker(),
            )
        ]

    items = asyncio.run(_collect())
    assert not any(isinstance(i, message.StreamErrorItem) for i in items)
    assistant = next(i for i in items if isinstance(i, message.AssistantMessage))
    assert assistant.stop_reason == "aborted"
    assert assistant.parts == []


def test_is_mock_http_client_unwraps_zstd_wrapper() -> None:
    from klaude_code.llm.http import _ZstdRequestTransport, is_mock_http_client

    wrapped_mock = httpx.AsyncClient(
        transport=_ZstdRequestTransport(httpx.MockTransport(lambda _r: httpx.Response(200)))
    )

    class _SdkStub:
        _client = wrapped_mock

    assert is_mock_http_client(_SdkStub()) is True


def test_uniterated_responses_stream_aclose_releases_ws_lease() -> None:
    async def _run() -> None:
        received_types: list[str] = []

        async def _handler(ws: Any) -> None:
            async for raw in ws:
                frame = json.loads(raw)
                received_types.append(frame["type"])
                if frame["type"] == "response.create":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "response.completed",
                                "response": {"id": f"resp_{len(received_types)}", "status": "completed", "output": []},
                            }
                        )
                    )

        async with websockets.serve(_handler, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            session = ResponsesWebSocketSession(
                base_url=f"http://127.0.0.1:{port}/v1",
                get_headers=lambda extra: {"Authorization": "Bearer tok_test", **(extra or {})},
            )
            try:
                raw_stream = await session.start_turn(
                    {"model": "gpt-5.4", "input": [{"role": "user", "content": "one"}]},
                )
                public_stream = ResponsesLLMStream(
                    raw_stream,
                    param=llm_param.LLMCallParameter(input=[], model_id="gpt-5.4"),
                    metadata_tracker=MetadataTracker(),
                )
                assert session._active_stream is raw_stream
                # Close public stream without ever iterating it.
                await public_stream.aclose()
                assert session._active_stream is None

                # Subsequent turn can immediately reuse WS instead of hitting busy fallback.
                raw_stream_2 = await session.start_turn(
                    {"model": "gpt-5.4", "input": [{"role": "user", "content": "two"}]},
                )
                events_2 = [ev async for ev in raw_stream_2]
                assert any(getattr(ev, "type", None) == "response.completed" for ev in events_2)
            finally:
                await session.aclose()

    asyncio.run(_run())


def test_interrupted_output_index_preserves_completed_earlier_output_index() -> None:
    from klaude_code.agent.step import StepExecutor, StepResult
    from klaude_code.llm.openai_responses.client import ResponsesStreamStateManager, parse_responses_stream

    raw_events = [
        {"type": "response.created", "response": {"id": "resp_multi", "status": "in_progress", "output": []}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"id": "msg_0", "type": "message", "role": "assistant", "status": "in_progress", "content": []},
        },
        {
            "type": "response.output_text.delta",
            "item_id": "msg_0",
            "output_index": 0,
            "content_index": 0,
            "delta": "kept prefix",
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "id": "msg_0",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "kept prefix"}],
            },
        },
        {
            "type": "response.output_item.added",
            "output_index": 1,
            "item": {"id": "msg_1", "type": "message", "role": "assistant", "status": "in_progress", "content": []},
        },
        {
            "type": "response.output_text.delta",
            "item_id": "msg_1",
            "output_index": 1,
            "content_index": 0,
            "delta": "aborted suffix",
        },
        {"type": "response.output_item.interrupted", "output_index": 1},
        {
            "type": "response.incomplete",
            "response": {
                "id": "resp_multi",
                "status": "incomplete",
                "incomplete_details": {"reason": "interrupted"},
                "output": [
                    {
                        "id": "msg_0",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "kept prefix"}],
                    },
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "status": "incomplete",
                        "content": [{"type": "output_text", "text": "aborted suffix"}],
                    },
                ],
            },
        },
    ]

    async def _gen() -> Any:
        for ev in raw_events:
            yield construct_type_unchecked(value=ev, type_=cast(Any, responses.ResponseStreamEvent))

    async def _collect() -> list[message.LLMStreamItem]:
        state = ResponsesStreamStateManager("gpt-5.4")
        param = llm_param.LLMCallParameter(input=[], model_id="gpt-5.4")
        return [
            item
            async for item in parse_responses_stream(
                _gen(),
                state=state,
                param=param,
                metadata_tracker=MetadataTracker(),
            )
        ]

    items = asyncio.run(_collect())
    assistant = next(i for i in items if isinstance(i, message.AssistantMessage))
    assert assistant.stop_reason == "aborted"
    assert message.join_text_parts(assistant.parts) == "kept prefix"
    # Upstream aborted without pending tool calls must finish the step rather than looping forever.
    executor = StepExecutor.__new__(StepExecutor)
    executor._step_result = StepResult(assistant_message=assistant, tool_calls=[], stream_error=None)
    assert executor.task_finished is True
