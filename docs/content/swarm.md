# Agent swarms

A `Swarm` gives ordinary [agents](agent.md) a shared directory for a run.
Ask one member to handle a request, let it consult specialists, or send the
same question to several members and compare their answers. A local swarm
needs only the base package. It starts no servers and opens no ports.

## Start with roles

Give each member a name and a short description of its job. This example
uses `protolink[ollama]` and assumes the named model is available on your
Ollama server.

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

Each role becomes both a public card description and an instruction for that
member's model. Keep secrets out of role descriptions. Pass configured
`Agent` objects to separate public descriptions from private instructions.

You can replace just one role. The key must match the configured agent's name.
Here the editor keeps the shared model choice and the reviewer uses its own
model and instructions.

```python
from protolink import Agent, Swarm

reviewer = Agent(
    name="reviewer",
    description="Check dates and deadlines.",
    system_prompt="Ask for a specific date whenever the notice uses a relative date.",
    llm="mock",
)
team = Swarm({"editor": "Edit notices with the reviewer's help.", "reviewer": reviewer}, llm="mock")
```

The first member is the default `leader`. It can ask a peer to reason about a
prompt or call one of the peer's advertised tools. Results come back to the
caller, which decides what to do next. A model may also answer directly.
Use [flows](flows.md) when particular steps must always execute in order.

**Try it offline.** Run these scripts from an installed checkout. They use
scripted models, real tool calls and the normal inference loop.

```bash
python examples/swarm.py
python examples/swarm_registry.py
python examples/swarm_investigation.py
python examples/swarm_invoices.py
```

The [local example](https://github.com/nMaroulis/protolink/blob/main/examples/swarm.py)
follows a request for ten mugs. Support asks the planner, which checks stock
through the warehouse tool. Change the inventory in `stock()` and the final
answer changes with it. The [registry example](https://github.com/nMaroulis/protolink/blob/main/examples/swarm_registry.py)
looks up a shipping fee through an independently served worker.

## Choose how the team works

Add one argument to schedule specialists before the leader answers. For
example, give billing, product and support the same question. When billing
publishes a finding, the other two can check it against their own records.

```python
from protolink import Swarm

investigation = Swarm(
    {
        "lead": "Explain the increase and identify what still needs checking.",
        "billing": "Compare the reasons for lost renewals.",
        "product": "Check recent activity on affected accounts.",
        "support": "Look for reports of payment problems.",
    },
    llm="ollama:qwen3:4b",
    strategy="cooperative",
)
summary = investigation.sync.invoke(
    "Compare April and May using the supplied data. "
    "April lost 2 accounts, 1 after retries. May lost 5, 4 after retries. "
    "Of those 4, 3 were active and 2 reported failed payments.",
    session_id="renewals-may",
)
```

Roles alone give a model no access to business data. The
[investigation example](https://github.com/nMaroulis/protolink/blob/main/examples/swarm_investigation.py)
uses real Python tools over synthetic account records and scripts just the
model decisions. Run it with `python examples/swarm_investigation.py`.

| `strategy=` | What runs before the final answer |
| --- | --- |
| `"hierarchical"` (default) | The leader chooses whether to consult anyone. Each caller retains control of its answer. |
| `"parallel"` | Each eligible worker answers the question. The leader receives answers in selection order and synthesizes them. |
| `"cooperative"` | Workers can publish findings and use the task board. The first publication of a key in this run prompts other workers to reassess their findings. The default allows two rounds. |
| `"competitive"` | At least two workers propose answers. The leader judges them against a criterion, or application code scores them. |
| `"reviewer"` | One worker drafts, a second checks it, and rejection sends feedback to the author. The leader gets the approved draft. The default allows two attempts. |

The scheduled strategies run on the leader's normal inference path, including
`start_run()`, `run_task()` and `invoke_typed()`. Directing a prompt to a
different member, running a tool task or calling `broadcast()` skips the plan.
A custom handler that bypasses inference owns its own orchestration.
JSON repair attempts on `team.invoke_typed()` skip the scheduled steps. The
model can still decide to call a tool or a peer again.

The leader can schedule only reachable local swarm members that accept
inference. Configure `routes` to keep workers from consulting one another
if you need independent candidates. Each scheduled consultation uses the
same `agent.delegate` policy, child limits, receipts and cancellation as a
model-selected call. A failed scheduled call stops the run. Use `broadcast`
when partial results are useful. Scheduled strategies require live execution.
The default hierarchical strategy supports durable blocking calls.

### Configure specific roles and checks

Pass a strategy object in place of its name. For example, reserve a verifier
and set a budget for the entire investigation. This example uses a configured
`verifier` agent alongside the previous four members.

```python
from protolink import Agent, Cooperative, SharedMemory, SubagentLimits, Swarm, SwarmBudget
from protolink.storage import SQLiteStorage

verifier = Agent(
    name="verifier",
    llm="ollama:qwen3:4b",
    system_prompt="Check counts against the supplied records. Reject unsupported claims.",
)
investigation = Swarm(
    [*investigation.agents.values(), verifier],
    routes={"lead": ["billing", "product", "support", "verifier"]},
    strategy=Cooperative(
        max_rounds=3,
        replan_on_discovery=True,
        require_verification=True,
        verifier="verifier",
    ),
    memory=SharedMemory(storage=SQLiteStorage("investigation.db")),
    limits=SubagentLimits(max_children=10, max_concurrency=3),
    budget=SwarmBudget(max_total_tokens=100_000, max_runtime_seconds=300, max_concurrency=3),
)
```

`max_rounds` includes the first pass. A worker only gets a follow-up when
another worker first publishes a key in this run. Updating the same key
repeatedly cannot keep a loop alive. Set `replan_on_discovery=False` to
always do one pass. Each pass uses fresh child conversations. Include a
reference to the supporting records in published findings.

### Select workers, score candidates or require revision

- `ParallelStrategy(workers=("billing", "support"))` selects two workers.
  `Parallel` remains the existing [flow primitive](flows.md).
- `Competitive(criteria="Fewest unsupported claims")` asks the leader to
  judge. `Competitive(score=score_answer)` calls a synchronous
  `score_answer(name, answer)` function. Return a finite number. Higher wins
  and ties favor the first worker. The leader receives the selected answer
  and scores. Read the `swarm.selection` event for the actual decision.
  Use an independent test or benchmark for scoring.
- `Reviewer(author="writer", reviewer="editor", max_rounds=3)` sends
  rejected drafts back with the reviewer's feedback. The two roles must be
  distinct from each other and the leader.

Both review modes require JSON such as
`{"approved": false, "feedback": "Missing source for the May count."}`.
`approved` must be a boolean. Invalid reviews, exhausted revision attempts
and a rejected cooperative verification raise `VerificationError` on
`invoke()`. Live handles report a failed run. Inspect `swarm.review` and
`swarm.round` events for review decisions and cooperative passes.
A reviewer checks the supplied work before synthesis. For consequential
actions enforce permissions, human approval and independent
[completion checks](execution-tools.md) in application code.

## Share findings

Enable `memory="shared"` on any strategy. Cooperative teams enable it
automatically. Members keep separate conversation histories. Two private
inference tools let them exchange only what they choose to publish.

| Tool | Capability | Operation |
| --- | --- | --- |
| `swarm_publish` | `swarm.memory.write` | Publish a JSON `value` under a `key` with optional `evidence` references and `expected_version`. The runtime supplies the author. |
| `swarm_read` | `swarm.memory.read` | Read one `key` or omit it to list current findings. |

To refresh a previously read key, supply its `key` and last known
`version` as `after_version` to `swarm_read`. A task can be refreshed in
the same way with `swarm_tasks(task_id=..., after_version=...)`. Versions
are local to each key or task. Identical recent calls within an inference
are subject to [duplicate action detection](llm.md).

With shared memory enabled, each new invocation gets a fresh session by
default. Pass the same `session_id` to reuse findings across submissions and
continue the conversation when the agent stores history. A broadcast
shares one memory scope across its participants and keeps separate model
histories. Pass `session_id=` to the broadcast to reuse its findings.
Only declared local members get these tools. Routes restrict delegation,
while memory and board permissions control a separate way to exchange
information. Set [capability policies](execution-tools.md) accordingly.
Choose scope IDs in trusted application code and keep tenants separate.

`SharedMemory` also works without a swarm. For example, publish an initial
observation from an import and update it only if its version still matches.

```python
from protolink import MemoryConflict, SharedMemory

memory = SharedMemory()
case = memory.scope("renewals-may")
original = case.publish("retries", 3, author="import", expected_version=0)
try:
    latest = case.publish(
        "retries",
        4,
        author="billing",
        expected_version=original.version,
        metadata={"evidence": ["may-export.csv"]},
    )
except MemoryConflict:
    print("Reconcile against", case.read("retries"))
print([item.value for item in case.history("retries")])
```

Pass that `memory` to `Swarm(memory=memory, ...)` and select the same
session to let agents see the import. The default `conflict_resolution="versioned"`
retains history. `"overwrite"` retains only the latest entry while advancing
its version. Omit `expected_version` to accept any previous version.
Use `0` for creation only. Writes use [atomic storage](storage.md#atomic-updates)
and update one scope as a unit. Keep values small and store references to
large documents. Private in-memory data lives with the memory instance.
Use a dedicated SQLite namespace for persistence and arrange retention for
sensitive data. Report redaction does not redact the memory store.

## Distribute work

Set `tasks=True` to enable the board and shared memory together. Cooperative
teams enable both by default. Pass `tasks=False` to keep shared findings
and follow-up rounds without giving agents task management tools.
An assignment records intent. Dispatch is a separate, explicit action.
The [invoice example](https://github.com/nMaroulis/protolink/blob/main/examples/swarm_invoices.py)
imports a batch, reassigns blocked work, runs order comparisons and routes
a mismatch for human review. Try `python examples/swarm_invoices.py`.

```python
from protolink import Swarm

team = Swarm({"lead": "Coordinate orders.", "orders": "Check order IDs."}, llm="mock", tasks=True)
board = team.board("batch-052")
job = board.create("Match invoice 11", creator="lead", assignee="orders")
claim = board.claim(job.id, "orders")
blocked = board.block(job.id, "orders", "Missing order export", expected_version=claim.version)
retry = board.assign(job.id, "orders", actor="lead", expected_version=blocked.version)
claim = board.claim(retry.id, "orders", expected_version=retry.version)
board.complete(job.id, "orders", {"difference_cents": 400}, expected_version=claim.version)
print([item.status for item in board.history(job.id)])
```

Use `TaskBoard()` by itself or `TaskBoard(memory.scope("batch-052"))`
to share the same records with application workers. Host code supplies the
trusted creator or actor. In model tools ProtoLink derives identity from
the calling member.

| Model tool | Behavior |
| --- | --- |
| `swarm_tasks` | List task IDs, versions, assignments, results and reasons. |
| `swarm_create_task` | Post a prompt for any member to claim or reserve it for a reachable worker with `assignee`. |
| `swarm_assign_task` | The creator can reassign unfinished work. A stale claim can no longer submit its result. |
| `swarm_claim_task` | Claim open work or accept your assignment. Concurrent claims have one winner. |
| `swarm_finish_task` | Report `completed`, `blocked` or `failed` for a claim you hold. |
| `swarm_dispatch_task` | The creator can run an assigned job on a reachable worker. The runtime claims it, waits and records the outcome. Available for live local calls. |

Pass the previous snapshot's `version` as `expected_version` on each
transition after creation. A completed job is final.
Reassigning work invalidates a claim. It cannot stop an already running
external operation. Use idempotent tools and partition writable resources.
These tools require `swarm.tasks.read` for inspection, `swarm.tasks.write`
for creation and both for transitions. Dispatch also requires `agent.delegate`.
Model-initiated board updates use normal tool budgets and policy checks.
The board provides coordination within the application. External job
scheduling, worker leases and recovery of external effects remain with the host.

## Choose who can talk to whom

Pass your existing agents to keep each one's model, tools, policy, storage,
hooks and telemetry. This example uses the offline mock so you can inspect
the routes and run the tool directly. The default mock gives a fixed response
to prompts. The local example above scripts both consultations.

```python
from protolink import Agent, SubagentLimits, Swarm, Task


def stock(sku: str) -> int:
    """Return the number of units available today."""
    return {"mug": 7, "bottle": 14}.get(sku, 0)


support = Agent(name="support", llm="mock", system_prompt="Ask the planner about shipping.")
planner = Agent(name="planner", llm="mock", description="Check whether an order can ship.")
warehouse = Agent(name="warehouse", tools=[stock])
team = Swarm(
    [support, planner, warehouse],
    leader="support",
    routes={"support": ["planner"], "planner": ["warehouse"]},
    limits=SubagentLimits(max_children=6, max_concurrency=3, max_depth=2),
)

print([c.name for c in team.sync.discover(agent="support")])  # ['planner']
print([c.name for c in team.sync.discover(agent="planner", skill="stock")])  # ['warehouse']

task = team.sync.run_task(Task.create_tool_call("stock", {"sku": "mug"}), agent="warehouse")
print(task.raise_for_status().get_output())  # 7
```

| Configuration | Effect on delegation |
| --- | --- |
| Omit `routes` | Each member can consult other members, subject to delegation capability and runtime controls. |
| `routes={"support": ["planner"]}` | Only support can initiate a swarm call, and only to the planner. Unlisted senders have no outbound swarm routes. |
| `routes={}` | Members can still answer application requests independently. All swarm routes are closed. |
| `agent="warehouse"` on an application request | Start directly at that local member. This does not require an outgoing route from the leader. |

Routes govern member-to-member delegation. They leave an agent's own tools,
explicitly configured [private subagents](subagents.md) and application code
under their existing controls. Use [policies and approvals](execution-tools.md)
to authorize actions. Treat direct selection of an entry agent as an
application permission when accepting requests from users.

Use exact member names. `team.leader` gives the default name and
`team.agents` is a read-only mapping to the original local agent objects.
`discover()` returns detached `AgentCard` values. Without `agent=` it lists
the membership, including available named registry peers. With `agent=` it
shows that sender's swarm peers and its private children. Filter by tool ID with `skill=` or card tag
with `tag=`. During a run, the model's catalog also excludes ancestors to
prevent calls back up the current chain.

## Run one request

The remaining snippets use an async function or notebook. In a blocking
script use `team.sync` for `invoke`, `invoke_typed`, `run_task`, `discover` and
`broadcast`. Live handles require a running event loop.

| Call | Use it for |
| --- | --- |
| `await team.invoke(prompt)` | Get the leader's answer. Failed and canceled tasks raise `TaskExecutionError`. |
| `await team.invoke(prompt, agent="planner")` | Ask a particular local member to lead this request. |
| `await team.invoke_typed(prompt, ResponseModel)` | Validate the answer against a Python type or Pydantic model. |
| `await team.run_task(task, agent="warehouse")` | Keep the complete `Task`, including its state, messages, artifacts and metadata. |
| `team.start_run(prompt_or_task)` | Get a `RunHandle` for progress, cancellation, the final result and its report. |

For example, with the three agents above, set a budget and inspect each
consultation and tool call as it happens.

```python
from protolink import RunBudget

handle = team.start_run(
    "Can you ship 10 mugs today?",
    session_id="order-42",
    budget=RunBudget(max_llm_calls=6, max_tool_calls=2),
)
async for event in handle.presentation_events():
    if event.type in {"consultation", "tool"}:
        print(event.agent_name, event.name, event.status)

result = await handle.result()
print(result.status, result.output)
for receipt in result.tool_evidence:
    print(receipt.agent_name, receipt.tool_name, receipt.outcome)
```

Use `handle.answer_events()` for the root answer, `handle.events()` for raw
events and `await handle.cancel()` to request cancellation. Stopping a stream
reader leaves the run active. Check `result.status` before using its output.
See [application streaming](application-runtime.md) for replay and redaction.

### Bound the work

Local delegation uses [supervised children](subagents.md). The root and
its descendants share a `RunBudget`. A child gets its own conversation and
must satisfy its ancestors' policies as well as its own. Ending a parent
cancels and drains its unfinished children. Cancellation cannot undo effects
that have already happened.

By default a swarm allows eight children in total, four concurrent children
and three levels of delegation. Explicit `subagent_limits` on the entry agent
override these defaults. Pass `limits=SubagentLimits(...)` to the swarm to
choose the limits for every entry point. Depth two permits the two calls from support to planner to
warehouse. A waiting planner still occupies a child slot, so a nested call
needs a free slot to proceed. These counts apply to a single local run tree.

For parallel consultations within one answer, set
`limits=SubagentLimits(max_depth=2, background=True)`. The model can use
`spawn_subagent`, `wait_subagent` and `cancel_subagent` for local work. These
tools are available inside swarm inference and leave the underlying agents'
tool lists unchanged. Your application can also call
`await handle.spawn("planner", "Check the stock")` while the root is running.
Await the returned child's `result()` to inspect its task. Background work
requires a live run. Durable execution supports blocking calls.

### Set a budget for the whole team

Pass `SwarmBudget` to the constructor. It applies across the local tree,
including retries, scheduled rounds and every root in a broadcast. A
`RunBudget` passed to an individual call still bounds that root and its
descendants. The tighter applicable limit wins.

```python
from protolink import Agent, RunBudget, Swarm, SwarmBudget
from protolink.llms import MockLLM

# Illustrative rates per million tokens. Supply your own model prices.
models = [MockLLM(default_response=answer) for answer in ("approved", "verified")]
for llm in models:
    llm.configure_metrics(input_cost_per_million=1.0, output_cost_per_million=3.0, currency="USD")

reviewers = Swarm(
    [Agent(name="copy", llm=models[0]), Agent(name="operations", llm=models[1])],
    budget=SwarmBudget(max_total_tokens=20_000, max_cost=0.25, max_runtime_seconds=30, max_concurrency=2),
)
with reviewers.bind() as tracker:
    results = await reviewers.broadcast("Check the notice", budget=RunBudget(max_llm_calls=1))
    print(tracker.usage.to_dict())
```

- Each submission starts a fresh aggregate. Use `with team.bind() as tracker`
  to share usage across several calls. Alternatively, `with budget.track()`
  shares an aggregate across native calls and teams that use the same
  budget object. Keep concurrent work on the same event loop.
- `max_concurrency` caps simultaneous local model attempts, broadcast
  workers and scheduled consultations. `SubagentLimits` separately bounds
  all live children, including children started by the model.
- The runtime reserves estimated input before each attempt. It uses provider
  counts when available and estimates missing usage. The token total is at
  least the sum of input and output tokens. Failed or canceled attempts
  without a response retain the input reservation. Generated
  tokens and other in-flight requests can take total usage over the cap.
  A detected overrun blocks further actions. Set provider output limits too.
- `max_cost` uses the prices from [model metrics](llm.md). Every selected
  model must have both prices in the budget currency, including fallbacks.
  Missing or incompatible prices block dispatch. Without a cost limit,
  unpriced requests make the aggregate cost unknown.
- Elapsed time includes waiting for a slot. Cancellation is cooperative.
  Threads and external effects can continue after a caller stops waiting.
  A remote service controls its own usage. Custom code outside the native
  inference loop must account for its own model calls.

## Compare independent answers

Use `broadcast` when your application wants several results. Here two
reviewers receive the same prompt and have no routes to consult each other.

```python
from protolink import Agent, RunBudget, Swarm
from protolink.llms import MockLLM

reviewers = Swarm(
    [
        Agent(name="copy", llm=MockLLM(default_response="Give an exact date.")),
        Agent(name="operations", llm=MockLLM(default_response="Include opening hours.")),
    ],
    routes={},
)
answers = await reviewers.broadcast(
    "Review this notice. We reopen next Friday.",
    agents=["copy", "operations"],
    max_concurrency=2,
    budget=RunBudget(max_llm_calls=1),
)
for name, result in answers.items():
    print(name, result.status, result.output if result.status == "completed" else result.error)
```

Omit `agents` to ask all local members that support inference. The returned
dictionary keeps the requested order and gives each member a separate
`RunResult`. Inspect failures alongside successful replies. Each root gets
its own `RunBudget`, so two reviewers with one model call each can use two calls
in total. `max_concurrency` bounds active roots for this broadcast. Each
root may still consult its permitted peers unless you restrict the routes.
A team-wide `SwarmBudget` applies across all these roots.

## Match a pattern to a workflow

| Work | Starting point | Application responsibility |
| --- | --- | --- |
| Review separate modules or documents | Parallel workers with restricted routes | Partition files and check source references. |
| Draft, test and revise | Reviewer or a [graph](flows.md) with a test step | Use real test results as acceptance criteria. |
| Compare experiments | Competitive with a score function | Isolate trials and score against a held-out benchmark. |
| Investigate an incident or triage alerts | Cooperative with a verifier | Supply authorized data sources and escalate uncertain cases. |
| Route support cases or invoice exceptions | Hierarchical with a task board | Select which context may be shared and require approval for external changes. |
| Repeat an advisory or document review | Run a bounded broadcast on each batch | Schedule runs externally and deduplicate processed records. |

Use an independent checker for formal proofs and domain-specific review
for consequential decisions. A team can distribute work and collect
evidence. The application still decides which actions or results to accept.

## Connect registry peers

With a running [registry](registry.md), add exact names to `remote` and
give the caller a compatible transport. The following assumes an existing
in-process registry and a registered worker named `rates`.

```python
from protolink import Agent, Swarm

lead = Agent(name="lead", llm="mock", transport="runtime")
shipping = Swarm([lead], registry=registry, remote=["rates"])
for card in await shipping.discover(agent="lead", skill="lookup"):
    print(card.name, card.url)
```

Supply a `Registry` or `RegistryClient`. The swarm uses only the peers you
name, even if an agent normally discovers a larger registry. A missing peer
is absent from discovery. Ambiguous names raise `ValueError` on explicit
discovery and cannot select an arbitrary endpoint for delegation. The caller
checks the registry again at dispatch. Trust and secure the registry and
configure [authentication](authentication.md) on the transport.

Remote agents are delegation targets. Start requests and broadcasts on local
members. Tasks travel directly to the peer, which owns its execution and
policy. Serialized limits do not provide a shared distributed counter.
Durable continuation supports local blocking delegation only.

## Use an existing runtime

The swarm borrows its agents. It does not publish cards, manage servers or
permanently change an agent's roster. Call an agent directly outside the
swarm to use its original configuration. Use `bind()` when another API
starts the run, for example [AgentGroup](application-runtime.md).

```python
from protolink import AgentGroup, Task

async with AgentGroup(list(team.agents.values())) as group:
    with team.bind():
        handle = group.run(team.leader, Task.create_infer("Check this shipment."))
    result = await handle.result()
```

The handle retains the routes after leaving the binding. The group owns
startup and shutdown in this example. When reusing a group request ID, submit
through the same swarm instance and member. Reusing an ID under another
swarm raises `ValueError`. For a [durable run](execution-tools.md#durable-execution),
rebuild the same swarm and call the owning root's `resume_task(...)` inside
`with team.bind():` so checkpoint validation sees the same delegation
configuration. Each paused broadcast member resumes separately. Its checkpoint
keeps the original shared session ID. To preserve findings and assignments
across a process restart, reopen the same persistent `SharedMemory` store.
Resume related members inside one `team.bind()` block to continue sharing a
budget. The tracker counts overlapping usage from their checkpoints once.
Each checkpoint covers work observed up to the time it was saved. It cannot
include later work by other members or enforce a limit across processes.
