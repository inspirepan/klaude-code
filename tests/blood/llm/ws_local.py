"""Exercise the native WebSocket state machine and C transport on loopback only."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import ssl
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import websockets
from compare import build

type Json = dict[str, Any]


def message(text: str, role: str = "user") -> Json:
    return {"role": role, "parts": [{"type": "text", "text": text}]}


def terminal(response_id: str, output: list[Json] | None = None) -> str:
    response: Json = {"id": response_id, "status": "completed"}
    if output is not None:
        response["output"] = output
    return json.dumps({"type": "response.completed", "response": response})


async def exchange(
    driver: Path,
    handler: Any,
    rows: list[Json],
    *,
    reject: int = 0,
    tls: ssl.SSLContext | None = None,
    trust: Path | None = None,
) -> list[Json]:
    errors: list[Exception] = []

    async def serve(ws: Any) -> None:
        try:
            headers = ws.request.headers
            assert headers["Authorization"] == "Bearer test-only"
            assert headers["OpenAI-Beta"] == "responses_websockets=2026-02-06"
            assert "Content-Type" not in headers
            assert ws.request.path == "/v1/responses"
            await handler(ws)
        except websockets.ConnectionClosed:
            pass
        except Exception as exc:
            errors.append(exc)

    def upgrade(_ws: Any, _request: Any) -> Any:
        if reject:
            return websockets.http11.Response(reject, "No upgrade", websockets.Headers())
        return None

    async with websockets.serve(
        serve, "127.0.0.1", 0, process_request=upgrade, ssl=tls, close_timeout=0.1, max_size=4 << 20
    ) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        base = f"{'https' if tls else 'http'}://127.0.0.1:{port}/v1"
        raw = "".join(json.dumps({"base_url": base, **row}) + "\n" for row in rows)
        env = {"PATH": os.environ["PATH"], "NO_PROXY": "*"}
        if trust is not None:
            env["SSL_CERT_FILE"] = os.fspath(trust)
        proc = await asyncio.create_subprocess_exec(
            driver,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(raw.encode()), timeout=10)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    if errors:
        raise errors[0]
    assert proc.returncode == 0, (proc.returncode, stderr)
    result = [json.loads(line) for line in stdout.splitlines()]
    assert len(result) == len(rows)
    for turn in result:
        if turn["started"]:
            assert turn["done"] and turn["busy"], turn
    return result


async def check(driver: Path, stage: Path) -> None:
    m1 = [message("first")]
    m2 = [*m1, message("second")]
    m3 = [*m2, message("你好", "assistant"), message("third")]
    output = {
        "type": "message",
        "id": "m",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "你好", "annotations": []}],
    }
    frames: list[Json] = []
    sessions: list[str] = []

    async def turns(ws: Any) -> None:
        sessions.append(ws.request.headers["x-session-id"])
        async for raw in ws:
            msg = json.loads(raw)
            frames.append(msg)
            match len(frames):
                case 1:
                    await ws.send(terminal("warm", []))
                case 2:
                    await ws.send('{"type":"response.created","response":{"id":"turn1"}}')
                    await ws.send('{"type":"codex.rate_limits"}')
                    pong = await ws.ping(b"fixture")
                    await asyncio.wait_for(pong, timeout=1)
                    await ws.send([b'{"type":"response.output_text.delta","delta":"', "你好".encode(), b'"}'])
                    await ws.send(json.dumps({"type": "response.output_item.done", "item": output, "output_index": 0}))
                    await ws.send(terminal("turn1"))
                case 3:
                    await ws.send('{"type":"response.created","response":{"id":"turn2"}}')
                case 4:
                    await ws.send('{"type":"response.interrupt.accepted","response_id":"turn2"}')
                    await ws.send(
                        '{"type":"response.incomplete","response":{"id":"turn2","status":"incomplete",'
                        '"incomplete_details":{"reason":"cancelled"},"output":[]}}'
                    )
                case _:
                    await ws.send(terminal("end", []))

    turns_out = await exchange(
        driver,
        turns,
        [
            {"messages": m1, "prewarm": True},
            {"messages": m2},
            {"messages": m3, "interrupt": True},
            {"messages": [message("x" * 262144)]},
            {"messages": m3, "session_id": "changed"},
        ],
    )
    assert sessions == ["fixture", "changed"], sessions
    assert len(frames) == 6
    warm, one, two, interrupt, changed, rotated = frames
    assert list(warm)[:5] == ["type", "model", "store", "prompt_cache_key", "generate"]
    assert warm["generate"] is False and all("stream" not in frame for frame in frames)
    assert one["previous_response_id"] == "warm" and len(one["input"]) == 1
    assert two["previous_response_id"] == "turn1" and len(two["input"]) == 1
    assert interrupt == {"type": "response.interrupt", "response_id": "turn2", "mode": "discard_partial_items"}
    assert all("previous_response_id" not in frame for frame in [changed, rotated])
    assert len(changed["input"][0]["content"][0]["text"]) == 262144
    assert turns_out[0]["id"] == "warm" and turns_out[1]["events"] == [
        {"type": "text", "text": "你好", "response_id": "turn1"}
    ], turns_out
    assert turns_out[2]["sent"] and turns_out[2]["id"] == "turn2", turns_out

    assert turns_out[2]["result"]["stop_reason"] == "aborted"

    replayed: list[Json] = []

    async def stale(ws: Any) -> None:
        async for raw in ws:
            replayed.append(json.loads(raw))
            if len(replayed) == 2:
                await ws.send('{"type":"error","error":{"code":"previous_response_not_found"}}')
            else:
                await ws.send(terminal(f"ok-{len(replayed)}", []))

    result = await exchange(driver, stale, [{"messages": m1}, {"messages": m2}])
    assert len(replayed) == 3 and replayed[1]["previous_response_id"] == "ok-1"
    assert "previous_response_id" not in replayed[2] and len(replayed[2]["input"]) == 2
    assert result[1]["id"] == "ok-3" and not result[1]["fallback"]

    drops: list[Json] = []

    async def drop(ws: Any) -> None:
        drops.append(json.loads(await ws.recv()))
        await ws.send('{"type":"response.output_text.delta","delta":"partial"}')
        ws.transport.abort()

    result = await exchange(driver, drop, [{"messages": m1}] * 3)
    assert len(drops) == 2, drops
    for dropped in result[:2]:
        assert not dropped["fallback"] and dropped["error"] and dropped["events"][0]["text"] == "partial", dropped
    assert result[1]["disabled"] and not result[2]["started"]

    early: list[Json] = []

    async def before_first(ws: Any) -> None:
        early.append(json.loads(await ws.recv()))
        ws.transport.abort()

    result = await exchange(driver, before_first, [{"messages": m1}])
    assert len(early) == 2 and result[0]["fallback"] and result[0]["original"]
    for status in (426, 503):
        result = await exchange(driver, before_first, [{"messages": m1}] * 2, reject=status)
        assert result[0]["fallback"] and result[0]["original"]
        assert result[0]["disabled"] == (status == 426) and result[1]["disabled"]
        assert result[1]["started"] == (status == 503)

    # A private test CA is never installed in the client trust store.
    cert, key = stage / "fixture.crt", stage / "fixture.key"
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
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        stderr=subprocess.PIPE,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    result = await exchange(driver, before_first, [{"messages": m1}], tls=tls)
    assert len(early) == 2 and result[0]["fallback"] and result[0]["original"]

    async def trusted(ws: Any) -> None:
        await ws.recv()
        await ws.send(terminal("tls", []))
        await ws.wait_closed()

    result = await exchange(driver, trusted, [{"messages": m1}], tls=tls, trust=cert)
    assert result[0]["id"] == "tls" and not result[0]["fallback"], result
    print("WS loopback passed: upgrade, prewarm, masking, ping, fragments, incremental, interrupt, large body,")
    print("  lease, rotation, stale ID, early/late drops, 426/503 fallback, TLS verification and private CA.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--driver", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="klaude-ws-") as tmp:
        root = Path(tmp)
        asyncio.run(check(args.driver or build(root, "ws_probe.blood"), root))
