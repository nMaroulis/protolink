"""Run-scoped, name-based collaboration between ordinary ProtoLink agents."""

from __future__ import annotations

import asyncio
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from types import MappingProxyType
from typing import Any, Literal, TypeVar, cast

from protolink.agents import Agent
from protolink.agents._collaboration import Collaboration
from protolink.agents._roster import Roster, bind_rosters, default_agent_session
from protolink.agents.subagents import SubagentLimits
from protolink.agents.sync import _run_sync_for
from protolink.client import RegistryClient
from protolink.core.redaction import RedactionPolicy
from protolink.core.run_context import RunBudget, RunContext
from protolink.core.shared_memory import SharedMemory
from protolink.core.swarm_budget import SwarmBudget, SwarmBudgetTracker, current_swarm_budget
from protolink.core.task_board import TaskBoard
from protolink.discovery import Registry
from protolink.models import AgentCard, Task
from protolink.runtime import RunHandle, RunResult
from protolink.storage.run_store import RunStore
from protolink.strategies import Cooperative, Strategy, StrategyName, StrategyPlan, resolve_strategy
from protolink.utils.id_generator import IDGenerator

ResponseT = TypeVar("ResponseT")
_DEFAULT_LIMITS = SubagentLimits(max_depth=3)


def _names(values: Iterable[str], label: str) -> tuple[str, ...]:
    """Reject ambiguous identities before they can select a peer or start work."""
    if isinstance(values, str):
        raise TypeError(f"{label} must be a collection of names, not a string")
    names = tuple(values)
    seen: set[str] = set()
    for name in names:
        if not isinstance(name, str) or not name or name.strip() != name or "://" in name:
            raise ValueError(f"Invalid {label} name {name!r}. Use nonblank names without URLs or surrounding spaces")
        if name.casefold() in seen:
            raise ValueError(f"Duplicate {label} name {name!r}. Names must be unique ignoring case")
        seen.add(name.casefold())
    return names


def _members(agents: Iterable[Agent] | Mapping[str, str | Agent], llm: str | None) -> list[Agent]:
    """Resolve shorthand without sharing model instances or replacing configured Agents."""
    if isinstance(agents, Mapping):
        roles = cast(Mapping[str, str | Agent], agents)
        _names(roles, "member")
        for name, role in roles.items():
            if isinstance(role, Agent):
                if role.card.name != name:
                    raise ValueError(f"Member key {name!r} must match its Agent name {role.card.name!r}")
            elif not isinstance(role, str) or not role.strip():
                raise ValueError(f"Expected a nonblank role or Agent for {name!r}")
            elif not isinstance(llm, str) or not llm.strip():
                raise ValueError("Provide llm= with a provider alias for role descriptions")
        members = [
            role if isinstance(role, Agent) else Agent(name=name, description=role, system_prompt=role, llm=llm)
            for name, role in roles.items()
        ]
    else:
        if llm is not None:
            raise ValueError("Configure llm on each Agent or pass a mapping of role descriptions")
        members = list(agents)
    if not members or not all(isinstance(member, Agent) for member in members):
        raise ValueError("A swarm requires at least one local Agent and accepts only Agent instances")
    return members


class Swarm:
    """Let agents discover and consult one another for the duration of a run.

    Start with public role descriptions and one provider alias, or bring fully
    configured Agents. The first member handles prompts unless you select a
    leader or pass an explicit local target to a call.

    >>> team = Swarm({"writer": "Write drafts.", "editor": "Review drafts."}, llm="mock")
    >>> [card.name for card in team.sync.discover(agent="writer")]
    ['editor']

    Local calls use the native supervised agent_call path. The sender retains
    control of its answer. The swarm starts no servers, takes no ownership of
    agents and never registers, rewires or stops them. Membership and routes
    are fixed at construction. Build another swarm to use a different topology.
    """

    def __init__(
        self,
        agents: Iterable[Agent] | Mapping[str, str | Agent],
        *,
        llm: str | None = None,
        leader: str | None = None,
        routes: Mapping[str, Iterable[str]] | None = None,
        limits: SubagentLimits | None = None,
        registry: Registry | RegistryClient | None = None,
        remote: Iterable[str] = (),
        strategy: StrategyName | Strategy = "hierarchical",
        memory: Literal["shared"] | SharedMemory | None = None,
        tasks: bool | None = None,
        budget: SwarmBudget | None = None,
    ) -> None:
        """Define a local mesh with optional named registry destinations.

        Args:
            agents: Ordered Agents or a mapping of names to roles or Agents. Role text
                becomes both public card description and system instructions.
                Use explicit Agents for private prompts, tools or custom models.
            llm: Provider alias or provider:model for role shorthand. Each member
                gets its own model. Existing Agents keep their own configuration.
            leader: Default local entry point, otherwise the first member.
            routes: Allowed outgoing edges by exact member name. By default all
                members with delegation enabled see every other member. With
                explicit routes, omitted senders have no swarm destinations.
                A member's own private subagents remain available separately.
            limits: Local run-tree limits. Defaults to eight children, four
                concurrent, depth three unless the root has explicit limits.
                Set background=True to expose supervised spawn/wait/cancel tools.
            registry: Externally managed registry or client used for discovery.
            remote: Exact allowlist of registry names, never URLs. Only senders
                with a configured transport can call remote agents. Remote
                endpoints enforce their own policies and budget counters.
            strategy: Default hierarchical delegation, or parallel, cooperative,
                competitive or reviewer. Pass a strategy object for finer control.
                Scheduled steps run before the leader's normal inference.
            memory: Enable session-scoped findings with "shared" or supply
                SharedMemory for custom storage. Cooperative enables it by default.
            tasks: Expose a shared task board with claim and dispatch tools.
                Enables memory. Defaults to true for cooperative teams only.
                Pass False to share findings without exposing board tools.
            budget: Local aggregate usage limits, shared across every branch
                in a submission. Per-call RunBudget controls still apply.
        """
        members = _members(agents, llm)
        if limits is not None and not isinstance(limits, SubagentLimits):
            raise TypeError("limits must be a SubagentLimits instance")
        if registry is not None and not isinstance(registry, Registry | RegistryClient):
            raise TypeError("registry must be a Registry or RegistryClient")
        if routes is not None and not isinstance(routes, Mapping):
            raise TypeError("routes must map local senders to collections of destination names")
        client = registry.client if isinstance(registry, Registry) else registry
        remote_names = _names(remote, "remote")
        if remote_names and client is None:
            raise ValueError("Named remote peers require registry=")
        local_names = tuple(member.card.name for member in members)
        all_names = _names((*local_names, *remote_names), "swarm")
        self._agents = MappingProxyType(dict(zip(local_names, members, strict=True)))
        self._leader = local_names[0] if leader is None else leader
        self._member(self._leader)
        if routes is not None:
            for sender in _names(routes, "sender"):
                self._member(sender)

        self._strategy = resolve_strategy(strategy)
        if tasks is not None and not isinstance(tasks, bool):
            raise TypeError("tasks must be a bool or None")
        if budget is not None and not isinstance(budget, SwarmBudget):
            raise TypeError("budget must be a SwarmBudget instance")
        self.budget = budget
        cooperative = isinstance(self.strategy, Cooperative)
        self._tasks = cooperative if tasks is None else tasks
        if memory == "shared" or (memory is None and (cooperative or self._tasks)):
            memory = SharedMemory()
        if memory is not None and not isinstance(memory, SharedMemory):
            raise TypeError("memory must be 'shared' or a SharedMemory instance")
        self._memory = memory
        self._directory = Roster(self._agents, remote_names, client, limits or _DEFAULT_LIMITS)
        reserved = {name.casefold() for name in all_names}
        self._rosters = {id(member): self._roster_for(member, routes, limits, reserved) for member in members}
        leader_id = id(self._member(self._leader))
        entry = self._rosters[leader_id]
        plan = StrategyPlan.build(self.strategy, self._workers(entry.local))
        if plan is not None:
            if self._member(self._leader).card.capabilities.supports_inference is False:
                raise ValueError("A scheduled strategy requires a leader with inference support")
            scheduled = (self.leader, *plan.workers, plan.verifier)
            if any(self.agents[name].durability is not None for name in scheduled if name is not None):
                raise ValueError("Scheduled strategies require live agents. Use hierarchical for durable runs")
            minimum = len(plan.workers) + int(plan.verifier is not None)
            if minimum > entry.limits.max_children:
                raise ValueError("Strategy needs more children than max_children permits")
            self._rosters[leader_id] = replace(entry, plan=plan)
        self.sync = SyncSwarm(self)

    def _workers(self, local: Mapping[str, Agent]) -> tuple[str, ...]:
        """Exclude private helpers and tool-only agents from automatic work."""
        return tuple(
            name
            for name, peer in local.items()
            if name in self.agents and peer.card.capabilities.supports_inference is not False
        )

    @property
    def memory(self) -> SharedMemory | None:
        """The configured memory store, partitioned by session. None disables sharing."""
        return self._memory

    @property
    def strategy(self) -> Strategy:
        """The resolved strategy used by this team's leader."""
        return self._strategy

    def board(self, session_id: str) -> TaskBoard:
        """Access the same session's task board from trusted application code."""
        if self.memory is None or not self._tasks:
            raise ValueError("Enable tasks=True to use the task board")
        return TaskBoard(self.memory.scope(session_id))

    def _roster_for(
        self,
        member: Agent,
        routes: Mapping[str, Iterable[str]] | None,
        limits: SubagentLimits | None,
        reserved: set[str],
    ) -> Roster:
        """Freeze one sender's routes while preserving its existing worker bindings."""
        name = member.card.name
        local: dict[str, Agent] = {}
        external: list[str] = []
        if routes is None:
            if member.card.capabilities.delegation:
                local = {key: peer for key, peer in self.agents.items() if peer is not member}
                if member.client is not None:
                    external.extend(self._directory.remote)
        else:
            for target in _names(routes.get(name, ()), f"route from {name!r}"):
                if not member.card.capabilities.delegation:
                    raise ValueError(f"Member {name!r} has delegation disabled")
                if target == name:
                    raise ValueError(f"Self-delegation is not allowed for {name!r}")
                if target in self.agents:
                    local[target] = self.agents[target]
                elif target in self._directory.remote:
                    if member.client is None:
                        raise ValueError(f"Member {name!r} requires a transport to call {target!r}")
                    external.append(target)
                else:
                    raise ValueError(f"Unknown swarm destination {target!r} for {name!r}")
        for child_name, child in member.subagents.items():
            if child_name.casefold() in reserved and local.get(child_name) is not child:
                raise ValueError(f"Private subagent {child_name!r} on {name!r} conflicts with swarm routes")
            local[child_name] = child
        effective = limits or (member.subagent_limits if member._explicit_subagent_limits else _DEFAULT_LIMITS)
        if effective.background and member.durability is not None:
            raise ValueError("Durable swarm members require blocking delegation")
        collaboration = (
            Collaboration(self.memory, name, self._workers(local), self._tasks) if self.memory is not None else None
        )
        return Roster(
            MappingProxyType(local), tuple(external), self._directory.registry, effective, member, collaboration
        )

    @property
    def agents(self) -> Mapping[str, Agent]:
        """Read-only directory of the original local Agents in declaration order."""
        return self._agents

    @property
    def leader(self) -> str:
        """Name of the default entry point. Other members can also start runs."""
        return self._leader

    def _member(self, name: str | None) -> Agent:
        name = self.leader if name is None else name
        if not isinstance(name, str) or name not in self.agents:
            raise ValueError(f"Unknown local swarm member {name!r}")
        return self.agents[name]

    @contextmanager
    def bind(self) -> Generator[SwarmBudgetTracker | None, None, None]:
        """Use these routes in native Agent or AgentGroup calls started in scope.

        Use a normal with block even in async code, for example to resume a
        durable root with await lead.resume_task(run_id). A handle retains the
        binding after the block exits. Other concurrent callers using the same
        Agent keep their own catalogs. The block yields the active aggregate
        tracker, if any. Start several calls inside one block to share usage.
        """
        scope = self.budget.track() if self.budget is not None else nullcontext(current_swarm_budget())
        with bind_rosters(self._rosters), scope as tracker:
            yield tracker

    async def discover(
        self, *, agent: str | None = None, skill: str | None = None, tag: str | None = None
    ) -> list[AgentCard]:
        """List detached cards, optionally from one sender's perspective.

        Match exact skill IDs and card tags. Without a sender the result covers
        declared members and currently advertised allowed peers. A sender sees
        only reachable peers, including its private children. Missing registry
        entries are omitted. Ambiguity and registry errors propagate explicitly.
        """
        roster = self._directory if agent is None else self._rosters[id(self._member(agent))]
        cards = [roster.peer_card(member) for member in roster.local.values()]
        cards.extend(await roster.remote_cards())
        return [
            deepcopy(card)
            for card in cards
            if (skill is None or any(item.id == skill for item in card.skills)) and (tag is None or tag in card.tags)
        ]

    async def invoke(
        self,
        prompt: str,
        *,
        agent: str | None = None,
        session_id: str | None = None,
        budget: RunBudget | None = None,
        context: RunContext | None = None,
    ) -> Any:
        """Ask the leader or another member for its answer with Agent.invoke semantics."""
        with self.bind():
            return await self._member(agent).invoke(prompt, session_id=session_id, budget=budget, context=context)

    async def invoke_typed(
        self,
        prompt: str,
        response_model: type[ResponseT],
        *,
        agent: str | None = None,
        max_attempts: int = 1,
        session_id: str | None = None,
        budget: RunBudget | None = None,
        context: RunContext | None = None,
    ) -> ResponseT:
        """Validate the leader's answer, optionally requesting a bounded JSON repair.

        Repair attempts skip the scheduled strategy. The leader can still
        choose to use tools or delegate again under the same budgets.
        """
        member = self._member(agent)
        entry = self._rosters[id(member)]
        with self.bind():
            if entry.plan is None or max_attempts == 1:
                return await member.invoke_typed(
                    prompt,
                    response_model,
                    max_attempts=max_attempts,
                    session_id=session_id,
                    budget=budget,
                    context=context,
                )

            from protolink.flows.responses import invoke_typed

            initial = True

            async def submit(task: Task) -> Task:
                nonlocal initial
                if initial:
                    initial = False
                    return await member.run_task(task)
                with bind_rosters({**self._rosters, id(member): replace(entry, plan=None)}):
                    return await member.run_task(task)

            return await invoke_typed(
                submit,
                prompt,
                response_model,
                default_session_id=default_agent_session(member),
                max_attempts=max_attempts,
                session_id=session_id,
                budget=budget,
                context=context,
            )

    async def run_task(self, task: Task, *, agent: str | None = None) -> Task:
        """Run an explicit task, including a tool call, and retain its full protocol state."""
        with self.bind():
            return await self._member(agent).run_task(task)

    def start_run(
        self,
        prompt: str | Task,
        *,
        agent: str | None = None,
        session_id: str | None = None,
        budget: RunBudget | None = None,
        context: RunContext | None = None,
        store: RunStore | None = None,
        redaction_policy: RedactionPolicy | None = None,
    ) -> RunHandle:
        """Start one native run with live child events, cancellation and a single final report."""
        with self.bind():
            return self._member(agent).start_run(
                prompt,
                session_id=session_id,
                budget=budget,
                context=context,
                store=store,
                redaction_policy=redaction_policy,
            )

    async def broadcast(
        self,
        prompt: str,
        *,
        agents: Iterable[str] | None = None,
        session_id: str | None = None,
        max_concurrency: int = 4,
        budget: RunBudget | None = None,
    ) -> dict[str, RunResult]:
        """Ask several local members independently and return results in selection order.

        By default select all members that accept inference. Each gets a fresh
        task, session and copy of the budget. Members can delegate along their
        own routes. Failures are retained as individual RunResults. Canceling
        the caller stops admission, cancels active runs and drains them.
        Broadcast skips leader strategy steps. Members share one aggregate
        budget and, when enabled, a memory scope. Set session_id to reuse
        that scope across calls without sharing model conversation histories.
        """
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or max_concurrency < 1:
            raise ValueError("max_concurrency must be a positive integer")
        names = (
            tuple(
                name for name, member in self.agents.items() if member.card.capabilities.supports_inference is not False
            )
            if agents is None
            else _names(agents, "broadcast")
        )
        if not names:
            raise ValueError("Select at least one member that accepts inference")
        for name in names:
            if self._member(name).card.capabilities.supports_inference is False:
                raise ValueError(f"Member {name!r} does not accept inference")
        scope_id = session_id if session_id is not None else IDGenerator.generate_context_id(prefix="broadcast_")
        if not isinstance(scope_id, str) or not scope_id.strip():
            raise ValueError("session_id must be nonblank")
        independent = {
            key: replace(
                roster,
                plan=None,
                collaboration=(
                    replace(roster.collaboration, session=scope_id) if roster.collaboration is not None else None
                ),
            )
            for key, roster in self._rosters.items()
        }
        pending = iter(names)
        results: dict[str, RunResult] = {}

        async def consume() -> None:
            for name in pending:
                handle = self.agents[name].start_run(Task.create_infer(prompt), budget=budget)
                try:
                    results[name] = await handle.result()
                except asyncio.CancelledError:
                    await handle.cancel("Swarm broadcast canceled")
                    await handle.result()
                    raise

        with self.bind() as tracker, bind_rosters(independent):
            if tracker is not None and tracker.budget.max_concurrency is not None:
                max_concurrency = min(max_concurrency, tracker.budget.max_concurrency)
            async with asyncio.TaskGroup() as group:
                for _ in range(min(max_concurrency, len(names))):
                    group.create_task(consume())
        return {name: results[name] for name in names}


class SyncSwarm:
    """Blocking Swarm calls for scripts without a running event loop."""

    def __init__(self, swarm: Swarm) -> None:
        self._swarm = swarm

    def discover(
        self, *, agent: str | None = None, skill: str | None = None, tag: str | None = None
    ) -> list[AgentCard]:
        """Return detached discovery cards, with the same filters as Swarm.discover."""
        return _run_sync_for("swarm", self._swarm.discover, agent=agent, skill=skill, tag=tag)

    def invoke(
        self,
        prompt: str,
        *,
        agent: str | None = None,
        session_id: str | None = None,
        budget: RunBudget | None = None,
        context: RunContext | None = None,
    ) -> Any:
        """Ask a member for its final response."""
        return _run_sync_for(
            "swarm", self._swarm.invoke, prompt, agent=agent, session_id=session_id, budget=budget, context=context
        )

    def invoke_typed(
        self,
        prompt: str,
        response_model: type[ResponseT],
        *,
        agent: str | None = None,
        max_attempts: int = 1,
        session_id: str | None = None,
        budget: RunBudget | None = None,
        context: RunContext | None = None,
    ) -> ResponseT:
        """Return a validated answer with the same repair controls as Swarm.invoke_typed."""
        return _run_sync_for(
            "swarm",
            self._swarm.invoke_typed,
            prompt,
            response_model,
            agent=agent,
            max_attempts=max_attempts,
            session_id=session_id,
            budget=budget,
            context=context,
        )

    def run_task(self, task: Task, *, agent: str | None = None) -> Task:
        """Execute a native task on a local member and return its full state."""
        return _run_sync_for("swarm", self._swarm.run_task, task, agent=agent)

    def broadcast(
        self,
        prompt: str,
        *,
        agents: Iterable[str] | None = None,
        session_id: str | None = None,
        max_concurrency: int = 4,
        budget: RunBudget | None = None,
    ) -> dict[str, RunResult]:
        """Run a bounded broadcast and return each member's result."""
        return _run_sync_for(
            "swarm",
            self._swarm.broadcast,
            prompt,
            agents=agents,
            session_id=session_id,
            max_concurrency=max_concurrency,
            budget=budget,
        )
