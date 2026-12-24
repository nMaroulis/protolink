"""Private request authentication shared by hosted and server-backed adapters."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Generator, Iterator, Mapping
from contextlib import ExitStack, asynccontextmanager, contextmanager
from typing import Any

from protolink.llms._streaming import _HTTPResponseError, http_stream, threaded_stream
from protolink.security.credentials import Auth, AuthenticationError, _Secret, validate_endpoint

_TOKENS = {"api_key", "bearer", "oauth2"}
_HTTP = _TOKENS | {"headers", "basic"}
_AUTH_HEADERS = {"authorization", "api-key", "x-api-key", "x-goog-api-key", "proxy-authorization", "host"}
_HEADER_ENV = {
    "openai": "OPENAI_CUSTOM_HEADERS",
    "deepseek": "OPENAI_CUSTOM_HEADERS",
    "anthropic": "ANTHROPIC_CUSTOM_HEADERS",
}
_SUPPORTED = {
    "openai": _TOKENS | {"azure"},
    "anthropic": _TOKENS,
    "deepseek": _TOKENS,
    "huggingface": _TOKENS,
    "gemini": {"google", "api_key"},
    "bedrock": {"aws"},
    "openai-compatible": _HTTP | {"azure"},
    "grok": _HTTP,
    "ollama": _HTTP,
    "vllm": _HTTP,
    "lmstudio": _HTTP,
    "llama.cpp-server": _HTTP,
}


def connection_config(model: Any) -> dict[str, Any]:
    """Public connection settings for reconstruction and durable routing contracts.

    Rotating a credential leaves the model contract intact. Changing a cloud
    destination or replacing the authentication mechanism changes it.
    """
    if not isinstance(model, ProviderConnection) or model.auth is None:
        return {}
    settings = {"auth": model.auth.to_dict()}
    for key in ("region", "project", "location"):
        if (value := getattr(model, key, None)) is not None:
            settings[key] = value
    return settings


class _ProviderError(RuntimeError):
    """Preserve the status for native retry decisions without including a provider's error body."""

    def __init__(self, status: int) -> None:
        self.status_code = status
        super().__init__(f"Model request failed with HTTP {status}")


def _check_status(auth: Auth | None, secret: _Secret | None, status: int) -> None:
    if auth is None or secret is None:
        return
    if status in (401, 403):
        if status == 401:
            auth._invalidate(secret)
        raise AuthenticationError(f"Model provider rejected credentials (HTTP {status})") from None
    if status >= 300:
        raise _ProviderError(status) from None


class ProviderConnection:
    """Keep outbound identity separate from model parameters, history and tool execution."""

    _auth: Auth | None = None
    _endpoint: str | None = None

    @property
    def _defer_validation(self) -> bool:
        return self.auth is not None

    @property
    def auth(self) -> Auth | None:
        """Explicit outbound identity. A shared Auth belongs to the calling application."""
        return self._auth

    def _bind_auth(
        self,
        provider: str,
        auth: Auth | None,
        endpoint: str | None,
        *,
        api_key: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        if auth is None:
            return
        if not isinstance(auth, Auth):
            raise TypeError("auth must be an outbound Auth instance")
        if auth.kind not in _SUPPORTED.get(provider, set()):
            raise ValueError(f"{provider} does not support Auth.{auth.kind}()")
        if api_key is not None:
            raise ValueError("Choose auth, api_key or authorization headers, never combine them")
        self._check_headers(headers)
        if auth.kind == "azure" and endpoint is None:
            raise ValueError("Auth.azure() requires an explicit Azure OpenAI base_url")
        if endpoint is not None:
            validate_endpoint(endpoint, azure=auth.kind == "azure")
        self._endpoint = endpoint
        self._auth = auth
        self._check_endpoint()

    @staticmethod
    def _check_headers(headers: Any) -> None:
        if headers is not None and (
            not isinstance(headers, Mapping) or any(str(k).strip().lower() in _AUTH_HEADERS for k in headers)
        ):
            raise ValueError("Choose auth or authorization headers, never combine them")

    def _check_endpoint(self) -> None:
        if self.auth is None:
            return
        if getattr(self, "base_url", None) != self._endpoint:
            raise ValueError("Reconfigure authentication before changing the model endpoint")
        # Some SDKs allow per-call overrides through generation parameters.
        self._check_headers(getattr(self, "_model_params", {}).get("extra_headers"))
        # SDKs merge custom headers from the process environment after
        # building auth headers. Never silently replace a tenant's credential.
        env = _HEADER_ENV.get(getattr(self, "provider", ""))
        if env:
            for line in os.environ.get(env, "").splitlines():
                name, separator, _ = line.partition(":")
                if separator and name.strip().lower() in _AUTH_HEADERS:
                    raise AuthenticationError(f"Remove authentication or host overrides from {env} when using auth")

    def _resolve_secret(self) -> _Secret | None:
        self._check_endpoint()
        return self.auth._resolve() if self.auth else None

    async def _resolve_async_secret(self) -> _Secret | None:
        self._check_endpoint()
        return await self.auth._aresolve() if self.auth else None

    def _request_headers(self, headers: dict[str, str], secret: _Secret | None) -> dict[str, str]:
        if secret is None:
            return headers
        self._check_endpoint()
        self._check_headers(headers)
        extra = secret.value if isinstance(secret.value, dict) else {"Authorization": f"Bearer {secret.value}"}
        if {s.lower() for s in headers} & {s.lower() for s in extra}:
            raise AuthenticationError("Authentication conflicts with existing headers")
        return {**headers, **extra}

    def _check_response(self, secret: _Secret | None, status: int, body: str = "") -> None:
        _check_status(self.auth, secret, status)

    @asynccontextmanager
    async def _http_stream(
        self, url: str, payload: dict[str, Any], *, headers: dict[str, str], timeout: float, provider: str
    ) -> AsyncGenerator[AsyncIterator[dict[str, Any]], None]:
        secret = await self._resolve_async_secret()
        try:
            async with http_stream(
                url,
                payload,
                headers=self._request_headers(headers, secret),
                timeout=timeout,
                provider=provider,
                private=secret is not None,
            ) as stream:
                yield stream
        except _HTTPResponseError as error:
            self._check_response(secret, error.status_code, error.body)
            raise


class SDKConnection(ProviderConnection):
    """Scope SDK clients to a single authenticated request, including the full lifetime of a stream."""

    _client: Any
    _client_factory: Callable[[Any], Any]

    @contextmanager
    def _sdk_client(self, secret: _Secret | None) -> Generator[Any, None, None]:
        if secret is None:
            yield self._client
            return
        self._check_endpoint()
        try:
            client = self._client_factory(secret.value)
            try:
                yield client
            finally:
                if callable(close := getattr(client, "close", None)):
                    close()
        except AuthenticationError:
            raise
        except Exception as error:
            response = getattr(error, "response", None)
            status = (
                getattr(error, "status_code", None)
                or getattr(response, "status_code", None)
                or getattr(error, "code", None)
            )
            if isinstance(response, dict):
                status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if response.get("Error", {}).get("Code") in {
                    "ExpiredTokenException",
                    "InvalidSignatureException",
                    "UnrecognizedClientException",
                    "AccessDeniedException",
                }:
                    status = 403
            if isinstance(status, int):
                self._check_response(secret, status)
            # SDK transport and validation errors can contain credential-bearing headers.
            if isinstance(error, (TimeoutError, ConnectionError, OSError)):
                raise ConnectionError("Model provider connection failed") from None
            if any(word in type(error).__name__.lower() for word in ("timeout", "connectionerror")):
                raise ConnectionError("Model provider connection failed") from None
            raise RuntimeError("Authenticated SDK request failed") from None

    def _sdk_call(self, request: Callable[[Any], Any]) -> Any:
        with self._sdk_client(self._resolve_secret()) as client:
            return request(client)

    @asynccontextmanager
    async def _sdk_stream(self, request: Callable[[Any], Any]) -> AsyncGenerator[AsyncIterator[Any], None]:
        secret = await self._resolve_async_secret()

        def events() -> Iterator[Any]:
            # The worker owns both resources even when its caller cancels an active read.
            with self._sdk_client(secret) as client, ExitStack() as stack:
                source = request(client)
                if hasattr(source, "__enter__"):
                    source = stack.enter_context(source)
                elif callable(close := getattr(source, "close", None)):
                    stack.callback(close)
                for event in source:  # noqa: UP028 - ExitStack owns close, including on early cancellation.
                    yield event

        async with threaded_stream(events if secret is not None else lambda: request(self._client)) as stream:
            yield stream


def token_client(sdk: Any, provider: str, endpoint: str, key: str, *, bearer: bool = False) -> Any:
    """Create an OpenAI or Anthropic client with no credential-bearing redirects."""
    constructor = sdk.Anthropic if provider == "anthropic" else sdk.OpenAI
    options = {"auth_token" if bearer else "api_key": key}
    http_client = sdk.DefaultHttpxClient(follow_redirects=False)
    try:
        return constructor(base_url=endpoint, http_client=http_client, **options)
    except BaseException:
        http_client.close()
        raise
