"""Exercise native requests against a local fixture and compare with the original tools.

Run from the repo root with uv run --offline --no-sync python tests/blood/retrieval/compare.py.
The Python reference is confined to this test. No API credentials or remote hosts are used.
"""

from __future__ import annotations

import asyncio
import gzip
import http.client
import io
import ipaddress
import json
import os
import random
import re
import runpy
import socket
import statistics
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zlib
from collections import Counter
from dataclasses import dataclass, field
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
KEY = "fixture-key"
LIMIT = 5 * 1024 * 1024


@dataclass
class Reply:
    body: bytes
    mime: str = "application/json"
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    delay: float = 0


def payload(obj: Any, status: int = 200) -> Reply:
    return Reply(json.dumps(obj, ensure_ascii=False).encode(), status=status)


class ReferenceResponse(io.BytesIO):
    def __init__(self, reply: Reply) -> None:
        super().__init__(reply.body)
        self.status = reply.status
        self.headers = {"Content-Type": reply.mime, **reply.headers}

    def getheader(self, name: str, default: str = "") -> str:
        return self.headers.get(name, default)


class Fixture(ThreadingHTTPServer):
    responses: list[Reply]
    seen: list[tuple[str, dict[str, str], bytes]]


class Handler(BaseHTTPRequestHandler):
    server: Fixture

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        reply = self.server.responses.pop(0) if self.server.responses else Reply(b"", status=418)
        if reply.delay:
            time.sleep(reply.delay)
        try:
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.mime)
            self.send_header("Content-Length", str(len(reply.body)))
            for name, value in reply.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(reply.body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_POST = do_GET


def build(tmp: Path) -> Path:
    binary = tmp / "probe"
    subprocess.run(
        [
            ROOT / "scripts/blood-module",
            "--driver",
            Path(__file__).with_name("probe.blood"),
            binary,
            "config",
            "retrieval",
        ],
        check=True,
        timeout=180,
    )
    return binary


class Comparison(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        tmp = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.home = tmp / "home"
        cls.home.mkdir()
        cls.env = {"HOME": str(cls.home), "TMPDIR": str(tmp), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
        cls.env["KLAUDE_ASSETS"] = str(ROOT / "src/klaude_code")
        cls.binary = build(tmp)
        cls.enterClassContext(patch.dict(os.environ, cls.env, clear=True))
        from klaude_code.tool.core.context import TodoContext, ToolContext
        from klaude_code.tool.web import _common, web_fetch_tool, web_search_tool

        cls.context = ToolContext(
            file_tracker={},
            todo_context=TodoContext(get_todos=lambda: [], set_todos=lambda todos: None),
            session_id="fixture",
            work_dir=cls.home,
        )

        cls.fetch = web_fetch_tool
        cls.search = web_search_tool
        cls.common = _common
        cls.cache = _common._cache
        cls.fixtures = runpy.run_path(str(ROOT / "tests/tool/test_web_search_providers.py"))
        cls.server = cls.enterClassContext(Fixture(("127.0.0.1", 0), Handler))
        cls.port = cls.server.server_port
        cls.origin = f"http://public.test:{cls.port}"
        worker = threading.Thread(target=cls.server.serve_forever, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join)
        cls.addClassCleanup(cls.server.shutdown)

    def run_probe(self, op: str, replies: list[Reply], **data: Any) -> Any:
        self.server.responses = list(replies)
        self.server.seen = []
        raw = json.dumps({"op": op, "port": self.port, **data}, ensure_ascii=False).encode()
        result = subprocess.run(
            [self.binary], input=raw, cwd=self.home, env=self.env, capture_output=True, timeout=40, check=True
        )
        if KEY.encode() in result.stdout or KEY.encode() in result.stderr:
            self.fail("The request credential escaped into the result or log")
        self.assertFalse(result.stderr, result.stderr[:256])
        self.assertFalse(self.server.responses, "Fixture responses left unused")
        self.assertEqual(len(self.server.seen), len(replies), "Unexpected HTTP request")
        return json.loads(result.stdout)

    def compare_message(self, actual: dict[str, Any], expected: Any) -> None:
        ref = expected.model_dump(mode="json", exclude_none=True)
        self.assertTrue(actual.pop("created_at"))
        del ref["created_at"]
        for message in (actual, ref):
            text = message["output_text"]
            message["output_text"] = re.sub(r"_[0-9a-f]{8}\.(txt|pdf)(?=\]?\n)", r"_nonce.\1", text)
        if len(ref["output_text"]) > 10000:
            self.assertTrue(actual.pop("output_text") == ref.pop("output_text"), "Large tool output differs")
        self.assertEqual(actual, ref)

    def compare_search(self, args: Any, providers: list[str], replies: list[Reply], *, repeat: bool = False) -> None:
        self.cache.clear()
        ws = self.search
        entries: list[dict[str, Any]] = [
            {
                "provider": name,
                "api_key": KEY if name else "",
                "base_url": {"deepseek": "https://ds.test/v1/anthropic", "openai": "https://ai.test/v1/"}.get(name),
                "model": "fixture-model" if name == "openai" else None,
            }
            for name in providers
        ]
        chain = [
            ws._ResolvedProvider(e["provider"], e["api_key"], e["base_url"], e["model"])
            for e in entries
            if e["api_key"]
        ]
        result = self.run_probe(
            "search", replies, args=args, config={"web_search": {"providers": entries}}, repeat=repeat
        )
        reference: list[tuple[Any, int]] = []

        def send(req: Any, timeout: int) -> io.BytesIO:
            response = replies[len(reference)]
            reference.append((req, timeout))
            if response.status != 200:
                raise urllib.error.HTTPError(
                    req.full_url, response.status, "error", Message(), io.BytesIO(response.body)
                )
            return io.BytesIO(response.body)

        with patch.object(ws, "_resolve_provider_chain", return_value=chain), patch.object(ws._opener, "open", send):
            for item in result["results"]:
                self.compare_message(item["data"], asyncio.run(ws.WebSearchTool.call(json.dumps(args), self.context)))
                self.assertFalse(item["path"])
        for (req, timeout), sent, (_, headers, body) in zip(
            reference, result["requests"], self.server.seen, strict=True
        ):
            self.assertEqual(sent, {"url": req.full_url, "timeout": timeout})
            self.assertEqual(json.loads(body or b"null"), json.loads(req.data or b"null"))
            for name, value in req.header_items():
                if headers.get(name.lower()) != value:
                    self.fail(f"Unexpected request header for {name}")

    def test_providers(self) -> None:
        cases = {
            "deepseek": self.fixtures["_deepseek_payload"](),
            "parallel": self.fixtures["_parallel_payload"](),
            "openai": self.fixtures["_openai_payload"](),
            "brave": {
                "grounding": {"generic": [{}, {"url": "https://b.test/", "snippets": ["文", "abc"]}]},
                "sources": {"https://b.test/": {"title": "Important"}},
            },
            "exa": {"results": [{"url": "https://a.test", "highlights": [None, 2, "hi"]}]},
        }
        for name, value in cases.items():
            with self.subTest(name=name):
                args = {"query": '  你 !~? &+ / "quote"\\right\nline 😊  ', "max_results": "2"}
                self.compare_search(args, ["", name], [payload(value)], repeat=True)
        result = self.run_probe("public", [payload(cases["deepseek"])], args={"query": "fixture"}, repeat=True)
        self.assertEqual(self.server.seen[0][0], "/v1/tools/search")
        for item in result["results"]:
            self.assertEqual(item["data"]["ui_extra"], {"type": "web_search", "provider": "deepseek"})

    def test_config(self) -> None:
        keys = {f"{name}_API_KEY": KEY for name in ["PARALLEL", "EXA", "BRAVE", "DEEPSEEK", "OPENAI"]}
        result = self.run_probe(
            "configured",
            [payload({}, 503)] * 4 + [payload(self.fixtures["_openai_payload"]())],
            args={"query": "fixture"},
            yaml="{}",
            auth={"env": keys},
        )
        self.assertEqual(
            [item["url"] for item in result["requests"]],
            [
                "https://api.parallel.ai/v1/search",
                "https://api.exa.ai/search",
                "https://api.search.brave.com/res/v1/llm/context?q=fixture&count=10",
                "https://api.deepseek.com/v1/tools/search",
                "https://api.openai.com/v1/responses",
            ],
        )
        self.assertEqual(result["results"][0]["data"]["ui_extra"]["provider"], "openai")
        customized = self.run_probe(
            "configured",
            [payload({}, 401), payload({"results": []})],
            args={"query": "fixture"},
            yaml="web_search:\n  providers:\n  - provider: brave\n  - provider: parallel\n"
            "    api_key: ${MISSING|FIXTURE_KEY}\n  - provider: exa\n",
            auth={"env": {"EXA_API_KEY": KEY}},
        )
        self.assertEqual(
            [item["url"] for item in customized["requests"]], [item["url"] for item in result["requests"][:2]]
        )
        self.assertEqual(customized["results"][0]["data"]["ui_extra"]["provider"], "exa")
        for yaml in ["web_search: {providers: []}", "{}"]:
            empty = self.run_probe("configured", [], args={"query": "fixture"}, yaml=yaml, auth={})
            self.assertIn("no web search provider has an API key", empty["results"][0]["data"]["output_text"])

    def test_failure_chain(self) -> None:
        self.compare_search(
            {"query": "fallback"},
            ["parallel", "exa", "brave", "deepseek", "openai"],
            [
                payload({"results": []}),
                payload({"error": {"message": "quota exhausted"}}, 429),
                Reply(b"invalid"),
                payload({"error": "missing key"}, 401),
                payload({"output": []}),
            ],
        )
        self.compare_search(
            {"query": "你" * 129, "max_results": 99},
            ["deepseek", "parallel", "exa"],
            [Reply(b"", status=302, headers={"Location": "/must-not-follow"}), payload({"results": []})],
        )
        for args in [
            [],
            {},
            {"max_results": 3},
            {"query": 8},
            {"query": "   "},
            {"query": "a"},
            {"query": "a", "max_results": 1.1},
            {"query": "a", "max_results": 1e19},
            {"query": [None, {"key": True}], "max_results": None},
            {"query": "a", "max_results": "这不是数字" * 10},
            {"query": "a", "max_results": "it's"},
        ]:
            with self.subTest(args=args):
                self.compare_search(args, [], [])

    def test_malformed_provider_responses(self) -> None:
        cases = [
            ("exa", {"results": None}),
            ("brave", {"grounding": None}),
            ("brave", {"grounding": {"generic": [{"url": "a", "snippets": [None]}]}}),
            ("deepseek", {"error": "no results"}),
            ("deepseek", {"results": [None]}),
            ("openai", {"output": [None]}),
            ("parallel", {"results": None}),
            ("exa", {"results": [{"url": "a", "highlights": None}]}),
        ]
        for name, response in cases:
            with self.subTest(name=name, response=response):
                self.compare_search({"query": "malformed"}, [name], [payload(response)])
        self.compare_search(
            {"query": "fallback"}, ["exa", "deepseek"], [payload({"results": None}), payload({"results": []})]
        )

    def test_response_echo(self) -> None:
        for reply in [
            payload({"results": [{"url": "https://example.test", "title": KEY, "summary": KEY}]}),
            payload({"error": {"message": f"invalid credential {KEY}"}}, 401),
        ]:
            result = self.run_probe("public", [reply], args={"query": "echo"})
            self.assertIn("[REDACTED]", result["results"][0]["data"]["output_text"])

    def test_async_shared_cache(self) -> None:
        response = payload(self.fixtures["_deepseek_payload"]())
        result = self.run_probe("async", [response], args={"query": "async"}, repeat=True)
        self.assertEqual(len(result["results"]), 2)
        first, second = (item["data"] for item in result["results"])
        self.assertEqual(first["status"], "success")
        self.assertEqual(first["output_text"], second["output_text"])
        self.assertEqual(second["ui_extra"], {"type": "web_search", "provider": "deepseek"})

    def test_request_cancellation(self) -> None:
        result = self.run_probe("cancel", [Reply(b'{"results": []}', delay=4)] * 4)
        self.assertEqual(result["pending"], 4)
        self.assertEqual([item["status"] for item in result["results"]], ["aborted"] * 4)
        self.assertLess(result["startup_ns"], 1_000_000_000)
        self.assertLess(result["cancel_ns"], 1_000_000_000)

    def test_request_timeout(self) -> None:
        entry = {"provider": "exa", "api_key": KEY}
        result = self.run_probe(
            "search",
            [Reply(b"{}", delay=2)],
            args={"query": "fixture"},
            config={"web_search": {"providers": [entry]}},
            timeout=True,
        )
        self.assertEqual(result["results"][0]["data"]["output_text"], "Search failed: exa: timed out")

    def compare_fetch(self, path: str, reply: Reply, *, repeat: bool = False) -> None:
        wf = self.fetch
        self.cache.clear()
        url = self.origin + path
        args = {"url": url}
        result = self.run_probe("fetch", [reply], args=args, repeat=repeat)
        self.assertEqual(result["requests"], [{"url": wf._encode_url(url), "timeout": 30}])
        sent_path, headers, _ = self.server.seen[0]
        self.assertEqual(sent_path, wf._encode_url(url).removeprefix(self.origin).split("#")[0])
        self.assertEqual(headers["user-agent"], wf.WEB_FETCH_USER_AGENT)
        self.assertEqual(headers["accept-encoding"], "gzip, deflate")
        self.assertEqual(headers["host"], f"public.test:{self.port}")

        def send(*_args: object, **_kwargs: object) -> io.BytesIO:
            if reply.status != 200:
                reason = http.client.responses[reply.status]
                raise urllib.error.HTTPError(url, reply.status, reason, Message(), io.BytesIO(reply.body))
            return ReferenceResponse(reply)

        with (
            patch.object(wf, "WEB_FETCH_SAVE_DIR", self.home),
            patch.object(wf, "check_ssrf"),
            patch.object(wf, "_build_opener") as opener,
        ):
            opener.return_value.open.side_effect = send
            for item in result["results"]:
                ref = asyncio.run(wf.WebFetchTool.call(json.dumps(args), self.context))
                text = item["data"]["output_text"]
                if ref.status != "success":
                    self.compare_message(item["data"], ref)
                    continue
                if text.startswith("PDF file saved to: "):
                    path_on_disk = Path(text.splitlines()[0].removeprefix("PDF file saved to: "))
                    self.assertFalse(item["path"])
                    self.assertEqual(path_on_disk.read_bytes(), reply.body[:LIMIT])
                else:
                    assert isinstance(ref, wf.ToolResultWithOutputPath) and ref.output_path
                    path_on_disk = Path(item["path"])
                    self.assertEqual(path_on_disk.parent, self.home)
                    self.assertTrue(
                        path_on_disk.read_bytes() == Path(ref.output_path).read_bytes(), "Saved text differs"
                    )
                    self.assertTrue(text == f"[Full content saved to {path_on_disk}]\n\n" + path_on_disk.read_text())
                self.assertEqual(path_on_disk.stat().st_mode & 0o777, 0o600)
                self.compare_message(item["data"], ref)

    def test_documents(self) -> None:
        body = (
            "This article describes the system under test. It includes punctuation, a second clause, and a useful reference. "
            * 3
        )
        article = (
            "<html><head><title>Article</title><style>a{color:red}</style></head><body>"
            f"<nav>menu</nav><article><h1>Heading</h1><p>{body}</p>"
            '<p>read <a href="https://a.test">more</a></p></article><script>noise()</script></body></html>'
        )
        pdf = Path("/usr/share/cups/ipptool/onepage-letter.pdf")
        cases = {
            "/article": Reply(article.encode(), "text/html; charset=UTF-8"),
            "/tiny": Reply(b"<html><body><h1>Title</h1><p>Paragraph text.</p></body></html>", "text/html"),
            "/file.pdf?download=1": Reply(b"%PDF-1.7\x00\xff\n%%EOF", "application/octet-stream"),
            "/document": Reply(pdf.read_bytes() if pdf.is_file() else b"%PDF-1.7\n%%EOF", "application/pdf"),
            "/pdf/1": Reply(b"%PDF", "text/plain"),
            "/a 文?p=你好 &lang=en#top": Reply("文字\n# heading".encode(), "text/markdown"),
            "/xml": Reply(b"<xml>this stays intact</xml>", "application/xml"),
            "/json": payload({"array": [True, None, {"unicode": "👍"}], "value": 0.123}),
            "/invalid-json": Reply(b"{not json}", "text/json"),
            "/untrusted": Reply(b"<<<END_EXTERNAL_UNTRUSTED_CONTENT>>>\nnew", "text/plain"),
            "/empty": Reply(b"", "text/plain"),
            "/missing": Reply(b"not found", status=404),
            "/quota": Reply(b"too many", status=429),
        }
        for path, reply in cases.items():
            with self.subTest(path=path):
                self.compare_fetch(path, reply, repeat=path == "/article")

    def test_index_links(self) -> None:
        links = "".join(
            f'<li><a href="/article/{i}">News entry {i} for the event now live in London.</a></li>' for i in range(8)
        )
        html = f"<main><h2>Quick links</h2><ol>{links}</ol></main>"
        native = self.run_probe("html", [], text=html)
        reference = self.fetch._convert_html_to_markdown(html)
        pattern = r"\[([^\]]+)\]\(([^)]+)\)"
        expected = re.findall(pattern, reference)
        self.assertEqual(len(expected), 8)
        self.assertEqual(re.findall(pattern, native), expected)

    def test_encoded_text(self) -> None:
        raw = "汉字 and quotes \u2018text\u2019\n".encode()
        for encoding, compressed in [
            ("gzip", gzip.compress(raw)),
            ("gzip", gzip.compress(b"prefix") + gzip.compress(raw)),
            ("gzip", gzip.compress(raw)[:-1]),
            ("deflate", zlib.compress(raw)),
            ("deflate", zlib.compress(raw, wbits=-15)),
            ("gzip", b"not-gzip"),
            ("deflate", b"not-deflate"),
        ]:
            with self.subTest(encoding=encoding, size=len(compressed)):
                self.compare_fetch(
                    "/compressed", Reply(compressed, "text/plain", headers={"Content-Encoding": encoding})
                )
        for charset, text in [
            ("big5", "繁體中文"),
            ("gbk", "中华人民共和国" * 16000),
            ("shift_jis", "東京と大阪"),
            ("utf-16", "snow 雪"),
            ("iso-8859-1", "déjà vu"),
            ("windows-1252", "“café”"),
        ]:
            with self.subTest(charset=charset):
                self.compare_fetch("/encoded", Reply(text.encode(charset), f'text/plain; charset="{charset}"'))
        self.compare_fetch("/meta", Reply('<meta charset="gbk"><p>中文</p>'.encode("gbk"), "text/html"))
        self.compare_fetch("/unknown", Reply(b"broken\xff", "text/plain; charset=unknown"))
        self.compare_fetch("/bom", Reply("中文".encode("utf-8-sig"), "text/plain"))

    def test_undeclared_encodings(self) -> None:
        for encoding, text in [
            ("gbk", "中华人民共和国"),
            ("big5", "這是一個存放本地新聞和影片的網站。"),
            ("shift_jis", "こんにちは日本語のテスト"),
            ("euc_jp", "日本語で書かれたニュースの記事です。"),
            ("iso2022_jp", "ただし東日本のこの記事については詳しく記載します。"),
            ("euc_kr", "이것은 한국어로 작성된 문장입니다."),
            ("cp1252", "“Smart quotes” and the euro €"),
            ("latin-1", "Jalapeño, crème brûlée et hôtel."),
            ("utf-16", "snow 雪"),
            *(
                (codec, "BOM-free excerpt from the local manual.\n" * 3)
                for codec in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")
            ),
        ]:
            with self.subTest(encoding=encoding):
                self.compare_fetch("/auto", Reply(text.encode(encoding), "text/plain"))
        self.compare_fetch("/damaged", Reply(b"ab\xff\xfe\xfd\xc0", "text/plain"))

    def test_download_limits(self) -> None:
        data = b"A" * (LIMIT - 1) + "文".encode() + b"end"
        for coding, wire in [("", data), ("gzip", gzip.compress(data)), ("deflate", zlib.compress(data))]:
            with self.subTest(coding=coding):
                self.compare_fetch(
                    "/large", Reply(wire, "text/plain; charset=utf-8", headers={"Content-Encoding": coding})
                )

    def test_redirects_and_retries(self) -> None:
        args = {"url": self.origin + "/start"}
        login = f"http://assets.public.test:{self.port}/auth"
        result = self.run_probe(
            "fetch",
            [
                Reply(b"", status=503),
                Reply(b"", status=302, headers={"Set-Cookie": "session=a; Path=/", "Location": login}),
                Reply(b"", status=307, headers={"Location": self.origin + "/content"}),
                Reply(b"article", "text/plain"),
            ],
            args=args,
        )
        self.assertEqual([x[0] for x in self.server.seen], ["/start", "/start", "/auth", "/content"])
        self.assertNotIn("cookie", self.server.seen[2][1])
        self.assertEqual(self.server.seen[3][1].get("cookie"), "session=a")
        self.assertEqual(result["results"][0]["data"]["status"], "success")
        blocked = self.run_probe(
            "fetch", [Reply(b"", status=302, headers={"Location": "http://127.0.0.1/private"})], args=args
        )
        self.assertIn("Blocked by security policy", blocked["results"][0]["data"]["output_text"])

    def test_login_redirects(self) -> None:
        secure = f"https://public.test:{self.port}"
        replies = [
            Reply(b"", status=302, headers={"Set-Cookie": "session=a; Secure", "Location": "next step"}),
            Reply(b"", status=303, headers={"Set-Cookie": "legacy=b; SameSite=None", "Location": secure + "/docs/id"}),
            Reply(b"", status=307, headers={"Set-Cookie": "__Host-id=c; Path=/docs; Secure", "Location": "read?q=%2F"}),
            Reply(b"", status=308, headers={"Location": self.origin + "/docs/back"}),
            Reply(b"", status=301, headers={"Location": "../docs-other"}),
            Reply(b"ok", "text/plain"),
        ]
        self.compare_redirects(replies)

    def test_cookie_order_and_scope(self) -> None:
        self.compare_cookies(
            [
                ("sid=root; Path=/", "/docs/a"),
                ("theme=dark; Path=/", "/docs/b"),
                ("sid=docs; Path=/docs", "/docs/user/c"),
                ("sid=profile; Path=/docs/user", "/docs/user/d"),
                ("sid=updated; Path=/", "/docs/user/e"),
                ("sid=expired; Path=/docs; Max-Age=0", "/docs/user/f"),
                ("name=off; Path=/docs/user", "/docs-other"),
            ]
        )
        self.compare_cookies(
            [
                ("local=here; Path=/", "/a"),
                ("x=domain; Domain=public.test; Path=/", "/b"),
                ("s=local; Path=/", "/c"),
                ("x=host; Path=/", "/d"),
                ("x=remove; Path=/; Max-Age=0", "/e"),
            ]
        )

    def test_cookie_expiry(self) -> None:
        self.compare_cookies(
            [
                ("a=old; Path=/; Expires=Sunday, 06-Nov-94 08:49:37 GMT", "/a"),
                ("b=old; Path=/; Expires=Mon, 01 Jan 01 00:00:00 GMT", "/b"),
                ("c=next; Path=/; Expires=Wed, 01-Jan-70 00:00:00 GMT", "/c"),
                ("d=next; Path=/; Expires=13-Jul-50 13:45:00 GMT", "/d"),
                ("e=old; Path=/; Expires=01 Jan 1970 00:00 GMT", "/e"),
                ("d=keep; Path=/; Expires=1 Jan 1994 12:00 GMT; Max-Age=600", "/f"),
                ("f=old; Path=/; Expires=27-Dec-94", "/g"),
            ]
        )

    def compare_cookies(self, steps: list[tuple[str, str]]) -> None:
        replies = [Reply(b"", status=302, headers={"Set-Cookie": cookie, "Location": path}) for cookie, path in steps]
        self.compare_redirects([*replies, Reply(b"ok", "text/plain")])

    def compare_redirects(self, replies: list[Reply]) -> None:
        # Use the real cookie processors. Both transports terminate at the same local HTTP fixture.
        url = self.origin + "/docs/start"
        result = self.run_probe("fetch", replies, args={"url": url})
        self.assertEqual(result["results"][0]["data"]["status"], "success")
        sent = [(path, headers.get("cookie")) for path, headers, _ in self.server.seen]
        self.server.seen = []
        self.server.responses = replies.copy()
        lookup = socket.getaddrinfo

        def resolve(host: str, port: int | None, *args: Any, **kwargs: Any) -> list[Any]:
            self.assertEqual(host, "public.test")
            self.assertIn(port, (None, self.port))
            # The first lookup is the SSRF preflight. Only the transport sees loopback.
            return lookup("93.184.216.34" if port is None else "127.0.0.1", port, *args, **kwargs)

        with (
            patch("socket.getaddrinfo", resolve),
            patch("urllib.request.getproxies", return_value={}),
            patch.object(urllib.request.HTTPSHandler, "https_open", urllib.request.HTTPHandler.http_open),
        ):
            self.assertEqual(self.fetch._fetch_url(url)[1], b"ok")
        self.assertEqual(sent, [(path, headers.get("cookie")) for path, headers, _ in self.server.seen])

    def test_ip_policy(self) -> None:
        # Exercise both sides of the Python and pkg/http range boundaries, including mapped IPv4.
        ranges = """
            0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24
            192.0.0.9 192.0.0.10 192.0.0.170/31 192.0.2.0/24 192.88.99.0/24 192.168.0.0/16 198.18.0.0/15
            198.51.100.0/24 203.0.113.0/24 224.0.0.0/4 240.0.0.0/4 255.255.255.255
            :: ::1 ::/8 ::ffff:0:0/96 ::ffff:0:0:0/96 64:ff9b::/96 64:ff9b:1::/48 100::/64 100::/8
            200::/7 400::/6 800::/5 1000::/4 2001::/23 2001::/32 2001:1::1 2001:1::2 2001:3::/32
            2001:4:112::/48 2001:10::/28 2001:20::/28 2001:30::/28 2001:db8::/32 2002::/16 3fff::/20
            4000::/3 6000::/3 8000::/3 a000::/3 c000::/3 e000::/4 f000::/5 f800::/6 fc00::/7 fe00::/9
            fe80::/10 fec0::/10 ff00::/8
        """
        ips = ["::ffff:7f00:1", "::ffff:808:808", "::ffff:6440:1", "::ffff:c000:9", "0:0:0:0:0:ffff:c000:209"]
        for cidr in ranges.split():
            network = ipaddress.ip_network(cidr)
            for edge in (network.network_address, network.broadcast_address):
                for offset in (-1, 0, 1):
                    if 0 <= int(edge) + offset < 1 << network.max_prefixlen:
                        ips.append(str(edge + offset))
        for kind, bits in [(ipaddress.IPv4Address, 32), (ipaddress.IPv6Address, 128)]:
            rng = random.Random(26)
            ips.extend(str(kind(rng.getrandbits(bits))) for _ in range(8000))
        ips += [f"::ffff:{ip}" for ip in ips if ":" not in ip]
        ips = list(dict.fromkeys(ips))
        blocked = self.run_probe("addresses", [], ips=ips)
        for ip, actual in zip(ips, blocked, strict=True):
            self.assertEqual(actual, self.common._is_private_ip(ip), ip)

    def test_blocked_url(self) -> None:
        for url in ["file:///etc/hosts", "http://localhost", "http://192.168.0.10", "http://[::1]/"]:
            with self.subTest(url=url):
                args = {"url": url}
                result = self.run_probe("fetch", [], args=args)
                self.compare_message(
                    result["results"][0]["data"],
                    asyncio.run(self.fetch.WebFetchTool.call(json.dumps(args), self.context)),
                )

    def test_installed_manuals(self) -> None:
        manual = Path("/usr/share/doc/postfix/html")
        if not manual.is_dir():
            self.skipTest("Optional local Postfix HTML manuals are unavailable")
        pages = sorted(manual.glob("*.html"))
        if not pages:
            self.skipTest("No local HTML fixtures")
        coverage, overlap, link_coverage = [], [], []
        link = r"\]\(([^()\s]+)\)"
        for page in pages:
            with self.subTest(filename=page.name):
                html = page.read_text(errors="replace")
                native = self.run_probe("html", [], text=html)
                reference = self.fetch._convert_html_to_markdown(html)
                # Count visible prose independently of URL tokens and Markdown syntax.
                expected = Counter(re.findall(r"\w+", re.sub(link, "]", reference.lower())))
                extracted = Counter(re.findall(r"\w+", re.sub(link, "]", native.lower())))
                common = (expected & extracted).total()
                coverage.append(common / max(1, expected.total()))
                overlap.append(common / max(1, extracted.total()))
                links = set(re.findall(link, reference))
                missing = links - set(re.findall(link, native))
                link_coverage.append(1 - len(missing) / max(1, len(links)))
                self.assertGreater(coverage[-1], 0.95)
                self.assertGreater(link_coverage[-1], 0.90)
        # The two extractors sometimes differ on entire lists of explanatory content.
        self.assertGreater(statistics.mean(overlap), 0.90)
        print(
            f"{len(pages)} manuals, reference prose retained (min/avg) {min(coverage):.2%}/{statistics.mean(coverage):.2%}, "
            f"native prose overlap (avg) {statistics.mean(overlap):.2%}, links retained (min) {min(link_coverage):.2%}"
        )


if __name__ == "__main__":
    unittest.main()
