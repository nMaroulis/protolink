"""AWS Bedrock Runtime Converse adapter using the standard ProtoLink JSON action protocol."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, ClassVar

from protolink.llms.actions import LLMActionResult
from protolink.llms.api.base import APILLM
from protolink.llms.base import ToolCallingMode
from protolink.llms.history import ConversationHistory
from protolink.llms.metrics import usage_metadata
from protolink.llms.parsing import ActionParseError
from protolink.security import Auth
from protolink.tools import BaseTool
from protolink.types import LLMProvider


class BedrockLLM(APILLM):
    """Invoke text models via AWS Converse and ConverseStream.

    Use a model ID or inference profile supported in the chosen region.
    Boto3 signs requests and manages temporary IAM credentials. Agent tools
    and delegation use ProtoLink's JSON actions and normal authorization.
    Construction never looks up AWS credentials.
    """

    provider: ClassVar[LLMProvider] = "bedrock"

    def __init__(
        self,
        *,
        model: str,
        region: str | None = None,
        auth: Auth | None = None,
        model_params: dict[str, Any] | None = None,
        tool_calling: ToolCallingMode | None = None,
    ) -> None:
        """Use Auth.aws() by default and the session region when region is omitted.

        model_params accepts Converse inferenceConfig fields, for example
        maxTokens and temperature. Native provider tool declarations are
        intentionally unavailable on this adapter.
        """
        if not isinstance(model, str) or not model.strip():
            raise ValueError("Bedrock requires a nonblank model ID")
        params = dict(model_params or {})
        if params.keys() - {"maxTokens", "temperature", "topP", "stopSequences"}:
            raise ValueError("Use Bedrock inferenceConfig keys: maxTokens, temperature, topP, stopSequences")
        super().__init__(model=model, model_params=params, tool_calling=tool_calling)
        self.region = region
        self._bind_auth(self.provider, Auth.aws() if auth is None else auth, None)
        self._client_factory = lambda provider: provider.client(self.region)

    def validate_connection(self) -> bool:
        """Probe CountTokens without generation. Some models or IAM policies omit this API."""
        try:
            self._sdk_call(
                lambda client: client.count_tokens(
                    modelId=self.model,
                    input={"converse": {"messages": [{"role": "user", "content": [{"text": "ping"}]}]}},
                )
            )
        except Exception:
            return False
        return True

    def _request(self, history: ConversationHistory) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        system: list[dict[str, str]] = []
        for message in history.messages:
            block = {"text": message["content"]}
            if message["role"] == "system":
                system.append(block)
                continue
            role = "assistant" if message["role"] == "assistant" else "user"
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"].append(block)
            else:
                messages.append({"role": role, "content": [block]})
        request: dict[str, Any] = {"modelId": self.model, "messages": messages}
        if system:
            request["system"] = system
        if self._model_params:
            request["inferenceConfig"] = dict(self._model_params)
        return request

    @staticmethod
    def _require_complete(message: dict[str, Any]) -> None:
        """Only completed text turns may become actions, even if a partial draft parses."""
        reason = message.get("stopReason")
        if reason in ("end_turn", "stop_sequence"):
            return
        if reason in ("guardrail_intervened", "content_filtered"):
            raise RuntimeError("Bedrock blocked the response")
        raise RuntimeError("Bedrock returned an incomplete or unsupported response")

    def _converse(self, history: ConversationHistory) -> tuple[str, dict[str, Any]]:
        request = self._request(history)
        result = self._sdk_call(lambda client: client.converse(**request))
        self._require_complete(result)
        blocks = result["output"]["message"]["content"]
        return "".join(block.get("text", "") for block in blocks), result.get("usage", {})

    def call(self, history: ConversationHistory) -> str:
        """Return the response text from a single Converse request."""
        return self._converse(history)[0]

    async def _chunks(self, history: ConversationHistory, usage: dict[str, Any]) -> AsyncIterator[str]:
        request = self._request(history)
        async with self._sdk_stream(lambda client: client.converse_stream(**request)["stream"]) as stream:
            stopped = False
            async for event in stream:
                if any(key.endswith("Exception") for key in event):
                    raise RuntimeError("Bedrock stream failed")
                if "messageStop" in event:
                    self._require_complete(event["messageStop"])
                    stopped = True
                if "metadata" in event:
                    usage.update(event["metadata"].get("usage", {}))
                if text := event.get("contentBlockDelta", {}).get("delta", {}).get("text"):
                    if stopped:
                        raise RuntimeError("Bedrock stream continued after messageStop")
                    yield text
            if not stopped:
                raise RuntimeError("Bedrock stream ended before messageStop")

    async def call_stream(self, history: ConversationHistory) -> AsyncIterator[str]:
        """Yield ConverseStream text and close the event stream on early exit."""
        from protolink.core.execution import closing_stream

        async with closing_stream(self._chunks(history, {})) as chunks:
            async for text in chunks:
                yield text

    def _action(
        self, text: str, usage: dict[str, Any], tools: dict[str, BaseTool], cards: list[Any] | None
    ) -> LLMActionResult:
        metadata = usage_metadata(
            {"provider": self.provider},
            {
                "input_tokens": usage.get("inputTokens"),
                "output_tokens": usage.get("outputTokens"),
                "total_tokens": usage.get("totalTokens"),
            },
        )
        try:
            action = self._parse_infer_response(text, tools=tools, agent_cards=cards)
        except ActionParseError as error:
            error.metadata.update(metadata)
            raise
        return LLMActionResult(action=action, raw_response=text, metadata=metadata)

    def call_action(
        self,
        history: ConversationHistory,
        *,
        tools: dict[str, BaseTool],
        agent_callback_available: bool = False,
        agent_cards: list[Any] | None = None,
    ) -> LLMActionResult:
        """Parse one standard action and retain the reported usage."""
        text, usage = self._converse(history)
        return self._action(text, usage, tools, agent_cards)

    async def call_action_stream(
        self,
        history: ConversationHistory,
        *,
        tools: dict[str, BaseTool],
        agent_callback_available: bool = False,
        agent_cards: list[Any] | None = None,
        chunk_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMActionResult:
        """Validate one complete streamed action, including the final usage event."""
        from protolink.core.execution import closing_stream

        usage: dict[str, Any] = {}
        parts = []
        async with closing_stream(self._chunks(history, usage)) as chunks:
            async for text in chunks:
                parts.append(text)
                if chunk_callback:
                    await chunk_callback(text)
        return self._action("".join(parts), usage, tools, agent_cards)
