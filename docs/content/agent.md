import ApiSurface from '@site/src/components/ApiSurface';
import ApiReference, {
  ApiCallout,
  ApiField,
  ApiFields,
  ApiSection,
} from '@site/src/components/ApiReference';
import agentChatCard from '@site/assets/agent_chat_card.png';
import agentStatusCard from '@site/assets/agent_status_card.png';
import registryStatusCard from '@site/assets/registry_status_card.png';

# Agents

Agents are the core building blocks in Protolink.

An **Agent** is ProtoLink's A2A-first runtime entity. It owns an `AgentCard`, receives and returns `Task` objects composed of `Message`, `Part` and `Artifact` primitives and can act as both **client and server**.
It is the **core building block** of Protolink, responsible for managing identity, capabilities and interactions between agents. The Agent integrates key components such as **tools**, **LLMs**, **knowledge and RAG**, **transport**, **state**, **storage**, **telemetry** and **logging**.

```python
from protolink import Agent

agent = Agent(name="helper", llm="mock")
print(agent.sync.invoke("Hello"))
```

`llm="mock"` selects the deterministic offline adapter. Use `await agent.invoke(...)` inside an async application; compose tools through `tools=` and network communication through `transport=`.

## Concepts

Agents **communicate through Tasks**, the fundamental unit of work:

- **Receive tasks** via ``handle_task()``
- **Send tasks** via ``call_agent()``

Agents also register themselves and discover others via the registry. For inference requests ("infer"), ProtoLink automatically manages the full LLM interaction cycle until the task is resolved.

Each component is **pluggable** to the agent and can be replaced with your own implementation.

High‑level ideas:

- **A2A primitives**: cards describe agents, tasks carry work and messages, parts and artifacts carry instructions and results.
- **Unified model**: a single `Agent` instance can send and receive messages.
- **AgentCard**: a small model describing the agent (name, description, metadata).
- **Modules**:
  - **LLMs** (e.g. `OpenAILLM`, `AnthropicLLM`, `LlamaCPPLocalLLM`, `LlamaCPPServerLLM`, `OllamaLLM`).
  - **Tools** (native Python functions or MCP‑backed tools).
  - **Storage** (e.g. `InMemoryStorage`, `SQLiteStorage`).
  - **Telemetry** (e.g. `LocalTraceTelemetry`, `LangfuseTelemetry`, `LangSmithTelemetry`).
  - **Logger** (e.g. `ConsoleLogger`, `FileLogger`, `QuietLogger`).
- **Transport abstraction**: agents communicate over transports such as HTTP, SSE JSON-RPC, WebSocket, gRPC or the in-process runtime transport.

<div className="centered-media">
  <img src="https://raw.githubusercontent.com/nMaroulis/protolink/main/docs/assets/agent_architecture.png" alt="Agent Architecture" width="100%" />
</div>

## Creating an Agent

A name is enough for an embedded agent. Add a model and typed functions when you
need inference and tools:

```python
from protolink import Agent


def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


agent = Agent(name="helper", llm="mock", tools=[add])
print(agent.sync.call_tool("add", a=2, b=3))  # 5
```

This generates a card with description `"Agent helper"` and URL `runtime://helper`,
without creating a transport. Set `description=` or `url=` to customize the
identity. The `llm` argument also accepts `"provider:model"` (for example,
`"ollama:qwen3:4b"`) or a configured LLM object. See [LLMs](llm.md) for provider
extras and credentials.

For networking, supply the endpoint explicitly:

```python
agent = Agent(name="helper", transport="http", url="http://127.0.0.1:8000")
```

Network aliases require a compatible URL scheme and an explicit bind port.
`Agent(name="helper", transport="http")` raises `ValueError` before initializing
an LLM. Passing a configured transport instead lets its URL provide the default;
an explicit `url=` can advertise a different public address. Secure binds need a
configured transport with a TLS certificate and key. Construction does not start
the server. Use `transport="runtime"` for in-process peers with unique names.

For full identity metadata, pass an `AgentCard` or dictionary instead of
`name=`, `description=` and `url=`:

```python
from protolink.agents import Agent
from protolink.models import AgentCard
from protolink.transport import HTTPTransport
from protolink.llms.api import OpenAILLM

# Agent card can be an AgentCard object or a dict for simplicity, both are handled the same way.
# Option 1: Using AgentCard object
agent_card = AgentCard(
    name="example_agent",
    description="A dummy agent",
    url="http://localhost:8000",
)

# Option 2: Using dictionary (simpler)
card_dict = {"name": "example_agent", "description": "A dummy agent", "url": "http://localhost:8000"}

transport = HTTPTransport(url="http://localhost:8000")
llm = OpenAILLM(model="gpt-4o-mini")

# Both approaches work
agent = Agent(card=agent_card, transport=transport, llm=llm)
# OR
agent = Agent(card=card_dict, transport=transport, llm=llm)
```

You can then attach tools and start the agent.

For automatic tool-protocol selection, pass a configured LLM rather than a bare model alias:

```python
from protolink import Agent, create_llm

agent = Agent(
    name="helper",
    llm=create_llm("ollama:qwen3:4b", base_url="http://localhost:11434", tool_calling="auto"),
)
```

ProtoLink uses advertised native-tool support where available and otherwise chooses its portable JSON action protocol.
Explicit `tool_calling="native"` or `"json"` provides control. Both paths validate actions, preserve completed tool
observations during correction and enforce the current run's budgets. See [action acquisition](llm.md#selecting-native-tools-or-json-actions)
for capability caching, provider behavior and [malformed-response recovery](llm.md#malformed-action-wrappers-and-native-answer-text).

Tools can raise `ToolRejectedError` for requests rejected before making changes. The same model receives correction
feedback within `max_tool_corrections` (two corrective turns by default), using the current run's budgets and history.
See [recoverable tool validation](tool.md#reject-a-request-the-model-can-correct) for the no-change guarantee, error
codes, valid-ID feedback and outcome reporting. Ordinary tool exceptions remain execution failures.

## Convenience methods

Start with `invoke` or `ask`, then add `budget=RunBudget(...)` or `context=RunContext(...)`.

- `start_run(prompt_or_task)` returns a `RunHandle` for chunks, events, reports and cancellation.
- `add_tools(iterable)` registers collections; `await add_mcp(...)` discovers selected MCP tools.
- `peer(target)` binds a remote agent and `invoke_typed(prompt, ResponseModel)` validates structured answers.

See [Progressive control](progressive-control.md) for signatures, examples, precedence and failure behavior.

For optional `Assistant`, `CodeAssistant` and `EchoAgent` classes, see [Built-in Agents](builtin-agents.md).
For reusable capabilities to register on any Agent, see [Built-in Tools](builtin-tools.md).

## Local specialists and durable execution

Configure `subagents=[specialist]` for owned local children and `durability="runs.sqlite"` for restartable default-loop execution. Both are optional. See [local subagents](subagents.md) for limits and background work and [durable execution](execution-tools.md#durable-execution) for approvals, input, `resume()` and uncertain outcomes.

`subagent_limits=SubagentLimits(...)` supplies deeper control. `execution_version="1"` identifies your application tool contract; increment it when executable behavior changes. `durability` also accepts a `SQLiteDurableStore` or a custom `DurableStore`.

Use `yield_after_steps=N` to checkpoint unfinished inference after each bounded
slice. `RunHandoff.from_task(task)` exposes the progress; explicitly resume the
owning root run with `resume_task(root_run_id)`. Children can inherit their
parent's durable store. `add_worker_tool()` exposes a child with a small typed
schema while preserving native delegation controls. See the complete
[worker execution guide](worker-execution.md).

### Model context and run controls

For model-input preparation, enable [`context_policy="auto"`](context-management.md) or configure a `ContextPolicy`. [`hooks=[AgentHooks(...)]`](hooks.md) adds before-model, after-tool and before-completion callbacks to the default loop. [`RoutedLLM`](llm.md#model-routing-and-fallback) selects and falls back between model adapters without replaying tools. Use [`evaluate()`](evaluation.md) to compare the resulting behavior on reference cases and [`RunManager`](execution-tools.md#manage-stopped-runs) to operate durable executions through your application configuration.

## Agent-to-Agent Communication

Agents communicate over a chosen transport.

`Agent(..., transport="http", a2a=True)` adds [A2A 1.0](https://a2a-protocol.org/latest/specification/) inbound and outbound translation without changing `handle_task(Task)` or removing the native ProtoLink endpoints. The default `a2a=False` preserves the previous native-only behavior.

Common patterns:

- **RuntimeTransport**: agents operate dedicated native local transports connected via a globally shared memory registry. This mirrors distributed HTTP environments perfectly, enabling zero network overhead testing workflows while retaining accurate boundaries.
- **HTTPTransport / SSEJSONRPCTransport**: agents expose normal HTTP endpoints so other agents, CLIs, dashboards, browser pages or external clients can send requests. SSE adds streamed task events over `text/event-stream`.
- **WebSocketTransport**: agents expose the same endpoint specs over JSON frames on a WebSocket connection. Use this for streamed task events and long-lived clients rather than direct browser page URLs.

### Agent Transport Layers

| Layer          | Responsibility                                 |
| -------------- | ---------------------------------------------- |
| Agent          | Domain logic (what to do with a Task)          |
| AgentServer    | Wiring & lifecycle (server orchestration)      |
| Transport      | Protocol abstraction (HTTP, SSE, WS, runtime)  |
| Backend        | Framework-specific routing (Starlette/FastAPI) |

e.g.

`Agent.handle_task() -> AgentServer -> Transport.setup_routes() -> Backend creates route`


---

## Agent API Reference

This section provides a detailed API reference for the `Agent` base class in `protolink.agents.base`. It is the core component for creating pluggable, A2A-based agents while combining client, server, execution and runtime modules in one facade. HTTP agents can opt into the dedicated A2A 1.0 adapters described in [A2A compatibility](a2a.md).

:::info[Unified Agent Model]

Protolink's `Agent` combines client and server functionality in a single class. You can send tasks and messages to peers while also serving incoming requests; protocol-specific translation remains at the server boundary.

:::

<ApiSurface
  eyebrow="Core runtime module"
  title="Agent"
  path="protolink.agents.Agent"
  description="The public facade for identity, lifecycle, transport wiring, task execution, tools, knowledge retrieval, LLM inference, state, policy, telemetry and registry discovery."
  pills={[
    "Unified client and server",
    "Async and sync facades",
    "Task, message and stream APIs",
    "Automatic knowledge tools",
    "Policy and approval checkpoints",
    "Pluggable modules",
  ]}
  cards={[
    {
      title: "Construct",
      text: "Bind card metadata to transport, registry, LLM, state, storage, telemetry, logging and policy dependencies.",
      code: "Agent(card, transport, llm)",
    },
    {
      title: "Run",
      text: "Start, stop, register, heartbeat and expose the server endpoints owned by the agent runtime.",
      code: "start() / stop()",
    },
    {
      title: "Execute",
      text: "Handle incoming tasks, retrieve knowledge, invoke tools, run inference loops, stream events and emit durable run snapshots.",
      code: "handle_task()",
    },
    {
      title: "Coordinate",
      text: "Call other agents, discover peers, inspect state, cancel work and compact conversation history.",
      code: "call_agent()",
    },
  ]}
/>

## Constructor

### Agent

<ApiReference
  kind="class"
  path="protolink.agents.Agent"
  signature={`Agent(
    card: AgentCard | dict[str, Any] | None = None,
    transport: TransportType | Transport | None = None,
    registry: TransportType | Registry | RegistryClient | None = None,
    registry_url: str | None = None,
    llm: LLM | str | None = None,
    system_prompt: str | None = None,
    storage: Storage | None = None,
    state: list[StateMode] | State | None = None,
    telemetry: Telemetry | None = None,
    skills: Literal["auto", "fixed"] = "auto",
    logger: BaseLogger | None = None,
    discovery_ttl: int = 0,
    *,
    name: str | None = None,
    description: str | None = None,
    url: str | None = None,
    tools: Iterable[BaseTool | Callable[..., Any]] | None = None,
    sync_execution: Literal["inline", "thread"] = "inline",
    max_sync_workers: int = 4,
    expose_tool_results: bool = False,
    override_system_prompt: bool = False,
    verbosity: Literal[0, 1, 2] = 1,
    expose_chat: bool = True,
    a2a: bool = False,
    authenticator: Authenticator | None = None,
    credentials: str | None = None,
    policy: Policy | None = None,
    approval_handler: ApprovalHandlerLike | None = None,
    run_store: Any | None = None,
    registry_heartbeat_interval: float | None = None,
    knowledge: Knowledge | Retriever | Sequence[Knowledge | Retriever] | None = None,
    retrieval: Literal["auto", "always", "required"] = "auto",
    subagents: Iterable[Agent] | None = None,
    subagent_limits: SubagentLimits | None = None,
    durability: DurableStore | str | Path | None = None,
    yield_after_steps: int | None = None,
    execution_version: str = "1",
    context_policy: ContextPolicy | Literal["auto"] | None = None,
    hooks: Iterable[AgentHooks | Callable[[ModelRequest], Any]] | None = None,
    llm_factory: Callable[[], LLM | str | Awaitable[LLM | str]] | None = None,
)`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/base.py"
>

Create the stable Agent facade and wire its identity, execution engine, communication clients, server routes, state, tools, policy and observability dependencies. Construction does not start a server or register the card; call <code>start()</code> or <code>register()</code> explicitly when those side effects are wanted.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="Agent constructor parameters">
    <ApiField name="card" type="AgentCard | dict[str, Any] | None" defaultValue="None">
      Explicit identity and capability metadata. Dictionaries are normalized with <code>AgentCard.from_dict()</code>. Provide either a card or the identity shorthand below. Existing card-based transport behavior is preserved.
    </ApiField>
    <ApiField name="name" type="str | None" defaultValue="None">
      Required non-empty name when <code>card</code> is omitted. Generates a card; cannot be combined with an explicit card.
    </ApiField>
    <ApiField name="description" type="str | None" defaultValue="None">
      Description for a generated card, defaulting to <code>"Agent &lt;name&gt;"</code>. Cannot be combined with an explicit card.
    </ApiField>
    <ApiField name="url" type="str | None" defaultValue="None">
      Advertised URL for a generated card. Without a transport or with the runtime alias, defaults to <code>runtime://&lt;URL-encoded name&gt;</code>. Network aliases require a URL with a matching scheme, explicit port and no path prefix. A configured transport supplies its own URL when omitted and permits a separate public address when supplied. Cannot be combined with an explicit card.
    </ApiField>
    <ApiField name="tools" type="Iterable[BaseTool | Callable[..., Any]] | None" defaultValue="None">
      Initial functions or tool instances registered through <code>add_tools()</code>, preserving schemas, policy metadata and skill registration. Registration does not execute the tools.
    </ApiField>
    <ApiField name="sync_execution" type={'Literal["inline", "thread"]'} defaultValue={'"inline"'}>
      Default execution mode for synchronous native tools. Use <code>"thread"</code> for blocking functions;
      per-tool settings override it and async tools are awaited directly. Cancellation cannot terminate running threads.
    </ApiField>
    <ApiField name="max_sync_workers" type="int" defaultValue="4">
      Positive bound on this agent's synchronous tool/provider calls. Canceled running calls retain capacity until they finish.
    </ApiField>
    <ApiField name="expose_tool_results" type="bool" defaultValue="False">
      Include ordinary inference tools' actual return values in public events and receipts. Knowledge passage
      sanitization remains enabled. Inspect terminal actions through <code>RunResult.tool_evidence</code>.
    </ApiField>
    <ApiField name="transport" type="TransportType | Transport | None" defaultValue="None">
      Inbound and outbound communication layer. A registered alias such as <code>"http"</code>, <code>"runtime"</code>, <code>"websocket"</code> or <code>"grpc"</code> creates a transport with defaults derived from <code>card.url</code>. A concrete instance preserves its TLS, retry, limits, keepalive, metrics and ownership configuration. <code>None</code> creates a local facade with no client or server.
    </ApiField>
    <ApiField name="registry" type="TransportType | Registry | RegistryClient | None" defaultValue="None">
      Optional discovery connection. A <code>Registry</code> contributes its client, a <code>RegistryClient</code> is used directly and a transport alias creates a default client at <code>registry_url</code>. Without one, discovery returns an empty list and registration methods are no-ops.
    </ApiField>
    <ApiField name="registry_url" type="str | None" defaultValue="None">
      Registry address used only when <code>registry</code> is a transport alias. Put advanced TLS and capacity settings on a configured registry transport and pass its <code>RegistryClient</code> instead.
    </ApiField>
    <ApiField name="llm" type="LLM | str | None" defaultValue="None">
      Optional language model used for explicit <code>infer</code> parts. Strings use <code>create_llm()</code> and accept provider aliases or <code>provider:model</code>. Pass an object for custom parameters, credentials or server URLs. Assignment calls <code>llm.validate_connection()</code> and uses its result to update <code>card.capabilities.has_llm</code>. Depending on the adapter, validation may contact a provider or local server during Agent construction.
      The request contract is separate: <code>supports_inference</code> is derived from the configured model, so a
      temporary connection failure does not advertise an otherwise valid inference request as unsupported.
    </ApiField>
    <ApiField name="llm_factory" type="Callable | None" defaultValue="None">
      Zero-argument sync or async factory returning an LLM or model specification. Use instead of <code>llm</code>
      for lazy per-request selection through <code>current_request_context()</code>. It runs once per inference-bearing
      task without changing shared configuration or validating a provider at application startup. See
      the <a href="../application-runtime/">application runtime guide</a> for frozen team settings and private dependencies.
    </ApiField>
    <ApiField name="system_prompt" type="str | None" defaultValue="None">
      Agent-specific role and behavior instructions appended to ProtoLink's runtime prompt. Tool, delegation, flow and action instructions are compiled separately. Set <code>override_system_prompt=True</code> only when the supplied text should replace that built-in blueprint.
    </ApiField>
    <ApiField name="storage" type="Storage | None" defaultValue="None">
      Persistence backend shared by the Agent and its <code>State</code> object. <code>None</code> creates an <code>InMemoryStorage</code> namespace based on <code>card.name</code>.
    </ApiField>
    <ApiField name="state" type="list[StateMode] | State | None" defaultValue="None">
      Persistent-state configuration. A list enables selected stores such as <code>"conversation"</code>, <code>"tools"</code>, <code>"task"</code> and <code>"flow"</code>; a <code>State</code> instance is adopted directly. <code>None</code> is intentionally stateless even though an in-memory storage object still exists.
    </ApiField>
    <ApiField name="telemetry" type="Telemetry | None" defaultValue="None">
      Observer receiving task, tool, LLM and inference events. The setter binds the telemetry object back to this Agent.
    </ApiField>
    <ApiField name="skills" type={'Literal["auto", "fixed"]'} defaultValue={'"auto"'}>
      <code>"auto"</code> advertises skills inferred from registered tools while retaining card-defined skills. <code>"fixed"</code> leaves the card's declared skill list under application control.
    </ApiField>
    <ApiField name="logger" type="BaseLogger | None" defaultValue="None">
      Logging implementation. When omitted, ProtoLink creates a namespaced <code>ConsoleLogger</code> whose level follows <code>verbosity</code>.
    </ApiField>
    <ApiField name="discovery_ttl" type="int" defaultValue="0">
      Seconds to cache registry discovery results per filter. Zero disables caching, so every discovery request reaches the registry.
    </ApiField>
    <ApiField name="override_system_prompt" type="bool" defaultValue="False">
      Replace the generated runtime prompt with <code>system_prompt</code> instead of treating it as complementary instructions. This can remove built-in action guidance, so use it only when the replacement prompt defines the complete contract.
    </ApiField>
    <ApiField name="verbosity" type="Literal[0, 1, 2]" defaultValue="1">
      Default Agent log level: <code>0</code> suppresses ordinary Agent logs, <code>1</code> emits informational lifecycle messages and <code>2</code> enables debug detail. A supplied <code>logger</code> owns its own level.
    </ApiField>
    <ApiField name="expose_chat" type="bool" defaultValue="True">
      Allow the built-in chat handler and browser page when an LLM and HTTP-compatible server are available. It does not create an LLM or transport.
    </ApiField>
    <ApiField name="a2a" type="bool" defaultValue="False">
      Enable the A2A 1.0 translation boundary. The current setter requires the exact HTTP transport; native ProtoLink endpoints remain available. Agent-originated A2A calls enforce same-origin advertised interfaces.
    </ApiField>
    <ApiField name="authenticator" type="Authenticator | None" defaultValue="None">
      Verifier for incoming transport requests. Authentication is enforced at the server boundary before task execution.
    </ApiField>
    <ApiField name="credentials" type="str | None" defaultValue="None">
      Credential value attached by the outbound client. Treat serialized configurations containing it as sensitive.
    </ApiField>
    <ApiField name="policy" type="Policy | None" defaultValue="None">
      Runtime policy evaluated before tools, state mutation, history compaction and other concrete actions. <code>None</code> installs an allow-by-default <code>CapabilityPolicy</code>, while tool- or run-level capability restrictions can still narrow access.
    </ApiField>
    <ApiField name="approval_handler" type="ApprovalHandlerLike | None" defaultValue="None">
      Synchronous or asynchronous application callback used to resolve typed approval checkpoints requested by policy.
    </ApiField>
    <ApiField name="run_store" type="Any | None" defaultValue="None">
      Optional object implementing the run-store protocol. The engine writes terminal and streamed task snapshots to it; the store is observational and does not replace the process-local active-task registry.
    </ApiField>
    <ApiField name="subagents" type="Iterable[Agent] | None" defaultValue="None">
      Owned local child roster with isolated conversation state, inherited policies and shared root budgets. See <a href="./subagents">Local subagents</a>.
    </ApiField>
    <ApiField name="subagent_limits" type="SubagentLimits | None" defaultValue="None">
      Configure maximum child depth, total launches, concurrency and optional background execution.
    </ApiField>
    <ApiField name="durability" type="DurableStore | str | Path | None" defaultValue="None">
      Private execution checkpoints for the default loop. A path creates a SQLite store; reconnect the same application to resume approvals, questions and committed-action boundaries.
    </ApiField>
    <ApiField name="execution_version" type="str" defaultValue='"1"'>
      Application execution-contract identifier. Increment when tool, hook, selector or other executable behavior changes.
    </ApiField>
    <ApiField name="yield_after_steps" type="int | None" defaultValue="None">
      Positive model-step count per cooperative slice. Requires this agent's durability or an owning durable parent. A settled slice returns an input-required Task with RunHandoff progress. Explicit resume grants another slice without resetting budgets or correction counters. Omission retains the existing inference limit; with this option, an explicit RunBudget.max_steps can set a larger finite total limit.
    </ApiField>
    <ApiField name="context_policy" type='ContextPolicy | Literal["auto"] | None' defaultValue="None">
      Opt into deterministic per-request context preparation and scoped retrieval of oversized observations. Configure explicit bounds with ContextPolicy.
    </ApiField>
    <ApiField name="hooks" type="Iterable[AgentHooks | Callable] | None" defaultValue="None">
      Ordered synchronous/asynchronous lifecycle callbacks. Bare functions run before model steps; AgentHooks names before-model, after-tool and before-completion stages.
    </ApiField>
    <ApiField name="registry_heartbeat_interval" type="float | None" defaultValue="None">
      Seconds between heartbeats after successful registration. <code>None</code> disables the loop. Values below <code>0.1</code> are clamped to 0.1 seconds.
    </ApiField>
    <ApiField name="knowledge" type="Knowledge | Retriever | Sequence[Knowledge | Retriever] | None" defaultValue="None">
      One knowledge source, a structural retriever or a sequence of sources.
      Each source becomes a typed <code>search_&lt;name&gt;</code> tool available
      to the inference loop. Plain retrievers are wrapped as knowledge named
      <code>"knowledge"</code>; wrap them in <code>Knowledge</code> to provide a
      specific name, description, result limit or reranker.
    </ApiField>
    <ApiField name="retrieval" type={'Literal["auto", "always", "required"]'} defaultValue={'"auto"'}>
      Default retrieval behavior for infer tasks. <code>"auto"</code> lets the
      model choose a knowledge tool, <code>"always"</code> retrieves before the
      first model call and <code>"required"</code> additionally raises
      <code>KnowledgeNotFoundError</code> when no selected source can provide a
      usable passage inside the bounded model context. Per-task metadata may
      strengthen this mode but cannot weaken it.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Construction side effects">
  The constructor creates default storage, logger, policy, state and sync facades and may construct transport clients and routes. LLM connection validation can perform I/O. Attaching knowledge creates retrieval tools and capability metadata, but staged knowledge sources remain lazy until <code>ready()</code> or the first search. Construction does not bind Agent server ports, register the card or begin heartbeats until lifecycle methods run.
</ApiCallout>

</ApiReference>

```python
from protolink.agents import Agent
from protolink.models import AgentCard
from protolink.transport import HTTPTransport
from protolink.llms.api import OpenAILLM

url = "http://localhost:8020"
card = AgentCard(name="my_agent", description="Example agent", url=url)
llm = OpenAILLM(model="gpt-4")
transport = HTTPTransport(url=url)

agent = Agent(card=card, transport=transport, llm=llm)
```

## Tool Management

### Agent.add_worker_tool

```python
parent.add_worker_tool("researcher")  # researcher(task: str)
parent.add_worker_tool("customers", tool="lookup", name="lookup_customer")
```

`add_worker_tool(worker: str, *, name: str | None = None, tool: str | None = None,
description: str | None = None) -> WorkerTool` registers a declaration for an
already configured owned local child. Inference takes `task: str`; selecting
`tool` copies that child's input and output schemas. The default name is the
worker name for inference or `<worker>_<tool>` for a selected tool. Names must
be unique, use 1–64 letters, digits, underscores or hyphens and begin with a
letter or underscore. Registration never executes work.

Model calls normalize to the existing `agent_call` route before authorization
and durable checkpointing. Standalone `await parent.call_tool(alias, **args)`
also uses a native parent task; a facade cannot be called as a plain Python
function or through `call_tool_in_context`. The child retains its policies,
budget accounting, cancellation and execution records. Configuration round trips
require reconnecting the declared child through `subagents=`. Unknown workers,
tools, reserved aliases and collisions raise `ValueError` at registration.
See [typed worker tools](worker-execution.md#expose-a-worker-through-a-typed-tool) for complete examples.

Tools give agents explicit callable capabilities. ProtoLink supports opt-in built-ins, native Python functions, custom `BaseTool` implementations and MCP adapters.

### Agent.add_tool

<ApiReference kind="method" path="protolink.agents.Agent.add_tool" signature={`add_tool(tool: BaseTool | Callable[..., Any]) -> None`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Register a Python callable or an existing tool and synchronize its public skill advertisement. Plain callables are wrapped with <code>Tool.from_callable()</code>, inferring their name, cleaned docstring and schemas. Synchronous functions, asynchronous functions, bound methods and callable objects are supported.

<ApiSection title="Parameters"><ApiFields ariaLabel="add tool parameters"><ApiField name="tool" type="BaseTool | Callable[..., Any]" required>A Python callable or a tool carrying its own name, description, schemas and tags. Existing native, built-in, MCP and custom tools are retained unchanged, including their policy metadata. Replacing an existing runtime name also replaces its generated skill; an independently card-defined skill with the same ID is preserved on the first registration. Tools belonging to attached knowledge sources cannot be replaced.</ApiField></ApiFields></ApiSection>

<ApiSection title="Raises"><ApiFields ariaLabel="add tool errors"><ApiField name="TypeError | ValueError">The argument is not callable, callable inspection or metadata inference fails, or the name would replace an attached knowledge tool.</ApiField></ApiFields></ApiSection>

<ApiCallout label="No execution">Registration does not invoke the callable. Agent calls apply validation, policy and approvals; task execution also supplies telemetry and cancellation. Calling the original Python function directly bypasses these runtime controls.</ApiCallout>

</ApiReference>

```python
def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


agent.add_tool(add)
print(agent.sync.call_tool("add", a=2, b=3))  # 5
```

Register the same function on another agent with `other_agent.add_tool(add)`. For explicit metadata such as a public name, tags or capabilities, pass `Tool.from_callable(add, ...)` to `add_tool()`.

### Agent.tool

<ApiReference kind="decorator factory" path="protolink.agents.Agent.tool" signature={`tool(
    name: str | ToolCallableT | None = None,
    description: str | None = None,
    input_schema: dict[str, Any] | None = None,
    output_schema: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    examples: list[Any] | None = None,
    capabilities: list[str] | tuple[str, ...] | set[str] | None = None,
    action_builder: ActionBuilder | None = None,
    sync_execution: Literal["inline", "thread"] | None = None,
    *,
    validate_output: bool = False,
    repair_output: Callable[[Any], Any] | None = None,
) -> ToolCallableT | Callable[[ToolCallableT], ToolCallableT]`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Wrap a Python callable as a ProtoLink <code>Tool</code>, register it immediately and preserve the original callable and its type signature. Use <code>@agent.tool</code> or <code>@agent.tool()</code> for inferred metadata; explicit keyword and positional forms remain supported. <code>ToolCallableT</code> represents the decorated callable's type.

<ApiSection title="Parameters"><ApiFields ariaLabel="tool decorator parameters">
  <ApiField name="name" type="str | ToolCallableT | None" defaultValue="None">Stable public identifier, inferred from the function name when omitted. Bare decoration passes the callable here automatically.</ApiField>
  <ApiField name="description" type="str | None" defaultValue="None">Purpose statement used in prompts and skill discovery. Omission uses the cleaned function docstring, or <code>Call &lt;name&gt;.</code> when absent.</ApiField>
  <ApiField name="input_schema" type="dict[str, Any] | None" defaultValue="None">Optional JSON Schema used to validate keyword arguments before authorization.</ApiField>
  <ApiField name="output_schema" type="dict[str, Any] | None" defaultValue="None">Descriptive return schema advertised with the tool.</ApiField>
  <ApiField name="tags" type="list[str] | None" defaultValue="None">Discovery and presentation labels.</ApiField>
  <ApiField name="examples" type="list[Any] | None" defaultValue="None">Representative invocations copied to the generated Agent skill.</ApiField>
  <ApiField name="capabilities" type="list[str] | tuple[str, ...] | set[str] | None" defaultValue="None">Permission capabilities that policy must authorize immediately before execution.</ApiField>
  <ApiField name="action_builder" type="ActionBuilder | None" defaultValue="None">Hook that can enrich the concrete <code>RunAction</code> with preview artifacts or metadata before approval.</ApiField>
  <ApiField name="sync_execution" type={'Literal["inline", "thread"] | None'} defaultValue="None">Override synchronous execution for this tool.</ApiField>
  <ApiField name="validate_output" type="bool" defaultValue="False">Check the result against the declared or inferred output schema.</ApiField>
  <ApiField name="repair_output" type="Callable[[Any], Any] | None" defaultValue="None">With validation enabled, transform an invalid result once before rechecking it.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="tool decorator return value"><ApiField name="function or decorator" type="ToolCallableT | Callable[[ToolCallableT], ToolCallableT]">Bare decoration returns the unchanged function; configured decoration returns a decorator that registers and returns it. Ordinary calls to that function bypass Agent validation and policy.</ApiField></ApiFields></ApiSection>

<ApiCallout label="Reusable tools">Register an existing function with <code>agent.add_tool(func)</code> on each agent that needs it. Use <code>Tool.from_callable(func, ...)</code> to share a tool definition with explicit metadata overrides.</ApiCallout>

</ApiReference>

```python
# Using the decorator approach
@agent.tool("calculate", "Performs basic calculations")
def calculate(operation: str, a: float, b: float) -> float:
    if operation == "add":
        return a + b
    elif operation == "multiply":
        return a * b
    else:
        raise ValueError(f"Unsupported operation: {operation}")


# Direct registration of built-in Tool instances
from protolink.tools import current_datetime, web_search

agent.add_tool(current_datetime())
agent.add_tool(web_search())  # Brave by default; calls may select engine="duckduckgo".
```

Built-ins are never enabled automatically. Registered built-ins follow the same validation, policy, telemetry, cancellation and skill-advertising path as native tools. See [Built-in Tools](builtin-tools.md) for the complete catalog, configuration and access boundaries.

### Agent.call_tool

<ApiReference kind="async method" path="protolink.agents.Agent.call_tool" signature={`async call_tool(
    tool_name: str,
    **kwargs,
) -> Any`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Validate, authorize and execute a registered tool with a fresh RunContext associated with this Agent.

<ApiSection title="Parameters"><ApiFields ariaLabel="call tool parameters"><ApiField name="tool_name" type="str" required>Registered key in <code>agent.tools</code>.</ApiField><ApiField name="**kwargs" type="Any">Arguments validated against the tool schema, then passed to its callable after policy authorization.</ApiField></ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="call tool return value"><ApiField name="result" type="Any">Raw tool result; unlike task execution, this method does not wrap success or failure in a <code>tool_output</code> Part.</ApiField></ApiFields></ApiSection>

<ApiSection title="Raises"><ApiFields ariaLabel="call tool errors"><ApiField name="ValueError">The named tool is not registered.</ApiField><ApiField name="validation, policy, approval, or tool error">Direct calls propagate these errors to the caller.</ApiField></ApiFields></ApiSection>

</ApiReference>

### Agent.call_tool_in_context

<ApiReference kind="async method" path="protolink.agents.Agent.call_tool_in_context" signature={`async call_tool_in_context(
    tool_name: str,
    context: RunContext,
    **kwargs: Any,
) -> Any`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Execute a tool while preserving an application-supplied RunContext. Use this form in deterministic flows and custom runtimes so permissions, trace IDs, budgets, workspace metadata and cancellation state participate in authorization.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="call tool in context parameters">
    <ApiField name="tool_name" type="str" required>Registered key in <code>agent.tools</code>. An unknown name raises <code>ValueError</code> before authorization.</ApiField>
    <ApiField name="context" type="RunContext" required>Existing typed run context supplied unchanged to tool-action preparation and policy authorization.</ApiField>
    <ApiField name="**kwargs" type="Any">Tool keyword arguments. The runtime validates supported schemas, authorizes the prepared action and invokes the tool with the authorized argument mapping, which may differ from the original mapping.</ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

### Agent.authorize_action

<ApiReference kind="async method" path="protolink.agents.Agent.authorize_action" signature={`async authorize_action(
    action: RunAction,
    context: RunContext | None = None,
) -> ActionAuthorization`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Evaluate a fully prepared runtime action without executing its side effect. Custom orchestration can use the same policy and approval checkpoint as built-in tools.

<ApiSection title="Parameters"><ApiFields ariaLabel="authorize action parameters"><ApiField name="action" type="RunAction" required>Concrete operation, payload, capabilities, description and preview artifacts to evaluate.</ApiField><ApiField name="context" type="RunContext | None" defaultValue="None">Active run context; omission creates a fresh context containing this Agent in its chain.</ApiField></ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="authorize action return value"><ApiField name="authorization" type="ActionAuthorization">Approved action, potentially with policy- or approver-modified payload.</ApiField></ApiFields></ApiSection>

<ApiCallout label="Important">Execute <code>authorization.action</code>, not an earlier copy of the action. Policies and approvers may narrow or replace arguments during authorization.</ApiCallout>

</ApiReference>

## Knowledge Management

Knowledge sources are specialized read-only tools. Attaching one keeps
`agent.knowledge`, `agent.tools`, advertised skills and Agent Card capability
metadata synchronized. See the complete
[Retrieval-Augmented Generation guide](rag.md) for ingestion and retrieval.

### Agent.add_knowledge

<ApiReference kind="method" path="protolink.agents.Agent.add_knowledge" signature={`add_knowledge(
    knowledge: Knowledge | Retriever,
) -> Knowledge`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">

Attach one knowledge source and register its generated
<code>search_&lt;name&gt;</code> tool.

<ApiSection title="Parameters"><ApiFields ariaLabel="add knowledge parameters">
  <ApiField name="knowledge" type="Knowledge | Retriever" required>A configured facade or structural retriever. A plain retriever is wrapped with the default name <code>"knowledge"</code>.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="add knowledge return value">
  <ApiField name="knowledge" type="Knowledge">The normalized attached facade.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Raises"><ApiFields ariaLabel="add knowledge errors">
  <ApiField name="ValueError">The knowledge name is already attached or its generated tool name conflicts with an existing tool.</ApiField>
</ApiFields></ApiSection>

<ApiCallout label="Capability metadata">Successful attachment sets both <code>card.capabilities.rag</code> and <code>card.capabilities.tool_calling</code> to true.</ApiCallout>

</ApiReference>

### Agent.retriever

<ApiReference kind="decorator factory" path="protolink.agents.Agent.retriever" signature={`retriever(
    *,
    name: str = "knowledge",
    description: str | None = None,
    default_k: int = 5,
)`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">

Adapt and attach a synchronous or asynchronous application search function as
retrieval-only knowledge. The callable receives <code>query</code> and, when
its signature accepts them, <code>k</code> and <code>where</code>.

</ApiReference>

## Skills Management

Skills represent the capabilities that an agent can perform. Skills are stored in the `AgentCard` and can be automatically detected or added.

### Skills Modes

| Mode | Description |
|------|-------------|
| `"auto"` | Automatically detects skills from tools and public methods and adds them to the AgentCard |
| `"fixed"` | Uses only the skills explicitly defined in the AgentCard |

### Skill Detection

When using `"auto"` mode, the agent detects skills from:

1. **Tools**: Each registered tool becomes a skill when it is added.
2. **Card declarations**: Existing `AgentCard.skills` are retained.

The internal detector can describe public methods, but the public `Agent(..., skills="auto")` path intentionally calls it with public-method detection disabled. This keeps infrastructure methods such as lifecycle and registry controls out of the advertised skill list.

```python
# Auto-detect skills from tools only
agent = Agent(card, skills="auto")

# Use only skills defined in AgentCard
agent = Agent(card, skills="fixed")
```

### Skills in AgentCard

Skills are persisted in the AgentCard and serialized when the card is exported to JSON:

```python
from protolink.models import AgentCard, AgentSkill

# Create skills manually in AgentCard
card = AgentCard(
    name="weather_agent",
    description="Weather information agent",
    skills=[
        AgentSkill(
            id="get_weather",
            description="Get current weather for a location",
            tags=["weather", "forecast"],
            examples=["What's the weather in New York?"],
        )
    ],
)

# Use fixed mode to only use these skills
agent = Agent(card, skills="fixed")
```

## Task and Message Handling

Use `invoke()` for a response value and `ask()` for a retrieved answer with evidence. The lower-level task methods expose lifecycle state, artifacts and streaming events.

### Agent.invoke

<ApiReference kind="async method" path="protolink.agents.Agent.invoke" signature={`async invoke(
    message: str,
    part_type: Literal["tool_call", "infer"] = "infer",
    tool_name: str | None = None,
    tool_args: dict[str, Any] | None = None,
    session_id: str | None = None,
    *,
    budget: RunBudget | None = None,
    context: RunContext | None = None,
) -> Any`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">

Create a one-step task, process it through <code>run_task()</code>, check its status and return only the final response part's content. This includes active-task registration, cancellation and configured persistence for custom handlers.

<ApiSection title="Parameters"><ApiFields ariaLabel="invoke parameters">
  <ApiField name="message" type="str" required>User prompt for inference. In tool-call mode it is not used as the tool argument payload.</ApiField>
  <ApiField name="part_type" type={'Literal["tool_call", "infer"]'} defaultValue={'"infer"'}>Choose an LLM inference part or an explicit registered-tool call.</ApiField>
  <ApiField name="tool_name" type="str | None" defaultValue="None">Registered tool name in tool-call mode. Omission becomes an empty name, producing a failed task and <code>TaskExecutionError</code>.</ApiField>
  <ApiField name="tool_args" type="dict[str, Any] | None" defaultValue="None">Keyword arguments encoded into the tool-call part.</ApiField>
  <ApiField name="session_id" type="str | None" defaultValue="None">Explicit conversation partition. Otherwise use the context session or <code>invocation_session_id</code>.</ApiField>
  <ApiField name="budget" type="RunBudget | None" defaultValue="None">Copied run limits overriding the supplied context budget.</ApiField>
  <ApiField name="context" type="RunContext | None" defaultValue="None">Copied tracing, permission and run controls; explicit session and budget take precedence.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="invoke return value"><ApiField name="response" type="Any">Final response part content, including <code>ToolOutput</code> for explicit tool calls. Empty strings, zero, false and empty containers are preserved. Returns <code>"No response generated"</code> only when there is no new response part or its content is <code>None</code>.</ApiField></ApiFields></ApiSection>

<ApiSection title="Raises"><ApiFields ariaLabel="invoke errors"><ApiField name="ValueError">An unsupported <code>part_type</code> was supplied.</ApiField><ApiField name="TaskExecutionError">The returned task is failed or canceled. The exception's <code>task</code> attribute retains its state, outputs and metadata.</ApiField><ApiField name="execution error">Exceptions raised by a handler, provider, policy, or other runtime component propagate with their original types.</ApiField></ApiFields></ApiSection>

<ApiCallout label="Choose the result">Use <code>call_tool()</code> for a known tool's raw return value. Use <code>run_task()</code> or the client API when callers need task state, artifacts, run context, or structured error information.</ApiCallout>

</ApiReference>

### Agent.ask

<ApiReference kind="async method" path="protolink.agents.Agent.ask" signature={`async ask(
    question: str,
    *,
    knowledge: str | list[str] | tuple[str, ...] | None = None,
    k: int | None = None,
    where: dict[str, Any] | None = None,
    citations: bool = True,
    session_id: str | None = None,
    budget: RunBudget | None = None,
    context: RunContext | None = None,
) -> RAGAnswer`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">

Run deterministic retrieve-then-answer through <code>run_task()</code> and the Agent's normal task,
policy, cancellation, telemetry, history, budget and inference boundaries.
Unlike <code>invoke()</code> in automatic mode, this method always searches
before the first model call.

<ApiSection title="Parameters"><ApiFields ariaLabel="ask parameters">
  <ApiField name="question" type="str" required>Non-empty user question used as both the retrieval query and original inference request.</ApiField>
  <ApiField name="knowledge" type="str | list[str] | tuple[str, ...] | None" defaultValue="None">Attached knowledge name or names. Omission searches every attached source.</ApiField>
  <ApiField name="k" type="int | None" defaultValue="None">Maximum hits per selected source. Omission uses each source's <code>default_k</code>.</ApiField>
  <ApiField name="where" type="dict[str, Any] | None" defaultValue="None">Metadata filter passed to every selected source.</ApiField>
  <ApiField name="citations" type="bool" defaultValue="True">Request bracketed evidence labels and retain structured Citation values. When false, hits are still returned but <code>RAGAnswer.citations</code> is empty.</ApiField>
  <ApiField name="session_id" type="str | None" defaultValue="None">Explicit conversation partition. Otherwise use the context session or <code>ask_session_id</code>.</ApiField>
  <ApiField name="budget" type="RunBudget | None" defaultValue="None">Copied run limits overriding the supplied context budget.</ApiField>
  <ApiField name="context" type="RunContext | None" defaultValue="None">Copied tracing, permission and run controls; explicit session and budget take precedence.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="ask return value">
  <ApiField name="answer" type="RAGAnswer">Final model text together with the original query, normalized hits and optional structured citations.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Raises"><ApiFields ariaLabel="ask errors">
  <ApiField name="RuntimeError">No knowledge source is attached.</ApiField>
  <ApiField name="ValueError | TypeError">The question, selected names, result count, or filters are invalid.</ApiField>
  <ApiField name="TaskExecutionError">The returned task is failed or canceled. Inspect <code>exception.task</code> for its complete details.</ApiField>
  <ApiField name="retrieval or inference error">Raised search, policy, budget, provider and handler exceptions keep their original types.</ApiField>
</ApiFields></ApiSection>

<ApiCallout label="Complete RAG guide">See <a href="rag">Retrieval-Augmented Generation</a> for managed indexes, existing vector databases, custom retrievers, retrieval modes, citations and lifecycle operations.</ApiCallout>

</ApiReference>

### Core Task Processing

Use these methods when you need the complete `Task`, streamed lifecycle events, or a custom handler boundary.

#### Task Lifecycle

The default `Agent` implementation manages `Task.state` for you:

1. Incoming non-terminal tasks move to `TaskState.WORKING`.
2. Successful tool or LLM outputs move the task to `TaskState.COMPLETED`.
3. Error parts, failed tool outputs, or raised exceptions move the task to `TaskState.FAILED`.
4. Status parts requesting more input move the task to `TaskState.INPUT_REQUIRED`.

Every successful state change is appended to `task.metadata["state_history"]`. Streaming handlers emit matching `TaskStatusUpdateEvent` events and include the final serialized task in the final status event metadata.

Before execution, the default runtime also normalizes `RunContext` into `task.metadata["run_context"]`. This gives applications one typed place for session IDs, trace IDs, workspace URIs, permission metadata, budgets, cancellation state and parent/child agent chains. See [Runtime](runtime.md) for the full context and event-sink API.

AgentServer routes call `run_task()` and `run_task_streaming()`, so fully overridden handlers still receive active-task registration and remote cancellation. Direct application code should also use these wrappers when it invokes a fully custom handler. Prefer calling `await self.execute_task(task)` inside custom handlers when you only need to wrap or augment the default execution.

#### Agent.run_task

<ApiReference kind="async method" path="protolink.agents.Agent.run_task" signature={`async run_task(task: Task) -> Task`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/engine.py">

Run the configured <code>handle_task()</code> implementation inside the live-execution registry. Server routes, <code>invoke()</code> and <code>ask()</code> use this wrapper so even a completely overridden handler remains discoverable through <code>active_task_ids</code> and cancellable by task ID. Use it directly when your application needs the full task.

<ApiSection title="Parameters"><ApiFields ariaLabel="run task parameters">
  <ApiField name="task" type="Task" required>The mutable protocol task to execute. Terminal tasks are returned immediately without registering a new execution.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="run task return value">
  <ApiField name="task" type="Task">The handler result. Successful, failed and canceled snapshots are offered to <code>run_store</code> when configured. Returned failed or canceled states do not automatically raise; call <code>task.raise_for_status()</code> for that check. Exceptions raised by the handler still propagate unchanged.</ApiField>
</ApiFields></ApiSection>

<ApiCallout label="Cancellation behavior">Protocol cancellation requested through <code>cancel_task()</code> is converted into a returned task in the <code>canceled</code> state. External coroutine cancellation is also persisted as canceled but <code>asyncio.CancelledError</code> is re-raised to its caller.</ApiCallout>

</ApiReference>

#### Agent.run_task_streaming

<ApiReference kind="async generator" path="protolink.agents.Agent.run_task_streaming" signature={`run_task_streaming(task: Task) -> AsyncIterator[Any]`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/engine.py">

Stream the configured handler under the same active-task registration used by non-streaming server routes. This outer wrapper gives custom streaming handlers the runtime's cancellation and snapshot guarantees.

<ApiSection title="Parameters"><ApiFields ariaLabel="run streaming task parameters">
  <ApiField name="task" type="Task" required>Task whose status and outputs are streamed. A terminal task yields one final status event and stops.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Yields"><ApiFields ariaLabel="run streaming task events">
  <ApiField name="event" type="Any">Typed task status, progress, LLM, artifact, or error events produced by <code>handle_task_streaming()</code>.</ApiField>
</ApiFields></ApiSection>

<ApiCallout label="Final cancellation event">A successfully canceled stream ends with a final <code>TaskStatusUpdateEvent</code> whose state is <code>canceled</code> and whose metadata includes the serialized task and reason.</ApiCallout>

<ApiCallout label="Abandoned consumers">If a consumer closes the iterator before a terminal event, unfinished work is marked canceled with a stream-closure reason and persisted before cleanup.</ApiCallout>

</ApiReference>

#### Agent.handle_task

<ApiReference kind="async method" path="protolink.agents.Agent.handle_task" signature={`async handle_task(task: Task) -> Task`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/engine.py">

Provide the default task-handler boundary. It normalizes a <code>RunContext</code>, emits best-effort telemetry start/end hooks and delegates deterministic execution to <code>execute_task()</code>. Telemetry failures are logged once per hook and cannot alter the task outcome. Override this method for application-specific routing or orchestration, not merely to add a tool or LLM.

<ApiSection title="Parameters"><ApiFields ariaLabel="handle task parameters">
  <ApiField name="task" type="Task" required>Task to process. Only explicit executable parts are acted upon; ordinary native text does not implicitly trigger inference.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="handle task return value">
  <ApiField name="task" type="Task">Updated task returned by the execution engine or custom handler.</ApiField>
</ApiFields></ApiSection>

<ApiCallout label="Subclassing">Remote cancellation wraps this method through <code>run_task()</code>. Direct callers of a fully custom handler should use that wrapper too, or call <code>execute_task()</code> inside the override to retain the standard engine.</ApiCallout>

</ApiReference>

#### Agent.handle_task_streaming

<ApiReference kind="async generator" path="protolink.agents.Agent.handle_task_streaming" signature={`handle_task_streaming(task: Task) -> AsyncIterator[Any]`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/engine.py">

Execute a task while emitting its lifecycle as typed events. The default stream begins with a working-state transition, relays tool and LLM progress, emits artifact updates and finishes with a terminal status containing the complete task.

<ApiSection title="Parameters"><ApiFields ariaLabel="handle streaming task parameters">
  <ApiField name="task" type="Task" required>Task to mutate as streamed work completes.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Yields"><ApiFields ariaLabel="handle streaming task events">
  <ApiField name="event" type="TaskStatusUpdateEvent | TaskProgressEvent | TaskLLMStreamEvent | TaskArtifactUpdateEvent | TaskErrorEvent">Provider-neutral events suitable for SSE, WebSocket, runtime, gRPC, or direct consumers.</ApiField>
</ApiFields></ApiSection>

<ApiCallout label="Error contract">Execution failures are converted into a <code>TaskErrorEvent</code> followed by a final failed status event. Consumers should use the final status metadata as the authoritative task snapshot.</ApiCallout>

<ApiCallout label="Internal-result privacy">For <code>tool_result</code> and <code>agent_call_result</code> events, client-visible <code>TaskLLMStreamEvent.metadata</code> retains correlation fields and sets <code>result_omitted=true</code> but does not carry the internal result. Ordinary tool observations can remain in private LLM history and configured telemetry. Generated knowledge-tool passages are stricter: raw evidence is available only to the active model loop, then replaced in persistent history and observability with an omission receipt and bounded search statistics.</ApiCallout>

</ApiReference>

#### Agent.execute_task

<ApiReference kind="async method" path="protolink.agents.Agent.execute_task" signature={`async execute_task(task: Task) -> Task`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/engine.py">

Execute one deterministic step from the most recently appended message or artifact. <code>tool_call</code> parts invoke registered tools, <code>infer</code> parts enter the LLM loop and authenticated inbound A2A text is translated to inference by the default engine. Other part types are left inert.

<ApiSection title="Parameters"><ApiFields ariaLabel="execute task parameters">
  <ApiField name="task" type="Task" required>The same mutable Task instance receives outputs, artifacts, state transitions and normalized run-context metadata.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="execute task return value">
  <ApiField name="task" type="Task">The input object after execution. Success completes it, error output fails it and an explicit input-required status pauses it.</ApiField>
</ApiFields></ApiSection>

<ApiCallout label="History isolation">The engine binds a task-local LLM history. Stateless tasks get fresh history; conversation-enabled sessions load and lock persisted history so concurrent work cannot interleave one session. Normally failed turns are discarded, but a failed turn with a new <code>action_result</code> receipt is retained because it contains the observation of a completed side effect.</ApiCallout>

<ApiCallout label="Task-wide budgets">One task-scoped <code>BudgetEnforcer</code> is shared by explicit tool parts and every iteration or retry inside all infer parts. Inline nested tasks use their own scope and restore the parent budget afterward.</ApiCallout>

<ApiCallout label="Completed-action receipts">Outputs are attached and offered to <code>run_store</code> after each completed top-level part. Successful tools or delegations selected inside <code>LLM.infer()</code> additionally create and immediately snapshot an <code>Artifact(kind="action_result")</code> JSON receipt with completion status, action ID and source/kind/step metadata. Internal results are deliberately omitted from this client-visible artifact. Ordinary tool observations remain private to model history; generated knowledge evidence is also scrubbed from persistent history and telemetry after the active loop. Later failure, cancellation, or budget exhaustion therefore preserves evidence of completed side effects without exposing internal result data.</ApiCallout>

<ApiCallout label="Rejected-request receipts">Inference records no-change tool rejections separately as <code>Artifact(kind="action_rejection")</code>, with status, code, phase and action ID where available. These artifacts never count as completed effects. <code>tool_rejected</code> events normalize to <code>action.rejected</code>; their structured correction feedback is intentionally visible to observers, so tools should avoid private details.</ApiCallout>

</ApiReference>

### The Inference Loop Integration

The Agent owns the runtime around each model decision. A turn proposes `final`, `tool_call` or `agent_call`; ProtoLink
validates the request, authorizes executable work and returns its result to the model. Correctable requests return
feedback to the same conversation, preserving completed work. The loop continues until a final answer, an explicit
pause or a stopping condition. See the [complete inference cycle](llm.md#the-complete-inference-cycle) for a worked
example covering tool-name mistakes, delegation modes and correction limits.

When `execute_task()` encounters an `infer` part, it delegates to `LLM.infer()` with:

1. **The query**: Extracted from the task's message content
2. **Knowledge retrieval**: Deterministic pre-retrieval for `"always"` or `"required"` (with knowledge tools suppressed afterward to avoid duplicate reads), while `"auto"` exposes each source as an ordinary search tool
3. **The agent's tools**: All registered tools passed as a dictionary
4. **Validated discovered Agents**: Registry-advertised targets, excluding this Agent and names already in the ancestor chain
5. **An agent callback**: Enables delegation only when at least one valid target was discovered
6. **Runtime controls**: Policy authorization, cancellation, the normalized `RunContext` and the task-scoped budget enforcer
7. **Optional stream observers**: Used by `handle_task_streaming()` to emit `task_llm_stream` events while the final `infer_output` part is produced

```python
# Simplified view of what happens inside execute_task()
result = await self.llm.infer(
    query=query,
    tools=self.tools,
    agent_callback=dispatch_discovered_agent,
    agent_cards=discovered_cards,
    cancellation_token=token,
    run_context=context,
    budget_enforcer=task_budget,
)
```

Registry discovery is a best-effort prompt affordance. If discovery fails, local LLM and tool work continues without delegation targets. Existing custom `LLM.infer()` overrides keep working: Agent supplies `budget_enforcer` only when the override explicitly accepts it or `**kwargs`.

The inference loop validates a model-produced `agent_call` against the advertised cards before invoking the
**agent callback** (`_handle_agent_call`). The callback checks the target again at dispatch. Together they:

1. **Require an advertised name** from the local roster or Registry, and reject a model-produced URL
2. **Reject self-delegation and ancestor-cycle targets** before dispatch
3. **Validate the request contract**: `infer` requires that the target has not declared inference unsupported;
   `tool_call` requires an advertised tool ID and valid arguments. Registry targets are rechecked using the normal
   discovery cache before task creation or tool-budget reservation.
4. **Authorize the operation and enforce budgets**, then create a child Task and RunContext with the infer or tool-call part
5. **Run the child** locally or send the task to a discovered target via `call_agent()`
6. **Validate the returned Task state** and return output only from a genuinely <code>completed</code> task. Item IDs
   distinguish new output from the outbound request, supporting both full-task and response-only transport shapes.
   A correlated single-tool rejection with an explicit no-change guarantee becomes bounded correction feedback.
   Other remote <code>failed</code>, <code>canceled</code>, non-terminal, empty-completion and <code>input-required</code>
   responses are propagated explicitly instead of echoing the child request as a successful result.

For example, a model-selected `tool_call` for `planner` is rejected if the Planner advertises no tools. Feedback tells
the same coordinator to use `action="infer"` with a prompt, preserving completed reads and other observations.
Conversely, a tools-only `coder` rejects `infer` before dispatch and suggests one of its advertised tools or another
agent. ProtoLink returns guidance; the model chooses the corrected action.
The existing `max_tool_corrections` allowance applies; no extra configuration is required. See
[delegation capability checks](llm.md#delegation-capability-checks) for custom callbacks, schema validation and recovery limits.

This enables a coordinator agent to delegate work to specialized agents without manual orchestration.

:::info[Agent Delegation Flow]

```
User query → Coordinator LLM proposes agent_call
                         ↓
              Validate target and request
                         ↓
           ┌─────────────┴─────────────┐
        Rejected                     Valid
           ↓                           ↓
     No child starts           Policy and budgets
           ↓                           ↓
     Correction feedback         Child executes
           ↓                           ↓
        Same LLM ←──────────── Result observation
           ↓
    Next action or final answer
```

:::

### Controlling Agent Delegation

By default, any agent with an LLM can dynamically delegate work to other agents discovered via the registry. However, you can explicitly disable or control delegation using the agent's **Capabilities**:

* **`delegation`**: A boolean flag (defaulting to `True`) indicating whether the agent is allowed to delegate tasks to other agents.
* **`has_llm`**: A boolean flag (defaulting to `False`) showing whether the agent has an LLM as a core component.
* **`supports_inference`**: Whether the target accepts an `infer` request. A standard Agent derives this automatically:
  a configured LLM means `True`, a tools-only Agent means `False`. An explicit declaration takes precedence.

#### Custom prompt handlers

Inference support describes the accepted request, rather than requiring a particular implementation. A deterministic
handler can accept prompts without a model:

```python
from protolink import Agent, AgentCard, Task


class PromptHandler(Agent):
    async def handle_task(self, task: Task) -> Task:
        """Answer a prompt using application logic."""
        return task.complete("Handled by the application.")


handler = PromptHandler(
    card=AgentCard(
        name="handler",
        description="Handles prompts with application logic",
        url="runtime://handler",
        capabilities={"supports_inference": True},
    ),
)
```

This declaration does not install a model or implement the handler. `EchoAgent` already advertises support for its
deterministic prompt echo. An undeclared custom handler, legacy card or external card keeps `None` (unknown) support;
ProtoLink leaves such requests to that handler for compatibility. Declare `True` or `False` to make the contract
explicit. The flag is ProtoLink-native metadata; it does not extend the standard A2A capability schema.

Replacing `agent.llm` refreshes automatic support. `agent.to_dict()` preserves the original declaration (`None` for
automatic detection), while `agent.get_agent_card()` publishes the current derived capability for discovery.

#### Disabling Delegation

If you set `"delegation": False` within the agent's card capabilities:
1. The agent will **not** query the registry to discover other agents.
2. The agent's prompt builder will **not** inject other agents' definitions or descriptions into the LLM system instructions.
3. The inference engine's `agent_callback` is set to `None`, completely preventing any remote task delegation loops.

#### Configuration Example

To disable delegation, simply define it in your `AgentCard` capabilities dictionary:

```python
from protolink.agents import Agent

writer = Agent(
    card={
        "name": "writer",
        "url": "http://localhost:8051",
        "description": "Writes drafts and decides routes.",
        "capabilities": {
            "delegation": False  # Disables A2A delegation completely
        },
    },
    llm=llm,
)
```

### Live Task Cancellation

`await agent.cancel_task(task.id, reason="Stopped by user")` controls work that is currently active on this Agent. It is different from `Task.cancel()`: the task helper records serializable lifecycle state, while the Agent API also signals a live `CancellationToken` and cancels the owning `asyncio.Task`.

The default LLM, tool, streaming and delegation paths already check this token. A custom CPU loop can retrieve it and add explicit checkpoints:

```python
async def handle_task(self, task: Task) -> Task:
    token = self.get_cancellation_token(task.id)
    for item in application_items:
        if token is not None:
            token.raise_if_cancelled()
        await process(item)
    return task.complete("done")
```

Only active runs appear in `active_task_ids`. Wait until task acceptance or a first status event before canceling; completed entries are removed and belong in application storage. Cancellation is best-effort because synchronous functions and external systems may not stop immediately. See [Runtime cancellation](runtime.md#canceling-running-tasks) for the complete contract.

#### Agent.cancel_task

<ApiReference kind="async method" path="protolink.agents.Agent.cancel_task" signature={`async cancel_task(
    request: str | TaskCancellationRequest,
    reason: str | None = None,
) -> Task`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">

Request best-effort cancellation of work currently registered on this process. The runtime marks both Task and RunContext cancellation state, signals the cooperative token and interrupts the owning coroutine at its next await point.

<ApiSection title="Parameters"><ApiFields ariaLabel="cancel task parameters">
  <ApiField name="request" type="str | TaskCancellationRequest" required>Active task ID or typed request. A typed request can carry its own reason.</ApiField>
  <ApiField name="reason" type="str | None" defaultValue="None">Human-readable reason. When supplied alongside a typed request, this explicit value takes precedence.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="cancel task return value"><ApiField name="task" type="Task">The active task after transition to <code>canceled</code>.</ApiField></ApiFields></ApiSection>

<ApiSection title="Raises"><ApiFields ariaLabel="cancel task errors">
  <ApiField name="TaskNotFoundError">No active execution with that ID exists on this Agent.</ApiField>
  <ApiField name="TaskNotCancelableError">The task has already reached a terminal state.</ApiField>
</ApiFields></ApiSection>

<ApiCallout label="Best effort">Already-issued external side effects and synchronous CPU work cannot be forcibly undone. Custom long-running handlers should call the live token's <code>raise_if_cancelled()</code> at safe checkpoints.</ApiCallout>

</ApiReference>

#### Agent.get_cancellation_token

<ApiReference kind="method" path="protolink.agents.Agent.get_cancellation_token" signature={`get_cancellation_token(task_id: str) -> CancellationToken | None`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Return the process-local cooperative token for an active task.

<ApiSection title="Parameters"><ApiFields ariaLabel="get cancellation token parameters"><ApiField name="task_id" type="str" required>Task ID currently visible in <code>active_task_ids</code>.</ApiField></ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="get cancellation token return value"><ApiField name="token" type="CancellationToken | None">Live token, or <code>None</code> after completion or before registration. Tokens are never serialized into protocol objects.</ApiField></ApiFields></ApiSection>

</ApiReference>

#### Agent.active_task_ids

<ApiReference kind="read-only property" path="protolink.agents.Agent.active_task_ids" signature={`active_task_ids: tuple[str, ...]`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Return an immutable snapshot of task IDs currently registered for live execution. Completed tasks disappear immediately; query a configured run store for historical snapshots.

</ApiReference>

## Synchronous API (`SyncAgent`)

Protolink uses `asyncio` for concurrent agent interactions and streaming. CLI tools and ordinary Python scripts can use the blocking `.sync` facade without managing an event loop.

The `Agent` class provides a `.sync` property, which is an instance of `SyncAgent`. This class acts as a thin, synchronous wrapper around the agent's core async methods.

### Why Use the Sync API?

1.  **Reduced Boilerplate**: Eliminates the need for `async/await` and event loop management in scripts.
2.  **Environment Compatibility**: Works seamlessly in standard Python environments and legacy codebases that are not yet async-ready.
3.  **Prototyping**: Allows for faster iteration when building simple "input-output" agent flows.

### How it Works Internally

The `SyncAgent` class does not re-implement any logic. Instead, it delegates calls to the agent's async methods using `asyncio.run()`. This ensures that all behavior, including tool execution, state management and LLM orchestration, remains identical across both APIs.

:::warning[Event Loop Conflict]

Every `SyncAgent` method checks for an active event loop before creating a coroutine. Inside an async function, a FastAPI endpoint, or a notebook with an active loop, it raises `RuntimeError` with the corresponding `await agent.method(...)` alternative. Use that async method directly; this is an event-loop restriction, not a thread-safety guarantee.

:::

### Agent.sync

<ApiReference kind="attribute" path="protolink.agents.Agent.sync" signature={`sync: SyncAgent`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/base.py">
Per-instance blocking facade created during Agent construction. It is an ordinary attribute rather than a class property and it delegates to this exact Agent instance.

</ApiReference>

### Key Sync Methods

The sync facade exposes blocking equivalents with the same parameter and return contracts:

#### SyncAgent.invoke

<ApiReference kind="method" path="protolink.agents.SyncAgent.invoke" signature={`invoke(
    message: str,
    part_type: Literal["tool_call", "infer"] = "infer",
    tool_name: str | None = None,
    tool_args: dict[str, Any] | None = None,
    session_id: str | None = None,
    *,
    budget: RunBudget | None = None,
    context: RunContext | None = None,
) -> Any`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/sync.py">
Blocking form of <code>Agent.invoke()</code>. Arguments, final-part content and <code>TaskExecutionError</code> behavior match the async method; the wrapper runs the coroutine with <code>asyncio.run()</code>.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="SyncAgent invoke parameters">
    <ApiField name="message" type="str" required>User prompt used to create an infer Part. In tool-call mode the wrapper still forwards it, but the underlying Agent builds the tool Part from <code>tool_name</code> and <code>tool_args</code>.</ApiField>
    <ApiField name="part_type" type={'Literal["tool_call", "infer"]'} defaultValue={'"infer"'}>Select direct inference or an explicit tool call. Other values are rejected by <code>Agent.invoke()</code>.</ApiField>
    <ApiField name="tool_name" type="str | None" defaultValue="None">Registered tool name for tool-call mode. Omission produces a failed tool-not-found task and raises <code>TaskExecutionError</code>.</ApiField>
    <ApiField name="tool_args" type="dict[str, Any] | None" defaultValue="None">Keyword arguments placed in the generated tool-call Part. <code>None</code> and an empty mapping are normalized to an empty argument mapping.</ApiField>
  <ApiField name="session_id" type="str | None" defaultValue="None">Explicit conversation partition. Otherwise use the context session or <code>invocation_session_id</code>.</ApiField>
  <ApiField name="budget" type="RunBudget | None" defaultValue="None">Copied run limits overriding the supplied context budget.</ApiField>
  <ApiField name="context" type="RunContext | None" defaultValue="None">Copied tracing, permission and run controls; explicit session and budget take precedence.</ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

#### SyncAgent.ask

<ApiReference kind="method" path="protolink.agents.SyncAgent.ask" signature={`ask(
    question: str,
    *,
    knowledge: str | list[str] | tuple[str, ...] | None = None,
    k: int | None = None,
    where: dict[str, Any] | None = None,
    citations: bool = True,
    session_id: str | None = None,
    budget: RunBudget | None = None,
    context: RunContext | None = None,
) -> RAGAnswer`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/sync.py">

Blocking form of <code>Agent.ask()</code> with the same retrieval, filter,
citation, return and <code>TaskExecutionError</code> contract. The wrapper uses <code>asyncio.run()</code> and
must not be called from an active event loop.

</ApiReference>

#### SyncAgent.call_tool

<ApiReference kind="method" path="protolink.agents.SyncAgent.call_tool" signature={`call_tool(tool_name: str, **kwargs: Any) -> Any`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/sync.py">

Blocking form of <code>Agent.call_tool()</code>. Validates arguments, applies policy and approvals and returns the raw tool value, including <code>None</code>. Validation, authorization and tool exceptions propagate unchanged. It does not create a task or its lifecycle records; use <code>run_task()</code> when those are needed.

</ApiReference>

#### SyncAgent.run_task

<ApiReference kind="method" path="protolink.agents.SyncAgent.run_task" signature={`run_task(task: Task) -> Task`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/sync.py">

Blocking form of <code>Agent.run_task()</code>. Runs the handler under active-task registration and configured run persistence, returning the complete task. Returned failed and canceled states remain available for inspection; call <code>result.raise_for_status()</code> to raise <code>TaskExecutionError</code> for either. Exceptions raised by execution still propagate.

</ApiReference>

#### SyncAgent.discover_agents

<ApiReference kind="method" path="protolink.agents.SyncAgent.discover_agents" signature={`discover_agents(
    filter_by: dict[str, Any] | None = None,
) -> list[AgentCard]`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/sync.py">
Blocking registry discovery with the Agent's normal TTL cache and empty-list behavior when no registry is configured.

<ApiSection title="Parameters"><ApiFields ariaLabel="sync discover parameters"><ApiField name="filter_by" type="dict[str, Any] | None" defaultValue="None">Optional nested card-field criteria forwarded to registry discovery.</ApiField></ApiFields></ApiSection>

</ApiReference>

#### SyncAgent.call_agent

<ApiReference kind="method" path="protolink.agents.SyncAgent.call_agent" signature={`call_agent(
    agent_url: str,
    task: Task,
    *,
    protocol: Literal["auto", "protolink", "a2a"] = "auto",
) -> Task`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/sync.py">
Blocking form of <code>Agent.call_agent()</code>, including context propagation and protocol selection.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="SyncAgent call_agent parameters">
    <ApiField name="agent_url" type="str" required>Reachable peer URL or runtime URI forwarded unchanged to the Agent client.</ApiField>
    <ApiField name="task" type="Task" required>Mutable task envelope sent to the peer after the Agent ensures its run context.</ApiField>
    <ApiField name="protocol" type={'Literal["auto", "protolink", "a2a"]'} defaultValue={'"auto"'}>Keyword-only protocol selector. <code>"auto"</code> prefers the native ProtoLink contract and discovers an A2A-only boundary when configured; the other values force one protocol.</ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

#### SyncAgent.cancel_task

<ApiReference kind="method" path="protolink.agents.SyncAgent.cancel_task" signature={`cancel_task(
    task_id: str,
    reason: str | None = None,
) -> Task`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/sync.py">
Blocking form of local live-task cancellation.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="SyncAgent cancel_task parameters">
    <ApiField name="task_id" type="str" required>ID of an execution currently registered on the wrapped Agent. Unlike the async method, this facade does not accept a <code>TaskCancellationRequest</code>.</ApiField>
    <ApiField name="reason" type="str | None" defaultValue="None">Optional human-readable cancellation reason propagated to the task state and serialized RunContext.</ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Concurrency requirement">The target task must already be running on another coroutine or the Agent's background loop. A synchronous caller cannot interrupt work while blocked inside the same call stack.</ApiCallout>

</ApiReference>

### Usage Example

```python
from protolink import Agent, AgentCard, Task

agent = Agent(
    card=AgentCard(name="calculator", description="Adds numbers", url="runtime://calculator"),
    transport="runtime",
    verbosity=0,
)


@agent.tool
def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


print(agent.sync.call_tool("add", a=2, b=3))  # 5

task = Task.create_tool_call(tool_name="add", args={"a": 2, "b": 3})
result = agent.sync.run_task(task).raise_for_status()
print(result.state.value)  # completed
```



## Storage and Persistence

Protolink provides a storage abstraction to allow agents to persist data across tasks or even standalone.

### Core Storage Interface

The `Storage` base class defines the CRUD interface:

```python
from protolink.storage import Storage


class MyStorage(Storage):
    def save(self, data): ...
    def load(self): ...
    def update(self, data): ...
    def delete(self): ...
```

### In-Memory Storage (Default)

Protolink includes a built-in `InMemoryStorage` which is the **default storage backend** for all agents. It is a lightweight, RAM-backed dictionary that supports TTL (Time-To-Live) for automatic cleanup.

```python
from protolink.storage import InMemoryStorage

# Default: shared class-level store
storage = InMemoryStorage(namespace="my_agent", ttl=3600)
agent = Agent(card=card, storage=storage)
```

### SQLite Storage

For persistent storage across restarts, use the built-in `SQLiteStorage`:

```python
from protolink.storage import SQLiteStorage

storage = SQLiteStorage(db_path="my_agent.db", namespace="main_agent")
agent = Agent(card=card, storage=storage)
```

### Durable Task Snapshots

Agents remain stateless by default, but production services and CLIs often need a durable record of the task state that was returned to a user. Pass a `RunStore` implementation to `run_store` to persist snapshots without changing task execution code.

```python
from protolink import Agent, AgentCard, SQLiteRunStore

store = SQLiteRunStore("runs.db")
agent = Agent(
    AgentCard(name="worker", description="Worker", url="runtime://worker"),
    llm=llm,
    run_store=store,
)
```

The built-in `SQLiteRunStore` indexes task ID, state, run ID, session ID, trace ID and agent name. Applications can implement the same `RunStore` protocol for Postgres, object storage, or an existing application database. The store is observational: it records completed, failed, canceled and streamed task snapshots, but active cancellation and live execution still use the process-local task registry.

For checkpoints that resume execution after a restart, configure `durability=` instead; see [durable execution](execution-tools.md#durable-execution).

## State Persistence

When an agent is initialized with the `state` parameter, it tracks internal state across multiple task executions based on a `session_id`.

1. **Activation**: Pass a list of state modules to the `Agent` constructor.
   ```python
   # Enable conversation history and tool state persistence
   agent = Agent(card=card, state=["conversation", "tools"])
   ```

2. **Identification**: Include a `session_id` in your task metadata. This ID is used to partition the state in the storage.
   ```python
   task = Task.create(Message.user("My name is Alice"))
   task.metadata["session_id"] = "user_123"
   await agent.execute_task(task)
   ```

3. **Resumption**: Subsequent tasks with the same `session_id` will automatically load the previous state (e.g., conversation history) into the execution context.

### Supported State Modules

| Module | Description |
|--------|-------------|
| `conversation` | Persists LLM conversation history between tasks with the same `session_id`. |
| `tools` | Provides a storage-backed extension point for tool-specific state. |
| `task` | Provides a storage-backed extension point for task metadata outside the live `Task` object. |
| `flow` | Provides storage-backed flow context; active flow prompts are carried on `task.flow_state`. |

:::tip[Session IDs]

When neither an explicit session nor a context session is supplied, `invoke()` and `sync.invoke()` use `"invocation_session_id"`; `ask()` and `sync.ask()` use `"ask_session_id"`. Each method reuses its default conversation when `state=["conversation"]` is enabled. Pass an explicit `session_id` for every independent conversation, especially in applications serving multiple users. Use the same explicit ID across `invoke()` and `ask()` when they should share history.

If no `session_id` is provided in the task metadata (for non-invoke calls), the agent falls back to using the `task.id`, effectively making that specific task stateless unless further responses are sent to it.

:::

### Agent.describe_state

<ApiReference kind="async method" path="protolink.agents.Agent.describe_state" signature={`async describe_state(
    request: str | StateOperationRequest | dict[str, Any] | None = None,
    *,
    session_id: str | None = None,
    stores: tuple[str, ...] | list[str] | None = None,
    include_data: bool | None = None,
) -> StateOperationResult`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">

Inspect enabled persistent-state stores without mutating them. A string request is shorthand for a session ID; explicit keyword arguments override values supplied in a request object or dictionary.

<ApiSection title="Parameters"><ApiFields ariaLabel="describe state parameters">
  <ApiField name="request" type="str | StateOperationRequest | dict[str, Any] | None" defaultValue="None">Optional normalized state-operation request or session-ID shorthand.</ApiField>
  <ApiField name="session_id" type="str | None" defaultValue="None">Limit session-aware reports, especially conversation history, to one logical session.</ApiField>
  <ApiField name="stores" type="tuple[str, ...] | list[str] | None" defaultValue="None">Store names to report. <code>None</code> asks the State implementation for its normal scope.</ApiField>
  <ApiField name="include_data" type="bool | None" defaultValue="None">Whether reports may include stored data in addition to existence and counts; omitted preserves any request value.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="describe state return value"><ApiField name="result" type="StateOperationResult">A structured per-store report, including disabled or missing stores rather than hiding them.</ApiField></ApiFields></ApiSection>

<ApiCallout label="Authorization">The operation requires <code>state.describe</code>. Although read-only, policy may still redact, replace, approve, or deny the concrete request.</ApiCallout>

</ApiReference>

### Agent.reset_state

<ApiReference kind="async method" path="protolink.agents.Agent.reset_state" signature={`async reset_state(
    request: str | StateOperationRequest | dict[str, Any] | None = None,
    *,
    session_id: str | None = None,
    stores: tuple[str, ...] | list[str] | None = None,
) -> StateOperationResult`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">

Clear persistent Agent state through an authorized control-plane action. Supplying a session ID precisely clears that conversation session; omitting it performs a namespace-level reset of all enabled stores.

<ApiSection title="Parameters"><ApiFields ariaLabel="reset state parameters">
  <ApiField name="request" type="str | StateOperationRequest | dict[str, Any] | None" defaultValue="None">Request object, dictionary, session-ID shorthand, or default full-reset request.</ApiField>
  <ApiField name="session_id" type="str | None" defaultValue="None">Conversation session to clear. This is the safer, narrower form for user-facing reset controls.</ApiField>
  <ApiField name="stores" type="tuple[str, ...] | list[str] | None" defaultValue="None">Requested store selection. Partial namespace-wide resets may be rejected because the current storage abstraction resets by namespace.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="reset state return value"><ApiField name="result" type="StateOperationResult">Structured reset, missing-store and error reports.</ApiField></ApiFields></ApiSection>

<ApiCallout label="Destructive operation">The action requires <code>state.reset</code> authorization and mutates persisted data. Use a <code>session_id</code> whenever the intent is to forget one conversation rather than the Agent namespace.</ApiCallout>

</ApiReference>

### Agent.compact_state

<ApiReference kind="async method" path="protolink.agents.Agent.compact_state" signature={`async compact_state(
    request: str | StateOperationRequest | dict[str, Any] | None = None,
    *,
    session_id: str | None = None,
    strategy: HistoryCompactionStrategy | None = None,
    max_messages: int | None = None,
    max_tokens: int | None = None,
    preserve_recent: int | None = None,
    summary_max_tokens: int | None = None,
) -> StateOperationResult`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">

Load one persisted conversation, compact it with the LLM-owned history compactor, save the replacement history and return before/after state metadata.

<ApiSection title="Parameters"><ApiFields ariaLabel="compact state parameters">
  <ApiField name="request" type="str | StateOperationRequest | dict[str, Any] | None" defaultValue="None">Base state-operation request or session shorthand.</ApiField>
  <ApiField name="session_id" type="str | None" defaultValue="None">Required logical conversation session. If absent, the method returns a structured error result rather than raising.</ApiField>
  <ApiField name="strategy" type="HistoryCompactionStrategy | None" defaultValue="None">Recent-message, token-budget, or summary strategy. <code>None</code> preserves the request/default strategy.</ApiField>
  <ApiField name="max_messages" type="int | None" defaultValue="None">Maximum retained messages for message-count compaction.</ApiField>
  <ApiField name="max_tokens" type="int | None" defaultValue="None">Estimated history-token budget for token compaction.</ApiField>
  <ApiField name="preserve_recent" type="int | None" defaultValue="None">Recent messages protected when older context is summarized.</ApiField>
  <ApiField name="summary_max_tokens" type="int | None" defaultValue="None">Maximum tokens requested for the generated summary.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="compact state return value"><ApiField name="result" type="StateOperationResult">A report showing whether conversation state existed, whether it was compacted and nested compaction counts.</ApiField></ApiFields></ApiSection>

<ApiCallout label="Requirements">Conversation state, an LLM and an existing session are required. Missing prerequisites are reported in <code>result.errors</code>; policy denial still raises through the authorization layer.</ApiCallout>

</ApiReference>

### Agent.compact_history

<ApiReference kind="async method" path="protolink.agents.Agent.compact_history" signature={`async compact_history(
    request: HistoryCompactionRequest | dict[str, Any] | None = None,
) -> HistoryCompactionResult`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">

Compact the Agent LLM's current or persisted session history through the control plane. The operation is deliberately outside task inference, so it is never advertised to the model and consumes no inference step.

<ApiSection title="Parameters"><ApiFields ariaLabel="compact history parameters">
  <ApiField name="request" type="HistoryCompactionRequest | dict[str, Any] | None" defaultValue="None">Compaction strategy, limits and optional session ID. <code>None</code> uses <code>HistoryCompactionRequest</code> defaults. Dictionaries are validated through <code>from_dict()</code>.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="compact history return value">
  <ApiField name="result" type="HistoryCompactionResult">Before/after counts, estimated tokens, strategy and summary metadata.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Raises"><ApiFields ariaLabel="compact history errors">
  <ApiField name="RuntimeError">The Agent has no LLM.</ApiField>
  <ApiField name="TypeError">The request or an authorized replacement payload has the wrong shape.</ApiField>
  <ApiField name="policy error">The <code>llm.history.compact</code> capability is denied or requires unavailable approval.</ApiField>
</ApiFields></ApiSection>

</ApiReference>

## Lifecycle Methods

These methods control the agent's server component lifecycle.

### Execution Models & Lifecycle

The `start()` method is the primary entrypoint for running an agent. To provide a "minimal boilerplate" experience, Protolink's lifecycle management automatically isolates the agent's internal async operations when running in the background, making it extremely robust across different environments.

#### The `background` Parameter

The `background` parameter controls the execution mode and event loop isolation:

- **`background=True`**: Starts the agent in a dedicated background thread with its own isolated `asyncio` event loop. It returns immediately. This is the **recommended mode** when running agents from Jupyter Notebooks, inside existing `asyncio` applications, or when orchestrating multiple agents in a single script.
- **`background=False` (Default)**: Takes over the main thread and blocks execution until the agent is stopped (e.g., via Ctrl+C in a terminal). Ideal for standalone agent processes.

#### Seamless Synchronous Teardown

Because `background=True` isolates the agent in its own thread, shutting down the agent is incredibly simple. You just call `agent.stop()`.
The `stop()` method operates synchronously, it tells the background thread to shut down and blocks for a fraction of a second to gracefully close Uvicorn and unregister from the registry. You **do not** need to `await` it and it will never trigger messy `CancelledError` exceptions in your main event loop.

#### Common Usage Patterns

**1. Standalone Python Script**
For simple scripts where the agent is the main process, use the default blocking mode:
```python
# This will take over the main thread and block until interrupted
agent.start()
```

**2. Multi-Agent Script**
If you need to start multiple agents in a single script, run them in the background and gracefully stop them at the end.
```python
agent_a.start(background=True)
agent_b.start(background=True)

# ... interact with agents ...

agent_a.stop()
agent_b.stop()
```

**3. Jupyter Notebooks & Async Apps**
Jupyter Notebooks and async frameworks (like FastAPI) already have an active event loop. Using `background=True` safely isolates the agent from this loop:
```python
async def main():
    agent.start(background=True)  # Spawns isolated thread, safe for async context

    # ... your async app logic ...

    agent.stop()  # Cleanly shuts down the thread without blocking your loop permanently
```

:::tip[Graceful Shutdown]

Always use `agent.stop()` to ensure that the agent unregisters from the registry and releases its network ports cleanly. In a standard script, `agent.start(background=False)` handles `KeyboardInterrupt` gracefully out of the box.

:::

### Agent.start

<ApiReference
  kind="method"
  path="protolink.agents.Agent.start"
  signature={`start(
    *,
    register: bool = True,
    background: bool = False,
) -> None`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py"
>

Start the configured server, optionally register the Agent and keep its lifecycle alive. This is a synchronous entry point even though the underlying server and registry operations are asynchronous.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="Agent start parameters">
    <ApiField name="register" type="bool" defaultValue="True">
      Register <code>card</code> with the configured registry after server startup. If registration fails with a connection error, the server remains running but is not discoverable. With no registry client, this flag has no effect.
    </ApiField>
    <ApiField name="background" type="bool" defaultValue="False">
      When <code>False</code>, run the lifecycle with <code>asyncio.run()</code> and block the calling thread. When <code>True</code>, create a non-daemon thread and a dedicated event loop, wait for startup readiness, then return to the caller.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="Agent start return value">
    <ApiField name="None" type="None">
      Background mode returns after readiness or the ten-second startup wait. Blocking mode returns only after shutdown.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Raises">
  <ApiFields ariaLabel="Agent start errors">
    <ApiField name="startup error">
      Server startup failures, including address conflicts, propagate to the caller. Background mode captures the exception in its thread and re-raises it after readiness synchronization.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Active event loops">
  Calling <code>start(background=False)</code> inside an already-running event loop blocks that loop. Use <code>background=True</code> from notebooks, ASGI applications and other async hosts.
</ApiCallout>

</ApiReference>

### Agent.stop

<ApiReference
  kind="method"
  path="protolink.agents.Agent.stop"
  signature={`stop() -> None`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py"
>

Request graceful shutdown of an Agent started in background mode and synchronously wait for its lifecycle thread to exit. Cancellation of the private lifecycle task triggers registry unregistration, heartbeat cleanup and server shutdown.

<ApiSection title="Returns">
  <ApiFields ariaLabel="Agent stop return value">
    <ApiField name="None" type="None">
      Returns after the background thread exits or after the ten-second join timeout.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Idempotent teardown">
  Repeated calls are safe. <code>stop()</code> is designed around the background lifecycle; normal blocking mode is ordinarily stopped by interrupting the process lifecycle.
</ApiCallout>

</ApiReference>

## Transport Management

Configure the transport used by the Agent client and server, then inspect the facades created around it. Server startup and shutdown are handled by the lifecycle methods above.

### Simple and Advanced Transports

The Agent API uses progressive control. Pass a registered transport name when defaults are sufficient:

```python
agent = Agent(card=card, transport="http", llm=llm)
```

This is the prototyping path: ProtoLink creates an `HTTPTransport` from `card.url`, applies safe default limits, collects local metrics and leaves retries disabled.

For TLS, resource policies, retries, or protocol-specific constructor options, build the transport explicitly:

```python
from protolink import Agent, AgentCard, RetryPolicy, TLSConfig, TransportConfig, TransportLimits
from protolink.transport import GRPCTransport

card = AgentCard(
    name="production-agent",
    description="Production task worker",
    url="grpcs://agent.internal:9443",
)
transport_config = TransportConfig(
    limits=TransportLimits(
        max_request_bytes=8 * 1024 * 1024,
        max_response_bytes=8 * 1024 * 1024,
        max_concurrent_requests=200,
        max_concurrent_streams=50,
    ),
    retry=RetryPolicy(max_attempts=3),
    shutdown_timeout=10.0,
)
transport = GRPCTransport(
    url=card.url,
    tls=TLSConfig(
        certfile="certs/agent.pem",
        keyfile="certs/agent-key.pem",
        cafile="certs/ca.pem",
    ),
    config=transport_config,
)

agent = Agent(
    card=card,
    transport=transport,
)
```

`Agent` deliberately does not duplicate `tls=` or `transport_config=` arguments. TLS, limits, retries, keepalive and connection ownership belong to the transport. This keeps the common Agent constructor small and lets the Agent transport and Registry transport use independent certificates and capacity policies.

An Agent uses its concrete transport in both directions: its server receives tasks from peers and its client sends tasks to peers. Inspect that instance through `agent.transport`; its `config`, `capabilities`, `metrics` and `health()` surfaces are documented in the [transport reference](./transport.md#shared-transport-api-reference).

For an advanced Registry connection, construct its transport separately and wrap it in `RegistryClient`. Passing `registry="http"` remains the simple default path.

### Agent.transport

<ApiReference
  kind="property"
  path="protolink.agents.Agent.transport"
  signature={`transport: Transport | None`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py"
>

Read or replace the communication transport used for both outbound client calls and inbound server routes.

<ApiSection title="Setter value">
  <ApiFields ariaLabel="Agent transport setter">
    <ApiField name="transport" type="TransportType | Transport" required>
      A registered transport alias or configured transport instance. Setting an alias creates a transport from <code>card.url</code>. Setting a value rebuilds the associated <code>AgentClient</code> and <code>AgentServer</code>, then updates the card's transport and streaming capability metadata. Although the setter annotation includes <code>None</code>, the implementation rejects it with <code>ValueError</code>; construct the Agent without a transport instead of assigning <code>None</code>.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Lifecycle boundary">
  Reassigning this property configures objects and routes but does not start the new server. Avoid swapping transports while an Agent is serving; stop it first so connection ownership and open ports remain deterministic.
</ApiCallout>

<ApiCallout label="Streaming capability">
  The card advertises streaming when the selected transport supports it, except when the Agent overrides only
  <code>handle_task()</code>. Such a worker must also implement <code>handle_task_streaming()</code> to advertise
  streaming. Model-driven delegation uses the advertised capability to preserve custom request/response handlers.
</ApiCallout>

</ApiReference>

### Agent.a2a

<ApiReference
  kind="read-only property"
  path="protolink.agents.Agent.a2a"
  signature={`a2a: bool`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py"
>

Report whether the optional A2A 1.0 compatibility boundary was enabled at construction. This is a configuration flag, not a live peer-capability probe.

</ApiReference>

### Agent.client

<ApiReference
  kind="read-only property"
  path="protolink.agents.Agent.client"
  signature={`client: AgentClient | None`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py"
>

Return the outbound client built around the current transport. It is <code>None</code> when no transport is configured; high-level methods such as <code>call_agent()</code> raise rather than silently ignoring that condition.

</ApiReference>

### Agent.server

<ApiReference
  kind="read-only property"
  path="protolink.agents.Agent.server"
  signature={`server: AgentServer | None`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py"
>

Return the inbound server facade created for the current transport, or <code>None</code> when that transport has no server implementation. Runtime and network transports can expose the same logical endpoint specifications through different backends.

</ApiReference>

## Registry & Discovery

Register this Agent for discovery, query matching peer cards, or replace the registry client. Automatic registration and heartbeats are managed by the Agent lifecycle.

### Agent.discover_agents

<ApiReference kind="async method" path="protolink.agents.Agent.discover_agents" signature={`async discover_agents(
    filter_by: dict[str, Any] | None = None,
) -> list[AgentCard]`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Query the configured registry for matching cards. Results are cached per stringified filter only when <code>discovery_ttl</code> is greater than zero.

<ApiSection title="Parameters"><ApiFields ariaLabel="discover agents parameters"><ApiField name="filter_by" type="dict[str, Any] | None" defaultValue="None">Optional registry-side card criteria, including nested fields such as <code>{'{"capabilities.streaming": true}'}</code>.</ApiField></ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="discover agents return value"><ApiField name="cards" type="list[AgentCard]">Matching cards, or an empty list when no registry client is configured.</ApiField></ApiFields></ApiSection>

</ApiReference>

### Agent.register / Agent.unregister

<ApiReference kind="async methods" path="protolink.agents.Agent.register / unregister" signature={`async register() -> None
async unregister() -> None`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Register this Agent's current card or remove its URL from the configured registry. Both methods return silently when no registry client exists. Manual <code>register()</code> does not start the automatic heartbeat loop; lifecycle startup owns heartbeat scheduling.

</ApiReference>

### Agent.set_registry

<ApiReference kind="method" path="protolink.agents.Agent.set_registry" signature={`set_registry(
    registry: TransportType | Registry | RegistryClient | None,
    registry_url: str | None = None,
) -> None`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Replace the Agent's discovery client. Passing <code>None</code> disables discovery; a Registry or RegistryClient is adopted; a transport alias constructs a client for <code>registry_url</code>.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="set registry parameters">
    <ApiField name="registry" type="TransportType | Registry | RegistryClient | None" required>Required selection value. A Registry contributes its client, a RegistryClient is retained directly and a transport alias constructs a new client. A falsey value clears <code>registry_client</code> and logs an error; an unsupported truthy object also clears it.</ApiField>
    <ApiField name="registry_url" type="str | None" defaultValue="None">Registry endpoint used only when <code>registry</code> is a transport alias. If omitted for an alias, the method logs an error and returns without replacing the existing registry client.</ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="No automatic registration">Reconfiguration does not register the card or start heartbeats. Call <code>register()</code>, or start the Agent with lifecycle registration enabled.</ApiCallout>

</ApiReference>

## Communication Methods

Send tasks or standalone messages through the configured client. Registry discovery supplies peer addresses; the `protocol` argument selects the native ProtoLink or A2A boundary.

### Agent.call_agent

<ApiReference kind="async method" path="protolink.agents.Agent.call_agent" signature={`async call_agent(
    agent_url: str,
    task: Task,
    *,
    protocol: Literal["auto", "protolink", "a2a"] = "auto",
    event_sink: EventSink | None = None,
) -> Task`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Send a complete Task to a peer through this Agent's configured client. Before dispatch, ProtoLink ensures that the task carries a RunContext. A delegated child keeps its prepared agent chain; standalone calls include the sending agent.

<ApiSection title="Parameters"><ApiFields ariaLabel="call agent parameters">
  <ApiField name="event_sink" type="EventSink | None" defaultValue="None">Optional observer with async <code>emit(RunEvent)</code>. A native peer advertising streaming on a capable transport delivers worker events while executing. Other peers use the normal task response. Observer failures do not invalidate effects. A failed or incomplete stream is never resubmitted. Model-driven delegation supplies its own sink to collect parent evidence automatically.</ApiField>
  <ApiField name="agent_url" type="str" required>Reachable peer URL or runtime URI.</ApiField>
  <ApiField name="task" type="Task" required>Mutable Task envelope to send. Transport serialization does not strip its native metadata when ProtoLink protocol is used.</ApiField>
  <ApiField name="protocol" type={'Literal["auto", "protolink", "a2a"]'} defaultValue={'"auto"'}><code>"auto"</code> preserves the richer native contract and discovers A2A-only peers when A2A is enabled. The other values force one boundary.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="call agent return value"><ApiField name="task" type="Task">Peer response task with its updated lifecycle and outputs.</ApiField></ApiFields></ApiSection>

<ApiSection title="Raises"><ApiFields ariaLabel="call agent errors"><ApiField name="RuntimeError">This Agent has no configured transport/client, or a delegated stream ends without its terminal task. A missing terminal task leaves remote effects unknown.</ApiField><ApiField name="transport or protocol error">Connection, authentication, translation and peer errors propagate from <code>AgentClient</code>.</ApiField></ApiFields></ApiSection>

</ApiReference>

### Agent.send_message_to

<ApiReference kind="async method" path="protolink.agents.Agent.send_message_to" signature={`async send_message_to(
    agent_url: str,
    message: Message,
    *,
    protocol: Literal["auto", "protolink", "a2a"] = "auto",
) -> Message`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Send a standalone Message to a peer and return its response message. Use <code>call_agent()</code> when lifecycle state, artifacts, metadata, cancellation, or structured-flow context matters.

<ApiSection title="Parameters"><ApiFields ariaLabel="send message parameters">
  <ApiField name="agent_url" type="str" required>Reachable peer address.</ApiField>
  <ApiField name="message" type="Message" required>Role and parts to send.</ApiField>
  <ApiField name="protocol" type={'Literal["auto", "protolink", "a2a"]'} defaultValue={'"auto"'}>Same protocol-selection rules as <code>call_agent()</code>.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="send message return value"><ApiField name="message" type="Message">Response decoded from the peer.</ApiField></ApiFields></ApiSection>

<ApiSection title="Raises"><ApiFields ariaLabel="send message errors"><ApiField name="RuntimeError">No transport/client is configured.</ApiField></ApiFields></ApiSection>

</ApiReference>

```python
agent = Agent(card=card, transport="http", a2a=True)

# Preserve the richer native contract when the peer supports it; otherwise use A2A.
result = await agent.call_agent(peer_url, task, protocol="auto")

# Select the protocol explicitly when the peer protocol is known.
result = await agent.call_agent(peer_url, task, protocol="a2a")
```

Agent-originated A2A calls require the advertised JSON-RPC interface to share the discovered Agent Card's origin. This secure policy is intentionally fixed on the compact `Agent` facade. Applications that explicitly trust a split-origin deployment can construct an `AgentClient(..., a2a_allow_cross_origin=True)` for that outbound integration.

At the A2A boundary, a standard user text part remains a ProtoLink `Part(type="text")` for custom handlers. The default Agent engine recognizes `task.metadata["a2a_inbound"]` and treats that text as an inference request when an LLM is configured. A ProtoLink `infer` prompt becomes standard A2A user text outbound. Standard text, data, file and URI content can be translated. ProtoLink-specific `tool_call` parts, structured-flow state, runtime context and native control endpoints are not portable A2A contracts; keep `protocol="protolink"` when a peer needs those details.


## Chat Gateway

When an agent is configured with an **LLM** and uses an HTTP-compatible transport, Protolink automatically exposes a built-in **Chat UI** at the `/chat` endpoint. This provides a browser-based interface for interacting with the agent directly, ideal for development, demos and quick testing.

### How It Works

- **`GET /chat`** - Serves a self-contained HTML/CSS/JS chat interface on HTTP-compatible transports. The endpoint is part of the agent route set and displays a fallback message if no LLM is configured or chat exposure is disabled.
- **`POST /chat`** - Accepts `{"message": "...", "session_id": "..."}` and returns `{"response": "..."}`. The endpoint is registered only when the agent has an LLM and the handler returns an error if chat exposure is disabled.

The chat page displays agent metadata (name, description, skills) and LLM configuration (provider, model, temperature) in a sidebar, alongside a modern conversational interface.

### Usage

No extra setup is needed, just provide an LLM when creating your agent:

```python
from protolink.agents import Agent
from protolink.llms.api import OpenAILLM

agent = Agent(
    card={"name": "assistant", "description": "A helpful assistant", "url": "http://localhost:8000"},
    transport="http",
    llm=OpenAILLM(model="gpt-4o"),
)

agent.start()
# Chat UI is now available at http://localhost:8000/chat
```

:::tip[Chat vs Status]

The `/status` page shows the agent's operational health and metadata. The `/chat` page provides an interactive conversation interface. Both are served automatically by HTTP-compatible agent transports when the agent starts.

:::

### Browser Pages

When served through an HTTP-compatible transport (`"http"`, `"sse"`, `"json-rpc"`, or `"sse-json-rpc"`), the **Agent** and **Registry** also expose browser pages for local inspection:

- **Registry status**: `GET <registry-url>/status`
- **Agent status**: `GET <agent-url>/status`
- **Agent chat**: `GET <agent-url>/chat` for a browser UI, plus `POST <agent-url>/chat` for chat messages when the agent has an LLM

These pages are generated by the built-in status and chat renderers and are mounted from the same server endpoint specs as the JSON APIs. `WebSocketTransport` and `RuntimeTransport` keep the same logical endpoint definitions for Protolink clients, but they do not serve normal browser HTML pages directly.

:::tip[Inspect registered agents in Devtools]

If the agent is registered, run `protolink dashboard --registry-url http://localhost:9000 --open` to inspect its card, health and chat support.

:::

<div className="agent-browser-slider" aria-label="Browser pages exposed by HTTP-compatible transports">
  <input className="agent-browser-slider__state" type="radio" name="agent-browser-surface" id="agent-browser-registry" defaultChecked />
  <input className="agent-browser-slider__state" type="radio" name="agent-browser-surface" id="agent-browser-agent" />
  <input className="agent-browser-slider__state" type="radio" name="agent-browser-surface" id="agent-browser-chat" />
  <div className="agent-browser-slider__viewport">
    <div className="agent-browser-slider__track">
      <figure className="agent-browser-slider__slide agent-browser-slider__slide--registry">
        <img src={registryStatusCard} alt="Registry status page" loading="lazy" />
      </figure>
      <figure className="agent-browser-slider__slide agent-browser-slider__slide--agent">
        <img src={agentStatusCard} alt="Agent status page" loading="lazy" />
      </figure>
      <figure className="agent-browser-slider__slide agent-browser-slider__slide--chat">
        <img src={agentChatCard} alt="Agent chat page" loading="lazy" />
      </figure>
    </div>
    <div className="agent-browser-slider__nav agent-browser-slider__nav--registry">
      <label className="agent-browser-slider__arrow agent-browser-slider__arrow--prev" htmlFor="agent-browser-chat" aria-label="Show agent chat"></label>
      <label className="agent-browser-slider__arrow agent-browser-slider__arrow--next" htmlFor="agent-browser-agent" aria-label="Show agent status"></label>
    </div>
    <div className="agent-browser-slider__nav agent-browser-slider__nav--agent">
      <label className="agent-browser-slider__arrow agent-browser-slider__arrow--prev" htmlFor="agent-browser-registry" aria-label="Show registry status"></label>
      <label className="agent-browser-slider__arrow agent-browser-slider__arrow--next" htmlFor="agent-browser-chat" aria-label="Show agent chat"></label>
    </div>
    <div className="agent-browser-slider__nav agent-browser-slider__nav--chat">
      <label className="agent-browser-slider__arrow agent-browser-slider__arrow--prev" htmlFor="agent-browser-agent" aria-label="Show agent status"></label>
      <label className="agent-browser-slider__arrow agent-browser-slider__arrow--next" htmlFor="agent-browser-registry" aria-label="Show registry status"></label>
    </div>
  </div>
  <div className="agent-browser-slider__dots" aria-label="Choose browser page preview">
    <label htmlFor="agent-browser-registry" aria-label="Show registry status"></label>
    <label htmlFor="agent-browser-agent" aria-label="Show agent status"></label>
    <label htmlFor="agent-browser-chat" aria-label="Show agent chat"></label>
  </div>
</div>

### Agent.get_status / Agent.get_chat

<ApiReference kind="methods" path="protolink.agents.Agent status renderers" signature={`get_status(
    output_format: Literal["html", "json"] = "html",
) -> str
get_chat() -> str`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Render the built-in operational status or chat page. HTML mode and <code>get_chat()</code> return self-contained browser markup. Despite the <code>"json"</code> format name, the current <code>get_status("json")</code> implementation returns <code>str(card.to_dict())</code>, which is a Python dictionary representation rather than guaranteed valid JSON. The chat renderer displays a fallback when no LLM is configured, while POST chat handling requires an LLM and enabled exposure.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="Agent status renderer parameters">
    <ApiField name="output_format" type={'Literal["html", "json"]'} defaultValue={'"html"'}>Format used only by <code>get_status()</code>. HTML renders the operational page; JSON returns the string form of the card dictionary. Any other runtime value raises <code>ValueError</code>. <code>get_chat()</code> takes no arguments.</ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

### Agent.handle_chat_message

<ApiReference kind="async method" path="protolink.agents.Agent.handle_chat_message" signature={`async handle_chat_message(
    data: dict[str, Any],
) -> dict[str, str]`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Validate an incoming chat payload, invoke the Agent with its message and session ID and return a response dictionary. The server route controls whether this handler is exposed.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="handle chat message parameters">
    <ApiField name="data" type="dict[str, Any]" required>Mapping containing <code>message</code> and optionally <code>session_id</code>. A missing or falsey message returns an error mapping; the session defaults to <code>"chat_default"</code>. The handler also returns error mappings when no LLM is configured, chat exposure is disabled, or invocation raises.</ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

## Utility Methods

Inspect the Agent identity and replace model or storage dependencies through the public facade.

### Agent.get_agent_card

<ApiReference kind="method" path="protolink.agents.Agent.get_agent_card" signature={`get_agent_card(*, as_json: bool = True) -> AgentCard | dict[str, Any]`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
Return the live identity card or its serializable dictionary representation. <code>as_json=True</code> returns a dictionary despite the historical parameter name; it does not return a JSON string.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="get agent card parameters">
    <ApiField name="as_json" type="bool" defaultValue="True">Keyword-only representation switch. True calls <code>card.to_dict()</code>; false returns the Agent's live <code>AgentCard</code> object rather than a defensive copy.</ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

### Agent.llm / Agent.storage

<ApiReference kind="properties" path="protolink.agents.Agent.llm / storage" signature={`llm: LLM | None
storage: Storage`} source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py">
The <code>llm</code> setter calls <code>validate_connection()</code> and updates <code>card.capabilities.has_llm</code> from that result. The <code>storage</code> setter updates the existing State object's storage reference so future persistence follows the replacement backend; the annotation expects <code>Storage</code>, but the setter performs no runtime type check.
The setter also refreshes automatic <code>supports_inference</code> from model configuration, independently of
connection health. Explicit inference-support declarations remain in effect when the model is replaced.

<ApiCallout label="Existing data">Changing <code>storage</code> does not migrate data from the old backend. Changing <code>llm</code> does not rewrite existing conversation histories or rebuild a running server's route set.</ApiCallout>

</ApiReference>

## YAML Import and Export

Install `protolink[yaml]` to use the YAML methods. Dictionary serialization (`to_dict()` and `from_dict()`)
is included in the base package.

Protolink supports exporting an agent's configuration (identity card, capabilities, transport, TLS file references, LLM, security/authenticator, registered tools and non-default first-party capability policy) to a YAML file and importing it back to reconstruct a functional `Agent` instance. TLS serialization stores certificate paths and settings, never certificate or private-key contents.

### Agent serialization methods

<ApiReference
  kind="methods"
  path="protolink.agents.Agent serialization"
  signature={`to_dict() -> dict[str, Any]
to_yaml_string() -> str
to_yaml(filepath: str) -> None

Agent.from_dict(data: dict[str, Any], **overrides) -> Agent
Agent.from_yaml_string(yaml_str: str, **overrides) -> Agent
Agent.from_yaml(filepath: str, **overrides) -> Agent`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py"
>

Export the reconstructable Agent configuration as Python data or YAML, or create a new Agent from one of those representations. Import methods are class methods: subclasses receive an instance of the subclass.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="Agent serialization parameters">
    <ApiField name="data" type="dict[str, Any]" required>
      Parsed Agent configuration for <code>from_dict()</code>.
    </ApiField>
    <ApiField name="yaml_str" type="str" required>
      YAML document for <code>from_yaml_string()</code>.
    </ApiField>
    <ApiField name="filepath" type="str" required>
      Destination for <code>to_yaml()</code> or source for <code>from_yaml()</code>.
    </ApiField>
    <ApiField name="**overrides" type="Any">
      Constructor values that replace serialized values during import. Use overrides for environment-specific transports, credentials, executable policies, approval handlers, or other dependencies that should not be trusted or embedded.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Serialization boundary">
  Configuration export is not a live runtime checkpoint. Active tasks, event loops, open connections, in-memory discovery caches, cancellation tokens, approval callbacks and arbitrary executable policy objects are not serialized.
</ApiCallout>

</ApiReference>

### Exporting an Agent

To serialize and export an agent's configuration:

```python
# Export to a YAML file
agent.to_yaml("agent_config.yaml")

# Get configuration as a YAML string
yaml_str = agent.to_yaml_string()

# Get configuration as a dictionary
config_dict = agent.to_dict()
```

### Importing an Agent

To load and reconstruct an agent from a serialized configuration:

```python
from protolink.agents import Agent

# Reconstruct from a YAML file
agent = Agent.from_yaml("agent_config.yaml")

# Reconstruct from a YAML string
agent = Agent.from_yaml_string(yaml_str)

# Reconstruct from a dictionary
agent = Agent.from_dict(config_dict)
```

#### Handling Dependencies and Overrides

1. **Security & Credentials**: Treat exported Agent configuration as sensitive. Configured outbound `credentials` and authenticator settings can be serialized, including bearer secrets, API-key maps, basic credentials and OAuth client secrets. Review and protect the file, or pass replacement values during import:
   ```python
   agent = Agent.from_yaml("agent_config.yaml", credentials="my-secret-key")
   ```
   `BRAVE_SEARCH_API_KEY` is different: `web_search()` reads it from the environment only when the default Brave engine is invoked, so the built-in tool does not place that key in Agent dict/YAML output. The explicit `engine="duckduckgo"` path is keyless.
2. **Built-ins & Policy**: Built-in tools serialize by stable first-party identity. A non-default, exact `CapabilityPolicy` serializes its declarative rules, default effect and name. Executable custom policies (including `CapabilityPolicy` subclasses) and approval callbacks are not embedded; pass them as `policy=` and `approval_handler=` overrides when importing. An explicit policy override takes precedence over serialized first-party rules.
3. **Tool Function Paths**: Standard Python tools are serialized using their module and function name paths (e.g. `my_module:my_tool_func`). When the agent is imported, Protolink dynamically imports the function. If the module cannot be imported (e.g., if loaded in a different environment), Protolink registers a stub tool that returns a clean runtime error when executed rather than crashing initialization.
4. **MCP Tool Adapters**: Model Context Protocol (MCP) tool configs are fully serialized. If the MCP dependencies are installed on the target machine, they will be initialized and bound correctly.


## Abstract Methods

The `Agent` class provides a default implementation for `handle_task` that handles tool use and LLM inference automatically. You generally do **not** need to implement any abstract methods unless you require custom logic.

- **`handle_task(task: Task) -> Task`**: Override this if you need custom task processing logic (e.g., conditional execution, routing).


:::note[Minimal Agent Implementation]

```python
from protolink.agents import Agent
from protolink.models import AgentCard, Task, Message


class EchoAgent(Agent):
    async def handle_task(self, task: Task) -> Task:
        last = task.get_last_part_content()
        return task.complete(f"Echo: {last}")
```

:::

### Implementation Layout

`protolink.agents.base.Agent` is the stable public facade. Internally, the agent package keeps the constructor and dependency wiring in `base.py`, the core task and LLM execution loop in `engine.py`, reusable behavior chunks in `mixins.py`, state-request normalization in `helpers.py` and the blocking convenience facade in `sync.py`.

## Error Handling

The `Agent` class includes several error handling patterns:

- **Missing Transport**: Construction and `start()` can operate without a server transport, but outbound `call_agent()` and `send_message_to()` raise `RuntimeError`.
- **Authentication Failures**: Returns `401` or `403` responses for invalid auth.
- **Tool Errors**: Direct `call_tool()` calls propagate validation, policy, approval and tool errors. Task-based tool execution converts ordinary tool failures into an error-bearing `tool_output` part; policy failures remain raised.
- **Convenience Calls**: `invoke()` and `ask()` raise the top-level `TaskExecutionError` when the returned task is failed or canceled. Its `.task` attribute preserves the complete task. Use `run_task()` to inspect returned states directly or add `raise_for_status()` explicitly; the check leaves nonterminal states unchanged.
- **Task Processing**: Non-streaming engine errors mark the task failed and are re-raised through direct handler calls. The streaming engine emits a `TaskErrorEvent` and a final failed status event.
