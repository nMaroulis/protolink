from __future__ import annotations

import importlib
from typing import Any

__all__ = [
    "VLLMLLM",
    "AnthropicLLM",
    "BedrockLLM",
    "ContextItem",
    "ContextLimitError",
    "ContextManifest",
    "ContextPolicy",
    "DeepSeekLLM",
    "GeminiLLM",
    "GrokLLM",
    "HistoryCompactionRequest",
    "HistoryCompactionResult",
    "HistoryCompactionStrategy",
    "HistoryCompactor",
    "HuggingFaceLLM",
    "InferParseError",
    "LLMModelProfile",
    "LMStudioLLM",
    "MockLLM",
    "OpenAICompatibleLLM",
    "OpenAILLM",
    "RoutedLLM",
    "ToolCallingMode",
    "build_context_manifest",
    "create_llm",
]

_EXPORTS = {
    "GrokLLM": "protolink.llms.api.GrokLLM",
    "HuggingFaceLLM": "protolink.llms.api.HuggingFaceLLM",
    "DeepSeekLLM": "protolink.llms.api.DeepSeekLLM",
    "OpenAILLM": "protolink.llms.api.OpenAILLM",
    "GeminiLLM": "protolink.llms.api.GeminiLLM",
    "BedrockLLM": "protolink.llms.api.BedrockLLM",
    "AnthropicLLM": "protolink.llms.api.AnthropicLLM",
    "ToolCallingMode": "protolink.llms.base.ToolCallingMode",
    "ContextPolicy": "protolink.llms.context_policy.ContextPolicy",
    "ContextLimitError": "protolink.llms.context_policy.ContextLimitError",
    "RoutedLLM": "protolink.llms.routed.RoutedLLM",
    "ContextItem": "protolink.llms.context.ContextItem",
    "ContextManifest": "protolink.llms.context.ContextManifest",
    "HistoryCompactionRequest": "protolink.llms.compaction.HistoryCompactionRequest",
    "HistoryCompactionResult": "protolink.llms.compaction.HistoryCompactionResult",
    "HistoryCompactionStrategy": "protolink.llms.compaction.HistoryCompactionStrategy",
    "HistoryCompactor": "protolink.llms.compaction.HistoryCompactor",
    "InferParseError": "protolink.llms.errors.InferParseError",
    "LLMModelProfile": "protolink.llms.metrics.LLMModelProfile",
    "LMStudioLLM": "protolink.llms.server.openai_compatible_client.LMStudioLLM",
    "MockLLM": "protolink.llms.mock_client.MockLLM",
    "OpenAICompatibleLLM": "protolink.llms.server.openai_compatible_client.OpenAICompatibleLLM",
    "VLLMLLM": "protolink.llms.server.vllm_client.VLLMLLM",
    "build_context_manifest": "protolink.llms.context.build_context_manifest",
    "create_llm": "protolink.llms.factory.create_llm",
}


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(name)
    module_path, attr = _EXPORTS[name].rsplit(".", 1)
    module = importlib.import_module(module_path)
    value = getattr(module, attr)
    globals()[name] = value
    return value
