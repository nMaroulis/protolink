import ApiSurface from '@site/src/components/ApiSurface';
import ApiReference, {
  ApiCallout,
  ApiField,
  ApiFields,
  ApiSection,
} from '@site/src/components/ApiReference';

# Tools

Tools extend agent capabilities with additional functions. They enable LLMs and agents to interact with external systems, execute code, access data and perform specialized tasks that go beyond pure text generation.

ProtoLink derives argument schemas from type hints, validates each call and applies the agent's policies before execution. The model can select a registered tool, or your application can call a known tool directly without a model.
Use [output validation](#validate-tool-outputs) when downstream decisions depend on the shape of a returned value.

```python
from protolink import Agent


def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


agent = Agent(name="calculator", tools=[add])
print(agent.sync.call_tool("add", a=2, b=3))  # 5
```

This example runs offline. Use `await agent.call_tool(...)` in async code, or attach an LLM and use `invoke()` when the model should decide which tool to call.

Use `Agent(sync_execution="thread", max_sync_workers=4)` for blocking synchronous functions.
`@agent.tool(sync_execution="inline")` and `Tool.from_callable(func, sync_execution="thread")` override that default
per tool. Async tools are awaited directly. Worker calls preserve context variables and native runtime controls;
cancellation cannot terminate a running Python thread. See [application execution](application-runtime.md#blocking-tools).

## Register a collection or MCP server

`agent.add_tools(iterable)` applies ordinary `add_tool` registration to tools and typed functions.
`await agent.add_mcp(command=..., args=..., include=[...], prefix="...")` discovers and registers
selected stdio tools; pass `url=...` for SSE or a configured `MCPToolAdapter` for full control.
Blocking scripts use `agent.sync.add_mcp(...)`. The adapter also exposes `list_tools_async` and
`get_tools_async`. See [collection and MCP registration](progressive-control.md#register-collections-and-mcp-tools)
for collision handling, discovery side effects and connection ownership.


See [Built-in Tools](builtin-tools.md) for the complete built-in catalog.
[Execution, approvals and recovery](execution-tools.md) covers run handles, approval brokers and completion checks.

## Reject a request the model can correct

Schema validation checks the shape of a request. A tool often also needs application validation: an ID must exist,
a selection must belong to the current catalog, or a requested combination must be supported. Raise
`ToolRejectedError` when this validation rejects a request **before any changes or external effects occur**.
The inference loop returns the structured feedback to the same model, which can correct its next request,
choose a different action, or explain why it cannot proceed.

```python
from protolink import Agent, ToolRejectedError, create_llm

checks = {"lint": "Check source style", "tests": "Run the test suite"}
plan = []


def plan_task(check_id: str) -> dict[str, str]:
    """Select a known check before changing the plan."""
    if check_id not in checks:
        raise ToolRejectedError(
            "Unknown check selection.",
            code="invalid_check_selection",
            details={"valid_ids": list(checks)},
            suggestion="Select one of the advertised check IDs.",
        )
    plan.append(check_id)
    return {"check_id": check_id, "description": checks[check_id]}


llm = create_llm(
    "ollama:qwen3:4b",
    base_url="http://localhost:11434",
    tool_calling="auto",
    max_tool_corrections=2,
)
agent = Agent(name="planner", llm=llm, tools=[plan_task])
answer = agent.sync.invoke("Select a suitable check.")
```

Only the tool's accepted branch changes `plan`. The model receives the error code, message, valid IDs and suggestion,
alongside `status="rejected"` and `changes_made=false`. JSON and native action acquisition use the same correction
machinery and the adapter's existing tool-observation hook. Try the runnable
[offline example](https://github.com/nMaroulis/protolink/blob/main/examples/tool_rejection.py) without a model server.

### Bound corrections within the current inference

`max_tool_corrections` defaults to **two corrective turns** per `infer()` invocation. Local and delegated tool validation,
unavailable delegation routes and explicit no-change rejections share this allowance. Two rejected requests can receive corrective turns; a third
rejection raises `ToolCorrectionLimitError`. Set the limit to `0` to stop at the first rejection, or assign
`llm.max_tool_corrections` after construction. The accepted range is `0` through `10`; the inference loop's existing
ten-step ceiling can stop work sooner.

Successful actions do not replenish the allowance. Every subsequent model call, step and actual tool invocation
still consumes the existing run budgets; an invoked tool that rejects counts as a tool call. A schema or unknown-tool
rejection never invokes the callable and does not charge a tool call. Completed observations remain available and
successful actions retain their deduplication protection. Rejected requests are not marked as successful, so the
model can correct and resubmit them. No automatic tool retry occurs outside a model-driven inference loop.

An `action_builder` or `PreparedTool.prepare` callback can also raise an explicit
`ToolRejectedError` before approval or execution. The same correction allowance
applies; feedback records `phase="preparation"` and consumes no tool call because
the executor never ran. Preparation must make no changes when it rejects.
Ordinary builder exceptions, policy denial and uncertain execution still stop
the run. Cancellation and hard budgets take precedence over correction. See the
[prepared proposal walkthrough](worker-execution.md#reject-a-prepared-proposal-before-approval).

`ToolCorrectionLimitError` exposes `tool_name`, `attempts`, `limit` and `last_error`. A limit failure concerns the latest
rejected request; earlier successful actions may already have changed resources. Agent task failures include a
`tool_correction_limit` blocker with the final rejection and counters.

### Distinguish rejection from execution failure

| Outcome | Contract | Reporting |
| --- | --- | --- |
| Successful execution | The tool returned its result | `tool_result` / `action.completed` |
| Request rejected | `ToolRejectedError`, or pre-execution tool/schema validation; nothing changed in this request | `tool_rejected` / `action.rejected` |
| Delegation rejected | Unsupported advertised target/tool/schema, or a correlated single-tool no-change response | `agent_call_rejected` / `action.rejected` |
| Permission denied | Policy or approval denied the action | `action.denied` |
| Execution failed | Ordinary exception inside the tool; effects may be partial or unknown | `tool_error` / `action.failed` |

A rejection is an application guarantee, not a rollback performed by ProtoLink. Do not convert arbitrary exceptions,
network failures, partial writes or uncertain external responses into `ToolRejectedError`. Keep them as execution
failures and use your application's reconciliation procedure where necessary. Raising `ValueError` inside a tool
continues to fail inference; it is not treated as argument-schema feedback.

Keep rejection details concise and safe to expose: the model, telemetry, client event streams and persisted reports
can see this feedback. Details must be a JSON object with serializable, finite values. `after_tool` hooks receive
successful observations only and do not run for rejections. Explicit tool objects and `agent.call_tool()` propagate
the rejection without correction; task-level tool execution returns a structured `tool_output.error`. Durable direct
calls use that task contract and can raise `TaskExecutionError`.

With [durability](execution-tools.md#durable-execution) enabled, ProtoLink commits a distinct rejection receipt and
preserves the correction counter. Approval pauses and application restarts do not reset the allowance. If the process
stops after the receipt is committed but before feedback enters history, resumption reuses the recorded rejection
without calling or charging the tool again. An `action_rejection` artifact never proves successful execution for
`CompletionValidator`.

Delegated tool calls use the same validation principles. The sender checks advertised tool names and schemas before
dispatch; native receivers return structured rejection errors for unknown tools or invalid arguments before entering
user code. A single-tool no-change response can be corrected by the parent's model. Ordinary remote failures and
completed effects remain terminal. See [delegation capability checks](llm.md#delegation-capability-checks).

### ToolRejectedError

<ApiReference
  kind="exception"
  path="protolink.ToolRejectedError"
  signature={`ToolRejectedError(
    message: str,
    *,
    code: str = "tool_rejected",
    details: dict[str, Any] | None = None,
    suggestion: str | None = None,
)`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/core/tool_errors.py"
>

Available from `protolink` and `protolink.tools`. Raise only for a rejected request that made no changes.
`message` and `code` must be nonblank strings; `suggestion` is nonblank text or `None`. `details` is copied through
JSON serialization. Invalid feedback raises `TypeError` or `ValueError` and is not silently recovered.
`to_dict()` returns detached feedback with the no-change outcome; `from_dict()` restores a committed rejection.

</ApiReference>

### ToolCorrectionLimitError

<ApiReference
  kind="exception"
  path="protolink.ToolCorrectionLimitError"
  signature={`ToolCorrectionLimitError(
    *,
    tool_name: str,
    attempts: int,
    limit: int,
    last_error: ToolRejectedError,
)`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/core/tool_errors.py"
>

Terminal inference exception available from `protolink` and `protolink.tools`. Applications normally inspect this
exception rather than construct it. `attempts` counts rejected requests; `limit` counts permitted corrective turns.
The final rejection is available through `last_error`, including its code, details and suggestion.

</ApiReference>

## Overview

Protolink provides a flexible tool system with three approaches:

- **Built-in Tools**: Opt-in factories for general capabilities and configured integrations; see [Built-in Tools](builtin-tools.md)
- **Native Tools**: Python functions decorated directly on an agent
- **MCP Tools**: Tools from external MCP (Model Context Protocol) servers

All three tool sources use the same interface, making them interchangeable from the agent's perspective.

## Module Structure

The tools module is organized as follows:

```python
# Core interfaces and opt-in built-ins
from protolink.tools import (
    BaseTool,
    Tool,
    calculator,
    current_datetime,
    fetch_url,
    web_search,
)

# Tool adapters for external integrations
from protolink.tools.adapters import MCPToolAdapter
```

| Module | Description |
|--------|-------------|
| `protolink.tools` | Core interfaces, native implementation and public built-in factories |
| `protolink.tools.builtins` | Built-in factories and configurable backends |
| `protolink.tools.adapters` | Adapters for integrating external tool systems |

---

<ApiSurface
  eyebrow="Tool module"
  title="Tools"
  path="protolink.tools"
  description="The callable capability layer for native Python functions, MCP-backed tools, JSON schemas, examples, capability policies and approval-aware action metadata."
  pills={[
    "Native decorators",
    "MCP adapters",
    "Schema inference",
    "Capability enforcement",
    "AgentSkill advertising",
  ]}
  cards={[
    {
      title: "Built-in tools",
      text: "Register general-purpose capabilities and configured integrations from the Built-in Tools catalog.",
      code: "agent.add_tool(web_search())",
    },
    {
      title: "Base contract",
      text: "Tools are async callables with a name, description, input schema, output schema, tags, examples and capabilities.",
      code: "BaseTool",
    },
    {
      title: "Native tools",
      text: "Register typed Python functions directly on an agent and let Protolink infer schemas.",
      code: "@agent.tool",
    },
    {
      title: "MCP tools",
      text: "Adapt tools from Model Context Protocol servers into the same runtime interface.",
      code: "MCPToolAdapter",
    },
    {
      title: "Policy hooks",
      text: "Attach capabilities and action builders so runtime policy can allow, deny, or request approval.",
      code: "capabilities",
    },
  ]}
/>

## BaseTool Protocol

All tools in ProtoLink conform structurally to `BaseTool`. It is a typing protocol rather than a concrete base class: any object with the advertised metadata and asynchronous call behavior can be registered, including native `Tool` instances and wrapped MCP tools.

### BaseTool

<ApiReference
  kind="protocol"
  path="protolink.tools.BaseTool"
  signature={`class BaseTool(Protocol):
    name: str
    description: str
    input_schema: dict[str, Any] | None
    output_schema: Any | None
    tags: list[str] | None
    examples: list[Any] | None
    capabilities: Collection[str] | None

    async __call__(**kwargs) -> Any`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/base.py#L5"
>

The protocol is the smallest contract understood by Agent registration and execution. Metadata describes the tool to models, discovery clients and policy; `__call__()` performs the actual operation.

<ApiSection title="Attributes">
  <ApiFields ariaLabel="BaseTool protocol attributes">
    <ApiField name="name" type="str">
      Stable identifier used in model tool declarations, task parts, registry skills, policy actions and <code>agent.call_tool()</code>. Names should be unique within one Agent because registering the same name replaces the runtime tool.
    </ApiField>
    <ApiField name="description" type="str">
      Human-readable purpose shown to the model and copied to the advertised <code>AgentSkill</code>. Explain when to call the tool, not only what its Python function is named.
    </ApiField>
    <ApiField name="input_schema" type="dict[str, Any] | None">
      JSON Schema for accepted keyword arguments. Agent execution validates model-provided arguments against this schema before the callable runs.
    </ApiField>
    <ApiField name="output_schema" type="Any | None">
      Optional schema describing the returned value. It is advertised to callers but does not currently validate the runtime result.
    </ApiField>
    <ApiField name="tags" type="list[str] | None">
      Discovery and presentation labels copied to the Agent's skill card.
    </ApiField>
    <ApiField name="examples" type="list[Any] | None">
      Representative calls or values copied to <code>AgentSkill.examples</code>. They guide clients and models but are not executed automatically.
    </ApiField>
    <ApiField name="capabilities" type="Collection[str] | None">
      Authority strings merged into the <code>RunAction</code> evaluated immediately before execution. Capabilities become enforceable only when the call passes through Agent policy.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Call">
  <ApiFields ariaLabel="BaseTool call contract">
    <ApiField name="**kwargs" type="Any">
      Keyword arguments matching <code>input_schema</code>. Positional invocation is outside the protocol.
    </ApiField>
    <ApiField name="return" type="Any">
      Tool-specific result. Implementations may return any JSON-compatible or application value.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Runtime boundary">
  Calling a tool object directly bypasses Agent authorization and approvals. Register it and use <code>agent.call_tool()</code> or <code>agent.sync.call_tool()</code> for those controls. Use task execution for the full cancellation, telemetry, budget and persistence lifecycle.
</ApiCallout>

</ApiReference>

### Tool

<ApiReference
  kind="dataclass"
  path="protolink.tools.Tool"
  signature={`class Tool(
    name: str,
    description: str,
    input_schema: dict[str, Any] | None,
    output_schema: Any | None,
    tags: list[str] | None,
    func: Callable[..., Any],
    args: dict[str, Any] | None = None,
    examples: list[Any] | None = None,
    capabilities: Collection[str] | None = None,
    action_builder: ActionBuilder | None = None,
    sync_execution: Literal["inline", "thread"] | None = None,
    validate_output: bool = False,
    repair_output: Callable[[Any], Any] | None = None,
)`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/tool.py#L22"
>

Adapt a synchronous or asynchronous Python callable to the `BaseTool` contract. Construction inspects the callable signature and resolved type hints, infers any missing schemas, normalizes explicit schemas and converts missing tags, examples and capabilities into empty collections.

For ordinary functions, use `agent.add_tool(func)` or `@agent.tool` to infer name, description and schemas. Use `Tool.from_callable(func, ...)` for a reusable definition with explicit metadata overrides and the constructor when restoring or assembling a complete tool definition.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="Tool constructor parameters">
    <ApiField name="name" type="str" required>
      Stable runtime and advertised identifier.
    </ApiField>
    <ApiField name="description" type="str" required>
      Purpose presented to models and discovery clients.
    </ApiField>
    <ApiField name="input_schema" type="dict[str, Any] | None" required>
      Explicit JSON Schema or legacy field map. Pass <code>None</code> to infer an object schema from <code>func</code>'s parameters and type annotations.
    </ApiField>
    <ApiField name="output_schema" type="Any | None" required>
      Explicit result schema, or <code>None</code> to infer one from the callable's return annotation.
    </ApiField>
    <ApiField name="tags" type="list[str] | None" required>
      Discovery labels. <code>None</code> becomes an empty list.
    </ApiField>
    <ApiField name="func" type="Callable[..., Any]" required>
      Wrapped Python function. Synchronous return values are accepted; awaitable results are awaited automatically.
    </ApiField>
    <ApiField name="args" type="dict[str, Any] | None" defaultValue="None">
      Legacy metadata retained on the dataclass. Runtime invocation uses arguments passed to <code>__call__()</code>, not this mapping.
    </ApiField>
    <ApiField name="examples" type="list[Any] | None" defaultValue="None">
      Advertised examples. <code>None</code> becomes an empty list.
    </ApiField>
    <ApiField name="capabilities" type="Collection[str] | None" defaultValue="None">
      Required policy capabilities. Empty values are removed and duplicates are discarded while preserving first occurrence.
    </ApiField>
    <ApiField name="action_builder" type="ActionBuilder | None" defaultValue="None">
      Optional sync or async callback that receives validated arguments and the active <code>RunContext</code>, then returns a customized <code>RunAction</code> with preview artifacts or metadata.
    </ApiField>
    <ApiField name="sync_execution" type={'Literal["inline", "thread"] | None'} defaultValue="None">
      Override synchronous execution for this tool; <code>None</code> inherits the executing agent's default.
      Standalone tools default to inline execution. Async callables are awaited directly in either mode.
    </ApiField>
    <ApiField name="validate_output" type="bool" defaultValue="False">Check the returned value against the advertised schema.</ApiField>
    <ApiField name="repair_output" type="Callable[[Any], Any] | None" defaultValue="None">Transform an invalid result once, then check it again. Requires output validation.</ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Raises">
  <ApiFields ariaLabel="Tool errors">
    <ApiField name="ValueError | TypeError">
      Callable inspection, type-hint resolution, or explicit schema normalization can fail during construction.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

### Tool.from_callable

<ApiReference
  kind="classmethod"
  path="protolink.tools.Tool.from_callable"
  signature={`Tool.from_callable(
    func: Callable[..., Any],
    *,
    name: str | None = None,
    description: str | None = None,
    input_schema: dict[str, Any] | None = None,
    output_schema: Any | None = None,
    tags: list[str] | None = None,
    examples: list[Any] | None = None,
    capabilities: Collection[str] | None = None,
    action_builder: ActionBuilder | None = None,
    sync_execution: Literal["inline", "thread"] | None = None,
    validate_output: bool = False,
    repair_output: Callable[[Any], Any] | None = None,
) -> Tool`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/tool.py"
>

Create a reusable tool from a synchronous or asynchronous callable. The default name is the function name, or the class name for a callable object. The default description is its cleaned docstring, falling back to <code>Call &lt;name&gt;.</code>. Explicit metadata takes precedence; missing input and output schemas use the same type-hint inference as the constructor. <code>agent.add_tool(func)</code> calls this factory automatically for ordinary callables; use it explicitly when adding metadata overrides or sharing a preconfigured tool.

<ApiSection title="Parameters"><ApiFields ariaLabel="Tool from_callable parameters">
  <ApiField name="func" type="Callable[..., Any]" required>Original callable retained as <code>tool.func</code>. The factory does not replace or execute it.</ApiField>
  <ApiField name="name, description" type="str | None" defaultValue="None">Optional public metadata overrides. All arguments after <code>func</code> are keyword-only.</ApiField>
  <ApiField name="input_schema, output_schema, tags, examples, capabilities, action_builder, sync_execution, validate_output, repair_output">The same schema, discovery, permission, preview and execution options accepted by the explicit constructor.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Returns"><ApiFields ariaLabel="Tool from_callable return value">
  <ApiField name="tool" type="Tool">A tool ready for <code>agent.add_tool()</code>, with inferred schemas and unchanged validation behavior.</ApiField>
</ApiFields></ApiSection>

<ApiSection title="Raises"><ApiFields ariaLabel="Tool from_callable errors">
  <ApiField name="TypeError">The input is not callable, its signature cannot be inspected, or its explicit or inferred name is not a string.</ApiField>
  <ApiField name="ValueError">The tool name is empty or whitespace-only, or signature inspection or explicit schema normalization fails.</ApiField>
</ApiFields></ApiSection>

</ApiReference>

```python
from protolink import Tool


def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


add_tool = Tool.from_callable(add, tags=["math"])
agent.add_tool(add_tool)
# The same definition can also be registered on another agent.
```

### Tool.validate_args

<ApiReference
  kind="method"
  path="protolink.tools.Tool.validate_args"
  signature={`validate_args(
    kwargs: dict[str, Any] | None,
) -> dict[str, Any]`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/tool.py#L140"
>

Validate proposed keyword arguments with the normalized input schema, wrapped callable signature and resolved type hints. Custom execution paths can call this method to perform the same coercion as `Tool.__call__()` before preparing policy metadata.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="Tool validate_args parameters">
    <ApiField name="kwargs" type="dict[str, Any] | None" required>
      Untrusted argument mapping. <code>None</code> becomes an empty dictionary and the supplied mapping is copied before coercion.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="Tool validate_args return value">
    <ApiField name="arguments" type="dict[str, Any]">
      Validated mapping containing any safe scalar conversions or reconstructed annotated objects.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Raises">
  <ApiFields ariaLabel="Tool validate_args errors">
    <ApiField name="ValueError">
      Schema violations, missing or unexpected fields, incompatible values and annotation-validation failures.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

### Tool.__call__

<ApiReference
  kind="async method"
  path="protolink.tools.Tool.__call__"
  signature={`async __call__(
    **kwargs: Any,
) -> Any`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/tool.py#L149"
>

Validate keyword arguments and invoke the wrapped Python callable. A synchronous result is returned from the coroutine immediately; an awaitable result is awaited before returning.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="Tool call parameters">
    <ApiField name="**kwargs" type="Any">
      Values accepted by the generated or explicit input schema and the callable signature.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="Tool call return value">
    <ApiField name="result" type="Any">
      Direct or awaited result from <code>func</code>, checked against <code>output_schema</code> when <code>validate_output=True</code>.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Raises">
  <ApiFields ariaLabel="Tool call errors">
    <ApiField name="ValueError">
      Argument validation fails before user code executes.
    </ApiField>
    <ApiField name="callable error">
      Exceptions from the wrapped function propagate unchanged.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Direct invocation">
  This method does not apply Agent policy or task controls by itself. Those surround the call in <code>Agent.call_tool_in_context()</code> and the task engine.
</ApiCallout>

</ApiReference>

### Tool.prepare_action

<ApiReference
  kind="async method"
  path="protolink.tools.Tool.prepare_action"
  signature={`async prepare_action(
    arguments: dict[str, Any],
    context: RunContext,
) -> RunAction`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/tool.py#L167"
>

Build the runtime action evaluated before this tool executes. Without a custom builder, the action has kind `tool.call`, the tool name and description, validated arguments as payload and the tool's declared capability set.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="Tool prepare_action parameters">
    <ApiField name="arguments" type="dict[str, Any]" required>
      Already validated keyword arguments proposed for execution.
    </ApiField>
    <ApiField name="context" type="RunContext" required>
      Active run identity, permissions, session, cancellation and budget context supplied to a custom builder.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="Tool prepare_action return value">
    <ApiField name="action" type="RunAction">
      Domain-neutral policy action. A sync or async custom builder may add metadata or preview artifacts, but the tool's required capabilities are merged back into the result.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Raises">
  <ApiFields ariaLabel="Tool prepare_action errors">
    <ApiField name="TypeError">
      The configured <code>action_builder</code> does not return <code>RunAction</code>.
    </ApiField>
    <ApiField name="builder error">
      Exceptions raised by the application builder propagate to the execution layer.
    </ApiField>
    <ApiField name="ToolRejectedError">
      Explicit no-change preparation rejection. Model-driven inference returns bounded correction feedback before approval or execution; direct tool tasks retain their structured rejection behavior.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

All tools are async callables from the caller's perspective and accept keyword arguments matching their input schema:

```python
# Tools are invoked with keyword arguments
result = await tool(location="Tokyo", units="celsius")
```

---

## Built-in Tools

ProtoLink provides optional web search/fetch, calculator/clock, process/shell/Git, user feedback,
filesystem, storage, HTTP, document, database, calendar and email tools. Register the factories on
any Agent and supply the resources, backends and policies your application needs.

See [Built-in Tools](builtin-tools.md) for the complete catalog, generated calls, configuration,
authentication, limits and examples. The [Built-in Agents](builtin-agents.md) page documents the
small agent presets that compose these capabilities.

## Native Tools

**Native tools** are regular Python callables that you register on an agent. They are exposed over the transport so that other agents (or clients) can invoke them.

### Registering Native Tools

Pass an existing function to `agent.add_tool()` or decorate a function with `@agent.tool`. Both infer the public name, cleaned docstring and schemas from the callable:

```python
from protolink import Agent, AgentCard

agent_card = AgentCard(url="runtime://calculator", name="calculator_agent", description="Agent with math tools")
agent = Agent(card=agent_card, transport="runtime", verbosity=0)


def add(a: int, b: int) -> int:
    """Add two integers and return the result."""
    return a + b


agent.add_tool(add)


@agent.tool()
async def multiply(a: float, b: float) -> float:
    """Multiply two numbers and return the result."""
    return a * b


print(agent.sync.call_tool("add", a=2, b=3))  # 5

# Inferred Schemas:
# input_schema: {
#     "type": "object",
#     "properties": {
#         "a": {"type": "integer"},
#         "b": {"type": "integer"}
#     },
#     "required": ["a", "b"],
#     "additionalProperties": False
# }
# output_schema: {"type": "integer"}
```

Synchronous functions, asynchronous functions, bound methods and callable objects can all be passed directly to `add_tool()`. To reuse `add` on another agent, call `other_agent.add_tool(add)`. Registration inspects the callable without executing it; the registered wrapper is available as `agent.tools["add"]`.

Existing `Tool`, built-in, MCP and custom tool objects retain their metadata and behavior when passed to `add_tool()`. For explicit schemas, tags, capabilities, or approval previews, create a configured `Tool.from_callable(add, ...)` first. See [Agent.add_tool](agent.md#agentadd_tool) for replacement rules.

### Agent.tool

<ApiReference
  kind="method"
  path="protolink.agents.Agent.tool"
  signature={`tool(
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
) -> ToolCallableT | Callable[[ToolCallableT], ToolCallableT]`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/agents/mixins.py#L783"
>

Wrap a Python callable in `Tool`, register it immediately on this Agent and synchronize the corresponding advertised `AgentSkill`. The decorated name remains bound to the original function and retains its type signature, while the runtime wrapper is available through `agent.tools[name]`. `ToolCallableT` represents the decorated callable's type. Bare decoration, empty parentheses, explicit keywords and the existing `@agent.tool("name", "description")` form are supported.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="Agent tool decorator parameters">
    <ApiField name="name" type="str | ToolCallableT | None" defaultValue="None">
      Stable public identifier, inferred from the function name when omitted. Bare decoration passes the callable here. Reusing an existing runtime name replaces the tool and its matching skill.
    </ApiField>
    <ApiField name="description" type="str | None" defaultValue="None">
      Selection guidance shown to the LLM and discovery clients. Defaults to the cleaned docstring, or <code>Call &lt;name&gt;.</code> when the function has none. Include the operation's purpose, prerequisites and relevant side effects in your docstring or explicit description.
    </ApiField>
    <ApiField name="input_schema" type="dict[str, Any] | None" defaultValue="None">
      Explicit JSON Schema or legacy field map. <code>None</code> infers a schema from the decorated function's signature and type hints.
    </ApiField>
    <ApiField name="output_schema" type="dict[str, Any] | None" defaultValue="None">
      Explicit result schema. <code>None</code> infers it from the return annotation. Enforcement is opt-in.
    </ApiField>
    <ApiField name="tags" type="list[str] | None" defaultValue="None">
      Discovery labels copied to the generated <code>AgentSkill</code>.
    </ApiField>
    <ApiField name="examples" type="list[Any] | None" defaultValue="None">
      Representative examples copied to the skill card.
    </ApiField>
    <ApiField name="capabilities" type="list[str] | tuple[str, ...] | set[str] | None" defaultValue="None">
      Authority required before Agent execution. The wrapper normalizes non-empty values and merges them into every prepared action.
    </ApiField>
    <ApiField name="action_builder" type="ActionBuilder | None" defaultValue="None">
      Optional sync or async builder for action metadata and approval-preview artifacts. It runs after argument validation and before policy evaluation.
    </ApiField>
    <ApiField name="sync_execution" type={'Literal["inline", "thread"] | None'} defaultValue="None">Override the agent's synchronous execution mode.</ApiField>
    <ApiField name="validate_output" type="bool" defaultValue="False">Check results against the declared or inferred schema.</ApiField>
    <ApiField name="repair_output" type="Callable[[Any], Any] | None" defaultValue="None">Transform an invalid result once when validation is enabled.</ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="Agent tool decorator return value">
    <ApiField name="function or decorator" type="ToolCallableT | Callable[[ToolCallableT], ToolCallableT]">
      Bare decoration returns the original function; the configured form returns a decorator that registers and returns it unchanged. Direct Python calls bypass Agent authorization and approvals.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Registration timing">
  Registration occurs when Python evaluates the decorated function definition, not when the tool is first called. In <code>skills="auto"</code> mode the Agent card is updated at the same time.
</ApiCallout>

</ApiReference>

### JSON Schema and Runtime Validation

Tool schemas are first-class JSON Schema objects. Native tools infer nested schemas from Python type hints, dataclasses, enums, typed dictionaries and Pydantic models. Before execution, Protolink validates and lightly coerces tool arguments against the schema, then applies Python annotation validation where available.

```python
from pydantic import BaseModel, Field


class BookingRequest(BaseModel):
    location: str
    guests: int = Field(gt=0)


@agent.tool(
    name="book_hotel",
    description="Book a hotel",
    examples=[{"booking": {"location": "Athens", "guests": 2}}],
)
async def book_hotel(booking: BookingRequest) -> dict[str, str]:
    return {"location": booking.location, "status": "confirmed"}
```

The inferred input schema is a JSON Schema object with a nested `booking` property. Runtime calls such as `{"booking": {"location": "Athens", "guests": "2"}}` are coerced before the function receives a `BookingRequest` instance. Missing required fields, unexpected fields, invalid enums and incompatible scalar values fail validation before reaching user code. Inference reports these as no-change rejections; direct `Tool` validation raises `ValueError`.

### Validate tool outputs

Suppose a supplier returns the text “unavailable” where your checkout expects
a number. Enable `validate_output` on the price lookup to catch that response
before an agent uses it in a total.

```python
from protolink import Agent, ToolOutputError

shop = Agent(name="shop")
prices = {"mug": 12.50, "tea": "unavailable"}


@shop.tool(validate_output=True)
def get_price(product_id: str) -> float:
    """Look up the unit price in dollars."""
    return prices[product_id]


assert shop.sync.call_tool("get_price", product_id="mug") == 12.50
try:
    shop.sync.call_tool("get_price", product_id="tea")
except ToolOutputError as error:
    assert error.to_dict()["code"] == "invalid_tool_output"
    print(error.reason)
```

The decorator preserves the Python function. Call through the agent or a
`Tool` wrapper to apply the contract. `Tool.from_callable` and `PreparedTool`
accept the same options. The agent checks the value returned by a custom
`Tool.__call__` or `execute_authorized` implementation too. By default output
schemas describe results and validation is off.

Inference reports omit tool results unless you set `expose_tool_results=True`
on the executing agent. This includes prepared tools. Keep sensitive values
out of any progress events you emit yourself.

Set `output_schema` to override the return annotation. ProtoLink checks the JSON
representation. Calling a `Tool` directly or using a standalone, non-durable
`agent.call_tool()` preserves the Python value. Tasks, model history, simulations
and saved reports use the checked JSON. For Pydantic models, the inferred
contract respects serialization aliases and excludes fields marked `exclude=True`.
This also applies to models nested in an output field map. JSON object keys
must remain distinct after encoding. For example, a checked result containing
both `1` and `"1"` as keys in the same dictionary fails validation.

Numeric strings fail a number check. Supported checks include nested objects and arrays,
required fields, unions, nulls, enums, constants, ranges, lengths and patterns.
`format` is descriptive. Local `$defs` references can include additional constraints.
A missing contract, recursive reference or unsupported assertion such as
`uniqueItems` raises a configuration error at registration. Materialize iterators
before returning them so validation can inspect the result without consuming it.

**Handle a failed check.** Look for `invalid_tool_output` in `result.error["code"]`
and the failed receipt in `result.tool_evidence`. The diagnostic omits the returned
value. A write may already have taken effect, so the runtime stops before the next
task part without spending a model correction or retrying the operation.
Failed calls cannot supply [citations](citations.md).

**Repair once.** If a known data conversion is safe, pass a sync or async callback
such as `@shop.tool(validate_output=True, repair_output=float)`. It receives the
invalid result once. Keep the callback free of side effects. A raised exception
or another invalid result produces `ToolOutputError`. When reloading an agent,
reconnect callbacks with `Agent.from_dict(data, output_repairs={"get_price": float})`.

**Reload a prepared tool.** When saving an agent, ProtoLink records the tool
contract. For prepared tools, tools with an `action_builder` and custom
executors, pass the configured tools back in with
`Agent.from_dict(data, tools=[prepared_tool])`. The same option works with
`Agent.from_yaml_string`. Reloading fails if a required tool is missing or its
declaration differs. Re-export older configurations from the original agent
to include this requirement.

**Resume a durable run.** The checkpoint tracks the enforced output schema and
whether a repair callback is configured. Bump `execution_version` when changing the
callback implementation. For an uncertain write, verify the external outcome first.
`agent.reconcile(run_id, action_id, result=verified_value)` checks that value
against the contract without invoking either callback or tool. If validation fails,
the action stays unresolved. After a successful resume, the tool receipt
and any citations of that result carry `reconciled=True`. The original
failure remains in the event history.

[Simulation](testing.md) checks the final fixture value without invoking your tool
or its repair callback. Try `python examples/tool_contracts.py` or
[inspect tool declarations](cli.md#inspect-tool-contracts) from the command line.

### Schema helper API

The helpers below are public for applications that build custom tool wrappers or want to inspect exactly what `Tool` will infer.

#### normalize_schema

<ApiReference
  kind="function"
  path="protolink.tools.normalize_schema"
  signature={`normalize_schema(
    schema: Any,
    title: str | None = None,
) -> dict[str, Any]`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/schema.py#L206"
>

Normalize a full JSON Schema, a Pydantic model, a Python annotation, or a legacy `{field: type}` map into one JSON Schema dictionary. Object schemas receive stable defaults for `properties`, `required` and `additionalProperties` and local `$ref` definitions are inlined for provider portability.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="normalize_schema parameters">
    <ApiField name="schema" type="Any" required>
      Supported schema representation. <code>None</code> becomes an empty closed object schema; dictionaries that already look like JSON Schema are copied before normalization.
    </ApiField>
    <ApiField name="title" type="str | None" defaultValue="None">
      Optional title written onto the returned top-level schema.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="normalize_schema return value">
    <ApiField name="schema" type="dict[str, Any]">
      New normalized schema dictionary. The input dictionary is not mutated.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

#### infer_input_schema

<ApiReference
  kind="function"
  path="protolink.tools.infer_input_schema"
  signature={`infer_input_schema(
    func: Callable[..., Any],
    *,
    title: str,
) -> dict[str, Any]`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/schema.py#L266"
>

Inspect a callable and build a closed object schema for its named parameters. `self`, `cls`, `*args` and `**kwargs` are omitted; parameters without Python defaults become required and parameters with defaults include that value in their property schema.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="infer_input_schema parameters">
    <ApiField name="func" type="Callable[..., Any]" required>
      Function whose signature and resolved type hints describe tool input.
    </ApiField>
    <ApiField name="title" type="str" required>
      Required schema title, normally derived from the tool name.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="infer_input_schema return value">
    <ApiField name="schema" type="dict[str, Any]">
      JSON Schema object with <code>additionalProperties=False</code>.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

#### infer_output_schema

<ApiReference
  kind="function"
  path="protolink.tools.infer_output_schema"
  signature={`infer_output_schema(
    func: Callable[..., Any],
    *,
    title: str,
) -> dict[str, Any]`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/schema.py#L299"
>

Convert a callable's resolved return annotation to JSON Schema. Missing or unresolvable annotations produce a permissive schema rather than inspecting or executing the function.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="infer_output_schema parameters">
    <ApiField name="func" type="Callable[..., Any]" required>
      Callable whose return type should be advertised.
    </ApiField>
    <ApiField name="title" type="str" required>
      Title added to the returned schema.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="infer_output_schema return value">
    <ApiField name="schema" type="dict[str, Any]">
      JSON Schema describing the annotated return value.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

#### validate_tool_args

<ApiReference
  kind="function"
  path="protolink.tools.validate_tool_args"
  signature={`validate_tool_args(
    args: dict[str, Any] | None,
    input_schema: dict[str, Any] | None,
    *,
    type_hints: dict[str, Any] | None = None,
    signature: inspect.Signature | None = None,
) -> dict[str, Any]`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/schema.py#L478"
>

Validate and coerce untrusted keyword arguments before tool code runs. JSON Schema validation happens first, Python signature checks catch missing and unexpected fields next and resolved annotations can finally reconstruct typed values through Pydantic `TypeAdapter`.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="validate_tool_args parameters">
    <ApiField name="args" type="dict[str, Any] | None" required>
      Proposed arguments. <code>None</code> is normalized to an empty dictionary and the caller's mapping is copied.
    </ApiField>
    <ApiField name="input_schema" type="dict[str, Any] | None" required>
      Schema used for structural validation and conservative coercion of strings, numbers, booleans, arrays and nested objects.
    </ApiField>
    <ApiField name="type_hints" type="dict[str, Any] | None" defaultValue="None">
      Resolved annotations keyed by parameter name. When supplied, matching values are validated and reconstructed after schema checks.
    </ApiField>
    <ApiField name="signature" type="inspect.Signature | None" defaultValue="None">
      Callable signature used to detect required and unexpected keyword fields. A callable accepting <code>**kwargs</code> permits additional names.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="validate_tool_args return value">
    <ApiField name="arguments" type="dict[str, Any]">
      New validated mapping, potentially containing coerced scalars or reconstructed annotated objects.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Raises">
  <ApiFields ariaLabel="validate_tool_args errors">
    <ApiField name="ValueError">
      Schema violations, missing fields, unexpected fields, incompatible scalar values, invalid enums or constants and annotation-validation failures.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

### Capabilities And Approval

Declare capabilities for operations that should participate in runtime policy. Capability names are extensible strings rather than a fixed coding or filesystem taxonomy.

```python
from protolink import Agent, ApprovalDecision, CapabilityPolicy


async def approve(request, context):
    return ApprovalDecision(approved=True, request_id=request.request_id)


agent = Agent(
    card,
    policy=CapabilityPolicy({"records.write": "require_approval"}),
    approval_handler=approve,
)


@agent.tool(
    name="publish_record",
    description="Publish one record",
    capabilities=["records.write"],
)
async def publish_record(record_id: str) -> dict[str, str]:
    return {"record_id": record_id, "status": "published"}
```

Policy is evaluated after argument validation and immediately before the callable runs. See [Runtime](runtime.md#capability-policy) for wildcard rules, `RunContext.permissions`, approval handlers and preview artifacts.

Use `agent.call_tool_in_context(name, context, **arguments)` to supply explicit per-run permissions and approval context. `agent.call_tool()` and `agent.sync.call_tool()` create a fresh context and return the raw result. These direct calls do not register a task or create its lifecycle, telemetry and persistence records; use `run_task(Task.create_tool_call(...))` when the full task boundary is needed.

### Tool Cancellation

Tools invoked by a running task participate in that task's live cancellation automatically. Protolink checks the token before authorization, before calling the tool and after the awaited result returns. It also cancels the owning task, so an async tool normally receives `asyncio.CancelledError` at its current `await` point.

```python
@agent.tool(name="build_report", description="Build a report in stages")
async def build_report() -> str:
    data = await load_data()
    report = await render_report(data)
    await commit_report(report)
    return "committed"
```

Cancellation can interrupt the first two awaits, but it cannot undo a commit that an external system already accepted. Side-effecting tools should therefore delay irreversible commits, use transactional APIs, or forward cancellation to a subprocess or remote service that supports it.

Synchronous Python tools cannot be forcibly stopped safely. If they run on the event-loop thread, the cancellation request is processed only after they return. If an application moves them to a worker thread, the event loop remains responsive but the thread itself may continue. These limits are why Protolink defines cancellation as best-effort rather than a rollback guarantee.

### When to Use Native Tools

Native tools are ideal for:

- **Business logic**: Domain-specific operations like order processing, data validation
- **Data access**: Database queries, API calls, file operations
- **Computation**: Complex calculations, data transformations
- **System integration**: Interacting with internal services

---

## Tool Tags

Tools can be categorized using tags for better organization and discovery:

```python
@agent.tool(name="calculate", description="Performs arithmetic calculations", tags=["math", "utility"])
async def calculate(operation: str, a: float, b: float) -> float:
    """Perform basic arithmetic operations."""
    if operation == "add":
        return a + b
    elif operation == "subtract":
        return a - b
    elif operation == "multiply":
        return a * b
    elif operation == "divide":
        if b == 0:
            raise ValueError("Cannot divide by zero")
        return a / b
    else:
        raise ValueError(f"Unsupported operation: {operation}")


@agent.tool(name="search_documents", description="Search internal documents", tags=["search", "documents", "rag"])
async def search_documents(query: str, limit: int = 10) -> list[dict]:
    """Search the document database."""
    # Implementation here
    pass
```

Tags are automatically propagated to the agent's skills and can be used for:

- **Filtering**: Find tools by category
- **Discovery**: Help users understand available capabilities
- **Organization**: Group related tools together

---

## MCP Tools

Protolink integrates seamlessly with **MCP (Model Context Protocol)** servers, allowing you to use tools from external MCP-compatible services as if they were native tools.

### What is MCP?

The [Model Context Protocol](https://modelcontextprotocol.io/) is an open standard for connecting AI assistants to external tools and data sources. MCP servers can be:

- Local Python scripts running as subprocesses
- Remote web services exposing Streamable HTTP or legacy SSE endpoints
- Third-party tool providers

### MCPToolAdapter

The `MCPToolAdapter` class connects to MCP servers and exposes their tools as callables compatible with Protolink's `BaseTool` protocol.

#### Supported Transports

| Transport | Description | Use Case |
|-----------|-------------|----------|
| `stdio` | Local subprocess via stdin/stdout | Local Python/Node.js MCP servers |
| `streamable_http` | Streamable HTTP | Remote MCP web services |
| `sse` | Legacy Server-Sent Events over HTTP | Older MCP web services |

#### Constructor

<ApiReference
  kind="class"
  path="protolink.tools.adapters.MCPToolAdapter"
  signature={`class MCPToolAdapter(
    transport: str = "stdio",
    *,
    command: str | None = None,
    args: list[str] | None = None,
    url: str | None = None,
    headers: dict[str, str] | None = None,
)`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/adapters/mcp_adapter.py#L96"
>

Store the connection configuration for an MCP server and provide discovery and wrapping helpers. Construction does not open a subprocess, network connection, or MCP session. Each operation initializes its own session unless a managed `adapter.session()` context is active.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="MCPToolAdapter constructor parameters">
    <ApiField name="transport" type="str" defaultValue={'"stdio"'}>
      MCP client transport: <code>"stdio"</code>, <code>"streamable_http"</code>, or legacy <code>"sse"</code>.
    </ApiField>
    <ApiField name="command" type="str | None" defaultValue="None">
      Executable launched for <code>stdio</code>, such as <code>"python"</code>, <code>"node"</code>, or an MCP server binary. It is required when the first stdio operation runs.
    </ApiField>
    <ApiField name="args" type="list[str] | None" defaultValue="None">
      Arguments passed unchanged to the stdio command. <code>None</code> becomes an empty list.
    </ApiField>
    <ApiField name="url" type="str | None" defaultValue="None">
      Endpoint URL required for either HTTP transport.
    </ApiField>
    <ApiField name="headers" type="dict[str, str] | None" defaultValue="None">
      Headers forwarded by the selected HTTP client, commonly for authentication. <code>None</code> becomes an empty dictionary.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Raises">
  <ApiFields ariaLabel="MCPToolAdapter errors">
    <ApiField name="ImportError">
      Importing <code>protolink.tools.adapters</code> fails when the optional MCP dependency is unavailable. Install <code>protolink[mcp]</code>.
    </ApiField>
    <ApiField name="ValueError">
      Discovery or invocation raises for an unknown transport, missing stdio command, or missing HTTP URL. Configuration is validated lazily, not by the constructor.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Session lifetime">
  By default, each uncached discovery or tool invocation opens and closes its own session. Use <code>async with adapter.session()</code> to share one connection across discovery and registered tools. Await all calls before leaving the context; open and close it in the same task. Nested contexts and calls from another event loop are rejected. Tool calls are never automatically retried.
</ApiCallout>

</ApiReference>

---

### Connecting to MCP Servers

#### Streamable HTTP and connection reuse

```python
from protolink.tools.adapters import MCPToolAdapter

adapter = MCPToolAdapter(
    "streamable_http",
    url="https://example.com/mcp",
    headers={"Authorization": "Bearer token"},
)
async with adapter.session():
    await agent.add_mcp(adapter, include=["search"], prefix="remote_")
    result = await agent.call_tool("remote_search", query="agent protocols")
```

The context owns the initialized session and closes it on exit, including on failure
or cancellation. Native wrappers and `wrap_tool()` adapters share their parent's
managed connection. Outside the context, they return to per-operation sessions.
Discovery follows all `tools/list` pages and caches the complete list; use
`await adapter.list_tools_async(refresh=True)` to refresh it.

For per-operation connections, use the agent helper directly:

```python
await agent.add_mcp(transport="streamable_http", url="https://example.com/mcp")
```

Omitting `transport` with a URL retains legacy SSE behavior. The blocking
`agent.sync.add_mcp(...)` accepts the same options.

#### Results, schemas and errors

The adapter follows the [MCP tool result contract](https://modelcontextprotocol.io/specification/2025-11-25/server/tools).

| Response | Python return value |
| --- | --- |
| One plain text block without metadata or structured content | `str`, including an empty string |
| Empty content without other data | `None` |
| Structured data, multiple blocks, non-text content, or metadata | Serializable dictionary with the complete MCP fields |
| `isError=True` | Raises `MCPToolError` |

Rich results preserve `content`, `structuredContent`, `_meta`, annotations, extension
fields and null values. Access structured data through `result["structuredContent"]`.
An empty structured object remains a structured result. Images, audio, resource links,
and embedded resources retain their original content blocks.

Discovered tools retain their original input and output schemas, including nullable
unions and local references. MCP arguments use JSON Schema validation without native
Python coercion or changes to `additionalProperties`. `output_schema` describes the
MCP `structuredContent` field, not the surrounding result dictionary. The MCP SDK
validates structured outputs against the server's schema.

```python
from protolink.tools.adapters import MCPToolError

try:
    result = await agent.call_tool("remote_search", query="agent protocols")
except MCPToolError as error:
    print(error.tool_name, error.result)  # Complete failed MCP result
```

Direct calls raise `MCPToolError`; the existing task runtime records a failed tool
output and convenience inference follows its existing failure behavior. No failed
call is silently converted into successful text or automatically resubmitted.

#### Local MCP Server (stdio)

Connect to a local MCP server running as a Python script:

```python
from protolink.tools.adapters import MCPToolAdapter

# Connect to a local MCP server
adapter = MCPToolAdapter(transport="stdio", command="python", args=["path/to/mcp_server.py"])

# Or with a Node.js server
adapter = MCPToolAdapter(transport="stdio", command="node", args=["path/to/mcp_server.js"])
```

#### Remote MCP Server (SSE)

Connect to a remote MCP server over HTTP:

```python
from protolink.tools.adapters import MCPToolAdapter

# Connect to a remote MCP server
adapter = MCPToolAdapter(transport="sse", url="http://localhost:8080/sse")

# With authentication
adapter = MCPToolAdapter(
    transport="sse", url="https://api.example.com/mcp/sse", headers={"Authorization": "Bearer your-api-token"}
)
```

---

### Discovering Tools

#### list_tools()

Retrieve all available tools from the MCP server as dictionaries:

```python
tools = adapter.list_tools()

for tool in tools:
    print(f"Tool: {tool['name']}")
    print(f"  Description: {tool['description']}")
    print(f"  Input Schema: {tool['input_schema']}")
    print(f"  Input Types: {tool['input_types']}")
    print(f"  Callable: {tool['callable']}")
```

The returned dictionaries contain the MCP name, description, original input and output schemas, a shallow Python input-type mapping and a synchronous callable. Nullable, union, referenced and unsupported types use `Any` in the inspection mapping; validation still uses the original JSON Schema. See [`MCPToolAdapter.list_tools`](#mcptooladapterlist_tools) for caching and event-loop behavior.

#### get_tools()

Retrieve all tools as `BaseTool`-compatible objects:

```python
base_tools = adapter.get_tools()

for tool in base_tools:
    print(f"{tool.name}: {tool.description}")
    print(f"  Input Schema: {tool.input_schema}")
    # e.g., {"type": "object", "properties": {"location": {"type": "string"}}}
```

**Returns** a list of native Protolink `Tool` instances. Each tool:

- Has `name`, `description`, `input_schema` populated from the MCP server
- Has `tags=["mcp"]` to identify it as an MCP-sourced tool
- Can be directly registered on a Protolink agent via `agent.add_tool()`

#### print_tools()

Display all available tools in a human-readable format:

```python
adapter.print_tools()
```

**Output:**
```
🛠 Available MCP Tools:

🔹 Name       : add
   Description: Add two integers.
   Input Schema: {'properties': {'a': {'type': 'integer'}, 'b': {'type': 'integer'}}, ...}
   Input Types : {'a': <class 'int'>, 'b': <class 'int'>}

🔹 Name       : greet
   Description: Greet a person by name.
   Input Schema: {'properties': {'name': {'type': 'string'}}, ...}
   Input Types : {'name': <class 'str'>}
```

---

### Invoking Tools

There are multiple ways to invoke MCP tools, depending on whether you need synchronous or asynchronous execution:

#### Method 1: get_callable() - Synchronous Callable

Get a **synchronous** callable for a specific tool. Best for quick scripts and non-async contexts:

```python
# Get the synchronous callable
add = adapter.get_callable("add")

# Invoke with keyword arguments (no await needed)
result = add(a=5, b=7)
print(result)  # "12"
```

:::note[Sync vs Async]

`get_callable()` returns a synchronous function that uses `asyncio.run()` internally. This is simple but cannot be used inside an existing async context (it would cause a nested event loop error).

:::
#### Method 2: get_tools() - Native Protolink Tools (Async)

Get all tools as native Protolink `Tool` objects with **async** `__call__` methods:

```python
import asyncio

# Get all tools as native Tool objects
tools = adapter.get_tools()

# Find a specific tool
multiply = next(t for t in tools if t.name == "multiply")

# Invoke asynchronously
result = asyncio.run(multiply(a=5, b=7))
print(result)  # "35"
```

This is the **recommended approach** for:
- Registering tools on Protolink agents
- Using tools in async contexts
- Avoiding nested event loop issues

:::tip[Agent Integration]

`get_tools()` returns `Tool` objects that can be directly registered via `agent.add_tool(tool)`. The agent's async runtime will properly await tool calls.

:::
#### Method 3: wrap_tool() - Single BaseTool Instance

Wrap a specific tool as a `BaseTool`-compatible object:

```python
# Wrap the tool
add_tool = adapter.wrap_tool("add")

# Access metadata
print(add_tool.name)  # "add"
print(add_tool.description)  # "Add two integers."
print(add_tool.input_schema)  # {"type": "object", "properties": {"a": {"type": "integer"}}, ...}

# Invoke asynchronously
import asyncio

result = asyncio.run(add_tool(a=5, b=7))
print(result)  # "12"
```

#### Method 4: Via list_tools() Callable

Use the **synchronous** callable directly from the tool dictionary:

```python
tools = adapter.list_tools()

# Find the tool you want
add_tool = next(t for t in tools if t["name"] == "add")

# Invoke it (synchronous)
result = add_tool["callable"](a=5, b=7)
print(result)  # "12"
```

:::warning[Sync Callable Limitation]

The `callable` in `list_tools()` is synchronous and cannot be used inside an async context. For async usage, use `get_tools()` instead.

:::
---

### Registering MCP Tools on Agents

Once you have MCP tools, you can register them on a Protolink agent:

```python
from protolink.agents import Agent
from protolink.models import AgentCard
from protolink.tools.adapters import MCPToolAdapter

# Create the agent
agent_card = AgentCard(url="http://localhost:8020", name="mcp_agent", description="Agent with MCP tools")
agent = Agent(card=agent_card, transport="http")

# Connect to MCP server
adapter = MCPToolAdapter(transport="stdio", command="python", args=["mcp_server.py"])

# Get all tools as native Protolink Tool objects
mcp_tools = adapter.get_tools()

# Register each tool with the agent
for tool in mcp_tools:
    agent.add_tool(tool)
```

:::tip[Native Tool Integration]

`get_tools()` returns native Protolink `Tool` objects with `tags=["mcp"]`, making them fully compatible with the agent system. No additional wrapping is needed.

:::
---

### Complete Example

Here's a complete example showing how to create an MCP server and use it with Protolink:

The `protolink[mcp]` extra uses MCP SDK 2.2 or newer. Server examples use
`MCPServer`, the SDK 2 replacement for `FastMCP`. Python SDK fields use snake_case;
ProtoLink's rich result dictionaries retain the MCP wire names, including
`structuredContent` and `isError`. In server tools, raise
`mcp.server.mcpserver.exceptions.ToolError` for an expected error whose message
should reach the caller; the SDK hides the details of unexpected exceptions.

#### MCP Server (mcp_server.py)

```python
from mcp.server.mcpserver import MCPServer

# Create the MCP server
mcp = MCPServer(name="math-tools", instructions="Simple MCP server with math tools")


@mcp.tool()
def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


@mcp.tool()
def multiply(a: int, b: int) -> int:
    """Multiply two integers."""
    return a * b


@mcp.tool()
def greet(name: str) -> str:
    """Greet a person by name."""
    return f"Hello, {name}! 👋"


if __name__ == "__main__":
    mcp.run()
```

#### Protolink Client

```python
from protolink.tools.adapters import MCPToolAdapter

# Connect to the MCP server
adapter = MCPToolAdapter(transport="stdio", command="python", args=["mcp_server.py"])

# Discover available tools
print("Available tools:")
adapter.print_tools()

# Get tools as BaseTool objects
tools = adapter.get_tools()
print(f"\nFound {len(tools)} tools")

# Use the add tool
add = adapter.get_callable("add")
result = add(a=10, b=20)
print(f"\n10 + 20 = {result}")

# Use the greet tool
greet = adapter.get_callable("greet")
message = greet(name="World")
print(f"\n{message}")
```

**Output:**
```
Available tools:

🛠 Available MCP Tools:

🔹 Name       : add
   Description: Add two integers.
   ...

🔹 Name       : multiply
   Description: Multiply two integers.
   ...

🔹 Name       : greet
   Description: Greet a person by name.
   ...

Found 3 tools

10 + 20 = 30

Hello, World! 👋
```

---

## MCPToolAdapter API Reference

### MCPToolAdapter.list_tools

<ApiReference
  kind="method"
  path="protolink.tools.adapters.MCPToolAdapter.list_tools"
  signature={`list_tools(
    *,
    refresh: bool = False,
) -> list[dict]`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/adapters/mcp_adapter.py#L283"
>

Discover tools synchronously and return metadata dictionaries. The first call opens an MCP session and caches the resulting list; later calls return the cached list object unless `refresh=True`.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="MCPToolAdapter list_tools parameters">
    <ApiField name="refresh" type="bool" defaultValue="False">
      Bypass cached discovery and replace it with a fresh server response.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="MCPToolAdapter list_tools result">
    <ApiField name="name" type="str">
      MCP tool identifier.
    </ApiField>
    <ApiField name="description" type="str">
      Server-provided description, normalized to an empty string when absent.
    </ApiField>
    <ApiField name="input_schema" type="dict[str, Any]">
      Original MCP <code>inputSchema</code>, or an empty dictionary.
    </ApiField>
    <ApiField name="input_types" type="dict[str, type]">
      Shallow mapping from top-level JSON Schema types to Python classes for display and introspection. Unsupported shapes become <code>Any</code>.
    </ApiField>
    <ApiField name="output_schema" type="dict | None">
      Original MCP output schema describing structuredContent, when supplied. The legacy <code>output</code> key is an alias for this value.
    </ApiField>
    <ApiField name="callable" type="Callable[..., Any]">
      Synchronous closure for this tool. It uses <code>asyncio.run()</code> and opens a new MCP session per invocation. Use async tool wrappers inside a managed session.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Raises">
  <ApiFields ariaLabel="MCPToolAdapter list_tools errors">
    <ApiField name="RuntimeError">
      Calling this synchronous method inside an active event loop fails because it uses <code>asyncio.run()</code>.
    </ApiField>
    <ApiField name="MCP or transport error">
      Subprocess startup, SSE connection, initialization, protocol and discovery failures propagate.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Mutable cache">
  The returned list and its dictionaries are the cached objects, not defensive copies. Treat them as read-only or use <code>refresh=True</code> to replace mutated cache state.
</ApiCallout>

</ApiReference>

### MCPToolAdapter.get_tool

<ApiReference
  kind="method"
  path="protolink.tools.adapters.MCPToolAdapter.get_tool"
  signature={`get_tool(
    tool_name: str,
) -> dict | None`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/adapters/mcp_adapter.py#L336"
>

Find one discovered metadata dictionary by exact name. This is a linear search over `list_tools()` and therefore uses its cache and synchronous event-loop constraints.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="MCPToolAdapter get_tool parameters">
    <ApiField name="tool_name" type="str" required>
      Exact case-sensitive MCP tool name.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="MCPToolAdapter get_tool return value">
    <ApiField name="tool" type="dict | None">
      Cached metadata dictionary when found; otherwise <code>None</code>.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

### MCPToolAdapter.get_tools

<ApiReference
  kind="method"
  path="protolink.tools.adapters.MCPToolAdapter.get_tools"
  signature={`get_tools() -> list[Tool]`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/adapters/mcp_adapter.py#L359"
>

Convert every discovered MCP definition into a native asynchronous `Tool`. Each call constructs a new wrapper list, while discovery metadata can come from the adapter cache.

<ApiSection title="Returns">
  <ApiFields ariaLabel="MCPToolAdapter get_tools return value">
    <ApiField name="tools" type="list[Tool]">
      Native tools with the original MCP input and output schemas and <code>tags=["mcp"]</code>. Async callables reuse an active managed session or open a session for the operation.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Recommended for Agent">
  Register these wrappers with <code>agent.add_tool()</code>. Their asynchronous call path is compatible with Agent execution and does not nest <code>asyncio.run()</code>.
</ApiCallout>

</ApiReference>

### MCPToolAdapter.get_callable

<ApiReference
  kind="method"
  path="protolink.tools.adapters.MCPToolAdapter.get_callable"
  signature={`get_callable(
    tool_name: str,
) -> Callable[..., Any]`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/adapters/mcp_adapter.py#L455"
>

Create a synchronous closure that invokes the named MCP tool. The name is not checked against discovery at construction; the MCP server validates it when the closure runs.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="MCPToolAdapter get_callable parameters">
    <ApiField name="tool_name" type="str" required>
      Tool identifier sent to <code>session.call_tool()</code>.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="MCPToolAdapter get_callable return value">
    <ApiField name="callable" type="Callable[..., Any]">
      Keyword-only synchronous wrapper returning plain text, an empty result, or a complete rich MCP result dictionary. Tool failures raise <code>MCPToolError</code>.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiCallout label="Event loops">
  The closure uses <code>asyncio.run()</code>. Do not call it from an asynchronous handler or notebook cell with an active event loop; use <code>get_tools()</code> there.
</ApiCallout>

</ApiReference>

### MCPToolAdapter.wrap_tool

<ApiReference
  kind="method"
  path="protolink.tools.adapters.MCPToolAdapter.wrap_tool"
  signature={`wrap_tool(
    tool_name: str,
) -> MCPToolAdapter`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/adapters/mcp_adapter.py#L543"
>

Discover one tool and return a new adapter configured to act as that asynchronous `BaseTool`. Connection settings and the metadata cache are shared by reference with the parent at wrapping time.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="MCPToolAdapter wrap_tool parameters">
    <ApiField name="tool_name" type="str" required>
      Exact tool name that must already be discoverable from the MCP server.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="MCPToolAdapter wrap_tool return value">
    <ApiField name="wrapped" type="MCPToolAdapter">
      New adapter with the MCP name, description, input schema and output schema. It shares the parent adapter's session context. Tags remain <code>None</code>.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Raises">
  <ApiFields ariaLabel="MCPToolAdapter wrap_tool errors">
    <ApiField name="ValueError">
      No discovered tool has the requested name.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

### MCPToolAdapter.__call__

<ApiReference
  kind="async method"
  path="protolink.tools.adapters.MCPToolAdapter.__call__"
  signature={`async __call__(
    **kwargs,
) -> Any`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/adapters/mcp_adapter.py#L510"
>

Invoke the MCP tool represented by a wrapped adapter. A plain connection adapter has an empty `name` and cannot be called directly.

<ApiSection title="Parameters">
  <ApiFields ariaLabel="MCPToolAdapter call parameters">
    <ApiField name="**kwargs" type="Any">
      Arguments sent unchanged to the MCP server. This adapter path does not run ProtoLink's native <code>Tool.validate_args()</code>.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Returns">
  <ApiFields ariaLabel="MCPToolAdapter call return value">
    <ApiField name="result" type="Any">
      Plain text string, <code>None</code> for empty content, or a rich MCP result dictionary preserving all content and metadata. Tool failures raise <code>MCPToolError</code>.
    </ApiField>
  </ApiFields>
</ApiSection>

<ApiSection title="Raises">
  <ApiFields ariaLabel="MCPToolAdapter call errors">
    <ApiField name="ValueError">
      The adapter does not wrap a named tool.
    </ApiField>
    <ApiField name="MCP or transport error">
      Session and remote tool failures propagate.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

### MCPToolAdapter.print_tools

<ApiReference
  kind="method"
  path="protolink.tools.adapters.MCPToolAdapter.print_tools"
  signature={`print_tools() -> None`}
  source="https://github.com/nMaroulis/protolink/blob/main/protolink/tools/adapters/mcp_adapter.py#L599"
>

Print cached or freshly discovered names, descriptions, input schemas and shallow Python input types to standard output.

<ApiSection title="Returns">
  <ApiFields ariaLabel="MCPToolAdapter print_tools return value">
    <ApiField name="None" type="None">
      Output is written for human inspection; no formatted string is returned.
    </ApiField>
  </ApiFields>
</ApiSection>

</ApiReference>

---

## Best Practices

### Registering built-ins

Register selectively, configure capabilities explicitly and use the Agent execution path. See
[Built-in Tools](builtin-tools.md#registration-and-policy) for policy, direct-call and serialization behavior.

### Tool Design

1. **Clear descriptions**: Write descriptions that help the LLM understand when to use each tool
2. **Typed parameters**: Use type hints for all parameters
3. **Error handling**: Raise `ToolRejectedError` for correctable requests only when they made no changes; retain ordinary exceptions for execution failures.
4. **Single responsibility**: Each tool should do one thing well

### MCP Integration

1. **Connection reuse**: Create one `MCPToolAdapter` and reuse it for multiple tool calls
2. **Caching**: Use `list_tools()` without `refresh=True` to leverage caching
3. **Error handling**: Wrap tool calls in try/except for network failures
4. **Transport choice**: Use `stdio` for local servers, `streamable_http` for remote services and `sse` for legacy endpoints

### Agent Registration

1. **Selective registration**: Only register tools the agent actually needs
2. **Descriptive names**: Use clear, action-oriented names like `search_documents` not `do_search`
3. **Tag organization**: Use consistent tagging for related tools

---

## See Also

- [Agent Documentation](agent.md) - How agents use tools
- [LLM Documentation](llm.md) - How LLMs invoke tools via `infer()`
- [MCP Specification](https://modelcontextprotocol.io/) - Model Context Protocol details
