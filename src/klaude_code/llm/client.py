from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from uuid import uuid4

from klaude_code.protocol import llm_param, message


def session_headers(provider_name: str, session_id: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if session_id:
        headers["x-session-id"] = session_id
    if provider_name in {"opencode-go", "opencode-go-responses"}:
        headers["x-opencode-session"] = session_id or uuid4().hex
    return headers


class LLMStreamABC(ABC):
    """Abstract base class for LLM streaming response with state access.

    Provides both async iteration over stream items and access to accumulated
    message state for cancellation scenarios.
    """

    request_image_hashes: tuple[str, ...] | None = None

    @abstractmethod
    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        """Iterate over stream items."""
        ...

    @property
    def supports_mid_stream_interrupt(self) -> bool:
        """Whether this stream supports graceful mid-stream server interruption (e.g. WS response.interrupt)."""
        return False

    async def request_interrupt(self) -> bool:
        """Ask the upstream server to cleanly discard partial output and close the current turn."""
        return False

    async def aclose(self) -> None:
        """Release any underlying transport resources even if the stream was never iterated."""
        return None

    @abstractmethod
    def get_partial_message(self) -> message.AssistantMessage | None:
        """Get accumulated message for cancel scenarios.

        Returns the message constructed from accumulated parts so far,
        including thinking and assistant text. Returns None if no content
        has been accumulated yet.

        """
        ...


class LLMClientABC(ABC):
    def __init__(self, config: llm_param.LLMConfigParameter) -> None:
        self._config = config

    @abstractmethod
    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        """Start an LLM call and return a stream object.

        The returned stream can be iterated to receive stream items,
        and provides get_partial_message() for cancellation scenarios.
        """
        raise NotImplementedError

    def get_llm_config(self) -> llm_param.LLMConfigParameter:
        return self._config

    def set_llm_config(self, config: llm_param.LLMConfigParameter) -> None:
        self._config = config

    async def aclose(self) -> None:
        """Close any persistent transport resources owned by this client (idempotent)."""
        return None

    @property
    def model_name(self) -> str:
        return self._config.model_id or ""

    @property
    def protocol(self) -> llm_param.LLMClientProtocol:
        return self._config.protocol
