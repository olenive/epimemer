# When a claim was true

Your team moved to Postgres on Monday. Your agent read the announcement
on Friday. On Tuesday the team used Postgres, even though the graph
still said SQLite.

| Question | Tool |
|---|---|
| What was true on Tuesday? | `search` with `valid_as_of` checks **valid time**, the periods each source supports. |
| What did the graph say on Tuesday? | `graph_as_of` checks **transaction time**, when the graph recorded, retired or restored each claim. |
| Did the migration happen before the outage? | [`query_timeline`](TIMELINES.md) checks dates and recorded order. |

## Did the world change, or was the record wrong?

Use `update` to write a replacement or `supersede_by` if it already
exists. Both require `because`. When evidence cannot settle which
happened, keep both claims and record the disagreement.

| | The team migrated | The original minutes named the wrong database |
|---|---|---|
| `because` | `the_world_changed` | `it_was_wrong` |
| Prior status becomes | `historical` | `corrected` |
| Link to replacement | `temporally_followed_by` | `superseded_by` |
| Prior claim in default search | Yes | Only with `include_corrected=True` |
| If the state recurs | Restore with new evidence | A past error stays corrected |
| Source links | Stay with the original | Move to the replacement |

A succession records a change. It need not say exactly when the first
period ended or whether the second followed immediately.

### If the team goes back to SQLite

The same state can hold twice. `check_conflicts` gives each candidate's
status. `reflect` lists similar active and historical pairs under
`recurrences`. Use `restore` with the historical ID in `node_ids` and
the new document ID in `sourced_from`. Epimemer reactivates the claim
and adds its new source in one transaction. Supply `validity` if the
new document supports dates.

The node's `lifecycle` records every absence and return. `query_changes`
shows these events. A snapshot during an absence leaves the node out.
A regularly scheduled event, such as a weekly backup, uses a
[timeline recurrence rule](TIMELINES.md#repeating-events) instead.

## Recording a period

A source may say the team used SQLite from 1 January until it switched
on 5 May. Include this `validity` field on the fact in
[`store_decomposition`](INGEST.md).

```json
{
  "validity": [{
    "start": {"instant_kind": "precise", "at": "2025-01-01"},
    "end": {"instant_kind": "precise", "at": "2025-05-05"},
    "basis": "stated"
  }]
}
```

An interval includes its start and excludes its end. At the exact
handover only the new period applies. Epimemer refuses a start at or
after the end or a witness clearly outside the interval.

| `instant_kind` | Meaning |
|---|---|
| `precise` | A date or timestamp in `at` |
| `named` | A phrase in `label`, such as “during the migration” |
| `unknown` | The source leaves this endpoint open. This is the default. |
| `unbounded` | The source positively asserts there is no boundary. |

Use `witnessed_at` for a moment when the source says the claim held,
even if it supplies neither endpoint. Each interval needs a `basis`.
Use `stated` for explicit dates and `inferred` for dates supported by
context. Never supply dates known only from elsewhere. A document's
`published_at` records publication. Its `created_at` records ingest.
Neither tells you when a claim became true.

Supply `timeline_id` for a separate clock. Otherwise Epimemer uses
real-world time. A metacontext says which world a claim describes.
A timeline says which clock its dates use. Two accounts of a real
event may share a clock even if they disagree.

### Why keep periods per source?

One report covers January to March. Another covers June to August.
Combining them into one interval would invent support for April and
May. Epimemer keeps each document's intervals on its `sourced_from`
edge, even after a merge. [Search](RETRIEVAL.md#what-was-true-at-a-particular-time)
returns them separately in `validity`.

For an example using MCP arguments in Python notation, ask about Tuesday.

```python
search(
    expected_graph="my-project",
    query="Which database did the team use?",
    valid_as_of="2025-05-06T12:00:00Z",
)
```

`valid` means at least one source supports that moment. `unknown` means
the dates cannot establish it. This includes moments outside all recorded
periods. Both groups appear. The visualiser's claim time view draws the
periods sources supplied.

## Checking dates during reflection

### The soundness check

An inference may rely on two conditions that never appear together
in the sources. For example, “the shared service runs on SQLite” might
combine a description of the old laptop app with a later plan for a
shared service.

`reflect` lists a pair of premises under `unsound_inferences` only if
every combination of their recorded periods falls clearly apart.
Overlapping periods or uncertain comparisons, including different clocks,
prevent a finding for that pair. An overly broad source can hide a
problem. A finding calls for another look at the evidence.

`merge_inferences` combines premises, so check the same warning on
`inference_merge_candidates` before deciding to merge. A narrower
conclusion or period may be more accurate.

### Boundary proposals

A first report states that the team uses SQLite. A second dates the
switch to Postgres. Once a judge records the succession, `reflect` can
propose the second report's start as the first period's end.

- A proposal requires a `temporally_followed_by` link. A correction
  supplies no basis for closing a period.
- A source must supply a located start or end. Epimemer chooses the
  boundary nearest the handover when several periods exist. Publication
  dates alone cannot supply it.
- Compare `current` with `proposed`. To accept, copy `node_id`,
  `source_id`, `endpoint`, `at` and `timeline_id` into an entry in
  `apply_reflection`'s `boundaries` list. **The whole interval becomes
  inferred**, including an endpoint originally stated by the source.
- The server checks again when writing. Unless exactly one open period
  matches, inspect `boundaries_refused` for the reason.

To decline, pass the same fields plus `reason` in `boundaries_declined`.
The journal records the decision. Another date or endpoint remains a
separate question. Use [`reopen`](REFLECTION.md#reopening-a-question)
to revisit a declined proposal.

### Correcting a recorded date

Use `correct_interval` if a reader misread a date, for example by
taking a republication date for the original. Supply the claim's
`node_id`, the **document** ID as `source_id`, a reason in `because`
and the complete replacement `intervals` list. Include `expected_graph`
and your `judge_token`. Each interval needs its own `basis`. An empty
list removes all periods attributed to that source for this claim.

The claim stays active if it was active before. The edge keeps the
previous list in `interval_corrections`. A blank reason, missing claim,
ambiguous or missing source link, or unchanged list causes a refusal.
Check the new dates before citing a corroboration count, since reports
about different periods may now count separately.

[Reflection](REFLECTION.md) · [User guides](README.md)
