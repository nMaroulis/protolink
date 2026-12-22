"""Aggregate local model accounting across run trees in one async application."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from protolink.core.budget import BudgetDecision, BudgetEnforcer, BudgetExceededError, BudgetUsage

if TYPE_CHECKING:
    from protolink.llms.metrics import LLMModelProfile, LLMUsage


def _nonnegative(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


@dataclass(frozen=True)
class SwarmBudget:
    """Limits shared by local members, their children and broadcast roots.

    Each invocation starts fresh. To share usage across several invocations,
    wrap them in a single ``with budget.track() as tracker:`` block and pass
    the same budget object to the swarm. Inspect ``tracker.usage`` at any time.
    A per-run ``RunBudget`` remains independently enforced.

    Args:
        max_total_tokens: Input plus output across physical model attempts.
            Estimated input is reserved before dispatch. Provider usage, or
            estimates for missing fields, replaces that reservation on return.
        max_cost: Aggregate model cost in ``currency``. Requires both input
            and output prices per million in each model's metrics profile.
            Missing or incompatible prices block a call before dispatch.
        max_runtime_seconds: Shared elapsed time in seconds, including queueing.
            Cancellation is cooperative. Blocking providers or external effects
            may outlive their canceled waiters.
        max_concurrency: Maximum simultaneous local model attempts. A parent
            releases its slot before it delegates, so a limit of one permits
            nested work. Use SubagentLimits to bound child task counts.
        currency: Currency of all prices used for cost enforcement, default USD.

    Output lengths are unknown at admission. In-flight calls can exceed a limit.
    Their observed usage is retained and over-budget responses cannot dispatch
    further actions. Remote workers and custom code outside the native infer
    loop have their own accounting. These limits are not a billing guarantee.
    """

    max_total_tokens: int | None = None
    max_cost: float | None = None
    max_runtime_seconds: float | None = None
    max_concurrency: int | None = None
    currency: str = "USD"

    def __post_init__(self) -> None:
        for field in ("max_total_tokens", "max_concurrency"):
            value = getattr(self, field)
            minimum = 1 if field == "max_concurrency" else 0
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < minimum):
                raise ValueError(f"{field} must be an integer >= {minimum}")
        for field in ("max_cost", "max_runtime_seconds"):
            value = getattr(self, field)
            if value is not None and not _nonnegative(value):
                raise ValueError(f"{field} must be a nonnegative finite number")
        if not isinstance(self.currency, str) or not self.currency.strip() or self.currency != self.currency.strip():
            raise ValueError("currency must be a nonblank string without surrounding whitespace")

    @contextmanager
    def track(self) -> Generator[SwarmBudgetTracker, None, None]:
        """Share a live tracker across local calls in this async context."""
        with swarm_budget_scope(self) as tracker:
            assert tracker is not None
            yield tracker


@dataclass(frozen=True)
class SwarmUsage:
    """One aggregate snapshot, including estimated input for outstanding attempts.

    An attempt without a response retains its input estimate. ``cost`` is
    unknown when any attempt lacks complete pricing in the requested currency.
    Runtime is elapsed time since the tracking scope started.
    """

    llm_calls: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost: float | None
    currency: str
    estimated_calls: int
    unpriced_calls: int
    runtime_seconds: float

    def to_dict(self) -> dict[str, Any]:
        """Return a detached, JSON-compatible snapshot."""
        return asdict(self)


class SwarmBudgetTracker:
    """Live accounting for one local scope. Obtain it from ``SwarmBudget.track()``.

    Updates are synchronous between await points on a single asyncio loop.
    The tracker is never serialized into a task sent to a remote peer.
    """

    def __init__(self, budget: SwarmBudget) -> None:
        self.budget = budget
        self._start = time.monotonic()
        self._calls = self._inputs = self._outputs = self._total = 0
        self._estimated = self._unpriced = 0
        self._cost = Decimal(0)
        self._restored: set[str] = set()
        self._slots = asyncio.Semaphore(budget.max_concurrency) if budget.max_concurrency else None

    @property
    def usage(self) -> SwarmUsage:
        """Read a frozen snapshot without resetting counters or observing model text."""
        return SwarmUsage(
            self._calls,
            self._inputs,
            self._outputs,
            self._total,
            None if self._unpriced else float(self._cost),
            self.budget.currency,
            self._estimated,
            self._unpriced,
            time.monotonic() - self._start,
        )

    def _restore(self, run_id: str, data: dict[str, Any] | None) -> None:
        """Restore a checkpointed root once, excluding time spent suspended."""
        if run_id in self._restored:
            return
        self._restored.add(run_id)
        if data:
            saved = SwarmUsage(**data)
            self._calls += saved.llm_calls
            self._inputs += saved.input_tokens
            self._outputs += saved.output_tokens
            self._total += saved.total_tokens
            self._estimated += saved.estimated_calls
            self._unpriced += saved.unpriced_calls
            self._cost += Decimal(str(saved.cost or 0))
            self._start -= saved.runtime_seconds

    def _deny(self, name: str, observed: int | float | None, reason: str | None = None) -> BudgetDecision:
        usage = self.usage
        limit = getattr(self.budget, name)
        return BudgetDecision(
            effect="deny",
            limit_name=name,
            observed=observed,
            limit=limit,
            message=reason or f"Swarm budget exceeded: {name} observed {observed} > limit {limit}",
            usage=BudgetUsage(
                llm_calls=usage.llm_calls,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                runtime_seconds=usage.runtime_seconds,
            ),
            metadata={"scope": "swarm", "swarm_usage": usage.to_dict()},
        )

    def _check(self, tokens: int = 0, cost: Decimal = Decimal(0)) -> BudgetDecision | None:
        runtime = time.monotonic() - self._start
        if self.budget.max_runtime_seconds is not None and runtime > self.budget.max_runtime_seconds:
            return self._deny("max_runtime_seconds", runtime)
        if self.budget.max_total_tokens is not None and self._total + tokens > self.budget.max_total_tokens:
            return self._deny("max_total_tokens", self._total + tokens)
        if self.budget.max_cost is not None and self._cost + cost > Decimal(str(self.budget.max_cost)):
            return self._deny("max_cost", float(self._cost + cost))
        return None

    def _prices(self, profile: LLMModelProfile | None) -> tuple[Decimal, Decimal] | None:
        if (
            profile is None
            or profile.currency != self.budget.currency
            or not _nonnegative(profile.input_cost_per_million)
            or not _nonnegative(profile.output_cost_per_million)
        ):
            return None
        return Decimal(str(profile.input_cost_per_million)) / 1_000_000, Decimal(
            str(profile.output_cost_per_million)
        ) / 1_000_000

    def _reserve(self, tokens: int, profile: LLMModelProfile | None, run: BudgetEnforcer) -> BudgetDecision:
        """Admit one physical attempt against both budgets without an intervening await."""
        prices = self._prices(profile)
        if prices is None and self.budget.max_cost is not None:
            return self._deny(
                "max_cost",
                None,
                f"Swarm max_cost requires input and output prices in {self.budget.currency}. "
                "Set both per-million rates with llm.configure_metrics().",
            )
        cost = tokens * prices[0] if prices else Decimal(0)
        denied = self._check(tokens, cost)
        if denied:
            return denied
        decision = run.check_llm_call(input_tokens=tokens)
        if decision.allowed:
            self._calls += 1
            self._estimated += 1
            self._inputs += tokens
            self._total += tokens
            self._cost += cost
            self._unpriced += int(prices is None)
        return decision

    def _settle(self, tokens: int, profile: LLMModelProfile | None, usage: LLMUsage) -> BudgetDecision | None:
        """Replace only the successful or malformed response's input reservation."""
        inputs = max(0, usage.input_tokens if usage.input_tokens is not None else tokens)
        outputs = max(0, usage.output_tokens or 0)
        total = usage.total_tokens if usage.total_tokens is not None else inputs + outputs
        self._inputs += inputs - tokens
        self._outputs += outputs
        self._total += max(0, total) - tokens
        self._estimated -= int(not usage.estimated)
        prices = self._prices(profile)
        if prices:
            self._cost += (inputs - tokens) * prices[0] + outputs * prices[1]
        return self._check()

    @asynccontextmanager
    async def _deadline(self) -> AsyncGenerator[None]:
        """Turn this scope's own timeout into a native budget denial."""
        limit = self.budget.max_runtime_seconds
        if limit is None:
            yield
            return
        elapsed = time.monotonic() - self._start
        if elapsed >= limit:
            raise BudgetExceededError(self._deny("max_runtime_seconds", elapsed))
        timeout = asyncio.timeout(limit - elapsed)
        try:
            async with timeout:
                yield
        except TimeoutError as error:
            if not timeout.expired():
                raise
            raise BudgetExceededError(self._deny("max_runtime_seconds", self.usage.runtime_seconds)) from error


_active: ContextVar[SwarmBudgetTracker | None] = ContextVar("swarm_budget", default=None)


def current_swarm_budget() -> SwarmBudgetTracker | None:
    """Return the active aggregate tracker, if this call is locally budgeted."""
    return _active.get()


@contextmanager
def swarm_budget_scope(budget: SwarmBudget | None) -> Generator[SwarmBudgetTracker | None, None, None]:
    """Reuse a matching enclosing tracker, start a new one or detach at a transport boundary."""
    tracker = _active.get()
    if budget is not None and (tracker is None or tracker.budget is not budget):
        tracker = SwarmBudgetTracker(budget)
    if budget is None:
        tracker = None
    token = _active.set(tracker)
    try:
        yield tracker
    finally:
        _active.reset(token)
