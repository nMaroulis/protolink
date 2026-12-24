"""Internal streaming adapters; provider callbacks always run on the event loop."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager
from contextvars import copy_context
from typing import Any

from protolink.core.workers import _reserve_sync_worker


class _HTTPResponseError(RuntimeError):
    """Retain a rejected HTTP response for narrowly scoped capability handling."""

    def __init__(self, message: str, *, status_code: int, body: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def response_error(message: str, detail: Any, *, private: bool) -> RuntimeError:
    """Keep echoed credentials out of errors, retry decisions and run reports."""
    return RuntimeError(message if private else f"{message}: {detail}")


@asynccontextmanager
async def http_stream(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str],
    timeout: float,
    provider: str,
    private: bool = False,
) -> AsyncGenerator[AsyncIterator[dict[str, Any]], None]:
    """Open an async NDJSON/SSE response and close it on every exit path.

    The client belongs to this request, so separate runs and event loops never
    share a live connection. HTTPX2 decodes split UTF-8 characters and partial
    lines; protocol completion markers stop reading even on a persistent
    connection. Error frames fail the call instead of producing a partial action.
    HTTPX2 remains optional for applications that do not stream HTTP backends.
    """
    try:
        import httpx2
    except ImportError as exc:
        raise ImportError(
            "HTTP LLM streaming requires httpx2. Install it with: pip install httpx2 "
            "or your provider extra, for example pip install 'protolink[ollama]'"
        ) from exc

    async def chunks(response: Any) -> AsyncIterator[dict[str, Any]]:
        async for line in response.aiter_lines():
            line = line.strip()
            if line.startswith("data:"):
                line = line[5:].lstrip()
            if line == "[DONE]":
                return
            if not line or line.startswith((":", "event:", "id:", "retry:")):
                continue
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError as exc:
                raise response_error(f"{provider} returned invalid streaming JSON", line, private=private) from (
                    None if private else exc
                )
            if not isinstance(chunk, dict):
                raise response_error(f"{provider} returned an invalid streaming payload", chunk, private=private)
            if "error" in chunk:
                raise response_error(f"{provider} API returned an error during stream", chunk["error"], private=private)
            yield chunk
            if chunk.get("done") is True:
                return

    async with httpx2.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", url, json=payload, headers=headers) as response:
            if not response.is_success:
                await response.aread()
                message = f"{provider} API streaming request failed with status {response.status_code}"
                raise _HTTPResponseError(
                    message if private else f"{message}: {response.text}",
                    status_code=response.status_code,
                    body=response.text,
                )
            yield chunks(response)


@asynccontextmanager
async def threaded_stream(factory: Callable[[], Any]) -> AsyncGenerator[AsyncIterator[Any], None]:
    """Read a synchronous SDK or local model iterator without blocking asyncio.

    Opening, reading and closing all happen on one worker, preserving iterator
    thread affinity. Only one item is requested at a time; there is no producer
    queue or generation ahead of the consumer. Callbacks stay on the caller's
    event loop. Context variables are copied to the worker. Admission shares the
    agent's bounded synchronous worker capacity for the entire stream lifetime.

    Cancellation returns promptly. Python cannot interrupt a synchronous SDK
    read or a local model evaluation already in progress, so cleanup is queued
    on that same worker and runs when the operation returns (or times out).
    The worker never calls ``close()`` on an executing generator. Its capacity
    remains occupied until cleanup really finishes, including after cancellation.
    """
    release = await _reserve_sync_worker()
    loop = asyncio.get_running_loop()
    try:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="protolink-stream")
    except BaseException:
        release()
        raise
    context = copy_context()
    stack = ExitStack()
    done = object()

    def open_stream() -> Iterator[Any]:
        source = factory()
        if hasattr(source, "__enter__"):
            source = stack.enter_context(source)
        else:
            close = getattr(source, "close", None)
            if close is not None:
                stack.callback(close)
        return iter(source)

    async def chunks() -> AsyncIterator[Any]:
        source = await loop.run_in_executor(executor, context.run, open_stream)
        while True:
            item = await loop.run_in_executor(executor, context.run, next, source, done)
            if item is done:
                return
            yield item

    canceled = False
    try:
        yield chunks()
    except asyncio.CancelledError:
        canceled = True
        raise
    finally:
        cleanup = executor.submit(context.run, stack.close)
        cleanup.add_done_callback(lambda _: release())
        executor.shutdown(wait=False)
        if not canceled:
            # Canceling this await must not cancel the queued cleanup itself;
            # an earlier SDK read may still be running on the affinity worker.
            await asyncio.shield(asyncio.wrap_future(cleanup))
