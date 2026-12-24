import http.client
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, ClassVar
from urllib.parse import urlparse

from protolink.llms._streaming import response_error
from protolink.llms.actions import AgentCallAction, LLMActionResult, ToolCallAction, action_to_json
from protolink.llms.base import ToolCallingMode
from protolink.llms.history import ConversationHistory
from protolink.llms.metrics import usage_metadata
from protolink.llms.parsing import normalize_native_text
from protolink.llms.server.base import ServerLLM
from protolink.llms.tool_calling import (
    ChatCompletionStreamAccumulator,
    chat_completion_stream_delta,
    chat_completion_tools,
    native_tool_call_to_action,
    parse_json_arguments,
    should_include_agent_tools,
)
from protolink.security import Auth
from protolink.tools import BaseTool
from protolink.types import LLMProvider
from protolink.utils.logging import get_logger

logger = get_logger(__name__)


class LlamaCPPServerLLM(ServerLLM):
    """Llama.cpp Server implementation of the LLM interface. Communicates directly with the `llama-server` via HTTP."""

    _native_tool_calling_available: ClassVar[bool] = True

    provider: ClassVar[LLMProvider] = "llama.cpp-server"
    DEFAULT_MODEL: ClassVar[str] = "gemma4:e4b"
    DEFAULT_MODEL_PARAMS: ClassVar[dict[str, Any]] = {
        "temperature": 1.0,
    }
    REQUEST_TIMEOUT: ClassVar[int] = 90
    _CHAT_TIMEOUT: ClassVar[int] = 300

    def __init__(
        self,
        *,
        base_url: str | None = None,
        auth: Auth | None = None,
        headers: dict[str, str] | None = None,
        model: str | None = None,
        model_params: dict[str, Any] | None = None,
        supports_tool_calling: bool = False,
        tool_calling: ToolCallingMode | None = None,
    ) -> None:
        """Create the adapter with an optional runtime tool-calling policy.

        Pass auth to resolve credentials lazily for each HTTP request.
        ``tool_calling`` accepts ``auto``, ``native`` or ``json``. Omit it
        to preserve the adapter default; the option is never forwarded as
        a provider generation setting. See ``LLM.resolve_tool_calling``.
        """
        resolved_model = model or self.DEFAULT_MODEL
        merged_params = {**self.DEFAULT_MODEL_PARAMS, **(model_params or {})}

        resolved_base_url = base_url or os.getenv("LLAMACPP_SERVER_URL", "http://localhost:8080")

        super().__init__(
            model=resolved_model,
            model_params=merged_params,
            base_url=resolved_base_url,
            supports_tool_calling=supports_tool_calling,
            tool_calling=tool_calling,
        )

        self.base_url = resolved_base_url
        self._bind_auth(self.provider, auth, self.base_url, headers=headers)
        self.headers = headers or {}
        if "Content-Type" not in self.headers:
            self.headers["Content-Type"] = "application/json"

        parsed = urlparse(self.base_url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Invalid URL scheme: {parsed.scheme}")
        if not parsed.hostname:
            raise ValueError("Invalid URL: missing hostname")

        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if auth is None:
            _ = self.validate_connection()

    # ----------------------------------------------------------------------
    # LLM calling (invocation)
    # ----------------------------------------------------------------------

    def call(self, history: ConversationHistory) -> str:
        """Generate a single non-streaming response from `llama-server`."""
        payload = {
            "model": self.model,
            "messages": history.messages,
            "stream": False,
            **self._model_params,
        }

        result = self._post_chat(payload)
        if "choices" in result and len(result["choices"]) > 0:
            return result["choices"][0]["message"]["content"]
        raise response_error("Unexpected response from llama-server", result, private=self.auth is not None)

    async def call_stream(self, history: ConversationHistory) -> AsyncIterator[str]:
        """Yield text as it arrives without blocking the event loop.

        Uses request-scoped async HTTP; completion, cancellation and explicit
        iterator closure release the connection. JSON-action mode yields raw
        JSON fragments. Requires ``httpx2`` (included in ``protolink[llms]``).
        """
        payload = {
            "model": self.model,
            "messages": history.messages,
            "stream": True,
            **self._model_params,
        }

        async with self._http_stream(
            f"{self.base_url.rstrip('/')}/v1/chat/completions",
            payload,
            headers=self.headers,
            timeout=self._CHAT_TIMEOUT,
            provider="llama.cpp server",
        ) as stream:
            async for chunk in stream:
                content, _ = chat_completion_stream_delta(chunk)
                if content:
                    yield content

    def call_action(
        self,
        history: ConversationHistory,
        *,
        tools: dict[str, BaseTool],
        agent_callback_available: bool = False,
        agent_cards: list[Any] | None = None,
    ) -> LLMActionResult:
        """Return one typed action from llama.cpp server.

        Native tool calling is opt-in because llama.cpp behavior depends on the
        selected model, chat template and server build. When disabled, Protolink
        uses the prompt JSON fallback. When enabled, this method sends
        Chat-Completions-style tools and normalizes returned tool calls.
        """
        if not self.uses_native_action_prompt:
            return super().call_action(
                history,
                tools=tools,
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
            )
        tool_specs = chat_completion_tools(
            tools,
            include_agent_tools=should_include_agent_tools(
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
            ),
        )
        payload = {
            "model": self.model,
            "messages": history.messages,
            "stream": False,
            **self._model_params,
        }
        if tool_specs:
            payload["tools"] = tool_specs
            payload["tool_choice"] = "auto"
        return self._action_from_chat_result(self._post_chat(payload))

    async def call_action_stream(
        self,
        history: ConversationHistory,
        *,
        tools: dict[str, BaseTool],
        agent_callback_available: bool = False,
        agent_cards: list[Any] | None = None,
        chunk_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMActionResult:
        """Return one action from a streaming ``llama-server`` response.

        The server exposes an OpenAI-compatible streaming shape, where content
        and tool calls arrive as incremental ``delta`` objects. Protolink
        accumulates those deltas until one complete tool call can be validated.
        If native tool calling is not explicitly enabled, the method delegates
        to the base JSON-stream fallback for small/local model friendliness.
        """
        if not self.uses_native_action_prompt:
            return await super().call_action_stream(
                history,
                tools=tools,
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
                chunk_callback=chunk_callback,
            )
        tool_specs = chat_completion_tools(
            tools,
            include_agent_tools=should_include_agent_tools(
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
            ),
        )
        payload = {
            "model": self.model,
            "messages": history.messages,
            "stream": True,
            **self._model_params,
        }
        if tool_specs:
            payload["tools"] = tool_specs
            payload["tool_choice"] = "auto"

        output_text: list[str] = []
        tool_accumulator = ChatCompletionStreamAccumulator()
        async with self._http_stream(
            f"{self.base_url.rstrip('/')}/v1/chat/completions",
            payload,
            headers=self.headers,
            timeout=self._CHAT_TIMEOUT,
            provider="llama.cpp server",
        ) as stream:
            async for chunk in stream:
                text, tool_call_deltas = chat_completion_stream_delta(chunk)
                if text:
                    output_text.append(text)
                    if chunk_callback is not None:
                        await chunk_callback(text)
                for tool_call_delta in tool_call_deltas:
                    tool_accumulator.add_delta(tool_call_delta)

        action = tool_accumulator.to_action()
        if action is not None:
            return LLMActionResult(
                action=action,
                raw_response=action_to_json(action),
                native=True,
                metadata={"provider": "llama.cpp-server", "streaming": True},
            )

        content = "".join(output_text).strip()
        if not content:
            raise ValueError("llama.cpp server stream did not contain content or tool_calls")
        return normalize_native_text(content, metadata={"provider": "llama.cpp-server", "streaming": True})

    # ----------------------------------------------------------------------
    # Utils
    # ----------------------------------------------------------------------

    def _new_connection(self, *, timeout: float | None = None) -> http.client.HTTPConnection:
        """Create a request-owned connection safe for concurrent worker calls."""
        parsed = urlparse(self.base_url)
        connection_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        return connection_type(self._host, self._port, timeout=self._CHAT_TIMEOUT if timeout is None else timeout)

    def _post_chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Read one completion using a connection closed on every exit path."""
        secret = self._resolve_secret()
        connection = self._new_connection()
        try:
            connection.request(
                method="POST",
                url=self._request_path("/v1/chat/completions"),
                body=json.dumps(payload),
                headers=self._request_headers(self.headers, secret),
            )
            response = connection.getresponse()
            self._check_response(secret, response.status)
            data = response.read().decode("utf-8")
        finally:
            connection.close()
        return json.loads(data)

    def validate_connection(self) -> bool:
        """Validate llama-server connectivity."""
        connection: http.client.HTTPConnection | None = None
        try:
            connection = self._new_connection(timeout=self.REQUEST_TIMEOUT)
            secret = self._resolve_secret()
            if secret is not None:
                connection.request(
                    "GET", self._request_path("/health"), headers=self._request_headers(self.headers, secret)
                )
            else:
                connection.request("GET", self._request_path("/health"))
            response = connection.getresponse()
            self._check_response(secret, response.status)
            if response.status != 200:
                logger.error(f"Llama.cpp Server unhealthy (HTTP {response.status})")
                return False

            return True

        except ConnectionRefusedError:
            logger.exception("Cannot connect to Llama.cpp Server (connection refused)")
            return False
        except TimeoutError:
            logger.exception("Connection to Llama.cpp Server timed out")
            return False
        except Exception as e:
            logger.exception(f"{e}")
            return False
        finally:
            if connection is not None:
                connection.close()

    def _action_from_chat_result(self, payload: dict[str, Any]) -> LLMActionResult:
        """Normalize a llama.cpp chat-completion payload into one action."""
        choices = payload.get("choices") or []
        if not choices:
            raise ValueError("llama.cpp server response did not contain choices")
        message = choices[0].get("message") or {}
        tool_calls = message.get("tool_calls") or []
        if tool_calls:
            action = self._action_from_tool_call(tool_calls[0])
            return LLMActionResult(
                action=action,
                raw_response=action_to_json(action),
                native=True,
                metadata=usage_metadata({"provider": "llama.cpp-server"}, payload),
            )

        content = str(message.get("content") or "").strip()
        if not content:
            raise ValueError("llama.cpp server response did not contain content or tool_calls")
        return normalize_native_text(content, metadata=usage_metadata({"provider": "llama.cpp-server"}, payload))

    @staticmethod
    def _action_from_tool_call(call: Any) -> ToolCallAction | AgentCallAction:
        """Convert one chat-completion tool call into a Protolink action."""
        function = call.get("function", {}) if isinstance(call, dict) else getattr(call, "function", {})
        name = function.get("name") if isinstance(function, dict) else getattr(function, "name", None)
        raw_args = function.get("arguments") if isinstance(function, dict) else getattr(function, "arguments", None)
        return native_tool_call_to_action(str(name), parse_json_arguments(raw_args))
