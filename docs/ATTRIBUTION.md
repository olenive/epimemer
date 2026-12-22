# Who made a decision?

“Who merged these two claims, and has anyone checked the merge?”
Epimemer keeps a decision journal for each graph. Your agent can read
the journal with `review`, check the evidence and record an answer
with `apply_review`. For possible problems in the graph itself, use
[reflection](REFLECTION.md).

## Choosing a judge

A **judge** is the identity you assign to an agent for its decisions.
You can name judges by role, model or task. For example, give the agent
that summarises meetings and the agent that checks summaries different
names so you can tell their work apart.

Before writing, the agent proposes a name and a description. These
examples show MCP arguments in Python notation.

```python
claim_agent(
    expected_graph="my-project",
    agent_id="meeting-reviewer",
    description="I check decisions against the original meeting notes.",
)
```

You choose the judge. You can pick an existing one, accept the proposal
or give a different name. If the client cannot ask you directly, follow
the [approval instructions](JUDGES.md#approving-a-judge). The agent
must show you any refusal.

- Read back `name` to confirm the choice. `agent_id` is a stable key.
  `new_agent` tells you whether a new record was created.
- Use the returned `judge_token` on every write that takes one. Agents
  sharing a connection each need their own claim and token. Without a
  token the most recent claim on the connection gets credit.
- Claim again after a reconnect, `use_graph` or a refusal because the
  client, conversation or model changed. See [Managing judges](JUDGES.md).

A description is self-reported. Approval assigns responsibility.
Neither the judge's name nor the description changes search ranking
or corroboration.

## Finding decisions to check

Ask for a small set of outstanding decisions by the agent that read
the meeting notes.

```python
review(
    expected_graph="my-project",
    mode="unreviewed",
    agent_id="meeting-reader",
    max_results=5,
)
```

| Mode | Selection |
|---|---|
| `all` (default) | All matching decisions |
| `by_agent` | One judge's decisions. Requires `agent_id`. |
| `since` | Decisions from a given time. Requires `since`. |
| `unreviewed` | Decisions with no subsequent review pointing to them |
| `warning` | Decisions that went ahead despite a warning that objected to the action |

Other arguments narrow any selection. Supply a name, key or former key
as `agent_id`. Check the returned `judge` for `unknown_here` if the
handle does not resolve. `since` includes the start, `until` excludes
the end. Use ISO 8601 timestamps.

### Which decisions come first?

Rated decisions appear first, lowest `certainty` first. Unrated ones
follow, ordered by the number of these signals.

| Signal | Reason to look again |
|---|---|
| `thin_source` | A subject has confidence below 0.5. |
| `wide_merge` | A merge combined at least three sources. |
| `open_contradiction` | Both sides of a recorded contradiction remain active. |
| `ground_moved` | A subject retired after the decision. |

`certainty_ceiling` includes ratings up to the ceiling and leaves out
unrated decisions. `unrated_count` shows how many there were before
this filter. Check `unattributed_count` and `unreviewed_count` too.
If `truncated` is true, work through what came back before requesting
more. `max_results` defaults to 200. The
[read allowance](RETRIEVAL.md#read-limits) applies.

`graph` names the graph whose decisions you received. `elsewhere` shows
counts for other graphs and lists any unreadable ones. Only the judge
and time filters apply to these counts. Check `counted_with` before
comparing them with a filtered result.

## Recording a review

Use the decision ID from `review` and your own judge token. If you checked
only part of a decision, give exactly those `subject_ids`. Omitting them
says you reviewed every subject.

```python
apply_review(
    expected_graph="my-project",
    judge_token=token,
    confirmations=[
        {
            "decision_id": decision_id,
            "subject_ids": [claim_id],
            "because": "The minutes explicitly name SQLite as the team's choice.",
        }
    ],
)
```

Use `dissents` for a finding you disagree with. Both lists require
`because`. Optional `certainty` and `certainty_basis` describe how
sure you are about this review. A blank rating means nobody assessed
certainty. Epimemer refuses the same judge repeating the same verdict
on subjects already covered. Another judge can offer a second opinion.
Two anonymous judgments cannot be distinguished.

**A dissent records your finding. Making a change takes a separate
call.** The dissent remains useful even when an undo is impossible.

| What needs fixing? | Tool |
|---|---|
| A claim was wrong or became outdated | `update` or `supersede_by` |
| Two claims were merged by mistake | `reverse_merge` |
| An active node was archived | `restore` with the saved archive |
| Two different claims were judged to be one | [Record `distinct`](REFLECTION.md#recording-a-pair) with `apply_reflection` |
| A fact is an event rather than a state, or its confidence is wrong | `rejudge` with a reason |
| The importance assessment | `judge_importance` |
| A claim was filed in the wrong world | `reassign_metacontext` |
| A source's dates were misread | [`correct_interval`](VALIDITY.md#correcting-a-recorded-date) |

`rejudge` preserves the claim and its author. The `rejudgments` trail
keeps the previous `claim_kind`, `confidence` or `confidence_basis` and
the reason for the change. To move a claim to the right world, supply
`assign` when withdrawing its old metacontext. A withdrawal that would
leave none is refused. The old link is removed and the change is recorded
in `metacontext_reassignments` and the journal.

## What the journal keeps

Each entry records the kind of decision, its subjects, the judge if known
and the time. A document yielding many facts can have a single ingest
entry. A batch of archivals, confirmed descriptions or declined splits
can likewise share one entry. Refused changes add no decision. Earlier
work from before the journal existed has no entries.

- `subject_kind` distinguishes a node from a relation label. A null value
  means the subject could no longer be resolved.
- `reviews` points to a decision someone checked. `supersedes` points
  to a decision they overturned. Reversing a merge or withdrawing a
  `one_claim` verdict does both. `reviewed` is derived from these links.
- A second judge confirming an existing contradiction leaves its edge
  intact. The journal records a confirmation and links to the original
  decision if available.
- `proceeded_despite_warning` records an objection in `certainty_basis`.
  A warning that simply alerts the user to a finding, such as a new
  contradiction, creates no such entry.

Decisions also leave evidence where they took effect. A retirement and
restoration have separate `retired_by` and `restored_by` fields.
`judged_by` on a replacement names the agent that wrote the new wording.
A renamed topic keeps its original author and records the rename in its
history. Source documents and passages themselves carry no judge.

The journal grows by appending entries. The graph keeps it and the judge
registry separate from searchable claims. See [managing judges](JUDGES.md)
for renaming, retirement and required attribution.

[Tool list](../INTEGRATION.md#available-tools) · [User guides](README.md)
