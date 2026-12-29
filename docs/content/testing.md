# Agent simulation

A support agent can say “I saved a draft” after calling the wrong tool. Test the decision itself with
`Simulation(agent)`. Supply the responses your tools and peers should give, then check which calls the agent
made, with which arguments and in what order. The base package is enough.

## Test one tool

Save this as `test_draft.py` and run `python test_draft.py`. It needs no account, model server or testing framework.

```python
from protolink import Agent
from protolink.testing import Simulation, tool_call


def create_draft(body: str) -> str:
    """Save a draft and return its ID."""
    raise AssertionError("Unexpected mailbox access")


def send_email(body: str) -> str:
    """Send an email."""
    raise AssertionError("Unexpected delivery")


agent = Agent(name="assistant", tools=[create_draft, send_email])
sim = Simulation(agent, script=[tool_call("create_draft", body="See you Friday."), "Saved a draft."])
sim.mock_tool("create_draft", returns="draft-1")

result = sim.sync.run("Draft a reply confirming Friday. Do not send it.")
result.assert_completed(output="Saved a draft.")
result.assert_tool_called_once("create_draft", body="See you Friday.")
result.assert_tool_not_called("send_email")
print(result.output)
```

Try changing the scripted tool name to `send_email`. The test raises `UnexpectedCallError` even if the script
would have produced the same final answer. An unmatched call never falls back to the real tool.

The script supplies model decisions. The fixtures supply the responses to those decisions.
End a script with the final answer as text. Each run starts from the first step. For a test
where the next step depends on the observation, see the [stock and draft example](https://github.com/nMaroulis/protolink/blob/main/examples/simulation.py).

In async code use `result = await sim.run(prompt)`. Both forms accept a prompt or a fresh submitted [Task](models.md),
plus optional `budget=` and `context=` controls. For a test with no model at all, pass
`Task.create_tool_call("create_draft", {"body": "See you Friday."})` to `run()`. That checks a known dispatch.
To test how a particular model chooses its actions, use that model for inference.

:::note[What runs]

With `script=`, ProtoLink uses [MockLLM](llm.md) locally. Omit the script to exercise the agent's own
model, or use `llm=` to substitute another provider. Choose one override per simulation. Hosted models
can incur charges and receive fixture data. The original agent keeps its model and tools.

Simulation uses a fresh, stateless Agent with the standard inference loop. Tool argument validation, declared
capabilities, policies, approvals, budgets and lifecycle hooks remain active. Model factories, validators,
policies, approval handlers and hooks are application code and can perform I/O. Use test callbacks where needed.

The simulator replaces tool bodies, custom action builders and child implementations. It leaves out registry
discovery, transports, telemetry, stored conversations and durable execution. Capabilities and previews added
by a tool's custom preparation step need a separate integration test. Simulation covers model-selected tools
with `retrieval="auto"`. It does not sandbox Python or run custom task handlers.

:::

## Choose a response or failure

A fixture applies to every matching call in that run. Use `args=` for exact arguments after validation and
coercion. An exact match takes precedence over a default for the same tool. Duplicate definitions for the
same arguments are rejected. Each dispatch receives its own copy of the value.

```python
from protolink import ToolRejectedError

sim = Simulation(
    agent,
    script=[tool_call("create_draft", body=""), tool_call("create_draft", body="Friday works."), "Saved."],
)
sim.mock_tool("create_draft", returns="draft-1")
sim.mock_tool(
    "create_draft",
    args={"body": ""},
    raises=ToolRejectedError("Supply the reply text."),
)
result = sim.sync.run("Save my reply.")
result.assert_completed(output="Saved.")
result.assert_tool_outcomes("create_draft", "rejected", "completed")
```

Choose exactly one of `returns=` or `raises=`. A return value of `None`, `False`, zero or an empty collection
is valid. Use an exception instance such as `TimeoutError("Mailbox offline")` to test an execution failure.
A [ToolRejectedError](tool.md) lets the model correct the request under the normal correction limit.
Execution failures appear in `result.status`, `result.error` and the run report.

## Test an approval decision

Check that the policy asks for approval and that a decline stops the tool before dispatch. This example
exercises the same policy twice with different answers. It reuses `send_email` from the first example.

```python
from protolink import CapabilityPolicy, Tool

mail = Agent(
    name="mail",
    tools=[Tool.from_callable(send_email, capabilities=["email.send"])],
    policy=CapabilityPolicy({"email.send": "require_approval"}),
)

for approved in (False, True):
    sim = Simulation(mail, script=[tool_call("send_email", body="Friday works."), "Submitted."])
    sim.mock_approval("send_email", approved=approved)
    sim.mock_tool("send_email", returns="message-1")
    result = sim.sync.run("Send the reply.")
    result.assert_approval_requested("send_email", approved=approved)
    if approved:
        result.assert_completed(output="Submitted.")
        result.assert_tool_called_once("send_email")
    else:
        result.assert_failed()
        result.assert_tool_not_called("send_email")
```

By default the agent's approval handler runs. The first `mock_approval()` replaces approval handlers
throughout this simulation. Any unmatched approval request then raises `UnexpectedCallError`.
Use `agent="warehouse"` for an action owned by a child. A decision only applies if the policy requests
approval. It cannot override a denial or force an approval prompt. The
[built-in Assistant example](https://github.com/nMaroulis/protolink/blob/main/examples/builtin_assistants.py)
checks both paths against a demo mailbox.

## Delegate to a peer

Use `mock_agent` for inference. It can stand in for an existing subagent or advertise a named local peer
without contacting a registry. An optional `prompt=` matches the entire delegated prompt.

```python
from protolink.testing import agent_call

review = Simulation(agent, script=[agent_call("reviewer", "Check Friday."), "Friday works."])
review.mock_agent("reviewer", returns="Approved.")
result = review.sync.run("Check the date with the reviewer.")
result.assert_completed()
result.assert_agent_called("reviewer", prompt="Check Friday.")
```

For a delegated tool call, register the child agent and use its name in `mock_tool`. The normal supervisor
checks the child's advertised schema and shares the parent budget. The child tool produces a native receipt
with its own agent name and parent action ID.

```python
def stock(sku: str) -> int:
    """Read the warehouse inventory."""
    raise AssertionError("Unexpected inventory access")


warehouse = Agent(name="warehouse", tools=[stock])
planner = Agent(name="planner", subagents=[warehouse])
sim = Simulation(planner, script=[agent_call("warehouse", tool_call("stock", sku="mug")), "Seven mugs available."])
sim.mock_tool("stock", agent="warehouse", args={"sku": "mug"}, returns=7)
result = sim.sync.run("Check mug inventory.")
result.assert_completed()
result.assert_agent_called("warehouse", tool="stock")
result.assert_call_order("warehouse.stock")
```

For [worker tools](worker-execution.md), configure the underlying peer or its tool. The parent still resolves
the alias. Run the [booking example](https://github.com/nMaroulis/protolink/blob/main/examples/simulation_booking.py)
to test a worker that rejects a taken appointment and accepts a second slot within a two-call budget.

```bash
python examples/simulation_booking.py
```

## Inspect the result

`SimulationResult` extends [RunResult](application-runtime.md) with an ordered `calls` tuple. Each entry
contains `agent`, `tool`, `arguments`, `delegated` and a display `name`. Delegated inference stores its
prompt in `arguments["prompt"]` and has `tool=None`.

| Assertion | What it checks |
| --- | --- |
| `assert_completed(output="Saved.")` | The run completed successfully and the output matched exactly. Omit `output=` to check success alone. |
| `assert_failed()` | The run ended in the failed state. |
| `assert_approval_requested("send_email", approved=False)` | A request received a matching denial. Omit `approved=` to check for the request alone. |
| `assert_tool_outcomes("reserve", "rejected", "completed")` | The tool receipts matched the exact outcome sequence. |
| `assert_tool_called("stock", sku="mug")` | At least one call matched the supplied argument subset. |
| `assert_tool_called_once("stock", sku="mug")` | Exactly one call used that tool name, and its arguments matched. |
| `assert_tool_not_called("send_email")` | No dispatch used that tool name. |
| `assert_agent_called("reviewer", prompt="Check Friday.")` | A peer received the request. Omit the prompt to match any call or use `tool=` to select a delegated tool. |
| `assert_call_order("stock", "reviewer", "create_draft")` | The full dispatch sequence matched, including repeats. Use `peer.tool` for child tools. |

Call assertions count dispatches across the root and its children, including simulated failures.
Outcome assertions use `result.tool_evidence`, which can include rejections before dispatch. Pass
`agent=` to the outcome or approval assertion to select one agent. For instance, a validation error followed
by a successful correction can produce two receipts and just one dispatch. Check `result.output` as
well to see whether the final answer used the observation correctly.

To test [cross-agent citations](citations.md), include a marker such as
`[cite:warehouse.stock]` in the scripted answer. Check `result.citations` for the
expected worker and `result.unresolved_citations` for unmatched markers.
For tools with [output validation](tool.md#validate-tool-outputs), supply the final
value in `returns=`. An invalid fixture fails the action without calling your repair function.

Strict matching is always on. Unknown targets, unmatched dispatches and recording mismatches raise
`UnexpectedCallError`, an `AssertionError` with the run available as `exc.result`. Reports carry
`report.metadata["simulation"]` and the task carries `task.metadata["simulation"]`.

## Record tool responses

`record_tools(report)` extracts tool fixtures from an existing [RunReport](runtime.md). This example makes
one explicit call to a local, read-only function and tests the recorded value in a fresh run.

```python
import asyncio
import json

from protolink import Agent, Task
from protolink.testing import Simulation, record_tools


def inventory(sku: str) -> int:
    return {"mug": 7}[sku]


async def main():
    shop = Agent(name="shop", tools=[inventory])
    lookup = Task.create_tool_call("inventory", {"sku": "mug"})
    live = await shop.start_run(lookup).result()
    fixtures = record_tools(live.report)
    print(json.dumps(fixtures, indent=2))

    sim = Simulation(shop, fixtures=fixtures)
    result = await sim.run(Task.create_tool_call("inventory", {"sku": "mug"}))
    result.assert_completed(output=7)


asyncio.run(main())
```

The list contains only `agent`, `tool`, `args` and `result` for each call. Review these fields for private data
before saving them as JSON. Load reviewed records with `json.loads()`. Model-selected tool results are private
by default. Set `expose_tool_results=True` on the recording agent only when it is appropriate to expose them in
its events and reports. Explicit tool tasks, including those sent to a child, usually include their results
in receipts. Knowledge searches omit raw passages even when result sharing is enabled. Use `mock_tool()`
with sample passages to test retrieval. Recording rejects omitted results, incomplete arguments, unsuccessful
calls and non-JSON values. It never consults private model history.

Each run starts at the first fixture. Tools must match agent, name, arguments and order. The order follows
the terminal receipts in the report. Choose a sequential recording with stable inputs. If a custom action
builder rewrites arguments, use `mock_tool()` with the inputs the model supplies. Extra or changed
calls fail, as does a completed run with unused records. Choose either `fixtures=` or `mock_tool()`. Both
work with `mock_agent()` for peer inference. Model responses are generated again. For read-only inspection
of an old run, use [RunReplay](runtime.md).

## Run a dataset

Pass a simulation directly to [evaluate()](evaluation.md) for sequential cases. Each sample starts with a
fresh set of fixtures. For concurrent samples supply a zero-argument factory that constructs a new simulation
and model. An unexpected call fails its sample and leaves the report available for diagnosis.

```python
from protolink import EvaluationCase, evaluate, tool_used

report = await evaluate(
    sim,
    [EvaluationCase("inventory", "Check mug inventory.")],
    checks=[tool_used("stock")],
    repetitions=3,
)
assert report.passed
```

Here `sim` is the planner simulation from the delegation example. A successful simulated receipt satisfies
`tool_used()`. Exported samples include `simulation: true` so they remain identifiable without full reports.
