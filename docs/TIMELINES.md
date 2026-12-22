# When did it happen?

“The mill burned the summer before the great flood.” An obituary gives
neither date. Later, the council minutes date the flood to 11 November
1899. Epimemer can now place the fire before that date and leave the
exact day open.

This example uses an invented town, Riverford. A timeline records
events, their order and repeating patterns. For a condition such as
“the Harker family owned the mill from 1861 to 1904”, use
[valid time](VALIDITY.md). A fact can have both an event date and a
period of validity.

## Adding events

Create a timeline with `create_timeline`. Use `add_timepoint` for
each event and `create_timelink` to link a claim to a point. The fields
you supply determine the kind.

| Supply | Kind | Example |
|---|---|---|
| `start` | `instant` | The flood began on 11 November 1899. |
| `start` and `end` | `interval` | The flood lasted from 11 to 19 November. |
| Only `label` | `vague` | The mill fire |

An end needs a start. An undated event needs a label. Dates use the
Gregorian calendar, years 1 to 9999, with up to microsecond precision.
Use labels when the source gives no usable date. During ingest,
`store_decomposition` can propose dates and named periods. The order
in which a writer tells the story says little about what happened first.

## Recording and querying an order

These examples show MCP arguments in Python notation. Use the actual
timeline, document and point IDs. Supply your
[judge token](ATTRIBUTION.md) when recording judgments.

```python
order_timepoints(
    expected_graph="riverford",
    judge_token=token,
    timeline_id=timeline_id,
    pairs=[{"earlier_id": fire_id, "later_id": flood_id}],
    source_id=obituary_id,
    basis="stated",
)
```

One call records one source's assertions. Each pair gets a
`constraint_id`. `basis` is required. Choose `stated` for an explicit
order and `inferred` for an order the reader deduced from context.

Ask which events a source explicitly places before the flood.

```python
query_timeline(
    expected_graph="riverford",
    timeline_id=timeline_id,
    before=flood_id,
    basis="stated",
)
```

By default `basis="all"` includes inferred order too. For an undated
point, `earliest` is the latest dated lower bound and `latest` is the
earliest dated upper bound. The fire has a `latest` of 11 November 1899
and no `earliest`. Epimemer computes these limits for each query.
Withdrawing an assertion can change them. The original point stays
undated.

| Question | Arguments to `query_timeline` |
|---|---|
| What happened near this date? | `target` and optionally `k` (default 5) |
| What was happening during this period? | `range_start` and `range_end`. Includes intervals already in progress. |
| What happened before or after this event? | `before` or `after` with a point ID |
| What falls between two events? | `between` with two point IDs. Both ordering relationships must hold. |

Date and range queries leave out undated points. Ordering queries can
include them. Use a focused question to keep the result within the
[read allowance](RETRIEVAL.md#read-limits).

## When sources disagree

A reader of the parish register concludes that the flood came first.
Epimemer keeps both assertions and opens a **temporal contradiction**
when the order forms a cycle or a point's earliest bound exceeds its
latest. Dates can establish an order too. Overlapping dated intervals
impose no order on each other.

While the dispute remains open, Epimemer sets the disputed assertions
aside. The points keep their dates and carry `contested` with the
contradiction ID. They receive no derived position. Set
`include_contested=False` to leave them out.

On a search result, `date_contested` identifies a dispute about timing.
A `contested` review label concerns the claim itself. A wrong claim may
need `supersede_by` even after the order is settled.

### The three verdicts

[Reflection](REFLECTION.md) lists open, unheld disputes in
`temporal_contradictions`. Use `resolve_temporal_contradiction` with
the timeline and contradiction IDs, `verdict`, a reason in `because`,
`expected_graph` and `judge_token`.

| Verdict | When to use it | What changes |
|---|---|---|
| `retire_constraint` | A reader misread the register. | Give `constraint_id`. Other assertions return to use unless still disputed elsewhere. |
| `not_the_same_event` | There were two fires. | Give `point_id` and `constraints_to_move`. The new point takes the original label and starts undated. Only facts named in `nodes_to_move` follow it. A split needs a label. |
| `hold` | The evidence cannot settle the disagreement. | The dispute stays open. Reflection stops asking until a new ordering assertion touches an involved point. A date alone cannot clear the hold. |

### Two names for the same event

“The mill fire” and “the night the mill went up” may describe one event.
Use `merge_timepoints` with `survivor_id`, `merged_id` and `because`.
All assertions and fact links move to the survivor. The retired point
keeps a record of the merge. A live constraint placing either event
before the other blocks the merge. Check that evidence first.

## Repeating events

`add_recurrence` stores a rule once. Use an `anchor` and `period`
for market day every seven days, or an RFC 5545 `rrule` for the second
Tuesday of each month. Check the preview of the first few occurrences
before relying on the rule.

`query_timeline` computes occurrences on demand. A range returns the
ones in the window. A nearest query gives the nearest occurrence of each
rule. `occurrence_cap` limits results per rule up to a fixed ceiling.
`truncated` identifies a shortened result and the window covered.
Set `include_recurrences=False` to see stored points alone.

### What does “next” mean?

Without a window, the query returns the next occurrence after the
timeline's present. Set `reference_time` at creation or with
`set_reference_time` to keep a historical timeline in May 1897.
Leave it unset to follow the clock. Use `next_after` to ask from
another moment.

### Linking a fact to a rule or one occurrence

- **Every market takes place in the square.** Use `create_timelink`
  with `recurrence_id`. Each occurrence lists shared facts under
  `linked_via_rule`.
- **The market on 8 June took place in the churchyard.** Call
  `add_timepoint` with `recurrence_id` and `occurrence_start` to give
  that occurrence its own point. Link the fact to that point. It
  appears under `linked`. Asking twice yields the same point.

An occurrence participates in `before`, `after` and `between` only once
it has its own point. `materialised_id` identifies it.

### Cancellations, moves and end dates

`record_recurrence_exception` takes `kind="cancelled"` or
`kind="moved"` with `moved_to`. A cancellation removes the occurrence
from answers and prevents creating a point for it. A new exception
replaces the old one.

A moved occurrence keeps its original `occurrence_start`. Range queries
select by **original start** and show the new date. An occurrence moved
out of a window still appears in that window. One moved in from outside
does not.

`end_recurrence` records `ends_at` and a reason. The latest entry applies.
Omit `ends_at` to withdraw an end date. The earlier dates remain in the
history.

## Reviewing the timeline

[`review`](ATTRIBUTION.md) shows decisions about ordering, disputes,
merges, rules, end dates and exceptions. Creating a timeline, setting its
clock, adding a point or linking a fact takes no judge.

The [visualiser](https://github.com/olenive/epimemer-bevy#readme) receives
points, derived bounds, disputes and occurrences. It shows occurrences
across the span of dated points. A timeline without dated points uses its
explicit reference time. With neither, it supplies no occurrences.

[Timeline tools](../INTEGRATION.md#timeline-operations) · [User guides](README.md)
