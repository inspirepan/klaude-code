"""Drive the complete Python and Blood workers with a fragmented provider stream."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import shutil
import ssl
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
import zstandard
from tests.blood.process.fixture import ROOT, Cli, Handler, isolated

PROTOCOLS = ("openai", "openrouter", "responses", "chatgpt_oauth", "anthropic", "bedrock", "google")
HOSTS = {
    "chatgpt_oauth": "api.openai.com",
    "openrouter": "openrouter.ai",
    "bedrock": "bedrock-runtime.us-east-1.amazonaws.com",
}
SCENARIOS = [
    "normal",
    "tool",
    "cancel",
    "failed",
    "retry",
    "fallback",
    "early",
    "disconnect",
    "interrupt_tool",
    "environment",
]
TRANSIENT_ERRORS = {"retry": 1, "retry2": 2, "retry3": 3}
RETRY_HEADERS = {
    "retry_allow": (400, {"X-Should-Retry": "true"}),
    "retry_block": (503, {"x-should-retry": "false"}),
    "retry_busy": (409, {}),
    "retry_after": (503, {"Retry-After": "1.15"}),
    "retry_ms": (503, {"Retry-After": "60", "Retry-After-Ms": "120"}),
    "hold_error": (503, {"Retry-After-Ms": "140"}),
    "retry_cancel": (503, {"Retry-After": "60"}),
}
SDK_CASES = ("retry2", "retry3", "no_headers", "after_headers", *RETRY_HEADERS)
EDGE_CASES = [
    ("openai", "refusal"),
    ("responses", "refusal"),
    ("anthropic", "refusal"),
    ("bedrock", "refusal"),
    ("openai", "filter"),
    ("anthropic", "filter"),
    ("responses", "filter"),
    ("google", "filter"),
    ("google", "blocked"),
    ("google", "unfinished"),
    ("google", "malformed"),
    ("responses", "invalid"),
    ("responses", "empty_args"),
    ("openai", "empty_args"),
    ("anthropic", "empty_args"),
    ("openai", "no_args"),
    ("anthropic", "no_args"),
    ("responses", "custom"),
    ("responses", "remote_empty"),
    ("responses", "remote_call"),
    ("responses", "remote_drop"),
    ("anthropic", "remote_text"),
]
TOKEN = "only-temporary-provider-token"
LEAD = "第一段🙂"
TAIL = " 最终答案"
MODEL = "fixture-model"
ARGS = {"file_path": "first.txt", "limit": 1}
ARGS_JSON = json.dumps(ARGS, separators=(",", ":"))
type Json = dict[str, Any]


def text_json(value: Json) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def aws_frame(event: Json) -> bytes:
    headers = bytearray()
    for name, value in [
        (b":message-type", b"event"),
        (b":event-type", b"chunk"),
        (b":content-type", b"application/json"),
    ]:
        headers.extend(bytes([len(name)]) + name + struct.pack(">BH", 7, len(value)) + value)
    payload = text_json({"bytes": base64.b64encode(text_json(event)).decode()})
    prefix = struct.pack(">II", 16 + len(headers) + len(payload), len(headers))
    body = prefix + struct.pack(">I", zlib.crc32(prefix)) + headers + payload
    return body + struct.pack(">I", zlib.crc32(body))


def stream_events(protocol: str, tool: bool) -> tuple[list[Json], list[Json]]:
    if protocol in ("openai", "openrouter"):

        def chat(delta: Json, finish: str | None = None) -> Json:
            return {
                "id": "turn-id",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": MODEL,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }

        if tool:
            first = {
                "index": 0,
                "type": "function",
                "id": "tool-id",
                "function": {"name": "Read", "arguments": ARGS_JSON[:11]},
            }
            last = {"index": 0, "function": {"arguments": ARGS_JSON[11:]}}
            prefix = [chat({"role": "assistant", "tool_calls": [first]})]
            end = [chat({"tool_calls": [last]})]
        else:
            prefix = [chat({"role": "assistant", "content": LEAD})]
            end = [chat({"content": TAIL})]
        usage = {
            "prompt_tokens": 120,
            "completion_tokens": 24,
            "total_tokens": 144,
            "prompt_tokens_details": {"cached_tokens": 20},
            "completion_tokens_details": {"reasoning_tokens": 5},
        }
        end.append({**chat({}, "tool_calls" if tool else "stop"), "usage": usage})
        return prefix, end

    if protocol in ("anthropic", "bedrock"):
        initial = {
            "type": "message_start",
            "message": {
                "id": "turn-id",
                "type": "message",
                "role": "assistant",
                "model": MODEL,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 90,
                    "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 10,
                    "output_tokens": 0,
                },
            },
        }
        if tool:
            block = {"type": "tool_use", "id": "tool-id", "name": "Read", "input": {}}
            parts = [{"type": "input_json_delta", "partial_json": piece} for piece in [ARGS_JSON[:11], ARGS_JSON[11:]]]
        else:
            block = {"type": "text", "text": ""}
            parts = [{"type": "text_delta", "text": piece} for piece in [LEAD, TAIL]]
        start = {"type": "content_block_start", "index": 0, "content_block": block}
        deltas = [{"type": "content_block_delta", "index": 0, "delta": p} for p in parts]
        return [initial, start, deltas[0]], [
            deltas[1],
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 24},
            },
            {"type": "message_stop"},
        ]

    if protocol == "google":

        def google(part: Json) -> Json:
            return {
                "responseId": "turn-id",
                "modelVersion": MODEL,
                "candidates": [{"index": 0, "content": {"role": "model", "parts": [part]}}],
            }

        front = google({"functionCall": {"id": "tool-id", "name": "Read", "args": ARGS}} if tool else {"text": LEAD})
        finish = {
            "responseId": "turn-id",
            "modelVersion": MODEL,
            "candidates": [{"index": 0, "finishReason": "STOP"}],
            "usageMetadata": {
                "promptTokenCount": 120,
                "cachedContentTokenCount": 20,
                "candidatesTokenCount": 19,
                "thoughtsTokenCount": 5,
                "totalTokenCount": 144,
            },
        }
        return [front], ([google({"text": TAIL})] if not tool else []) + [finish]

    base = {
        "id": "turn-id",
        "object": "response",
        "model": MODEL,
        "created_at": 1,
        "output": [],
        "status": "in_progress",
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "temperature": 1,
        "top_p": 1,
    }

    def event(kind: str, **data: Any) -> Json:
        return {"type": "response." + kind, "output_index": 0, **data}

    prefix = [event("created", response=base)]
    if tool:
        item = {
            "type": "function_call",
            "id": "fc-id",
            "call_id": "tool-id",
            "name": "Read",
            "arguments": ARGS_JSON,
            "status": "completed",
        }
        prefix.extend(
            [
                event("output_item.added", item={**item, "status": "in_progress", "arguments": ""}),
                event("function_call_arguments.delta", item_id="fc-id", delta=ARGS_JSON[:11]),
            ]
        )
        end = [
            event("function_call_arguments.delta", item_id="fc-id", delta=ARGS_JSON[11:]),
            event("function_call_arguments.done", item_id="fc-id", arguments=ARGS_JSON),
        ]
    else:
        content = {"type": "output_text", "text": LEAD + TAIL, "annotations": []}
        item = {"type": "message", "id": "msg-id", "role": "assistant", "status": "completed", "content": [content]}
        prefix.extend(
            [
                event("output_item.added", item={**item, "status": "in_progress", "content": []}),
                event("content_part.added", item_id="msg-id", content_index=0, part={**content, "text": ""}),
                event("output_text.delta", item_id="msg-id", content_index=0, delta=LEAD),
            ]
        )
        end = [
            event("output_text.delta", item_id="msg-id", content_index=0, delta=TAIL),
            event("output_text.done", item_id="msg-id", content_index=0, text=LEAD + TAIL),
            event("content_part.done", item_id="msg-id", content_index=0, part=content),
        ]
    usage = {
        "input_tokens": 120,
        "output_tokens": 24,
        "total_tokens": 144,
        "input_tokens_details": {"cached_tokens": 20},
        "output_tokens_details": {"reasoning_tokens": 5},
    }
    end.extend(
        [
            event("output_item.done", item=item),
            event("completed", response={**base, "status": "completed", "output": [item], "usage": usage}),
        ]
    )
    for i, ev in enumerate(prefix + end):
        ev["sequence_number"] = i
    return prefix, end


def edge_events(protocol: str, scenario: str) -> tuple[list[Json], list[Json]]:
    """Vary only the provider's terminal decision or tool payload."""
    tool = scenario in ("empty_args", "no_args", "custom", "remote_call", "remote_drop", "unfinished")
    front, end = stream_events(protocol, tool)
    if protocol == "openai":
        if scenario == "refusal":
            front[0]["choices"][0]["delta"] = {"role": "assistant", "refusal": "fixture refused"}
            end[0]["choices"][0]["delta"] = {}
        elif scenario == "filter":
            end[-1]["choices"][0]["finish_reason"] = "content_filter"
        else:
            call = front[0]["choices"][0]["delta"]["tool_calls"][0]
            call["function"] = {"name": "ListPeers"} if scenario == "no_args" else {"name": "Read", "arguments": ""}
            end = end[-1:]
    elif protocol in ("anthropic", "bedrock"):
        if scenario in ("no_args", "empty_args"):
            if scenario == "no_args":
                front[1]["content_block"]["name"] = "ListPeers"
            front, end = front[:2], end[1:]
        else:
            reasons = {"filter": "content_filter", "refusal": "refusal", "remote_text": "cancelled"}
            end[-2]["delta"]["stop_reason"] = reasons[scenario]
    elif protocol == "google":
        if scenario == "blocked":
            front, end = [{"promptFeedback": {"blockReason": "SAFETY"}}], []
        elif scenario == "unfinished":
            front[0]["candidates"][0]["content"]["parts"][0]["functionCall"]["willContinue"] = True
        else:
            if scenario == "filter":
                front[0]["candidates"][0]["content"]["parts"][0]["thoughtSignature"] = "Q1RseQ=="
            end[-1]["candidates"][0]["finishReason"] = "SAFETY" if scenario == "filter" else "MALFORMED_FUNCTION_CALL"
    else:
        response = end[-1]["response"]
        item = response["output"][0]
        if scenario == "refusal":
            item["content"] = [{"type": "refusal", "refusal": "fixture refused"}]
            front = [
                *front[:2],
                {
                    "type": "response.refusal.delta",
                    "item_id": "msg-id",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": "fixture refused",
                },
            ]
            end = end[-2:]
        elif scenario == "empty_args":
            # Complete argument deltas were already sent. The final item explicitly clears them.
            item["arguments"] = ""
        elif scenario == "custom":
            item.update(type="custom_tool_call", name="FakeCustom", input="raw-text")
            del item["arguments"]
            front[1]["item"] = {**item, "status": "in_progress", "input": ""}
            front, end = front[:2], end[-2:]
        elif scenario == "invalid":
            # A signature and usage counts alone do not imply a delivered reasoning delta.
            signature = {"type": "reasoning", "id": "rs", "summary": [], "encrypted_content": "fixture"}
            end.insert(-1, {"type": "response.output_item.done", "output_index": 1, "item": signature})
            response.update(status="failed", error={"code": "invalid_prompt", "message": "fixture is unsupported"})
            end[-1]["type"] = "response.failed"
        else:
            reason = "content_filter" if scenario == "filter" else "interrupted"
            response.update(status="incomplete", incomplete_details={"reason": reason})
            end[-1]["type"] = "response.incomplete"
            if scenario == "remote_empty":
                response["output"] = []
                front, end = front[:1], end[-1:]
            elif scenario == "remote_drop":
                end.insert(-1, {"type": "response.output_item.interrupted", "output_index": 0})
        for i, event in enumerate(front + end):
            event["sequence_number"] = i
    return front, end


def encode(protocol: str, events: list[Json]) -> bytes:
    if protocol == "bedrock":
        return b"".join(aws_frame(event) for event in events)
    out = bytearray()
    for event in events:
        if "type" in event:
            out.extend(f"event: {event['type']}\r\n".encode())
        out.extend(b"data: " + text_json(event) + b"\r\n\r\n")
    return bytes(out)


@pytest.fixture(scope="session")
def tls_fixture(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, ssl.SSLContext]:
    temp = tmp_path_factory.mktemp("cert")
    cert, key = temp / "local.crt", temp / "local.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            key,
            "-out",
            cert,
            "-days",
            "1",
            "-subj",
            "/CN=Local fixture",
            "-addext",
            "subjectAltName=" + ",".join("DNS:" + host for host in (*HOSTS.values(), "auth.openai.com")),
        ],
        check=True,
        stderr=subprocess.PIPE,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    return cert, tls


def configure(cli: Cli, protocol: str, scenario: str, cert: Path) -> None:
    port = cli.model.server_port
    address = f"http://127.0.0.1:{port}"
    cli.env.update(
        {
            "HTTPS_PROXY": address,
            "https_proxy": address,
            "NO_PROXY": "127.0.0.1,localhost",
            "SSL_CERT_FILE": str(cert),
            "KLAUDE_OPENAI_WEBSOCKET": "0",
            "AWS_EC2_METADATA_DISABLED": "true",
        }
    )
    model: Json = {"model_name": "local", "model_id": MODEL, "context_limit": 64000, "max_tokens": 4096}
    if scenario == "environment" and protocol == "anthropic":
        model.update(model_id="claude-opus-5-5", thinking={"type": "adaptive"})
    primary: Json = {
        "provider_name": "fixture",
        "protocol": protocol,
        "base_url": address + "/model",
        "api_key": TOKEN,
        "model_list": [model],
    }
    if scenario == "environment":
        del primary["base_url"]
        for name in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "ANTHROPIC_BEDROCK_BASE_URL", "GOOGLE_GEMINI_BASE_URL"):
            cli.env[name] = address + "/environment"
    elif protocol in HOSTS:
        if scenario == "pinned":
            primary["base_url"] = address + "/must-not-receive"
        else:
            del primary["base_url"]
    if protocol == "bedrock":
        if sys.platform != "darwin":
            cli.env.setdefault("ANTHROPIC_BEDROCK_BASE_URL", address)
        primary.update(
            aws_access_key="temporary-access",
            aws_secret_key=TOKEN,
            aws_region="us-east-1",
            aws_session_token="temporary-session",
        )
        del primary["api_key"]
    if protocol == "chatgpt_oauth":
        auth = cli.data / "klaude-auth.json"
        auth.write_text(
            json.dumps(
                {
                    "chatgpt": {
                        "access_token": TOKEN,
                        "refresh_token": "temporary-refresh",
                        "id_token": "temporary-id",
                        "scopes": ["chatgpt.tokens.use.direct"],
                        "client_id": "oaiapp_issued",
                        "expires_at": int(time.time()) + 86400,
                    }
                }
            )
        )
        auth.chmod(0o600)
        del primary["api_key"]
    secondary = {
        "provider_name": "secondary",
        "protocol": "openai",
        "base_url": address + "/side",
        "api_key": "temporary-helper",
        "model_list": [
            {"model_name": name, "model_id": name, "context_limit": 64000, "max_tokens": 4096}
            for name in ["helper", "backup"]
        ],
    }
    data = {
        "main_model": ["local", "backup"] if scenario == "fallback" else "local",
        "fast_model": "local" if scenario == "title_retry" else "helper",
        "compact_model": "helper",
        "cache_warming": "off",
        "provider_list": [primary, secondary],
    }
    (cli.data / "klaude-config.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    (cli.work / "first.txt").write_text("marker content\nsecond line\n")


class Mock:
    def __init__(
        self,
        cli: Cli,
        protocol: str,
        scenario: str,
        tls: ssl.SSLContext,
        oauth: Callable[[Handler], None] | None = None,
    ):
        self.titles: list[Json] = []
        self.request_times: list[float] = []
        self.requests: list[Json] = []
        self.paths: list[str] = []
        self.errors: list[str] = []
        self.second = threading.Event()
        self.visible = threading.Event()
        self.release = threading.Event()
        mock = self

        class Endpoint(Handler):
            protocol_version = "HTTP/1.1"

            def do_CONNECT(self) -> None:
                if self.path != HOSTS.get(protocol, "") + ":443" and not (
                    oauth is not None and self.path == "auth.openai.com:443"
                ):
                    mock.errors.append("unexpected host")
                    self.send_error(403)
                    return
                self.send_response_only(200, "Connection established")
                self.end_headers()
                self.close_connection = True
                with (
                    contextlib.suppress(ssl.SSLEOFError, ConnectionResetError),
                    tls.wrap_socket(self.connection, server_side=True) as local,
                ):
                    Endpoint(local, self.client_address, self.server)

            def fragment(self, data: bytes) -> None:
                # Split framing, CRLF and multibyte text across HTTP chunks.
                split = data.find(LEAD.encode())
                points = [1, 7, 13, len(data) // 2, len(data) - 3, len(data)]
                if split >= 0:
                    points.extend([split + 1, split + 8])
                prev = 0
                for point in sorted(set(points)):
                    if point <= prev:
                        continue
                    bits = data[prev:point]
                    self.wfile.write(f"{len(bits):x}\r\n".encode() + bits + b"\r\n")
                    self.wfile.flush()
                    prev = point
                    time.sleep(0.005)

            def fail_http(self, status: int, problem: str, headers: dict[str, str] | None = None) -> None:
                retryable = status == 503
                info: Json = {
                    "message": problem,
                    "code": "server_error" if retryable else "invalid_prompt",
                    "type": "server_error" if retryable else "invalid_request_error",
                }
                error: Json = {"error": info}
                if protocol in ("anthropic", "bedrock"):
                    error = {
                        "type": "error",
                        "error": {"type": "api_error" if retryable else "invalid_request_error", "message": problem},
                    }
                if protocol == "google":
                    error = {
                        "error": {
                            "message": problem,
                            "code": status,
                            "status": "UNAVAILABLE" if retryable else "INVALID_ARGUMENT",
                        }
                    }
                body = text_json(error)
                self.send_response(status)
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if scenario == "hold_error" and not mock.second.wait(2.5):
                    mock.errors.append("waited for error body")
                self.wfile.write(body)
                if scenario == "retry_cancel":
                    mock.visible.set()

            def do_POST(self) -> None:
                with contextlib.suppress(BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                    self.post()

            def authenticated(self, current: str, side: bool) -> bool:
                if current == "google":
                    return self.headers.get("x-goog-api-key") == TOKEN
                if current == "anthropic":
                    return self.headers.get("x-api-key") == TOKEN
                auth = self.headers.get("Authorization", "")
                if current == "bedrock":
                    return (
                        auth.startswith("AWS4-HMAC-SHA256 Credential=temporary-access/")
                        and self.headers.get("X-Amz-Security-Token") == "temporary-session"
                    )
                return auth == "Bearer " + ("temporary-helper" if side else TOKEN)

            def post(self) -> None:
                if oauth and self.path == "/api/accounts/oauth/token":
                    oauth(self)
                    return
                data = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers.get("Content-Encoding") == "zstd":
                    data = zstandard.ZstdDecompressor().decompress(data, max_output_size=2_000_000)
                body = json.loads(data)
                side = self.path.startswith("/side/")
                helper = (side and body.get("model") == "helper") or "[SUGGESTION MODE:" in str(body)
                current = "openai" if side else protocol
                if scenario == "title_retry" and not body.get("tools"):
                    # Exhaust one SDK retry budget before the title generator's second attempt.
                    mock.titles.append(body)
                    if len(mock.titles) <= 3:
                        self.fail_http(503, "title transient", {"Retry-After-Ms": "35"})
                        return
                    helper = True
                if not helper:
                    if self.path.startswith("/must-not-receive"):
                        mock.errors.append("provider used unsupported base_url")
                    if not self.authenticated(current, side):
                        mock.errors.append("missing provider authentication")
                    mock.request_times.append(time.monotonic())
                    mock.paths.append(self.path)
                    mock.requests.append(body)
                    attempt = len(mock.requests)
                    if attempt > 5:
                        mock.errors.append("extra request")
                        self.fail_http(400, "too many requests")
                        return
                    if attempt > 1:
                        mock.second.set()
                    if attempt == 1 and scenario == "no_headers":
                        self.close_connection = True
                        return
                    if attempt == 1 and scenario in RETRY_HEADERS:
                        status, headers = RETRY_HEADERS[scenario]
                        self.fail_http(status, "fixture transient", headers)
                        return
                    if scenario == "failed":
                        self.fail_http(400, "fixture rejected input")
                        return
                    if attempt <= TRANSIENT_ERRORS.get(scenario, 0):
                        self.fail_http(503, "fixture transient")
                        return
                    if scenario == "fallback" and attempt == 1:
                        self.fail_http(404, "model_not_found")
                        return
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "application/vnd.amazon.eventstream" if current == "bedrock" else "text/event-stream",
                )
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                if not helper and scenario == "after_headers" and len(mock.requests) == 1:
                    return
                tool = not helper and scenario in ("tool", "interrupt_tool") and len(mock.requests) == 1
                if (
                    not helper
                    and (protocol, scenario) in EDGE_CASES
                    and (len(mock.requests) == 1 or scenario == "refusal")
                ):
                    prefix, end = edge_events(protocol, scenario)
                else:
                    prefix, end = stream_events(current, tool)
                self.fragment(encode(current, prefix))
                if not helper and scenario == "normal":
                    time.sleep(0.18)
                if not helper and scenario in ("early", "disconnect") and len(mock.requests) == 1:
                    if scenario == "early":
                        self.wfile.write(b"0\r\n\r\n")
                    return
                if not helper and scenario in ("cancel", "interrupt_tool", "title_retry"):
                    mock.visible.set()
                    assert mock.release.wait(30)
                ending = encode(current, end)
                if current in ("openai", "openrouter"):
                    ending += b"data: [DONE]\r\n\r\n"
                self.fragment(ending)
                self.wfile.write(b"0\r\n\r\n")

        cli.model.RequestHandlerClass = Endpoint


def events(cli: Cli, sid: str) -> list[Json]:
    [path] = (cli.data / "projects").glob(f"*/sessions/{sid}/events.jsonl")
    text = path.read_text()
    for secret in (TOKEN, "temporary-access", "temporary-session", "temporary-refresh", "temporary-helper"):
        assert secret not in text
    return [json.loads(line) for line in text.splitlines()]


def token_usage(usage: Json | None) -> Json | None:
    if usage is None:
        return None
    keys = (
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "cache_write_tokens",
        "cache_write_1h_tokens",
        "reasoning_tokens",
        "total_tokens",
        "context_size",
        "context_limit",
        "max_tokens",
        "model_name",
        "provider",
        "response_id",
    )
    return {k: usage.get(k) for k in keys}


def provider_records(rows: list[Json], *, detailed: bool) -> list[tuple[str, Json]]:
    fields = (
        "error_kind",
        "status_code",
        "retryable",
        "retry_after_s",
        "had_reasoning",
        "stop_reason",
        "status",
        "output_text",
        "tool_name",
        "from_provider",
        "to_provider",
    )
    kinds = (
        "AssistantMessage",
        "StreamErrorItem",
        "ToolResultMessage",
        "InterruptEntry",
        "FallbackModelConfigWarnEntry",
    )
    records = []
    for row in rows:
        if row["type"] not in kinds:
            continue
        data = row["data"]
        attrs = {k: data[k] for k in fields if data.get(k) is not None}
        if detailed:
            attrs["error"] = data.get("error")
            attrs["usage"] = token_usage(data.get("usage"))
            attrs["parts"] = [
                {k: part.get(k) for k in ("type", "text", "tool_name", "call_id", "arguments_json", "custom_input")}
                for part in data.get("parts", [])
            ]
        records.append((row["type"], attrs))
    return records


def edge_result(mock: Mock, brief: Json, records: list[tuple[str, Json]], scenario: str) -> Json:
    last = brief["status"]["last_turn"]
    if scenario == "empty_args":
        assert records[1][0] == "ToolResultMessage" and records[1][1]["status"] == "error"
        assert "marker content" not in str(mock.requests)
    if scenario == "no_args":
        assert records[1][0] == "ToolResultMessage" and records[1][1]["status"] == "success"
    if scenario.startswith("remote_"):
        assert last["result"] == "succeeded" and not any(kind == "ToolResultMessage" for kind, _ in records)
    return {
        "paths": mock.paths,
        "state": brief["state"],
        "result": last["result"],
        "reason": last.get("reason"),
        "answer": brief.get("output"),
        "usage": token_usage(brief.get("usage")),
        "records": records,
        "empty_prompt": "previous model response was empty" in str(mock.requests[-1]).lower(),
    }


def drive(cli: Cli, protocol: str, scenario: str, tls_fixture: tuple[Path, ssl.SSLContext]) -> Json:
    cert, tls = tls_fixture
    configure(cli, protocol, scenario, cert)
    mock = Mock(cli, protocol, scenario, tls)
    if scenario in ("environment", "pinned"):
        display = cli.run("models", "--all").stdout
        assert "http://" not in display and TOKEN not in display
    sid = cli.start()
    try:
        if scenario == "title_retry":
            assert mock.visible.wait(10), mock.paths
            cli.until(sid, lambda item: item.get("title") == LEAD + TAIL)
            assert len(mock.titles) == 4 and mock.titles[0] == mock.titles[1] == mock.titles[2]
        if scenario in ("cancel", "interrupt_tool", "retry_cancel"):
            assert mock.visible.wait(10), mock.paths
            if scenario == "cancel":
                cli.until(sid, lambda item: item.get("streaming_output") == LEAD)
            else:
                cli.json("brief", sid)
            cli.run("interrupt", sid)
    finally:
        mock.release.set()
    cli.offline()
    brief = cli.json("brief", sid)
    edge = (protocol, scenario) in EDGE_CASES
    records = provider_records(events(cli, sid), detailed=edge)
    assert not mock.errors
    if edge:
        return edge_result(mock, brief, records, scenario)
    cancelled = scenario in ("cancel", "interrupt_tool", "retry_cancel")
    rejected = scenario == "failed"
    single = cancelled or rejected or scenario in ("normal", "environment", "pinned", "title_retry")
    expected_count = 1 if single else 1 + TRANSIENT_ERRORS.get(scenario, 1)
    assert len(mock.paths) == expected_count, mock.paths
    if scenario == "environment":
        override = protocol not in ("openrouter", "chatgpt_oauth")
        assert mock.paths[0].startswith("/environment/") == override
        if protocol == "anthropic":
            assert mock.requests[0]["thinking"]["display"] == "updates"
    if scenario == "tool":
        assert "marker content" in str(mock.requests[1])
    if scenario == "fallback":
        assert mock.paths[1] == "/side/chat/completions"
    if scenario == "retry_after":
        assert mock.request_times[1] - mock.request_times[0] >= 1.1
    if protocol == "bedrock" and scenario in ("retry", *SDK_CASES) and not cancelled:
        assert mock.requests[0] == mock.requests[1]
    resumed = scenario in ("early", "disconnect")
    assert ("previous response" in str(mock.requests[-1]).lower()) == resumed
    if resumed:
        assert LEAD in str(mock.requests[-1])
    assert brief["state"] == ("needs_you" if rejected else "idle")
    last = brief["status"]["last_turn"]
    assert last["result"] == ("interrupted" if cancelled else "failed" if rejected else "succeeded")
    answer = LEAD if scenario == "cancel" else "" if cancelled or rejected else LEAD + TAIL
    assert brief.get("output") == answer

    usage = brief.get("usage")
    if cancelled or rejected:
        assert usage is None
    else:
        assert usage
        assert (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"], usage["cached_tokens"]) == (
            120,
            24,
            144,
            20,
        )
        anthropic = protocol in ("anthropic", "bedrock") and scenario != "fallback"
        assert usage["cache_write_tokens"] == (10 if anthropic else 0)
        assert usage["reasoning_tokens"] == (0 if anthropic else 5)
        assert usage["provider"] == ("secondary" if scenario == "fallback" else "fixture")
        if scenario == "normal":
            assert usage["first_token_latency_ms"] > 0 and usage["throughput_tps"] > 0
        usage = token_usage(usage)
    failures = [row for kind, row in records if kind == "StreamErrorItem"]
    expect_error = (
        rejected
        or resumed
        or scenario in ("fallback", "retry3", "retry_block", "after_headers")
        or (scenario == "retry" and protocol != "bedrock")
    )
    assert len(failures) == int(expect_error), records
    if cancelled:
        assert [kind for kind, _ in records] == ["AssistantMessage" if scenario == "cancel" else "InterruptEntry"]
    if scenario == "tool":
        assert [kind for kind, _ in records] == ["AssistantMessage", "ToolResultMessage", "AssistantMessage"]
    return {"paths": mock.paths, "answer": answer, "reason": last["reason"], "usage": usage, "records": records}


@pytest.mark.parametrize(
    "protocol,scenario",
    [(p, s) for p in PROTOCOLS for s in SCENARIOS]
    + [(p, "pinned") for p in HOSTS]
    + [("bedrock", s) for s in (*SDK_CASES, "title_retry")]
    + EDGE_CASES,
)
def test_provider(tmp_path: Path, protocol: str, scenario: str, tls_fixture: tuple[Path, ssl.SSLContext]) -> None:
    # Fixed SDK hosts are intercepted locally inside the fixture's outbound sandbox.
    fixed_host = protocol in ("chatgpt_oauth", "openrouter") or scenario == "pinned"
    if fixed_host and sys.platform != "darwin":
        pytest.skip("fixed-host cases require the local-only macOS sandbox")
    source = Path(os.getenv("KLAUDE_PROCESS_BINARY", ROOT / "build/klaude"))
    native = tmp_path / "klaude"
    shutil.copy(source, native)
    with isolated(tmp_path / "python", None) as cli:
        expected = drive(cli, protocol, scenario, tls_fixture)
    with isolated(tmp_path / "blood", native) as cli:
        assert drive(cli, protocol, scenario, tls_fixture) == expected
