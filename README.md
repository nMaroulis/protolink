# ProtoLink

[![Python Version](https://img.shields.io/badge/Python-3.11%2B-60A5FA?style=flat&logo=python&logoColor=white&labelColor=1F2937)](https://www.python.org/downloads/)
[![PyPI version](https://img.shields.io/pypi/v/protolink?style=flat&logo=pypi&logoColor=white&label=PyPI&labelColor=1F2937&color=38BDF8)](https://pypi.org/project/protolink/)
[![Pydantic](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/pydantic/pydantic/main/docs/badge/v2.json&style=flat&logo=pydantic&logoColor=white&labelColor=1F2937&color=F472B6)](https://pydantic.dev)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json&style=flat&logo=ruff&logoColor=white&labelColor=1F2937&color=A3E635)](https://github.com/astral-sh/ruff)
[![ty](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ty/main/assets/badge/v0.json&style=flat&labelColor=1F2937&color=C4B5FD)](https://github.com/astral-sh/ty)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask_AI-A78BFA?style=flat&logo=readme&logoColor=white&labelColor=1F2937)](https://deepwiki.com/nmaroulis/protolink)
[![License: MIT](https://img.shields.io/badge/License-MIT-34D399?style=flat&labelColor=1F2937)](https://opensource.org/licenses/MIT)
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/protolink?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=BLUE&left_text=Downloads)](https://pepy.tech/projects/protolink)


<div align="center">
  <img src="https://raw.githubusercontent.com/nMaroulis/protolink/main/docs/assets/banner.png" alt="ProtoLink logo" width="60%">
</div>

ProtoLink is a lightweight, [**A2A**](https://a2a-protocol.org/latest/specification/)-first Python framework for building **pluggable agents** and multi-agent systems. It began as an A2A-based alternative to chain-centric frameworks such as LangChain: instead of organizing an application around chains of model calls, ProtoLink treats each `Agent` as a self-contained runtime entity with identity, capabilities, lifecycle, tools, optional reasoning and direct task-based communication.

A2A is the architectural core, not a bolt-on integration. ProtoLink's native `AgentCard`, `Task`, `Message`, `Part` and `Artifact` runtime model was originally built on [A2A 0.3](https://a2a-protocol.org/v0.3.0/specification/), then extended for inference, tools, structured agent flows and operational modules without abandoning those protocol primitives. That choice keeps the `Agent`/`Task` API simple and the runtime pluggable; `a2a=True` translates the implemented HTTP surface between ProtoLink's native model and canonical [A2A 1.0](https://a2a-protocol.org/latest/specification/) JSON-RPC shapes for standard peers.

The agent is the stable composition surface. Plug in only what that agent needs: an API or local **LLM**, application knowledge for **RAG**, built-in, native or **MCP** tools, a transport, registry, storage and state, telemetry, authentication, logging, policy or durable run records. Every module is optional and replaceable through a small public interface.

ProtoLink is deliberately **LLM-agnostic and local-first**. Provider-native tool calling is used when available; a strict JSON action fallback keeps self-hosted and smaller models on Ollama, llama.cpp, LM Studio, vLLM or custom backends inside the same infer loop. Changing the model does not require rewriting the agent, its tools or its communication layer.

The base package has one runtime dependency: Pydantic. HTTP servers, gRPC, hosted model SDKs, MCP, telemetry providers and other integrations are installed only when you choose them.

> **Simple by default. Explicit when it matters.**

[Get started](https://nmaroulis.github.io/protolink/docs/getting-started/) · [Concept](https://nmaroulis.github.io/protolink/docs/concept/) · [API documentation](https://nmaroulis.github.io/protolink/docs/) · [Examples](https://nmaroulis.github.io/protolink/docs/examples/)

## Why ProtoLink?

- **Pluggable by design** - compose an agent from independent modules instead of adopting a mandatory stack.
- **Progressive control** - start with names and aliases, then configure or replace individual components through the same API.
- **Local first, distributed when needed** - develop with no network or provider, then move the same task contract to HTTP, SSE JSON-RPC, WebSocket or gRPC.
- **Friendly to smaller models** - one-action-at-a-time inference, schema validation, JSON fallback and deterministic flows reduce reliance on hidden prompt behavior.
- **Explicit and inspectable** - tool calls, delegation, task state, policy decisions, approvals, runtime events, traces and reports have typed representations.
- **A2A at the core** - agents communicate through cards, tasks, messages, parts and artifacts rather than framework-private graph state.

Focus on the agent's role and capabilities. ProtoLink handles the infer loop, validated tool execution, delegation, communication, lifecycle and the operational modules around them.

ProtoLink also works as an engine for **coding agents and other agent applications**. Authorized command execution, recoverable file edits, cancellation and execution limits help applications handle real work reliably. Typed outcomes and completion checks distinguish an approved plan from an executed, verified result, while bounded workflows keep repair attempts under control. The same lifecycle, policy and reporting primitives support research assistants, data processing and operational automation. See the [execution and recovery guide](docs/content/execution-tools.md) and [runnable examples](examples/runtime_capabilities/). Local command execution runs on the host and is not a sandbox.

## Start with one agent

Install the base package:

```bash
uv add protolink
```

Register an ordinary typed function and call it:

```python
from protolink import Agent


def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


agent = Agent(name="calculator", tools=[add])
print(agent.sync.call_tool("add", a=2, b=3))  # 5
```

This example needs no model, API key, server or network connection. The function name, docstring and type hints become the tool's public metadata and argument schema. `@agent.tool` and `@agent.tool()` also work; explicit names and descriptions remain available when needed. Register an existing function on any agent with `agent.add_tool(add)`.

Choose the result you need:

| Goal | Blocking API | Result |
| --- | --- | --- |
| Call a known tool | `agent.sync.call_tool("add", a=2, b=3)` | The validated, authorized tool's raw result |
| Let a model respond or choose tools | `agent.sync.invoke("What is 2 + 3?")` | Final part content; requires an LLM |
| Keep task state, artifacts and metadata | `agent.sync.run_task(task)` | The complete `Task` |

In async applications and notebooks with an active event loop, use `await agent.call_tool(...)`, `await agent.invoke(...)` or `await agent.run_task(...)`.

Add an LLM when you need inference. The mock backend lets you try the same API without a provider:

```python
from protolink import create_llm

agent.llm = create_llm("mock", default_response="Hello from ProtoLink")
print(agent.sync.invoke("Say hello"))
```

`invoke()` and the retrieval helper `ask()` raise `TaskExecutionError` when execution returns a failed or canceled task; the exception's `.task` retains the details. `run_task()` returns task states for your application to inspect and `task.raise_for_status()` adds the same explicit check. Exceptions raised directly by handlers keep their original types. See the [Agent API](https://nmaroulis.github.io/protolink/docs/agent/).

## Progressive control

Progressive control is central to ProtoLink's plug-and-play design: start with shortcuts, then configure or replace each component as needed. 

> ProtoLink is built from the ground up around this philosophy: make it fast and simple to get started, with the API flexibility to take full control whenever you need it.

Reuse `add` above:

```python
agent = Agent(name="helper", llm="gemini", tools=[add])
```

Let's build an Agent that comminicates through HTTP:

```python
agent = Agent(name="helper", url="http://127.0.0.1:8010", transport="http", llm="gemini")

agent.add_tool(add)

agent.start()  # That's it !
```

Pass configured objects to the same constructor when you need more control:

```python
from protolink import AgentCard
from protolink.llms.api import GeminiLLM
from protolink.transport import HTTPTransport

card = AgentCard(name="helper", description="A helpful agent", url="http://127.0.0.1:8000")
llm = GeminiLLM(model="gemini-3.8-flash", model_params={"temperature": 0.2})
transport = HTTPTransport(url=card.url, timeout=30)

agent = Agent(card=card, llm=llm, transport=transport, tools=[add])
```

`card=card.to_dict()` works too, since card also accepts dictionaries. Mix defaults and configured objects independently,
for example `Agent(name="helper", llm=llm)` or supply your own implementations of
LLM, tool and transport interfaces. The same pattern extends to storage, state,
knowledge and observability; execution stays on `invoke`, `.sync` and task APIs.

These Gemini examples need `uv add "protolink[gemini]"` and `GEMINI_API_KEY` as an environment variable or pass api key directly into the constructor.
Name-only agents need no transport; network aliases such as `transport="http"`
require an explicit `url=` with a port. A configured transport can supply its own
URL. Construction does not start a server.

See the [progressive-control guide](docs/content/progressive-control.md) for
component configuration, per-run budgets and complete task control.

For bounded worker assignments, add `yield_after_steps=3` with durable execution
and inspect `RunHandoff.from_task(task)` before explicitly granting another slice
through `resume_task(root_run_id)`. Shared budgets and completed actions survive
continuation. `parent.add_worker_tool("researcher")` exposes an owned child through
a simple `task: str` schema; select `tool="lookup"` to expose that child's typed
tool instead. See [worker execution](docs/content/worker-execution.md) and run
`python examples/worker_execution.py` for the offline walkthrough, including
correctable preparation errors and live child activity.

For application servers, use `Agent(sync_execution="thread")` for blocking typed tools,
`llm_factory=` for request-local providers, and `request_context()` for private dependencies.
`RunResult.tool_evidence` exposes correlated terminal tool observations over the existing events.
When a final answer includes a marker such as `[cite:warehouse.stock]`, [`result.citations`](docs/content/citations.md) links the claim to the worker and completed action. Check `result.unresolved_citations` before displaying those links.
See the [application runtime guide](docs/content/application-runtime.md) and the
[FastAPI example](examples/application_runtime.py) with two specialists, a coordinator,
streaming, cancellation and persistent sessions.

## Build an agent swarm

Give each member a name and a role. The first member handles the request and can
consult the others through ProtoLink's existing `agent_call` action. Local agents
need no registry, server or ports.

```python
from protolink import Swarm

team = Swarm(
    {
        "editor": "Ask the reviewer to check the draft, then write the final version.",
        "reviewer": "Flag ambiguous dates and missing details.",
    },
    llm="ollama:qwen3:4b",
)
print(team.sync.invoke("Edit this notice for customers. We reopen next Friday."))
```

This uses `protolink[ollama]` and a running Ollama server with the named model.
For a complete offline run, try [`python examples/swarm.py`](examples/swarm.py).
It follows a customer request through two agents to a warehouse tool and uses
the actual stock count in the answer.

Pass your own `Agent` objects to choose each model, tool set and policy. Add
`routes=` to restrict who can consult whom, use `broadcast()` for independent
answers, or bring in [named registry peers](examples/swarm_registry.py).
Add `strategy="cooperative"` to share findings and revisit a question when a
specialist publishes new evidence. Choose `SwarmBudget` to cap usage across
branches. The [investigation example](examples/swarm_investigation.py)
checks a spike in lost renewals against billing, activity and support records.
The [invoice example](examples/swarm_invoices.py) uses a shared task board
to route mismatches for human review. Both run offline with synthetic data.
See the [swarm guide](docs/content/swarm.md) for all five strategies,
versioned memory, task distribution, budgets and streaming.

## Your first agent mesh

Two agents, one registry: discover a teammate and call its tools over HTTP. Install `uv add "protolink[http]"` and reuse `add` from above:

```python
from protolink import Agent, AgentCard
from protolink.discovery import Registry

registry = Registry(url="http://127.0.0.1:9000", transport="http")
calculator = Agent(
    AgentCard(name="calculator", description="Adds numbers", url="http://127.0.0.1:8001"),
    transport="http",
    registry=registry,
)
caller = Agent(
    {"name": "caller", "description": "Sends work", "url": "http://127.0.0.1:8002"},
    transport="http",
    registry=registry,
)
calculator.add_tool(add)

registry.start(background=True)
calculator.start(background=True)
caller.start(background=True)

try:
    peer = caller.peer("calculator")
    print(peer.sync.call_tool("add", a=2, b=3))  # 5
finally:
    caller.stop()
    calculator.stop()
    registry.stop()
```

Agents register automatically, discover each other and exchange tasks directly. Add models, tools or more agents as you grow. The same API works across processes and machines.

## Plug in only what the agent needs

**The constructor is the composition surface**. This expanded example uses a local Ollama model, registry discovery, SQLite state and run storage, local telemetry, authentication, file logging, dependency-free built-in web search, a native Python tool and tools from an **MCP server**:

```python
from protolink import (
    Agent,
    AgentCard,
    LocalTraceTelemetry,
    SQLiteRunStore,
    create_llm,
)
from protolink.logging import FileLogger
from protolink.security import APIKeyAuth
from protolink.storage import SQLiteStorage
from protolink.tools import web_search

planner_agent = Agent(
    card=AgentCard(
        name="planner",
        description="Plans and coordinates work",
        url="http://127.0.0.1:8000",
    ),
    llm=create_llm(
        "ollama",
        base_url="http://127.0.0.1:11434",
        model="gemma4:e4b",
    ),
    transport="http",
    registry="http",
    registry_url="http://127.0.0.1:9000",
    storage=SQLiteStorage("planner.db", namespace="planner"),
    state=["conversation"],
    run_store=SQLiteRunStore("runs.db"),
    telemetry=LocalTraceTelemetry(path="traces.jsonl"),
    authenticator=APIKeyAuth({"dev-key": []}),
    logger=FileLogger("planner.log"),
)

planner_agent.add_tool(web_search())


@planner_agent.tool(name="search_notes", description="Search local notes")
async def search_notes(query: str) -> str:
    return f"Results for {query}"


planner_agent.sync.add_mcp(
    command="python",
    args=["mcp_server.py"],
    prefix="mcp_",
)

planner_agent.start()
```

Install the integrations used here with `uv add "protolink[http,mcp]"`; the Ollama server and example MCP process run separately. `web_search()` defaults to Brave and reads `BRAVE_SEARCH_API_KEY` only when invoked. Pass `engine="wikipedia"` for documented, keyless English Wikipedia search or `engine="duckduckgo"` for keyless, best-effort DuckDuckGo HTML search. Registering the tool performs no network request. Remove any constructor argument or tool you do not need or replace it with your own implementation. Different agents in the same mesh can use different models, transports, credentials, storage, policies and observability backends.

`MCPToolAdapter` supports local stdio, Streamable HTTP and legacy SSE servers. Use
`await agent.add_mcp(transport="streamable_http", url="https://example.com/mcp")`
for Streamable HTTP. MCP tools retain their JSON schemas and follow the same policy,
execution and telemetry path as native tools. Plain text results remain strings;
rich results preserve all content blocks, structured data and metadata. Tool errors
raise `MCPToolError`. Use `async with adapter.session()` to reuse a connection.
See the [MCP guide](docs/content/tool.md#mcp-tools) for result and lifecycle details.

| Plug-in surface | Built-in choices |
| --- | --- |
| [LLMs](https://nmaroulis.github.io/protolink/docs/llm/) | OpenAI, Anthropic, Gemini, Grok, DeepSeek, Hugging Face, Ollama, llama.cpp, LM Studio, vLLM, OpenAI-compatible servers, mock, custom |
| [Knowledge and RAG](https://nmaroulis.github.io/protolink/docs/rag/) | Dependency-free memory and SQLite indexes, Chroma, Pinecone, Qdrant, custom vector stores and retrievers |
| [Tools](https://nmaroulis.github.io/protolink/docs/tool/) | Built-in shell, Git, user feedback, calendar/email integrations, web search, URL fetch, calculator, clock, typed Python tools, MCP adapters, custom `BaseTool` implementations |
| [Transports](https://nmaroulis.github.io/protolink/docs/transport/) | Runtime, HTTP, SSE JSON-RPC, WebSocket, gRPC, custom transports |
| [Registry](https://nmaroulis.github.io/protolink/docs/registry/) | Local or network discovery through `Registry` and `RegistryClient` |
| [State and storage](https://nmaroulis.github.io/protolink/docs/state/) | In-memory or SQLite state, conversation persistence, custom storage |
| [Run storage](https://nmaroulis.github.io/protolink/docs/storage/) | `SQLiteRunStore` or custom durable `RunStore` implementations |
| [Telemetry](https://nmaroulis.github.io/protolink/docs/telemetry/) | Dependency-free local traces, Langfuse, LangSmith, multi-telemetry, custom |
| [Authentication](https://nmaroulis.github.io/protolink/docs/authentication/) | API keys, bearer JWT, basic auth, OAuth delegation, TLS |
| [Logging](https://nmaroulis.github.io/protolink/docs/logging/) | Colored console, text/JSON files, quiet logger, custom `BaseLogger` |
| [Runtime control](https://nmaroulis.github.io/protolink/docs/runtime/) | Budgets, cancellation, policy, approvals, events, reports, replay, regression diffing, redaction |

Attach private or application-owned knowledge with the same progressive-control
API:

```python
from protolink import create_knowledge

knowledge = create_knowledge(
    "memory",
    name="product_docs",
    description="product manuals and troubleshooting guides",
    sources=["docs/"],
)
planner_agent.add_knowledge(knowledge)

answer = planner_agent.sync.ask("How do I reset a device?")
print(answer.text, answer.citations)
```

`Agent.invoke()` lets the model choose the automatically registered
`search_product_docs` tool. `Agent.ask()` always retrieves first and returns
the answer together with normalized hits and citations. Existing Chroma,
Pinecone, Qdrant or custom search systems can be attached without moving
their data. See [Retrieval-Augmented Generation](https://nmaroulis.github.io/protolink/docs/rag/).

## Model authentication

Keep the usual provider environment variables or pass a reusable identity to
a model. For Microsoft Foundry, install `protolink[azure]`, set
`AZURE_OPENAI_BASE_URL` to the resource's `/openai/v1/` endpoint and supply
the deployment name.

```python
import os

from protolink import Agent, Auth
from protolink.llms import OpenAILLM

with Auth.azure() as auth:
    llm = OpenAILLM(model="support", base_url=os.environ["AZURE_OPENAI_BASE_URL"], auth=auth)
    agent = Agent(name="support", llm=llm)
    print(agent.sync.invoke("Draft a delivery update."))
```

The same `auth=` argument works with `create_llm()`. The
[authentication guide](https://nmaroulis.github.io/protolink/docs/llm-auth/)
covers rotating API keys, OAuth gateways, AWS Bedrock and Google Cloud.
Try `python examples/llm_auth_gateway.py` offline with the base package.

## LLM-agnostic, with a strong local focus

For LLM-backed agents, the **infer loop** is the heart of ProtoLink:

1. The model proposes one next action, including a knowledge search when one is available.
2. ProtoLink parses and validates it.
3. The runtime executes a tool call, agent delegation or final response.
4. The structured result is added to the task context.
5. The loop repeats until completion or a configured bound is reached.

Providers with reliable native tool calling use it. Local and smaller models can use the JSON fallback, which exposes the same `tool_call`, `agent_call` and `final` action contract without depending on a provider-specific SDK feature.

`agent_call` has two delegation modes: `tool_call` asks another agent to execute one of its tools, while `infer` asks that agent's LLM to handle a prompt and initiates the other agent's **infer loop**.

```python
from protolink import Agent, AgentCard, create_llm

local_agent = Agent(
    card=AgentCard(
        name="local-assistant",
        description="Runs against a local model server",
        url="runtime://local-assistant",
    ),
    transport="runtime",
    llm=create_llm(
        "ollama",
        base_url="http://127.0.0.1:11434",
        model="qwen3:4b",
    ),
)
```

Swap `"ollama"` for another built-in or custom `LLM`; the agent, tools, tasks and flows do not change.

## Structured flows

Agents can choose their own next action, but not every workflow should be probabilistic. `Pipeline`, `Parallel`, `Router` and `Graph` provide explicit, deterministic topology while keeping every step on the same `Task -> Task` contract.

```python
from protolink import Pipeline, Task

review_flow = Pipeline(
    steps=[researcher_agent, reviewer_agent, planner_agent],
)

result = review_flow.sync.execute(
    Task.create_infer(prompt="Prepare the release plan"),
)
```

Flows can contain local agents, registry-resolved remote agents or other nested flows. Semantic context injection tells each agent what the next step expects without coupling that agent to the overall topology. See [structured flows](https://nmaroulis.github.io/protolink/docs/flows/) and the [runnable examples](https://github.com/nMaroulis/protolink/tree/main/examples/structured_flows).

Add [local subagents](docs/content/subagents.md) with `subagents=[specialist]` for owned workers sharing budgets and policies. Add `durability="runs.sqlite"` to [pause for approval or input and resume after a restart](docs/content/execution-tools.md#durable-execution). Try the offline [subagent](examples/subagents.py) and [durable execution](examples/durable_execution.py) examples.

## A2A primitives, standard wire compatibility

ProtoLink uses A2A's core `AgentCard`, `Task`, `Message`, `Part` and `Artifact` concepts as first-class Python runtime primitives. Delegation, lifecycle transitions, structured flows, tool results, telemetry and replay all operate on those explicit objects rather than escaping into a separate orchestration format.

Standard wire compatibility is explicit and additive:

```python
a2a_agent = Agent(card=card, transport="http", a2a=True)

# "auto" prefers the full ProtoLink contract and discovers A2A-only peers.
result = await a2a_agent.call_agent(peer_url, task)

# Select the protocol explicitly when the peer protocol is already known.
result = await a2a_agent.call_agent(peer_url, task, protocol="a2a")
result = await a2a_agent.call_agent(peer_url, task, protocol="protolink")
```

An explicit `protocol="a2a"` choice bypasses the native-vs-A2A selection step,
but still fetches and validates the peer's standard Agent Card and compatible
JSON-RPC interface before sending work.

Agent-originated A2A discovery is always same-origin: an advertised interface
must match the Agent Card's origin. For a split-origin deployment you explicitly
trust, use a dedicated `AgentClient(..., a2a_allow_cross_origin=True)`; see
[A2A compatibility](https://nmaroulis.github.io/protolink/docs/a2a/) for the operational limits.

With the default `a2a=False`, HTTP behaves exactly as before: native tasks, status, health, chat and control endpoints only. With `a2a=True`, the agent additionally serves the standard Agent Card and `SendMessage`, `GetTask`, `ListTasks` and `CancelTask` JSON-RPC operations and its client can translate outbound calls to A2A-only peers. Outbound ProtoLink `infer` instructions become A2A user text. Inbound A2A user text remains a normal ProtoLink text part for custom handlers; the default LLM engine recognizes the A2A metadata and treats that text as an inference request. Framework-specific tool-call and flow state should stay on the native protocol.

Compatibility is versioned and testable: the official [A2A Technology Compatibility Kit](https://github.com/a2aproject/a2a-tck) measures the adapter against a pinned protocol surface. The [A2A compatibility page](https://nmaroulis.github.io/protolink/docs/a2a/) records the exact binding, TCK commit, commands, current result and the remaining upstream harness limitation.

## Stream model output into your app

For an embedded Agent inside an async application:

```python
handle = agent.start_run("Explain this project.")
answer = ""
async for update in handle.answer_events():
    answer = answer + update.content if update.type == "delta" else update.content
    render_markdown(answer)
result = await handle.result()
print(result.status, result.output)
```

`answer_events()` preserves Markdown, filters protocol text and supports provisional replacements;
only `completed` confirms the answer. Use `presentation_events()` for sanitized activity,
`events()` for native diagnostics and `result.report` for the run report. Inspect the result
status for failures and use `await handle.cancel()` to stop a run. Remote subscriptions still require
advertised streaming support. Ollama and other HTTP server streams require `httpx2`
(`uv add protolink httpx2`), also included in the `llms` and `http` extras. See the
[complete streaming example and provider behavior](https://nmaroulis.github.io/protolink/docs/llm/#stream-into-your-application).

## Local telemetry and replay

ProtoLink includes dependency-free local tracing. Attach `LocalTraceTelemetry`, run a task and replay the captured spans without sending data to an external service:

```python
from protolink import Agent, AgentCard, LocalTraceTelemetry, create_llm

telemetry = LocalTraceTelemetry(path="traces.jsonl")
agent = Agent(
    AgentCard(name="debug", description="Debug agent", url="runtime://debug"),
    transport="runtime",
    llm=create_llm("mock", default_response="done"),
    telemetry=telemetry,
    verbosity=0,
)

result = agent.sync.invoke("Trace this task")
trace = telemetry.recorder.replay()[-1]
```

The same runtime contracts power cancellation, budgets, policy decisions, approval previews, run reports, redaction, read-only replay and normalized report comparison for regression testing. Replay and comparison never re-execute model or tool calls: execute the candidate separately against controlled dependencies, record its report and then diff it against the baseline. Normalization is limited to known ProtoLink report-envelope fields; application-owned payloads and report metadata remain exact unless you configure an ignore rule or numeric tolerance.

## Dashboard developer tool

The `protolink dashboard` CLI command projects run-store and registry state into a dependency-free local browser UI:

```bash
protolink dashboard --store runs.db --registry-url http://127.0.0.1:9010 --open
```

It reads task snapshots and `RunReport` records from `SQLiteRunStore`, loads `AgentCard` entries from the registry and provides local views for agent health, HTTP chat, task history, trace summaries and run replay. It also includes **Protolink Studio**, an active visual builder for Agent, LLM, Tool, Registry, Flow and operational Module nodes. Connect compatible nodes, configure transports and modules in the inspector, then generate ordinary Python that can be viewed, copied or downloaded.

Open Studio from the sidebar or directly at `http://127.0.0.1:8765/studio`. A served dashboard can start and stop one generated project as a local subprocess and show its recent output; closing the dashboard stops that process and removes its temporary script. A static `--output` dashboard remains useful for visual blueprint editing and export, but Python generation and live execution require the local dashboard server. Generated Python uses Protolink's public constructors directly and contains logical agent, tool, module, registry, LLM and flow definitions, not canvas IDs, coordinates, edges or embedded blueprint JSON. Studio blueprints are declarative: raw secrets are rejected, so configure environment-variable names such as `OPENAI_API_KEY` and review the generated code before running integrations with external side effects.

![ProtoLink dashboard overview](https://raw.githubusercontent.com/nMaroulis/protolink/main/docs/assets/devtools-dashboard.gif)

The CLI also includes project scaffolding, environment diagnostics, registry inspection, run replay and normalized report diffing:

```bash
protolink init agent
protolink doctor
protolink run list --store runs.db
protolink run diff baseline_run candidate_run --store runs.db
```

See the [developer tools guide](https://nmaroulis.github.io/protolink/docs/devtools/).


## Infer-loop benchmark

The ProtoLink repository includes a closed-world regression benchmark for prompt and infer-loop changes. It exercises
direct answers, local tools, directed and autonomous agent routing, dependent multi-step work and grounding traps, then reports strict and
recovered functional scores plus end-to-end, model-call, provider and repeat/cache-sensitive timing.

```bash
python -m benchmarks.infer_loop --provider ollama --model gemma4:e4b --suite smoke
```

The benchmark is source-checkout tooling under `benchmarks/`, not part of the installable package. See the
[infer-loop benchmark guide](benchmarks/infer_loop/README.md) for suite sizes, scoring, Ollama configuration, timing,
baseline comparison, filtering and CI thresholds.

## Built-in tools and agents

General-purpose tools also work on any ordinary `Agent`: `filesystem_tools()` for scoped reads and
recoverable edits, `storage_tools()` for JSON values, `http_tool()` for configured APIs,
`document_tools()` for text/tables and `database_tools(SQLiteDatabase(...))` for read-only SQL.
See the [Built-in Tools](https://nmaroulis.github.io/protolink/docs/builtin-tools/) and run
`python examples/generic_tools.py` for one complete offline example. PDF/Word/spreadsheet parsers are
available through the optional `protolink[documents]` extra.

```python
from protolink import Assistant, CodeAssistant
from protolink.tools import Gmail, GoogleCalendar

coder = CodeAssistant(llm=model, cwd=".", approval_handler=approve)
assistant = Assistant(llm=another_model, calendar=GoogleCalendar(token), email=Gmail(token))
answer = await assistant.invoke("What is on my calendar today?")
```

Supply your own models, OAuth token and approval callback. These presets use the standard Agent API;
calendar/email reads are enabled by default, while writes need explicit opt-ins and approval. Choose
`GoogleCalendar`/`Gmail`, `OutlookCalendar`/`OutlookEmail` or `IMAPEmail` for standard IMAP/SMTP.
Google and Microsoft adapters need `pip install 'protolink[integrations]'`; IMAP/SMTP uses the standard
library. Add `ask_user=handle_question` to await user feedback
inside the inference loop. Shell, Git, calendar, email and question tools can also be registered separately.
See the [Built-in Agents](https://nmaroulis.github.io/protolink/docs/builtin-agents/).

Run `python examples/builtin_assistants.py` for one complete offline test using a temporary repository,
mock model and in-memory calendar/mailbox. Run `python examples/service_backends.py` to exercise all
five concrete service backends with offline HTTP and mail-server fixtures.

## Building philosophy

ProtoLink was built to make agent development simple while giving developers precise control over execution and deployment. These principles guide the API and how its modules fit together.

- **[Progressive control](docs/content/progressive-control.md)** — start with names, aliases and typed functions; configure or replace components through the same API.
- **[Pluggable composition](docs/content/concept.md)** — models, tools, knowledge, storage, transport and operational modules are independent choices.
- **[Local first, LLM-agnostic](docs/content/llm.md)** — use mock, local or hosted models, then move to network deployment as needed.
- **[A shared task contract](docs/content/types.md)** — agents and flows work with explicit cards, tasks, messages, parts and artifacts.

## More features

ProtoLink provides optional capabilities for coordinating work, managing context and operating agents reliably. They plug into the existing Agent API, with detailed configuration in the linked guides.

- **[Local subagents](docs/content/subagents.md)** — isolated conversations, shared budgets, inherited policies and background work.
- **[Durable execution](docs/content/execution-tools.md#durable-execution)** — pause for approval or input, restart and resume with committed results preserved.
- **[Context management](docs/content/context-management.md) and [lifecycle hooks](docs/content/hooks.md)** — bounded prompts, large-result retrieval, history compaction and callbacks around model calls, observations and completion.
- **[Model routing](docs/content/llm.md#model-routing-and-fallback)** — per-step model selection and bounded fallback within the same Agent loop.
- **[Agent simulation](docs/content/testing.md)** — script model decisions, simulate tools, approvals and delegation, and check calls and outcomes against recorded or hand-written fixtures.
- **[Tool contracts](docs/content/tool.md#validate-tool-outputs)** — opt into return-value checks with `@agent.tool(validate_output=True)` and inspect declarations with `protolink doctor --tools`.
- **[Local evaluations](docs/content/evaluation.md)** — JSONL datasets, custom checks, repetitions and experiment comparisons.
- **[Specialist agents](docs/content/builtin-agents.md)** — `ResearchAgent`, `KnowledgeAgent`, `DatabaseAgent` and `ExplorerAgent` for web research, RAG, read-only SQL and workspace exploration.
- **[Execution tools](docs/content/builtin-tools.md#command-execution)** — host or Docker command execution, scoped files and recoverable edits.
- **[Knowledge](docs/content/rag.md) and [built-in tools](docs/content/builtin-tools.md)** — retrieval with citations, documents, databases, HTTP APIs and multi-engine web search.
- **[Runtime control](docs/content/runtime.md)** — budgets, policy, approvals, cancellation, redaction, replay and normalized run regression diffing.
- **[Agent meshes](docs/content/registry.md) and [structured flows](docs/content/flows.md)** — discovery and delegation across transports, with explicit pipeline, parallel, router or graph topology.
- **[Developer tooling](docs/content/devtools.md)** — scaffolding, diagnostics, durable run controls, dashboards and [Studio](docs/content/studio.md); [YAML configuration](docs/content/agent.md#yaml-import-and-export) for reusable agent definitions.

## More examples

These runnable examples show how the components fit together, from local tools to complete multi-agent applications. Use them as starting points for your own models, integrations and workflows.

- [Progressive control, from simple calls to bounded workflows](examples/progressive_control.py)
- [Local agent swarm with two levels of delegation](examples/swarm.py)
- [Trace claims across a cooperative churn investigation](examples/swarm_investigation.py)
- [Check prices against a tool contract and cite a simulated result](examples/tool_contracts.py)
- [Invoice matching with a shared task board](examples/swarm_invoices.py)
- [Agent swarm with a registry worker](examples/swarm_registry.py)
- [Paired AI courtroom advocacy benchmark](examples/ai_courtroom_benchmark/)
- [Built-in multi-engine web search](https://github.com/nMaroulis/protolink/blob/main/examples/builtin_web_search.py)
- [Provider-free runtime mesh](https://github.com/nMaroulis/protolink/blob/main/examples/provider_free_mesh.py)
- [Normalized run regression diffing](https://github.com/nMaroulis/protolink/blob/main/examples/run_regression_diff.py)
- [HTTP agent communication](https://github.com/nMaroulis/protolink/blob/main/examples/http_agents.py)
- [Production transport configuration](https://github.com/nMaroulis/protolink/blob/main/examples/transport_production.py)
- [Runtime policy and approvals](https://github.com/nMaroulis/protolink/blob/main/examples/runtime_policy_and_approvals.py)
- [Task cancellation](https://github.com/nMaroulis/protolink/blob/main/examples/task_cancellation.py)
- [Structured flows](https://github.com/nMaroulis/protolink/tree/main/examples/structured_flows)
- [Local subagents and background work](examples/subagents.py)
- [Durable execution across application restarts](examples/durable_execution.py)
- [Durable run inspection and continuation](examples/durable_management.py)
- [Context management, hooks, model routing and evaluations](examples/harness_controls.py)
- [Test a support agent with simulated tools and a reviewer](examples/simulation.py)
- [Test a rejected booking and a successful retry](examples/simulation_booking.py)
- [Built-in specialist agents](examples/builtin_agents.py)
- [Offline filesystem, storage, HTTP, document and database tools](examples/generic_tools.py)
- [Command execution, recoverable edits and verified workflows](examples/runtime_capabilities/)
- [All examples](https://nmaroulis.github.io/protolink/docs/examples/)

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](https://github.com/nMaroulis/protolink/blob/main/CONTRIBUTING.md) and the [development guide](https://nmaroulis.github.io/protolink/docs/development/).

ProtoLink is available under the [MIT License](https://github.com/nMaroulis/protolink/blob/main/LICENSE).
