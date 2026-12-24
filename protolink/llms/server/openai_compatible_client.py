from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, ClassVar

from protolink.llms.actions import LLMActionResult, action_to_json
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class OpenAICompatibleLLM(ServerLLM):
    """OpenAI-compatible Chat Completions client for local or custom servers.

    This client targets servers that expose ``/v1/chat/completions`` and
    ``/v1/models`` without requiring the official OpenAI SDK. It is useful for
    LM Studio, llama.cpp server, vLLM, LocalAI and similar local-first runtimes.
    """

    _native_tool_calling_available: ClassVar[bool] = True

    provider: ClassVar[LLMProvider] = "openai-compatible"
    DEFAULT_MODEL: ClassVar[str] = "local-model"
    DEFAULT_BASE_URL: ClassVar[str] = "http://localhost:1234/v1"
    BASE_URL_ENV: ClassVar[str] = "OPENAI_COMPATIBLE_BASE_URL"
    API_KEY_ENV: ClassVar[str] = "OPENAI_COMPATIBLE_API_KEY"
    DEFAULT_MODEL_PARAMS: ClassVar[dict[str, Any]] = {
        "temperature": 1.0,
    }
    REQUEST_TIMEOUT: ClassVar[int] = 300

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        auth: Auth | None = None,
        headers: dict[str, str] | None = None,
        model: str | None = None,
        model_params: dict[str, Any] | None = None,
        supports_tool_calling: bool = False,
        tool_calling: ToolCallingMode | None = None,
    ) -> None:
        """Create a client for an OpenAI-compatible chat completions server.

        Args:
            base_url: Base server URL. If omitted, reads
                ``OPENAI_COMPATIBLE_BASE_URL`` and falls back to
                ``http://localhost:1234/v1``.
            api_key: Optional bearer token. If omitted, reads
                ``OPENAI_COMPATIBLE_API_KEY``.
            auth: Optional outbound credentials resolved for each request instead of api_key.
            headers: Extra request headers merged into every request.
            model: Model id passed to the server.
            model_params: Generation parameters such as ``temperature``.
            supports_tool_calling: Whether this server can consume native tool
                calling payloads.
        """
        resolved_model = model or self.DEFAULT_MODEL
        merged_params = {**self.DEFAULT_MODEL_PARAMS, **(model_params or {})}
        resolved_base_url = (base_url or os.getenv(self.BASE_URL_ENV) or self.DEFAULT_BASE_URL).rstrip("/")

        super().__init__(
            model=resolved_model,
            model_params=merged_params,
            base_url=resolved_base_url,
            supports_tool_calling=supports_tool_calling,
            tool_calling=tool_calling,
        )

        self.base_url = resolved_base_url
        self._bind_auth(self.provider, auth, self.base_url, api_key=api_key, headers=headers)
        self.api_key = None if auth else api_key or os.getenv(self.API_KEY_ENV)
        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            **(headers or {}),
        }
        if self.api_key:
            self.headers.setdefault("Authorization", f"Bearer {self.api_key}")

        if auth is None:
            _ = self.validate_connection()

    def call(self, history: ConversationHistory) -> str:
        """Generate a single non-streaming chat completion."""
        params = dict(self._model_params)
        if "response_format" not in params:
            params["response_format"] = {"type": "json_object"}
        payload = {
            "model": self.model,
            "messages": history.messages,
            "stream": False,
            **params,
        }
        result = self._post_json(self._chat_completions_url, payload)
        return self._extract_message_content(result)

    async def call_stream(self, history: ConversationHistory) -> AsyncIterator[str]:
        """Yield text as it arrives without blocking the event loop.

        Uses request-scoped async HTTP; completion, cancellation and explicit
        iterator closure release the connection. JSON-action mode yields raw
        JSON fragments. Requires ``httpx2`` (included in ``protolink[llms]``).
        """
        params = dict(self._model_params)
        if "response_format" not in params:
            params["response_format"] = {"type": "json_object"}
        payload = {
            "model": self.model,
            "messages": history.messages,
            "stream": True,
            **params,
        }
        async with self._http_stream(
            self._chat_completions_url,
            payload,
            headers=self.headers,
            timeout=self.REQUEST_TIMEOUT,
            provider="OpenAI-compatible",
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
        """Return one typed action from a chat-completions-compatible server.

        Local and self-hosted OpenAI-compatible servers vary widely. By default
        Protolink uses the prompt JSON fallback. If ``supports_tool_calling`` is
        enabled for a known-good model/server, this method sends native function
        tool declarations and normalizes returned ``tool_calls`` into the same
        typed action protocol used by every provider.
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
        result = self._post_json(self._chat_completions_url, payload)
        return self._action_from_chat_result(result)

    async def call_action_stream(
        self,
        history: ConversationHistory,
        *,
        tools: dict[str, BaseTool],
        agent_callback_available: bool = False,
        agent_cards: list[Any] | None = None,
        chunk_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMActionResult:
        """Return one action from an OpenAI-compatible streaming response."""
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
            self._chat_completions_url,
            payload,
            headers=self.headers,
            timeout=self.REQUEST_TIMEOUT,
            provider="OpenAI-compatible",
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
                metadata={"provider": self.provider, "streaming": True},
            )

        content = "".join(output_text).strip()
        if not content:
            raise ValueError("OpenAI-compatible stream did not contain content or tool_calls")
        return normalize_native_text(content, metadata={"provider": self.provider, "streaming": True})

    def validate_connection(self) -> bool:
        """Validate that the configured server exposes a models endpoint."""
        secret = None
        try:
            secret = self._resolve_secret()
            request = urllib.request.Request(self._models_url, headers=self._request_headers(self.headers, secret))
            with self._open(request, timeout=3) as response:
                return 200 <= response.status < 300
        except Exception as exc:
            if self.auth is not None:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                    if exc.code == 401 and secret is not None:
                        self.auth._invalidate(secret)
                return False
            logger.warning(f"OpenAI-compatible connection validation failed for {self.base_url}: {exc}")
            return False

    @property
    def _chat_completions_url(self) -> str:
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/chat/completions"
        return f"{self.base_url}/v1/chat/completions"

    @property
    def _models_url(self) -> str:
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/models"
        return f"{self.base_url}/v1/models"

    def _open(self, request: urllib.request.Request, timeout: float) -> Any:
        if self.auth is not None:
            return urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout)
        return urllib.request.urlopen(request, timeout=timeout)

    def _post_json(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        secret = self._resolve_secret()
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=self._request_headers(self.headers, secret),
            method="POST",
        )
        try:
            with self._open(request, timeout=self.REQUEST_TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if secret is not None:
                exc.close()
                self._check_response(secret, exc.code)
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"OpenAI-compatible request failed with HTTP {exc.code}: {detail}") from exc

    def _extract_message_content(self, payload: dict[str, Any]) -> str:
        choices = payload.get("choices") or []
        if not choices:
            return ""
        message = choices[0].get("message") or {}
        content = message.get("content", "")
        if isinstance(content, list):
            return "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
        return str(content)

    def _extract_delta_content(self, payload: dict[str, Any]) -> str:
        choices = payload.get("choices") or []
        if not choices:
            return ""
        delta = choices[0].get("delta") or {}
        content = delta.get("content")
        if content is None:
            content = (choices[0].get("message") or {}).get("content")
        return str(content or "")

    def _action_from_chat_result(self, payload: dict[str, Any]) -> LLMActionResult:
        """Normalize a Chat Completions payload into one Protolink action."""
        choices = payload.get("choices") or []
        if not choices:
            raise ValueError("OpenAI-compatible response did not contain choices")

        message = choices[0].get("message") or {}
        tool_calls = message.get("tool_calls") or []
        if tool_calls:
            call = tool_calls[0]
            function = call.get("function", {}) if isinstance(call, dict) else getattr(call, "function", None)
            name = function.get("name") if isinstance(function, dict) else getattr(function, "name", None)
            raw_args = function.get("arguments") if isinstance(function, dict) else getattr(function, "arguments", None)
            action = native_tool_call_to_action(str(name), parse_json_arguments(raw_args))
            return LLMActionResult(
                action=action,
                raw_response=action_to_json(action),
                native=True,
                metadata=usage_metadata({"provider": self.provider}, payload),
            )

        content = str(message.get("content") or "").strip()
        if not content:
            raise ValueError("OpenAI-compatible response did not contain content or tool_calls")

        return normalize_native_text(content, metadata=usage_metadata({"provider": self.provider}, payload))


class LMStudioLLM(OpenAICompatibleLLM):
    """LM Studio client using its OpenAI-compatible local server."""

    provider: ClassVar[LLMProvider] = "lmstudio"
    DEFAULT_BASE_URL: ClassVar[str] = "http://localhost:1234/v1"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        auth: Auth | None = None,
        headers: dict[str, str] | None = None,
        model: str | None = None,
        model_params: dict[str, Any] | None = None,
        supports_tool_calling: bool = False,
        tool_calling: ToolCallingMode | None = None,
    ) -> None:
        """Create an LM Studio client using its local OpenAI-compatible API.

        Args:
            base_url: LM Studio server URL. If omitted, reads ``LMSTUDIO_URL``
                and falls back to ``http://localhost:1234/v1``.
            api_key: Optional bearer token. LM Studio accepts any value for
                local use, so ``"lm-studio"`` is used when no key is supplied.
            auth: Optional outbound credentials resolved for each request instead of api_key.
            headers: Extra request headers merged into every request.
            model: Model id selected in LM Studio.
            model_params: Generation parameters such as ``temperature``.
            supports_tool_calling: Whether this model/server setup supports
                native tool calling.
        """
        super().__init__(
            base_url=base_url or os.getenv("LMSTUDIO_URL") or self.DEFAULT_BASE_URL,
            api_key=api_key if auth else api_key or os.getenv("LMSTUDIO_API_KEY") or "lm-studio",
            auth=auth,
            headers=headers,
            model=model,
            model_params=model_params,
            supports_tool_calling=supports_tool_calling,
            tool_calling=tool_calling,
        )
