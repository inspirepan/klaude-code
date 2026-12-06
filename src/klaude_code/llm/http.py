"""Shared HTTP timeout and transport helpers for LLM clients."""

from __future__ import annotations

import os
import socket
import ssl
from collections.abc import Iterator, Mapping
from urllib.parse import urlparse

import certifi
import httpx
import httpx2

try:
    import zstandard as _zstd  # type: ignore[import-untyped]
except ImportError:
    _zstd = None  # ty: ignore[invalid-assignment]

from klaude_code.const import LLM_HTTP_TIMEOUT_CONNECT, LLM_HTTP_TIMEOUT_READ, LLM_HTTP_TIMEOUT_TOTAL
from klaude_code.log import log_debug

try:
    from httpx._utils import get_environment_proxies
except ImportError:
    # Installed (non-lockfile) environments may resolve a newer httpx whose
    # internals moved; degrade to no keepalive rather than fail at import.
    get_environment_proxies = None  # ty: ignore[invalid-assignment]

try:
    from httpx2._utils import get_environment_proxies as get_httpx2_environment_proxies
except ImportError:
    get_httpx2_environment_proxies = None  # ty: ignore[invalid-assignment]

# TCP keepalive cadence: start probing after 60s idle, then every 10s, giving
# up after 3 unanswered probes (~90s total). A connection idle through an OS
# suspend looks healthy locally but is dead at the peer; without keepalive the
# first request after wake hangs until the read timeout (285s). Kernel
# keepalive timers fire promptly after wake, so the dead peer is detected in
# about a minute and the request fails fast into the retry loop instead.
_TCP_KEEPALIVE_IDLE_SECONDS = 60
_TCP_KEEPALIVE_INTERVAL_SECONDS = 10
_TCP_KEEPALIVE_PROBE_COUNT = 3


def create_http_timeout() -> httpx.Timeout:
    """Standard LLM client timeout: total budget with separate connect/read limits."""
    return httpx.Timeout(LLM_HTTP_TIMEOUT_TOTAL, connect=LLM_HTTP_TIMEOUT_CONNECT, read=LLM_HTTP_TIMEOUT_READ)


def create_image_fetch_timeout() -> httpx.Timeout:
    """Timeout for synchronous image fetches (read budget without a separate total)."""
    return httpx.Timeout(LLM_HTTP_TIMEOUT_READ, connect=LLM_HTTP_TIMEOUT_CONNECT)


def create_http_transport(*, proxy: str | None = None) -> httpx.AsyncHTTPTransport:
    """Async transport with TCP keepalive so dead connections fail fast.

    Note: httpx does not forward socket_options on its SOCKS-proxy branch, so
    socks:// proxies get proxied connections without keepalive.
    """
    return httpx.AsyncHTTPTransport(
        proxy=proxy,
        socket_options=_tcp_keepalive_socket_options(),
        verify=_create_ssl_context(),
    )


_ZSTD_MIN_BODY_BYTES = 1024
_OPENAI_OFFICIAL_HOSTS = frozenset({"api.openai.com"})


def is_openai_official_base_url(base_url: str | None) -> bool:
    """Return True when ``base_url`` targets OpenAI's official API host (or is unset/default)."""
    if not base_url:
        return True
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return False
    return host in _OPENAI_OFFICIAL_HOSTS


class _ZstdRequestTransport(httpx.AsyncBaseTransport):
    """Wrap an httpx AsyncBaseTransport to zstd-compress large JSON POST bodies to OpenAI /responses."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        is_buffered_body = isinstance(request.stream, httpx.ByteStream) or (
            "content-length" in request.headers and "transfer-encoding" not in request.headers
        )
        if (
            _zstd is not None
            and is_buffered_body
            and request.method == "POST"
            and request.url.path.rstrip("/").endswith("/responses")
            and "content-encoding" not in request.headers
            and is_openai_official_base_url(str(request.url))
            and os.environ.get("KLAUDE_OPENAI_ZSTD", "1") != "0"
        ):
            raw = await request.aread()
            if len(raw) >= _ZSTD_MIN_BODY_BYTES:
                compressed = _zstd.ZstdCompressor(level=3).compress(raw)
                if len(compressed) < len(raw):
                    headers = httpx.Headers(request.headers)
                    headers.pop("transfer-encoding", None)
                    headers["content-encoding"] = "zstd"
                    headers["content-length"] = str(len(compressed))
                    request = httpx.Request(
                        method=request.method,
                        url=request.url,
                        headers=headers,
                        content=compressed,
                        extensions=request.extensions,
                    )
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def is_mock_http_client(sdk_client: object) -> bool:
    """Return True when ``sdk_client`` uses a test/mock transport instead of live network sockets."""
    http_client = getattr(sdk_client, "_client", None)
    if http_client is None:
        return True
    transport = getattr(http_client, "_transport", None)
    while isinstance(transport, _ZstdRequestTransport):
        transport = transport._inner
    return transport is None or not isinstance(transport, httpx.AsyncHTTPTransport)


def create_async_http_client() -> httpx.AsyncClient:
    """Async httpx client with the standard LLM timeout, TCP keepalive, and OpenAI /responses zstd."""

    def _wrap(transport: httpx.AsyncBaseTransport) -> httpx.AsyncBaseTransport:
        return _ZstdRequestTransport(transport)

    if get_environment_proxies is None:
        # Env-proxy rebuild is impossible without httpx internals; fall back
        # to httpx defaults (env proxies keep working, keepalive is lost).
        log_debug("httpx._utils.get_environment_proxies unavailable; TCP keepalive disabled")
        return httpx.AsyncClient(timeout=create_http_timeout(), follow_redirects=True)
    mounts: dict[str, httpx.AsyncBaseTransport | None] = {
        pattern: None if proxy_url is None else _wrap(create_http_transport(proxy=proxy_url))
        for pattern, proxy_url in get_environment_proxies().items()
    }
    # follow_redirects mirrors the openai/anthropic SDK default clients.
    return httpx.AsyncClient(
        timeout=create_http_timeout(),
        transport=_wrap(create_http_transport()),
        mounts=mounts,
        follow_redirects=True,
    )


# The anthropic SDK (>= 1.8) rejects `httpx` objects and requires `httpx2`
# ones, so its clients build their transport from the twins below instead of
# the `httpx` helpers above. Keep the two families in sync.
def create_httpx2_http_timeout() -> httpx2.Timeout:
    """httpx2 twin of create_http_timeout."""
    return httpx2.Timeout(LLM_HTTP_TIMEOUT_TOTAL, connect=LLM_HTTP_TIMEOUT_CONNECT, read=LLM_HTTP_TIMEOUT_READ)


def create_httpx2_http_transport(*, proxy: str | None = None) -> httpx2.AsyncHTTPTransport:
    """httpx2 twin of create_http_transport."""
    return httpx2.AsyncHTTPTransport(
        proxy=proxy,
        socket_options=_tcp_keepalive_socket_options(),
        verify=_create_ssl_context(),
    )


def create_httpx2_async_http_client() -> httpx2.AsyncClient:
    """httpx2 twin of create_async_http_client, for SDKs that require httpx2."""
    if get_httpx2_environment_proxies is None:
        log_debug("httpx2._utils.get_environment_proxies unavailable; TCP keepalive disabled")
        return httpx2.AsyncClient(timeout=create_httpx2_http_timeout(), follow_redirects=True)
    mounts: dict[str, httpx2.AsyncHTTPTransport | None] = {
        pattern: None if proxy_url is None else create_httpx2_http_transport(proxy=proxy_url)
        for pattern, proxy_url in get_httpx2_environment_proxies().items()
    }
    return httpx2.AsyncClient(
        timeout=create_httpx2_http_timeout(),
        transport=create_httpx2_http_transport(),
        mounts=mounts,
        follow_redirects=True,
    )


def _create_ssl_context() -> ssl.SSLContext:
    # Mirror google-genai's semantics: certifi bundle *plus* the env overrides.
    # httpx's default picks SSL_CERT_FILE, else SSL_CERT_DIR, else certifi —
    # never combining — which would drop the certifi bundle on the Google
    # path, whose SDK used to combine them.
    return ssl.create_default_context(
        cafile=os.environ.get("SSL_CERT_FILE", certifi.where()),
        capath=os.environ.get("SSL_CERT_DIR") or None,
    )


def _tcp_keepalive_socket_options() -> list[tuple[int, int, int]]:
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    # macOS spells the idle-time option TCP_KEEPALIVE; Linux/Windows use TCP_KEEPIDLE.
    keepidle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
    if keepidle is not None:
        options.append((socket.IPPROTO_TCP, keepidle, _TCP_KEEPALIVE_IDLE_SECONDS))
    if hasattr(socket, "TCP_KEEPINTVL"):
        options.append((socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, _TCP_KEEPALIVE_INTERVAL_SECONDS))
    if hasattr(socket, "TCP_KEEPCNT"):
        options.append((socket.IPPROTO_TCP, socket.TCP_KEEPCNT, _TCP_KEEPALIVE_PROBE_COUNT))
    return options


SOCKS_PROXY_ENV_VARS = (
    "ALL_PROXY",
    "all_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
)

_SOCKS_PROXY_SCHEMES = ("socks://", "socks4://", "socks4a://", "socks5://", "socks5h://")


def configured_socks_proxy_var(environ: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if environ is None else environ
    for name in SOCKS_PROXY_ENV_VARS:
        value = env.get(name)
        if value and value.strip().lower().startswith(_SOCKS_PROXY_SCHEMES):
            return name
    return None


def is_missing_socks_proxy_support_error(exc: BaseException) -> bool:
    for current in _iter_exception_chain(exc):
        if not isinstance(current, ImportError):
            continue
        message = str(current).lower()
        if "socks" in message and ("socksio" in message or "python-socks" in message):
            return True
    return False


def _iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__
