from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, ClassVar

from protolink.llms._deps import require_gemini
from protolink.llms.actions import LLMActionResult, action_to_json
from protolink.llms.api.base import APILLM
from protolink.llms.base import ToolCallingMode
from protolink.llms.history import ConversationHistory
from protolink.llms.metrics import usage_metadata
from protolink.llms.parsing import normalize_native_text
from protolink.llms.tool_calling import (
    gemini_function_declarations,
    native_tool_call_to_action,
    should_include_agent_tools,
)
from protolink.security import Auth
from protolink.tools import BaseTool
from protolink.types import LLMProvider
from protolink.utils.logging import get_logger

logger = get_logger(__name__)


class GeminiLLM(APILLM):
    """Google Gemini API implementation of the LLM interface."""

    _native_tool_calling_available: ClassVar[bool] = True
    _native_tool_calling_default: ClassVar[bool] = True

    provider: ClassVar[LLMProvider] = "gemini"

    # Pick a stable or "latest" model alias from Gemini API
    DEFAULT_MODEL: ClassVar[str] = "gemini-3-flash-preview"  # stable, high-quality text gen
    DEFAULT_MODEL_PARAMS: ClassVar[dict[str, Any]] = {
        # Google GenAI SDK specifics:
        # You can pass config dicts such as temperature, thinking budgets, etc.
        "temperature": 1.0,  # sampling randomness
        "top_p": 1.0,  # nucleus sampling
        # You may add other config options via the SDK's GenerateContentConfig
    }

    def __init__(
        self,
        *,
        api_key: str | None = None,
        auth: Auth | None = None,
        project: str | None = None,
        location: str | None = None,
        model: str | None = None,
        model_params: dict[str, Any] | None = None,
        base_url: str | None = None,
        tool_calling: ToolCallingMode | None = None,
    ) -> None:
        """Create the adapter with an optional runtime tool-calling policy.

        Use Auth.google() with project and location for Vertex AI. The SDK
        receives a native credential and a regional Google Cloud endpoint.
        Pass ``auth=`` instead of ``api_key=`` to resolve credentials lazily per request.
        ``tool_calling`` accepts ``auto``, ``native`` or ``json``. Omit it
        to preserve the adapter default; the option is never forwarded as
        a provider generation setting. See ``LLM.resolve_tool_calling``.
        """
        resolved_model = model or self.DEFAULT_MODEL
        merged_params = {
            **self.DEFAULT_MODEL_PARAMS,
            **(model_params or {}),
        }

        super().__init__(
            model=resolved_model,
            model_params=merged_params,
            base_url=base_url,
            tool_calling=tool_calling,
        )

        genai, GenerateContentConfig = require_gemini()  # noqa: N806
        self._GenerateContentConfig = GenerateContentConfig
        self._bind_auth(self.provider, auth, base_url, api_key=api_key)
        self.project, self.location = project, location
        if auth is not None and auth.kind == "google":
            import re

            if (
                base_url is not None
                or not project
                or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", project)
                or not re.fullmatch(r"[a-z0-9-]+", location or "")
            ):
                raise ValueError("Auth.google() requires project and location without a custom base_url")
            host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
            self._client_factory = lambda credential: genai.Client(
                vertexai=True,
                credentials=credential,
                project=project,
                location=location,
                http_options={"base_url": f"https://{host}", "client_args": {"follow_redirects": False}},
            )
            return
        if project is not None or location is not None:
            raise ValueError("Gemini project and location require Auth.google()")
        if auth is not None:
            self._client_factory = lambda token: genai.Client(
                vertexai=False,
                api_key=token,
                http_options={
                    "base_url": base_url or "https://generativelanguage.googleapis.com",
                    "client_args": {"follow_redirects": False},
                },
            )
            return
        # Initialize the Gemini (GenAI) client
        client_options: dict[str, Any] = {"api_key": api_key or os.getenv("GEMINI_API_KEY")}
        if base_url is not None:
            client_options["http_options"] = {"base_url": base_url}
        self._client = genai.Client(**client_options)

        # Non-blocking validation - just log if connection fails
        _ = self.validate_connection()

    # ----------------------------------------------------------------------
    # LLM calling (invocation)
    # ----------------------------------------------------------------------

    def _check_endpoint(self) -> None:
        """Check per-request HTTP settings as well as the client endpoint."""
        super()._check_endpoint()
        if self.auth is None:
            return
        for key in ("http_options", "httpOptions"):
            options = self._model_params.get(key)
            if options is None:
                continue
            if hasattr(options, "model_dump"):
                options = options.model_dump(exclude_none=True)
            if not isinstance(options, dict):
                raise ValueError("Expected Gemini HTTP options as a mapping or HttpOptions")
            self._check_headers(options.get("headers"))
            for name, value in options.items():
                if value is not None and name.replace("_", "").lower() in {
                    "baseurl",
                    "clientargs",
                    "asyncclientargs",
                    "httpxclient",
                    "httpxasyncclient",
                    "aiohttpclient",
                }:
                    raise ValueError("Configure the authenticated Gemini endpoint on the adapter, outside model_params")

    def call(self, history: ConversationHistory) -> str:
        """Generate a single non-streaming response from Gemini."""
        prompt = "\n".join(msg["content"] for msg in history.messages)

        params = dict(self._model_params)
        config = self._GenerateContentConfig(**params)

        response = self._sdk_call(
            lambda client: client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=config,
            )
        )
        return response.text  # The SDK exposes a .text attribute

    async def call_stream(self, history: ConversationHistory) -> AsyncIterator[str]:
        """Yield text while synchronous SDK reads run on a dedicated worker.

        The event loop stays available to consumers. Close this iterator when
        stopping early; cleanup waits for any in-progress SDK operation to
        return on the worker. Text parsing happens on the caller's event loop.
        """
        prompt = "\n".join(msg["content"] for msg in history.messages)

        params = dict(self._model_params)
        config = self._GenerateContentConfig(**params)
        async with self._sdk_stream(
            lambda client: client.models.generate_content_stream(
                model=self.model,
                contents=prompt,
                config=config,
            )
        ) as stream:
            async for chunk in stream:
                if chunk.text:
                    yield chunk.text

    def call_action(
        self,
        history: ConversationHistory,
        *,
        tools: dict[str, BaseTool],
        agent_callback_available: bool = False,
        agent_cards: list[Any] | None = None,
    ) -> LLMActionResult:
        """Return one typed action using Gemini function declarations.

        Gemini receives Protolink tools as native function declarations. A
        returned ``function_call`` is normalized into the runtime action union;
        regular text becomes a final answer unless it validates as fallback
        JSON.
        """
        if not self.uses_native_action_prompt:
            return super().call_action(
                history,
                tools=tools,
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
            )
        prompt = "\n".join(msg["content"] for msg in history.messages)
        params = dict(self._model_params)
        declarations = gemini_function_declarations(
            tools,
            include_agent_tools=should_include_agent_tools(
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
            ),
        )
        if declarations:
            params["tools"] = [{"function_declarations": declarations}]

        config = self._GenerateContentConfig(**params)
        response = self._sdk_call(
            lambda client: client.models.generate_content(
                model=self.model,
                contents=prompt,
                config=config,
            )
        )
        return self._action_from_response(response)

    async def call_action_stream(
        self,
        history: ConversationHistory,
        *,
        tools: dict[str, BaseTool],
        agent_callback_available: bool = False,
        agent_cards: list[Any] | None = None,
        chunk_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMActionResult:
        """Return one action from Gemini's streaming endpoint."""
        if not self.uses_native_action_prompt:
            return await super().call_action_stream(
                history,
                tools=tools,
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
                chunk_callback=chunk_callback,
            )
        prompt = "\n".join(msg["content"] for msg in history.messages)
        params = dict(self._model_params)
        declarations = gemini_function_declarations(
            tools,
            include_agent_tools=should_include_agent_tools(
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
            ),
        )
        if declarations:
            params["tools"] = [{"function_declarations": declarations}]

        config = self._GenerateContentConfig(**params)
        output_text: list[str] = []
        function_name: str | None = None
        function_args: dict[str, Any] | None = None

        async with self._sdk_stream(
            lambda client: client.models.generate_content_stream(
                model=self.model,
                contents=prompt,
                config=config,
            )
        ) as stream:
            async for chunk in stream:
                for candidate in (getattr(chunk, "candidates", []) or [])[:1]:
                    content = getattr(candidate, "content", None)
                    for part in getattr(content, "parts", []) or []:
                        function_call = getattr(part, "function_call", None)
                        if function_call is not None:
                            if function_name is not None:
                                raise ValueError(
                                    "Gemini stream returned multiple parallel tool calls; expected exactly one"
                                )
                            function_name = str(function_call.name)
                            function_args = dict(getattr(function_call, "args", {}) or {})

                text = str(getattr(chunk, "text", "") or "")
                if text:
                    output_text.append(text)
                    if chunk_callback is not None:
                        await chunk_callback(text)

        if function_name:
            action = native_tool_call_to_action(function_name, function_args or {})
            return LLMActionResult(
                action=action,
                raw_response=action_to_json(action),
                native=True,
                metadata={"provider": "gemini", "streaming": True},
            )

        text = "".join(output_text).strip()
        if not text:
            raise ValueError("Gemini stream did not contain text or a function call")
        return normalize_native_text(text, metadata={"provider": "gemini", "streaming": True})

    # ----------------------------------------------------------------------
    # Utils
    # ----------------------------------------------------------------------

    def validate_connection(self) -> bool:
        try:
            # Lightweight validation by listing or getting the model
            _ = self._sdk_call(lambda client: client.models.get(model=self.model))
            # If no exception, connection & model exist
            return True
        except Exception as e:
            logger.warning(f"Gemini connection validation failed for model {self.model}: {e}")
            return False

    def _action_from_response(self, response: Any) -> LLMActionResult:
        """Normalize a Gemini response into one Protolink action."""
        function_calls = [
            part.function_call
            for candidate in (getattr(response, "candidates", []) or [])[:1]
            for part in getattr(getattr(candidate, "content", None), "parts", []) or []
            if getattr(part, "function_call", None) is not None
        ]
        if len(function_calls) > 1:
            raise ValueError("Gemini response returned multiple parallel tool calls; expected exactly one")
        if function_calls:
            function_call = function_calls[0]
            args = dict(getattr(function_call, "args", {}) or {})
            action = native_tool_call_to_action(str(function_call.name), args)
            return LLMActionResult(
                action=action,
                raw_response=action_to_json(action),
                native=True,
                metadata=usage_metadata({"provider": "gemini"}, response),
            )

        text = (getattr(response, "text", "") or "").strip()
        if not text:
            raise ValueError("Gemini response did not contain text or a function call")

        return normalize_native_text(text, metadata=usage_metadata({"provider": "gemini"}, response))
