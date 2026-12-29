# Cross-agent evidence and citations

A support agent says seven mugs are left. Which warehouse check did it use?
Place `[cite:warehouse.stock]` after the claim. ProtoLink matches the marker
against completed actions recorded in the same run, including delegated calls.
The answer keeps its original text. No additional model call is needed.

## Try a delegated lookup

This [simulation](testing.md) uses the real delegation path with a fixed stock count.
It runs offline with the base package.

```python
from protolink import Agent, RunReport
from protolink.testing import Simulation, agent_call, tool_call


def stock(sku: str) -> int:
    """Read the available unit count."""
    raise AssertionError("Unexpected warehouse access")


warehouse = Agent(name="warehouse", tools=[stock])
shop = Agent(name="shop", subagents=[warehouse])
sim = Simulation(
    shop,
    script=[
        agent_call("warehouse", tool_call("stock", sku="mug")),
        "Seven mugs are left [cite:warehouse.stock].",
    ],
)
sim.mock_tool("stock", agent="warehouse", returns=7)
result = sim.sync.run("How many mugs can I order?")
result.assert_completed()
assert not result.unresolved_citations

(citation,) = result.citations
assert citation.claim == "Seven mugs are left"
assert citation.agent_name == "warehouse" and citation.tool_name == "stock"
print(citation.action_id, citation.artifact_id)

saved = RunReport.from_dict(result.report.to_dict())
assert saved.citations == result.citations
```

## Ask for citations

With a live model, describe the available worker and tool names in the leader's
instructions. For the shop above, a suitable instruction is “Check stock with the
warehouse. After each inventory claim, write [cite:warehouse.stock] before the
period. If the lookup fails, say the count is unknown.”

Read the same properties after `result = await team.start_run(question).result()`
on an agent or swarm. For a complete example, run
`python examples/swarm_investigation.py`. The
[investigation](https://github.com/nMaroulis/protolink/blob/main/examples/swarm_investigation.py)
traces four claims across billing, product and support.

| Marker | What it identifies |
| --- | --- |
| `[cite:warehouse.stock]` | The only completed call to that worker's tool. Use the worker's own names even when the parent exposes an alias. |
| `[cite:warehouse.stock#2]` | The second completed call in report order when several calls share the name. Failed calls do not count. |
| `[cite:agent:reviewer]` | A completed inference request to the reviewer. |
| `[cite:library.search_guide/1]` | The hit at rank 1 if it has a recorded source. Use `#2/1` for the first hit of the second search. |
| `[cite:memory:renewals@1]` | Version 1 of the `renewals` finding published in this run. Later edits leave this link unchanged. |
| `[cite:action:ID]` or `[cite:artifact:ID]` | A completed action or its linked result artifact. Replace `ID` with the recorded identifier. |

Use one claim per sentence. The text since the preceding sentence boundary,
line break or marker becomes `citation.claim`. Adjacent markers such as
`Seven remain [cite:warehouse.stock] [cite:agent:reviewer].` share a claim.

## Decide which answers to display

ProtoLink reads the last part of the completed task. The answer can be a text
or inference output from an agent or assistant message, or a `result` artifact.
Prompts, previews, diagnostics and tool outputs cannot supply claims.

- `result.evidence` lists available `EvidenceRef` records even when the answer has
  no markers. Each record exposes a `label`, agent and action, plus available run,
  task, delegation, artifact, retrieval or memory identifiers.
- `result.citations` contains a `RunCitation` for each resolved marker in the
  final text, in order. It adds `claim` and `marker` to the reference.
- `result.unresolved_citations` lists incomplete markers and markers with missing
  or ambiguous sources or no claim. An unmarked answer has both citation tuples empty.
  When multiple workers reuse an action ID, cite the worker and tool by name.
  The reference leaves `artifact_id` empty if the link is ambiguous, including
  when multiple artifacts share the same ID.

After [reconciling a durable tool call](tool.md#validate-tool-outputs), a resumed
run can cite the verified outcome. Check `citation.reconciled` to distinguish
an application-supplied result from the tool's original return. The event
history retains the original failure.

If an answer requires sources, check both `result.citations` and
`result.unresolved_citations`. A resolved marker confirms that the action happened.
Your application still needs to check whether the result supports the claim and
whether all required claims have sources.

Reports derive references from recorded events and final task data. Reloading a
report never calls a tool or reads current shared memory. Redaction can remove the
information needed to resolve a link. If two completions in the same run have
the same masked action ID, neither can supply a citation. References omit tool
values and passages.
Ranked [knowledge](rag.md) hits use an opaque `source_id` when a source is present.
Use `Agent.ask()` and its existing `Citation` records for passage-level details.
Treat claim text, tool names and memory keys as application data when sharing reports.
