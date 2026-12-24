"""Lazy, blocking credential sources called under a per-identity lock."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC
from typing import Any
from urllib.parse import quote_plus

from .credentials import _Secret, _text


class OAuth:
    def __init__(self, url: str, client_id: str, secret: str, scope: str, client_auth: str, timeout: float):
        self.url = url
        self.timeout = timeout
        self.form = {"grant_type": "client_credentials"}
        if scope:
            self.form["scope"] = scope
        self.basic = None
        if client_auth == "post":
            self.form.update(client_id=client_id, client_secret=secret)
        else:
            self.basic = (quote_plus(client_id), quote_plus(secret))

    def acquire(self) -> _Secret:
        import httpx2

        started = time.time()
        with (
            httpx2.Client(timeout=self.timeout, follow_redirects=False, trust_env=False) as client,
            client.stream("POST", self.url, data=self.form, auth=self.basic) as response,
        ):
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_bytes():
                if len(content) + len(chunk) > 2 * 1024 * 1024:
                    raise ValueError("OAuth response exceeds the 2 MiB limit")
                content.extend(chunk)
            data = json.loads(content)
        if str(data.get("token_type", "Bearer")).lower() != "bearer":
            raise ValueError("Unsupported OAuth token type")
        expiry = started + float(data["expires_in"]) if "expires_in" in data else None
        return _Secret(_text(data["access_token"]), expiry)

    def close(self) -> None:
        self.form.clear()
        self.basic = None


class _Native:
    def __init__(self, credential: Any):
        self.credential = credential
        self.owned = credential is None

    def close(self) -> None:
        if self.owned and (close := getattr(self.credential, "close", None)):
            close()


class Azure(_Native):
    def __init__(self, credential: Any, identity: str | None, scope: str):
        super().__init__(credential)
        self.identity = identity
        self.scope = scope

    def acquire(self) -> _Secret:
        if self.credential is None:
            from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

            self.credential = (
                ManagedIdentityCredential(client_id=self.identity) if self.identity else DefaultAzureCredential()
            )
        token = self.credential.get_token(self.scope)
        return _Secret(_text(token.token), float(token.expires_on))


class Google(_Native):
    def acquire(self) -> _Secret:
        if self.credential is None:
            import google.auth

            self.credential, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not self.credential.valid:
            from google.auth.transport.requests import Request

            request = Request()
            try:
                self.credential.refresh(request)
            finally:
                request.session.close()
        _text(self.credential.token)
        expiry = self.credential.expiry
        if expiry and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        return _Secret(self.credential, expiry.timestamp() if expiry else None)


class AWS(_Native):
    def __init__(self, session: Any, profile: str | None):
        super().__init__(session)
        self.profile = profile
        self.lock = threading.Lock()

    def acquire(self) -> _Secret:
        # boto3 Sessions are not thread safe. Share credential discovery,
        # serialize client creation, and let botocore sign each request.
        with self.lock:
            if self.credential is None:
                import boto3

                self.credential = boto3.Session(profile_name=self.profile)
            credentials = self.credential.get_credentials()
            if credentials is None:
                raise ValueError("Missing AWS credentials")
            credentials.get_frozen_credentials()
        return _Secret(self)

    def client(self, region: str | None) -> Any:
        from botocore.config import Config

        config = Config(signature_version="v4", ignore_configured_endpoint_urls=True, retries={"total_max_attempts": 1})
        with self.lock:
            return self.credential.client("bedrock-runtime", region_name=region, config=config)
