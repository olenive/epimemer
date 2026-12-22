# Checking the graph with reflection

“The app uses SQLite” and “The app uses Postgres” look similar.
They might describe different versions of the app, a mistake in one
report or an unresolved disagreement. **`reflect` finds the pair.
A reader decides what it means.**

Ask your agent to check the graph, show the evidence for any disputed
claims and ask before archiving anything. To check **who made a decision**
instead, use [`review`](ATTRIBUTION.md).

## Running a check

These examples show MCP arguments in Python notation. Use the intended
graph name and, on writes, the `judge_token` from [`claim_agent`](ATTRIBUTION.md).

```python
reflect(expected_graph="my-project")
```

Read `warnings` first. Raise anything marked `notify_user` with the user.
Check the status of the pass before interpreting the lists.

| Result | What to do |
|---|---|
| A list is present and empty | The check ran and found no nominations. |
| `partial: true` | Review the nominations that arrived. `not_reached` lists missing checks. Follow `retry` for the rest. |
| `cut_short` names a check | That check was interrupted. A null value means no individual check was identified. |
| `truncated` names a list | The check finished but only its highest-ranked pairs fit the list. Act on those results and run reflection again. |
| Error or timeout without results | **Stop and tell the user.** Never substitute a full graph read or ask another agent to do one. |

For example, a retry might request just these two lists.

```python
reflect(expected_graph="my-project", only=["pending_review", "archival_candidates"])
```

If a check uses all the time, tell the user and run just the remaining
independent checks. Asking for `recurrences` also runs contradiction
detection. Every successful response includes `temporal_contradictions`.
After a partial pass or timeout, `graph_stats`, `store_decomposition`
and `apply_reflection` can warn about outstanding checks. A successful
selective retry can still leave other checks outstanding.

**`max_nominations` limits the reply.** Reducing it saves no analysis
time. It defaults to 200 per pair list, covering `similar_pairs`,
`contradictions`, `recurrences`, `inference_merge_candidates`,
`similar_inferences` and `similar_relations`. The default tool timeout
is 30 seconds. Topic sizes matter as well as total node count.
See [benchmarks](../dev-docs/BENCHMARKS.md#what-the-30-second-limit-means).

### When it runs

`store_decomposition` suggests reflection after a configurable number of
stores, 10 by default. `graph_stats` reports the count.
`configure_reflection` changes the threshold for one graph. The agent
starts the check. The suggestion schedules nothing.

Reflection leaves claims and verdicts alone. **Only a complete pass
without `only` clears the store count.** It also advances the graph's
reflection round if there were new stores. Partial, selective and failed
calls leave both unchanged. `stores_since_last_reflect` reports the count
cleared on a full pass or the outstanding count when available on other passes.

Backups have their own threshold and counter. When `backup_suggested`
appears, ask the user before calling `backup_graph`. A successful backup
clears that counter. See [Administration](ADMINISTRATION.md).

## Deciding what to do

Check the sources, dates and metacontexts. Escalate genuine disagreements
and decisions that cross metacontexts. Record each decision, including
a decision to leave similar claims separate. Unanswered nominations can
come back.

| Evidence | Decision |
|---|---|
| The team migrated from SQLite to Postgres. | Use `supersede_by` with `because="the_world_changed"`. The previous claim becomes `historical`. |
| The report named the wrong database. | Use `because="it_was_wrong"`. The old claim becomes `corrected`. |
| The sources disagree and neither settles the matter. | Use `record_contradiction` and ask the user. Keep both active. |
| The reports describe two different projects. | Record `distinct` for the nominated pair. |
| One report describes a hypothetical version. | Check the metacontexts. Use `record_variant` for a variation across worlds. |
| Two sources describe the same state. | Consider `merge_facts`. If they say the same thing but must stay separate, consider `one_claim`. |
| An earlier state holds again. | Use `restore` with the historical ID in `node_ids` and the new document ID in `sourced_from`. |

Use `supersede_by` when the replacement already exists, or `update` to
write new wording. Both require `because`. If the evidence cannot
distinguish a correction from a change, leave the question open.
[When a claim was true](VALIDITY.md) explains the consequences.

## What each list means

The table pairs each result key with its usual response. Names in the
last column are `apply_reflection` fields unless marked **tool**.

| List | What to check | How to respond |
|---|---|---|
| `pending_review` | Claims with [review labels](#review-labels) | `supersessions`, `retained` or **tool** `record_variant` |
| `contradictions` | Similar active facts in the same metacontext, score at least 0.80 | Use the decision table above |
| `recurrences` | An active fact alongside a similar historical claim | **tool** `restore` if the state recurs |
| `similar_pairs` | Topics meeting the similarity threshold (default 0.85) or matching names (`same_name`) | `merges`, `parents` or `similarities` |
| `split_candidates` | One topic may cover two subjects | `splits` or `splits_declined` |
| `enrichment_candidates` | New material or a missing description | `enrichments` or `descriptions_confirmed` |
| `inference_merge_candidates` | Similar conclusions with a shared premise | **tool** `merge_inferences` or `similarities` |
| `similar_inferences` | Similar conclusions without a shared premise | `similarities` |
| `unsound_inferences` | Premises lack a common period in the sources | Check evidence, narrow the claim or retire it |
| `temporal_contradictions` | Events in an impossible order | **tool** [`resolve_temporal_contradiction`](TIMELINES.md#the-three-verdicts) |
| `boundary_proposals` | A succession suggests a missing date | [`boundaries` or `boundaries_declined`](VALIDITY.md#boundary-proposals) |
| `similar_relations` | Relationship labels that may mean the same thing (threshold 0.9 by default) | `relation_verdicts` |
| `archival_candidates` | Up to 20 active nodes to reconsider | `judgments`, `retained`, `deferred` or approved `archivals` |

## Recording decisions with `apply_reflection`

Pass just the lists you need. A malformed batch writes nothing. Fix all
reported problems and resend. A well-formed batch can succeed in part.
Read warnings and `*_refused` and `*_skipped` lists before retrying,
since other entries may already have taken effect.

### Recording a pair

For two claims about different projects, use the actual IDs from the
nomination and your token.

```python
apply_reflection(
    expected_graph="my-project",
    judge_token=token,
    similarities=[
        {
            "pair": [first_id, second_id],
            "verdict": "distinct",
            "because": "The laptop app and the shared service use different stores.",
        }
    ],
)
```

Both `distinct` and `one_claim` mark the pair assessed. Only `one_claim`
adds a `similarity` edge. Between facts it can add
[corroboration](RETRIEVAL.md#how-many-sources-agree). Between inferences
it records agreement without adding a witness. Cross-metacontext pairs
cannot receive `one_claim`.

**Withdrawing `one_claim` is final.** Recording `distinct` over it adds
a retraction and stops the pair corroborating. The original edge remains
in the record. You cannot later reassert `one_claim` for that pair.
Eligible duplicate facts can still be merged.

For `relation_verdicts` pass a pair of labels, `kind` from the nomination,
`verdict` (`distinct` or `synonymous`) and `because`. Existing edges keep
their wording. `list_relations` reports the verdicts and
`relation_pairs_suppressed` counts pairs omitted because of them.
Pair decisions run before any step that retires nodes.

### Organising topics

- **Related topics.** Use `parents` with `children_ids` and `content`.
  The children stay active.
- **Duplicates.** Use `merges` with `source_ids` and `content`. Every
  pair must reach 0.92 unless the names qualify as identical after
  normalisation. A nomination alone does not guarantee a merge.
  `topic_merges_refused` gives the reason and any failing pair.
- **Broad topics.** Use `splits` with `topic_id` and descriptions in
  `subtopics`. To keep the topic intact, put its ID in `splits_declined`.
- **Descriptions.** Send `topic_id` and `description` in `enrichments`.
  The topic keeps its name, ID, edges and previous wording. If the current
  description still fits, put the ID in `descriptions_confirmed`.

A reviewed topic's nomination includes `since`, up to 20 recent entries
in `changed_material`, `changed_count` and `material_count`. An unreviewed
topic can appear with `since: null` and a sample when its material is at
least three times the length of its name and description together.
Updating or confirming a description and declining a split each refresh
`description_reviewed_at`. The checks resume when the material changes.

A split inherits its parent's metacontexts. A parent or a merge normally
requires the same set across all inputs. If all inputs are topic nodes
created from tags, the result can span their combined metacontexts.

### Merging claims and undoing merges

`merge_facts` accepts similar active states with matching metacontexts
and preserves each document's provenance. Events and facts with no
`claim_kind` stay separate. `merge_inferences` combines the premises.
Check the [warning about dates](VALIDITY.md#the-soundness-check) before
merging. Proceeding despite an objection appears in `review` under
`mode="warning"`.

`reverse_merge` restores the original nodes and edges and removes the
survivor. It can refuse if the survivor gained connections, was merged
again or lost its undo record. `configure_merge` controls `undo_depth`
(default 10 merges along a chain) and `cycle_limit` (default 2 merge and
reversal cycles per node). At the cycle limit, involve the user.

## Review labels

`search`, `query_graph` and `query_changes` compute these labels from
current edges and put them under `review`.

| Label | What to do |
|---|---|
| `superseded_candidate` | Check the proposed replacement. In `supersessions` supply `old_id`, `by_id` and `because`. |
| `evidence_stale` | A premise was superseded. Reconsider the inference. |
| `evidence_merged` | A premise absorbed another claim. Reread the inference against the surviving wording and sources. |
| `contested` | A contradiction with another active claim remains. The flag clears when the partner retires. |

If an inference still stands, use `retained` with `node_id`, `because`
and `covers`. Copy exactly the outstanding evidence IDs from
`pending_review`. Missing, extra or already covered IDs fail. A later
change to the evidence can raise a fresh nomination.

## Keeping, deferring or archiving a node

**Ask the user before archiving anything.** A nomination offers choices.

| Reason | Next step |
|---|---|
| `evidence_stale` | Revisit an inference whose evidence changed or was all archived. |
| `stale_judgment` | Reassess a high importance judgment over 180 days old. For `judgments` give `node_id`, `direction` (`up` or `down`) and `reason`. |
| `never_retrieved` | Review an unused fact or topic with no dependents and no high importance. Keep, defer or ask about archiving. |

For `never_retrieved`, give `node_id` and `because` in one of these lists.

- `retained` without `covers` keeps the node until explicitly reopened.
- `deferred` delays a decision. The default wait starts at two reflection
  rounds and doubles up to 32. Returning nominees take priority among
  unused nodes. Check `deferrals_recorded` for the wait. Only currently
  eligible nodes can be deferred. A keep clears the previous wait.

Sending both skips both. `configure_deferral` sets `first_wait` and
`cap` for one graph. Both are 1 to 1024 rounds and the cap must cover the
first wait. Changes apply to existing deferrals. `clear` takes a list
of setting names to reset.

Send approved active IDs in `archivals`. Archiving takes priority over
keeping and deferring. **Save the returned `archive_data`** for recovery
with `restore`. Check `archivals_skipped` for unknown or inactive IDs.
The separate `archive` tool exports older corrected and merged nodes
without changing their status. It leaves historical nodes alone.

## Reopening a question

Use `reopen` with a `reason` and exactly one target when new evidence
warrants another look.

| Target | Question reopened |
|---|---|
| Two `node_ids` | A pair judged distinct |
| Two `relation_labels` | A verdict about labels |
| One entry in `node_ids` | A keep or a deferral still in effect |
| `boundary` with `node_id`, `source_id`, `endpoint`, `at` and `timeline_id` | A declined date proposal |

The next eligible nomination includes `reopened` with the reason, date and
judge. The prior decision stays in the journal. Reopening ends an active
deferral and resets its next wait. It cannot withdraw an assertion such as
a contradiction, variant or standing `one_claim`. A target with nothing
currently suppressed is refused.

[Tool list](../INTEGRATION.md#available-tools) · [User guides](README.md)
