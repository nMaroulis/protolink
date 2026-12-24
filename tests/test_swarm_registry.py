"""Registry-backed swarms use the normal transport and a scoped peer catalog."""

import pytest

from protolink import (
    Agent,
    AgentGroup,
    RunBudget,
    Swarm,
    SwarmBudget,
    Task,
    current_request_context,
    current_swarm_budget,
    request_context,
)
from protolink.discovery import Registry
from protolink.llms import MockLLM


@pytest.fixture
def registry():
    return Registry(url="runtime://swarm-directory", transport="runtime", verbosity=0)


def worker(calls, *, name="rates", endpoint="rates", fee=12):
    def lookup(zone: str) -> int:
        """Return the shipping fee for a delivery zone."""
        calls.append((endpoint, zone))
        return fee

    agent = Agent(name=name, url=f"runtime://{endpoint}", transport="runtime", tools=[lookup], verbosity=0)
    agent.card.tags = ["shipping"]
    return agent


def delegate(name="rates"):
    return {"type": "agent_call", "agent": name, "action": "tool_call", "tool": "lookup", "args": {"zone": "east"}}


def leader(*responses, **kwargs):
    return Agent(
        name="lead",
        transport="runtime",
        llm=MockLLM(sequential_responses=list(responses)),
        verbosity=0,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_registry_lookup_scopes_discovery_and_preserves_remote_tool_receipts(registry):
    calls = []
    rates = worker(calls)
    outsider = worker(calls, name="unlisted", endpoint="unlisted")
    lead = leader(delegate("unlisted"), delegate(), "€12", registry=registry)
    async with AgentGroup([rates, outsider], registry=registry, own_registry=True):
        swarm = Swarm([lead], registry=registry, remote=["rates"])
        assert {card.name for card in await swarm.discover()} == {"lead", "rates"}
        (peer,) = await swarm.discover(agent="lead", skill="lookup", tag="shipping")
        assert peer.name == "rates"
        peer.skills.clear()
        assert [card.name for card in await swarm.discover(skill="lookup")] == ["rates"]
        assert await swarm.discover(tag="other") == []

        result = await swarm.start_run("Check the fee").result()
        assert result.status == "completed", result.error
        assert result.output == "€12"
        assert calls == [("rates", "east")]
        (receipt,) = result.tool_evidence
        assert (receipt.agent_name, receipt.tool_name, receipt.result) == ("rates", "lookup", 12)
        assert receipt.parent_action_id and receipt.parent_action_id == receipt.delegation_id
        assert "unlisted" not in lead.llm.system_prompt
        assert lead.registry_client is registry.client
        assert {card.name for card in await lead.discover_agents()} == {"rates", "unlisted"}


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_mixed_swarm_charges_remote_tool_once_per_side(registry, *, streaming):
    calls = []
    rates = worker(calls)
    rates.card.capabilities.streaming = streaming
    lead = leader(delegate(), "€12")
    local = Agent(name="local", verbosity=0)
    async with AgentGroup([rates], registry=registry, own_registry=True):
        swarm = Swarm([lead, local], registry=registry, remote=["rates"])
        result = await swarm.start_run("Check the fee", budget=RunBudget(max_tool_calls=1)).result()
        assert result.status == "completed", result.error
        assert calls == [("rates", "east")]
        assert [receipt.tool_name for receipt in result.tool_evidence] == ["lookup"]


@pytest.mark.asyncio
async def test_remote_inference_retains_lineage_and_receives_no_private_dependencies(registry):
    observed = []

    def observe(request):
        observed.append((request.context.agent_chain, request.context.parent_run_id, dict(current_request_context())))

    reviewer = Agent(
        name="reviewer", llm=MockLLM(default_response="OK"), hooks=[observe], transport="runtime", verbosity=0
    )
    lead = leader({"type": "agent_call", "agent": "reviewer", "action": "infer", "prompt": "Check the fee"}, "Ready")
    async with AgentGroup([reviewer], registry=registry, own_registry=True):
        swarm = Swarm([lead], registry=registry, remote=["reviewer"], routes={"lead": ["reviewer"]})
        with request_context({"workspace": "private"}, inherit=["workspace"]):
            run = swarm.start_run("Check the fee")
        result = await run.result()
        assert result.status == "completed", result.error
        assert observed == [(["lead", "reviewer"], run.context.run_id, {})]
        assert lead.registry_client is None
        assert registry.list_urls() == [reviewer.card.url]


@pytest.mark.asyncio
async def test_agent_registry_is_not_an_implicit_swarm_directory(registry):
    calls = []
    rates = worker(calls)
    lead = leader(delegate(), "No rates", registry=registry, discovery_ttl=60)
    async with AgentGroup([rates], registry=registry, own_registry=True):
        assert [card.name for card in await lead.discover_agents()] == ["rates"]
        swarm = Swarm([lead])
        assert await swarm.discover(agent="lead") == []
        assert await swarm.invoke("Check the fee") == "No rates"
        assert not calls
        assert [card.name for card in await lead.discover_agents()] == ["rates"]


@pytest.mark.asyncio
async def test_routes_can_hide_an_allowed_remote_from_one_sender(registry):
    calls = []
    rates = worker(calls)
    lead = leader(delegate(), "No rates")
    billing = Agent(name="billing", transport="runtime", verbosity=0)
    async with AgentGroup([rates], registry=registry, own_registry=True):
        swarm = Swarm([lead, billing], registry=registry.client, remote=["rates"], routes={"billing": ["rates"]})
        assert await swarm.discover(agent="lead") == []
        assert [card.name for card in await swarm.discover(agent="billing")] == ["rates"]
        assert await swarm.invoke("Check the fee") == "No rates"
        assert not calls


@pytest.mark.asyncio
async def test_registry_removal_and_replacement_are_visible_without_rebuilding_swarm(registry):
    calls = []
    old = worker(calls, endpoint="old")
    new = worker(calls, endpoint="new", fee=15)
    lead = leader(delegate(), "€12", delegate(), "€15", discovery_ttl=60)
    swarm = Swarm([lead], registry=registry.client, remote=["rates"])
    async with AgentGroup([old], registry=registry, own_registry=True):
        assert await swarm.invoke("Check the fee") == "€12"
        await registry.client.unregister(old.card.url)
        assert await swarm.discover(agent="lead") == []
        async with AgentGroup([new], registry=registry):
            assert [card.url for card in await swarm.discover(agent="lead")] == [new.card.url]
            assert await swarm.invoke("Check again") == "€15"
        assert calls == [("old", "east"), ("new", "east")]


@pytest.mark.asyncio
async def test_ambiguous_names_never_dispatch_to_an_arbitrary_endpoint(registry):
    calls = []
    first = worker(calls, endpoint="first")
    second = worker(calls, endpoint="second")
    lead = leader(delegate(), "No rates")
    async with AgentGroup([first], registry=registry, own_registry=True), AgentGroup([second], registry=registry):
        swarm = Swarm([lead], registry=registry, remote=["rates"])
        with pytest.raises(ValueError, match="rates"):
            await swarm.discover()
        await swarm.start_run("Check the fee").result()
        assert not calls


@pytest.mark.asyncio
async def test_dispatch_rechecks_membership_after_the_prompt_is_built(registry):
    calls = []
    rates = worker(calls)

    async def remove_worker(request):
        await registry.client.unregister(rates.card.url)

    lead = leader(delegate(), "Unavailable", hooks=[remove_worker], registry=registry, discovery_ttl=60)
    async with AgentGroup([rates], registry=registry, own_registry=True):
        # A stale entry in the ordinary Agent cache must never authorize dispatch.
        assert await lead.discover_agents({"name": "rates"})
        swarm = Swarm([lead], registry=registry, remote=["rates"])
        result = await swarm.start_run("Check the fee").result()
        assert '"name": "rates"' in lead.llm.system_prompt
        assert result.output == "Unavailable"
        assert any(event.payload.get("llm_event_type") == "agent_call_rejected" for event in result.report.events)
        assert not calls


def test_remote_members_are_names_not_direct_urls(registry):
    with pytest.raises(ValueError):
        Swarm([leader("hello")], registry=registry, remote=["runtime://rates"])


@pytest.mark.asyncio
async def test_direct_runtime_client_does_not_inherit_the_callers_swarm():
    seen = []

    def observe(request):
        seen.append((current_swarm_budget(), "swarm_publish" in peer.llm.system_prompt))

    peer = Agent(name="peer", llm="mock", transport="runtime", hooks=[observe], verbosity=0)
    caller = leader("ready")
    team = Swarm([caller, peer], memory="shared", budget=SwarmBudget())
    async with AgentGroup([peer]):
        with team.bind() as tracker:
            await caller.peer(peer.card).invoke("direct")
            async for _ in caller.client.send_task_streaming(peer.card.url, Task.create_infer("stream")):
                assert current_swarm_budget() is tracker
            assert seen == [(None, False), (None, False)]
            assert tracker.usage.llm_calls == 0
            assert await team.invoke("local") == "ready"
            assert tracker.usage.llm_calls == 1
