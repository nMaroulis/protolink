from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, ClassVar

from protolink.llms._connection import token_client
from protolink.llms._deps import require_openai
from protolink.llms.actions import LLMActionResult, action_to_json
from protolink.llms.api.base import APILLM
from protolink.llms.base import ToolCallingMode
from protolink.llms.history import ConversationHistory
from protolink.llms.metrics import usage_metadata
from protolink.llms.parsing import normalize_native_text
from protolink.llms.tool_calling import (
    native_tool_call_to_action,
    openai_responses_tools,
    parse_json_arguments,
    should_include_agent_tools,
)
from protolink.security import Auth
from protolink.tools import BaseTool
from protolink.types import LLMProvider
from protolink.utils.logging import get_logger

logger = get_logger(__name__)


class OpenAILLM(APILLM):
    """OpenAI API implementation of the LLM API interface."""

    _native_tool_calling_available: ClassVar[bool] = True
    _native_tool_calling_default: ClassVar[bool] = True

    provider: ClassVar[LLMProvider] = "openai"
    DEFAULT_MODEL: ClassVar[str] = "gpt-4o-mini"
    DEFAULT_MODEL_PARAMS: ClassVar[dict[str, Any]] = {
        "temperature": 1.0,  # Sampling randomness (0-2)
        "top_p": 1.0,  # Nucleus sampling
        "top_logprobs": None,  # Number of logprobs to return (optional)
        "truncation": "disabled",  # How to handle inputs exceeding model context; "disabled" or "auto"
    }

    def __init__(
        self,
        *,
        api_key: str | None = None,
        auth: Auth | None = None,
        model: str | None = None,
        model_params: dict[str, Any] | None = None,
        base_url: str | None = None,
        tool_calling: ToolCallingMode | None = None,
    ) -> None:
        """Create the adapter with an optional runtime tool-calling policy.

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

        # Set OpenAI API Client
        openai, _, _ = require_openai()
        self._bind_auth(self.provider, auth, base_url, api_key=api_key)
        if auth is not None:
            self._client_factory = lambda token: token_client(
                openai,
                self.provider,
                base_url or "https://api.openai.com/v1",
                token,
                bearer=False,
            )
            return
        self._client = openai.OpenAI(
            api_key=api_key or os.getenv("OPENAI_API_KEY"),
            base_url=base_url,
        )
        # Non-blocking validation - just log if connection fails
        _ = self.validate_connection()

    # ----------------------------------------------------------------------
    # LLM calling (invocation)
    # ----------------------------------------------------------------------

    def call(self, history: ConversationHistory) -> str:
        """Generate a single response from the model."""
        params = dict(self._model_params)
        response = self._sdk_call(
            lambda client: client.responses.create(model=self.model, input=history.messages, **params)
        )
        return self._parse_output(response)

    async def call_stream(self, history: ConversationHistory) -> AsyncIterator[str]:
        """Yield text while synchronous SDK reads run on a dedicated worker.

        The event loop stays available to consumers. Close this iterator when
        stopping early; cleanup waits for any in-progress SDK operation to
        return on the worker. Text parsing happens on the caller's event loop.
        """
        params = dict(self._model_params)
        async with self._sdk_stream(
            lambda client: client.responses.create(
                model=self.model,
                input=history.messages,
                stream=True,
                **params,
            )
        ) as stream:
            async for event in stream:
                self._raise_stream_error(event)
                # We only care about output text deltas
                if event.type != "response.output_text.delta":
                    continue

                # event.delta is a string chunk - yield only the new chunk
                yield event.delta

    def call_action(
        self,
        history: ConversationHistory,
        *,
        tools: dict[str, BaseTool],
        agent_callback_available: bool = False,
        agent_cards: list[Any] | None = None,
    ) -> LLMActionResult:
        """Return one typed action using OpenAI Responses native function tools.

        Protolink exposes each local tool as an OpenAI Responses function tool.
        The model may either return a ``function_call`` output item, which is
        normalized into ``ToolCallAction``/``AgentCallAction``, or regular text,
        which is treated as a final answer unless it is valid fallback JSON.
        This avoids the fragile generic action-schema response format and lets
        OpenAI validate real tool arguments against each tool's own schema.
        """
        if not self.uses_native_action_prompt:
            return super().call_action(
                history,
                tools=tools,
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
            )
        params = dict(self._model_params)
        tool_specs = openai_responses_tools(
            tools,
            include_agent_tools=should_include_agent_tools(
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
            ),
        )
        if tool_specs:
            params.setdefault("tools", tool_specs)
            params.setdefault("tool_choice", "auto")
            params.setdefault("parallel_tool_calls", False)

        response = self._sdk_call(
            lambda client: client.responses.create(model=self.model, input=history.messages, **params)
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
        """Return one action from an OpenAI Responses streaming call.

        Text deltas are forwarded to ``chunk_callback`` for user-visible
        streaming. Function-call argument deltas are accumulated privately until
        OpenAI finishes the streamed call, then normalized into a Protolink
        action before the runtime dispatches it.
        """
        if not self.uses_native_action_prompt:
            return await super().call_action_stream(
                history,
                tools=tools,
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
                chunk_callback=chunk_callback,
            )
        params = dict(self._model_params)
        tool_specs = openai_responses_tools(
            tools,
            include_agent_tools=should_include_agent_tools(
                agent_callback_available=agent_callback_available,
                agent_cards=agent_cards,
            ),
        )
        if tool_specs:
            params.setdefault("tools", tool_specs)
            params.setdefault("tool_choice", "auto")
            params.setdefault("parallel_tool_calls", False)

        output_text: list[str] = []
        function_name: str | None = None
        function_args: list[str] = []
        call_id: str | None = None
        function_item_ids: set[Any] = set()

        async with self._sdk_stream(
            lambda client: client.responses.create(model=self.model, input=history.messages, stream=True, **params)
        ) as stream:
            async for event in stream:
                self._raise_stream_error(event)
                event_type = str(getattr(event, "type", ""))
                if event_type == "response.output_text.delta":
                    delta = str(getattr(event, "delta", "") or "")
                    if delta:
                        output_text.append(delta)
                        if chunk_callback is not None:
                            await chunk_callback(delta)
                    continue

                if "function_call_arguments" in event_type:
                    delta = getattr(event, "delta", None)
                    if delta:
                        function_args.append(str(delta))
                    arguments = getattr(event, "arguments", None)
                    if arguments:
                        function_args = [str(arguments)]

                item = getattr(event, "item", None)
                if getattr(item, "type", None) == "function_call":
                    item_id = getattr(item, "id", None) or getattr(item, "call_id", None)
                    if item_id is not None:
                        function_item_ids.add(item_id)
                        if len(function_item_ids) > 1:
                            raise ValueError(
                                "OpenAI stream returned multiple parallel tool calls; expected exactly one"
                            )
                    function_name = str(getattr(item, "name", "") or function_name or "")
                    call_id = getattr(item, "call_id", call_id)
                    arguments = getattr(item, "arguments", None)
                    if arguments:
                        function_args = [str(arguments)]

        if function_name:
            action = native_tool_call_to_action(function_name, parse_json_arguments("".join(function_args) or "{}"))
            return LLMActionResult(
                action=action,
                raw_response=action_to_json(action),
                native=True,
                metadata={"provider": "openai", "call_id": call_id, "streaming": True},
            )

        text = "".join(output_text).strip()
        if not text:
            raise ValueError("OpenAI stream did not contain text or a function call")
        return normalize_native_text(text, metadata={"provider": "openai", "streaming": True})

    # ----------------------------------------------------------------------
    # Agent-LLM Interface - A2A Operations
    # ----------------------------------------------------------------------

    def _inject_tool_call(self, *, tool_name: str, tool_args: dict[str, Any], tool_result: Any):
        """Inject a completed OpenAI-native tool call as a runtime observation.

        ``call_action`` already consumes OpenAI's native ``function_call`` item
        and converts it into a Protolink ``ToolCallAction``. After the runtime
        executes the tool, we intentionally use the provider-neutral observation
        format from ``LLM`` rather than fabricating a Responses API
        ``function_call_output`` message without a persisted response id. This
        keeps continuation deterministic and prevents invalid mixed-protocol
        chat history.
        """
        return super()._inject_tool_call(tool_name=tool_name, tool_args=tool_args, tool_result=tool_result)

    # ----------------------------------------------------------------------
    # Utils
    # ----------------------------------------------------------------------

    @staticmethod
    def _raise_response_error(response: Any) -> None:
        status = getattr(response, "status", None)
        if status == "failed":
            message = getattr(getattr(response, "error", None), "message", None) or "Unknown provider error"
            raise RuntimeError(f"OpenAI response failed: {message}")
        if status == "incomplete":
            reason = getattr(getattr(response, "incomplete_details", None), "reason", None) or "unknown reason"
            raise RuntimeError(f"OpenAI response incomplete: {reason}")

    @classmethod
    def _raise_stream_error(cls, event: Any) -> None:
        event_type = getattr(event, "type", None)
        if event_type == "error":
            raise RuntimeError(f"OpenAI stream failed: {getattr(event, 'message', None) or 'Unknown provider error'}")
        if event_type in {"response.failed", "response.incomplete"}:
            cls._raise_response_error(event.response)

    def _parse_output(self, response: Any) -> str:
        """Convert OpenAI completion to internal Message format."""

        self._raise_response_error(response)
        output_text: str = ""
        for item in response.output or []:
            # item: ResponseOutputMessage
            if item.type != "message":
                continue
            if item.role != "assistant":
                continue

            for content in item.content:
                # content: ResponseOutputText (or other types later)
                if content.type == "output_text":
                    output_text += content.text

        return output_text

    def _action_from_response(self, response: Any) -> LLMActionResult:
        """Normalize an OpenAI Responses payload into one Protolink action."""
        self._raise_response_error(response)
        function_items = [item for item in response.output or [] if getattr(item, "type", None) == "function_call"]
        if len(function_items) > 1:
            raise ValueError("OpenAI response returned multiple parallel tool calls; expected exactly one")
        output_text: str = ""
        for item in response.output or []:
            if getattr(item, "type", None) == "function_call":
                args = parse_json_arguments(getattr(item, "arguments", None))
                action = native_tool_call_to_action(str(item.name), args)
                metadata = usage_metadata(
                    {"provider": "openai", "call_id": getattr(item, "call_id", None)},
                    response,
                )
                return LLMActionResult(
                    action=action,
                    raw_response=action_to_json(action),
                    native=True,
                    metadata=metadata,
                )
            if getattr(item, "type", None) != "message" or getattr(item, "role", None) != "assistant":
                continue
            for content in getattr(item, "content", []) or []:
                if getattr(content, "type", None) == "output_text":
                    output_text += content.text

        text = output_text.strip()
        if not text:
            raise ValueError("OpenAI response did not contain text or a function call")

        return normalize_native_text(text, metadata=usage_metadata({"provider": "openai"}, response))

    def validate_connection(self) -> bool:
        try:
            # Check that the configured model is available / accessible
            self._sdk_call(lambda client: client.models.retrieve(self.model))
            return True
        except Exception as e:
            logger.warning(f"OpenAI connection validation failed for model {self.model}: {e}")
            return False
