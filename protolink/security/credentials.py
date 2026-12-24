"""Outbound identity for service clients, independent of incoming agent authentication."""

from __future__ import annotations

import asyncio
import base64
import inspect
import math
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import urlsplit

TokenSource = str | Callable[[], str | Awaitable[str]]
HeaderSource = Mapping[str, str] | Callable[[], Mapping[str, str] | Awaitable[Mapping[str, str]]]


class AuthenticationError(RuntimeError):
    """Credential acquisition or provider authorization failed."""


@dataclass(frozen=True, slots=True)
class AuthStatus:
    """Local credential availability and expiry in Unix seconds, when known."""

    authenticated: bool
    expires_at: float | None = None


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Expected a nonblank credential without control characters")
    return value


def _headers(values: Any) -> dict[str, str]:
    if not isinstance(values, Mapping) or not values:
        raise ValueError("Expected a nonempty header mapping")
    result: dict[str, str] = {}
    reserved = {"host", "content-length", "transfer-encoding", "connection", "proxy-authorization", "upgrade"}
    for key, value in values.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9!#$%&'*+.^_|~-]+", key) or key.lower() in reserved:
            raise ValueError("Invalid, reserved or duplicate authentication header")
        reserved.add(key.lower())
        result[key] = _text(value)
    return result


def validate_endpoint(url: str, *, azure: bool = False, local: bool = True) -> None:
    """Reject ambiguous destinations before invoking any credential source."""
    if not isinstance(url, str) or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
        raise ValueError("Invalid authentication endpoint")
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host or parsed.username is not None or parsed.fragment or parsed.query:
        raise ValueError("Authentication endpoints require a host and no user info, query or fragment")
    if parsed.scheme != "https" and not (
        local and parsed.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")
    ):
        raise ValueError("Authentication requires HTTPS outside loopback")
    if azure and (
        parsed.port not in (443, None)
        or not re.fullmatch(r"[a-z0-9-]+\.(openai\.azure\.com|services\.ai\.azure\.com)", host)
        or parsed.path.rstrip("/") != "/openai/v1"
    ):
        raise ValueError("Azure credentials require a Foundry or Azure OpenAI /openai/v1/ endpoint")


class _Secret:
    """Private resolution. Refresh early, allowing for short-lived tokens."""

    __slots__ = ("expires_at", "refresh_at", "value")

    def __init__(self, value: Any, expires_at: float | None = None) -> None:
        self.value = value
        self.expires_at = expires_at
        self.refresh_at = 0.0
        if expires_at is not None:
            remaining = expires_at - time.time()
            if not math.isfinite(remaining) or remaining <= 0:
                raise AuthenticationError("Provider returned an expired credential")
            self.refresh_at = expires_at - min(60.0, remaining / 5)


class Auth:
    """Reusable outbound identity. Construct via Auth.azure(), Auth.bearer(token) or another factory.

    Construction performs no network calls. Share an instance only within one
    trusted identity and audience. Application callbacks run per request and
    may use private request context. Close an owned identity after its last
    consumer finishes, or use a context manager. Supplied SDK objects remain
    owned by the application.
    """

    __slots__ = ("_cached", "_closed", "_kind", "_lock", "_provider", "_source")

    def __init__(self, kind: str, source: Any) -> None:
        self._kind = kind
        self._provider = source if kind in {"azure", "google", "aws", "oauth2"} else None
        self._source = source
        self._lock = threading.Lock()
        self._cached: _Secret | None = None
        self._closed = False

    @property
    def kind(self) -> str:
        """Public mechanism name for configuration checks."""
        return self._kind

    def __repr__(self) -> str:
        return f"Auth({self.kind})"

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        return self

    def __reduce__(self) -> Any:
        raise TypeError("Reconnect Auth explicitly instead of pickling credentials")

    def to_dict(self) -> dict[str, Any]:
        """Return a reconnect marker without account identifiers or secrets."""
        return {"kind": self.kind, "reconnect_required": True}

    @classmethod
    def api_key(cls, key: TokenSource | None = None, *, env: str | None = None) -> Self:
        """Resolve a provider API key from a string, callback or named environment variable."""
        if (key is None) == (env is None):
            raise ValueError("Provide exactly one key or env name")
        if env is not None:
            _text(env)
            return cls("api_key", lambda: os.environ[env])
        return cls("api_key", key if callable(key) else _text(key))

    @classmethod
    def bearer(cls, token: TokenSource) -> Self:
        """Supply a bare access token or a zero-argument sync or async token provider."""
        return cls("bearer", token if callable(token) else _text(token))

    @classmethod
    def basic(cls, username: str, password: str) -> Self:
        """Use HTTP Basic credentials on a trusted gateway."""
        if ":" in _text(username):
            raise ValueError("Basic username cannot contain a colon")
        encoded = base64.b64encode(f"{username}:{_text(password)}".encode()).decode("ascii")
        return cls("basic", {"Authorization": f"Basic {encoded}"})

    @classmethod
    def headers(cls, headers: HeaderSource) -> Self:
        """Supply gateway headers or a callback returning a fresh mapping for each request."""
        return cls("headers", headers if callable(headers) else _headers(headers))

    @classmethod
    def oauth2(
        cls,
        *,
        token_url: str,
        client_id: str,
        client_secret: str,
        scopes: Sequence[str] = (),
        client_auth: str = "basic",
        timeout: float = 15,
    ) -> Self:
        """Use the OAuth 2.0 client credentials grant for a confidential service.

        Authenticate with HTTP Basic or pass client_auth="post" for form
        credentials. Scopes are space-joined. Tokens without expires_in are
        acquired for every request. Redirects are disabled.
        """
        from ._providers import OAuth

        validate_endpoint(token_url, local=False)
        if isinstance(scopes, str) or any(
            not isinstance(s, str) or not s or any(c.isspace() for c in s) for s in scopes
        ):
            raise ValueError("scopes must be a sequence of individual scope names")
        if client_auth not in ("basic", "post") or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Use client_auth='basic' or 'post' and a positive finite timeout")
        return cls(
            "oauth2", OAuth(token_url, _text(client_id), _text(client_secret), " ".join(scopes), client_auth, timeout)
        )

    @classmethod
    def azure(
        cls,
        *,
        credential: Any = None,
        managed_identity_client_id: str | None = None,
        scope: str = "https://ai.azure.com/.default",
    ) -> Self:
        """Use Azure Identity's default chain, a managed identity or a sync TokenCredential.

        The scope selects the token audience. Use a separate Auth per audience.
        """
        from ._providers import Azure

        if credential is not None and managed_identity_client_id is not None:
            raise ValueError("Choose credential or managed_identity_client_id")
        if credential is not None:
            get_token = getattr(credential, "get_token", None)
            if not callable(get_token) or inspect.iscoroutinefunction(get_token):
                raise TypeError("Azure requires a synchronous TokenCredential")
        if managed_identity_client_id is not None:
            _text(managed_identity_client_id)
        return cls("azure", Azure(credential, managed_identity_client_id, _text(scope)))

    @classmethod
    def google(cls, *, credential: Any = None) -> Self:
        """Use Application Default Credentials or supplied google-auth credentials on Vertex AI."""
        from ._providers import Google

        return cls("google", Google(credential))

    @classmethod
    def aws(cls, *, profile: str | None = None, session: Any = None) -> Self:
        """Use boto3's credential chain, a named profile or an application-owned boto3 Session."""
        from ._providers import AWS

        if profile is not None:
            _text(profile)
            if session is not None:
                raise ValueError("Choose profile or session")
        return cls("aws", AWS(session, profile))

    def _value(self, result: Any) -> _Secret:
        return _Secret(_headers(result) if self.kind in ("basic", "headers") else _text(result))

    def _resolve(self) -> _Secret:
        if self._closed:
            raise AuthenticationError("Authentication is closed")
        if self._provider is not None:
            # One renewal across synchronous workers and concurrent event loops.
            with self._lock:
                if self._closed:
                    raise AuthenticationError("Authentication is closed")
                if self._cached is not None and self._cached.refresh_at > time.time():
                    return self._cached
                try:
                    result = self._provider.acquire()
                except ImportError:
                    extra = "oauth" if self.kind == "oauth2" else self.kind
                    raise ImportError(f"Install protolink[{extra}] for this credential") from None
                except Exception:
                    raise AuthenticationError("Credential acquisition failed") from None
                if result.expires_at is not None:
                    self._cached = result
                return result
        try:
            value = self._source() if callable(self._source) else self._source
            if not inspect.isawaitable(value):
                return self._value(value)
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return asyncio.run(self._await_value(value))
        except Exception:
            raise AuthenticationError("Credential acquisition failed") from None
        if inspect.iscoroutine(value):
            value.close()
        raise AuthenticationError("Run synchronous calls with async credentials in a worker or use streaming")

    async def _await_value(self, value: Awaitable[Any]) -> _Secret:
        return self._value(await value)

    async def _aresolve(self) -> _Secret:
        from protolink.core.workers import run_sync

        if self._closed:
            raise AuthenticationError("Authentication is closed")
        if self._provider is not None:
            return await run_sync(self._resolve)
        if not callable(self._source):
            return self._value(self._source)
        try:
            value = self._source() if inspect.iscoroutinefunction(self._source) else await run_sync(self._source)
            return await self._await_value(value) if inspect.isawaitable(value) else self._value(value)
        except Exception:
            raise AuthenticationError("Credential acquisition failed") from None

    def _invalidate(self, secret: _Secret) -> None:
        with self._lock:
            if self._cached is secret:
                self._cached = None

    async def check(self) -> AuthStatus:
        """Check credential acquisition only. A supplied static token is checked locally."""
        try:
            secret = await self._aresolve()
        except AuthenticationError:
            return AuthStatus(authenticated=False)
        return AuthStatus(authenticated=True, expires_at=secret.expires_at)

    def close(self) -> None:
        """Release owned credentials and discard cached tokens after all consumers finish."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._cached = None
                if self._provider is not None:
                    self._provider.close()
                self._source = self._provider = None

    async def aclose(self) -> None:
        """Close a shared credential source off the event loop."""
        await asyncio.to_thread(self.close)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()
