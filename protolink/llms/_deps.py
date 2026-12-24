"""Lazy imports for LLM backends"""


def require_anthropic():
    """Lazy import for Anthropic API."""
    try:
        import anthropic
        from anthropic.types.message_stream_event import MessageStreamEvent
    except ImportError as exc:
        raise ImportError(
            "Anthropic LLM backend requires the 'anthropic' library. Install it with: uv add 'protolink[anthropic]'"
        ) from exc
    return anthropic, MessageStreamEvent


def require_gemini():
    """Lazy import for Google Gemini API."""
    try:
        import google.genai as genai
        from google.genai.types import GenerateContentConfig
    except ImportError as exc:
        raise ImportError(
            "Gemini LLM backend requires the 'google-genai' library. Install it with: uv add 'protolink[gemini]'"
        ) from exc
    return genai, GenerateContentConfig


def require_hugging_face():
    """Lazy import for HuggingFace Inference API."""
    try:
        from huggingface_hub import InferenceClient
    except ImportError as exc:
        raise ImportError(
            "HuggingFace LLM backend requires the 'huggingface-hub' library. "
            "Install it with: uv add 'protolink[huggingface]'"
        ) from exc
    return InferenceClient


def require_openai():
    """Lazy import for OpenAI API."""
    try:
        import openai
        from openai.types.chat import ChatCompletion, ChatCompletionChunk
    except ImportError as exc:
        raise ImportError(
            "This LLM backend requires the 'openai' library. Install it with: uv add 'protolink[openai]'"
        ) from exc
    return openai, ChatCompletion, ChatCompletionChunk


def require_grok():
    """Lazy import for the Grok HTTP client."""
    try:
        import httpx2
    except ImportError as exc:
        raise ImportError("Grok requires httpx2. Install it with: uv add 'protolink[grok]'") from exc
    return httpx2


def require_llama_cpp():
    """Lazy import for LLaMA.cpp."""
    try:
        import llama_cpp
    except ImportError as exc:
        raise ImportError(
            "Local Llama.cpp backend requires the 'llama-cpp-python' library. "
            "Install it with: uv add 'protolink[llama-cpp-local]'"
        ) from exc
    return llama_cpp
