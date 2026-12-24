"""Invocation-local delegation targets shared by inference and supervision."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from protolink.agents import Agent
    from protolink.agents._collaboration import Collaboration
    from protolink.agents.subagents import SubagentLimits
    from protolink.client import RegistryClient
    from protolink.core.run_context import RunContext
    from protolink.models import AgentCard
    from protolink.strategies import StrategyPlan
    from protolink.tools import BaseTool


@dataclass(frozen=True)
class Roster:
    """One sender's permitted local and registry routes, captured at submission."""

    local: Mapping[str, Agent]
    remote: tuple[str, ...]
    registry: RegistryClient | None
    limits: SubagentLimits
    sender: Agent | None = None
    collaboration: Collaboration | None = None
    plan: StrategyPlan | None = None

    @staticmethod
    def peer_card(peer: Agent) -> AgentCard:
        """A sender's live child handles are private to its own model."""
        if not peer.subagent_limits.background:
            return peer.card
        skills = [
            skill
            for skill in peer.card.skills
            if not getattr(peer.tools.get(skill.id), "_protolink_supervision_tool", False)
        ]
        return replace(peer.card, skills=skills)

    def inference_tools(self, tools: dict[str, BaseTool]) -> dict[str, BaseTool]:
        """Apply the effective background setting without mutating Agent.tools."""
        from protolink.agents.subagents import supervision_tools

        assert self.sender is not None
        enabled = self.limits.background and bool(self.local)
        if enabled == self.sender.subagent_limits.background:
            return tools
        if not enabled:
            return {
                name: tool for name, tool in tools.items() if not getattr(tool, "_protolink_supervision_tool", False)
            }
        scoped = dict(tools)
        for tool in supervision_tools():
            if tool.name in scoped:
                raise ValueError(f"Swarm background tool {tool.name!r} conflicts with an existing tool")
            scoped[tool.name] = tool
        return scoped

    async def prepare_inference(
        self,
        prompt: str,
        query: str,
        tools: dict[str, BaseTool],
        context: RunContext,
        emit: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> tuple[str, dict[str, BaseTool]]:
        """Build a private catalog and run only the entry leader's scheduled calls."""
        from protolink.agents.subagents import current_subagent_supervisor
        from protolink.core.actions import RunAction
        from protolink.core.durable import current_durable_run

        supervisor = current_subagent_supervisor()
        member = self.sender
        assert member is not None

        async def delegate(name: str, request: str) -> Any:
            if supervisor is None or supervisor.agent is not member or name not in self.local:
                raise RuntimeError("Scheduled delegation requires a reachable local worker and active supervision")
            if current_durable_run() is not None:
                raise RuntimeError("Scheduled delegation requires a live run")
            payload = {"action": "infer", "agent": name, "prompt": request}
            action = RunAction(
                kind="agent.call", name=name, payload=payload, capabilities=frozenset({"agent.delegate"})
            )
            authorization = await member.authorize_action(action, context)
            action_id = authorization.action.action_id
            member._enforce_budget_decision(supervisor.budget.evaluate())
            event = {"action_id": action_id, "agent": name, "action": "infer", "step": 0}
            await emit(dict(event, type="agent_call_start", payload=payload))
            try:
                result = await member._handle_agent_call(
                    name, "infer", payload, parent_context=context, parent_action_id=action_id
                )
            except asyncio.CancelledError:
                await emit(dict(event, type="agent_call_canceled"))
                raise
            except Exception as error:
                await emit(dict(event, type="agent_call_error", message=str(error), recoverable=False))
                raise
            await emit(dict(event, type="agent_call_result", result=result))
            return result

        tools = self.inference_tools(tools)
        if self.collaboration is not None:
            tools = dict(tools)
            for tool in self.collaboration.tools(context, supervisor, delegate):
                if tool.name in tools:
                    raise ValueError(f"Swarm tool {tool.name!r} conflicts with an existing tool")
                tools[tool.name] = tool
        if self.plan is not None and supervisor is not None and supervisor.parent is None:
            # Only the application question goes to workers. Knowledge retrieved
            # privately by the leader stays with the leader.
            query = await self.plan.prepare(
                prompt,
                query,
                delegate,
                supervisor.discoveries,
                context=context,
                concurrency=self.limits.max_concurrency,
            )
        return query, tools

    async def remote_cards(self, name: str | None = None) -> list[AgentCard]:
        """Resolve allowed names afresh. Dispatch must never guess between endpoints."""
        if not self.remote or self.registry is None or (name is not None and name not in self.remote):
            return []
        names = self.remote if name is None else (name,)
        cards = await self.registry.discover({"name": names[0]} if len(names) == 1 else None)
        allowed = set(names)
        found: dict[str, AgentCard] = {}
        for card in cards:
            if card.name in allowed:
                if card.name in found:
                    raise ValueError(f"Ambiguous swarm peer {card.name!r} in registry")
                found[card.name] = card
        return [found[key] for key in names if key in found]


# Scope by object identity, never by a name supplied in a Task or by a model.
_active: ContextVar[Mapping[int, Roster] | None] = ContextVar("protolink_swarm_rosters", default=None)


@contextmanager
def bind_rosters(rosters: Mapping[int, Roster] | None) -> Generator[None, None, None]:
    """Bind routes to work started in this context, restoring nested scopes."""
    token = _active.set(rosters)
    try:
        yield
    finally:
        _active.reset(token)


def current_roster(agent: Any) -> Roster | None:
    """Return only the binding belonging to this exact Agent instance."""
    rosters = _active.get()
    return rosters.get(id(agent)) if rosters is not None else None


def local_agents(agent: Any) -> Mapping[str, Agent]:
    """Keep normal Agent execution unchanged outside swarm calls."""
    roster = current_roster(agent)
    return roster.local if roster is not None else agent.subagents


def default_agent_session(agent: Any, fallback: str = "invocation_session_id") -> str | None:
    """A shared workspace requires a fresh task session unless the caller chose one."""
    roster = current_roster(agent)
    return None if roster is not None and roster.collaboration is not None else fallback
