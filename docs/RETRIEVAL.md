# Finding an answer and its sources

“Why did the deployment fail?” describes the question. “JIRA-4417”
identifies the incident. Give the agent both. It can find an explanation
even when the ticket number appears only in the original document.

```python
search(
    expected_graph="my-project",
    query="Why did the deployment fail?",
    terms=["JIRA-4417", "certificate rotation"],
    k=3,
    graph_hops=0,
)
```

This example shows MCP arguments in Python notation. It requests up to
three results per search method and skips neighbouring nodes. Use `terms` for
names, codes and filenames that matter. Each term requires all its words.
Matching either term can bring back a result. An absent term contributes
nothing.

## How to read an answer

- **`nodes`** contains topics, facts and inferences. Check their status,
  `metacontexts` and any [review labels](REFLECTION.md#review-labels)
  before relying on them.
- **`segments`** contains matching passages. A fact's `source_id` points
  to a passage. If the agent stored “the deployment ticket was closed”,
  only the passage may contain the ticket number. A matching passage can
  bring back the claims the agent extracted from it.
- **`edges`** shows how the results connect. For example, a `supports`
  edge tells you which inference relies on a fact.

Each node gives a `provenance` value. When several routes found the same
node, the first applicable label wins.

| Label | Why the node appeared |
|---|---|
| `lexical` | A keyword matched its own text. |
| `segment` | A keyword matched its source passage. |
| `vector` | Its meaning is close to the query. |
| `expanded` | A graph edge led to it from another result. |

A `date_contested` entry identifies the timeline, timepoint and dispute
when sources disagree about **when** something happened. A `contested`
review label concerns the **claim itself**. A topic can also list
`parents` and `subtopics` with short previews. Use `topic_tree` to explore
a specific branch.

## Read limits

By default, agents on one connection share **500,000 characters of
replies in a rolling hour** across all graphs.

- At **50,000 characters** or half the limit, whichever comes first, the
  agent must explain what it is reading and check with you before continuing.
- If a reply would exceed the remaining allowance, Epimemer withholds it.
  Check `remaining_chars` and, when available, `retry_after_seconds`.
  Ask a narrower question or wait for space. For `search` try a smaller
  `k` and `graph_hops=0`. For `list_sources` or `list_relations` use
  `name_contains` or `max_results`.
- `reflect` stays available for graph maintenance. Never try to reconstruct
  a graph by paging through `find_nodes` or running repeated searches.

The following tools share the allowance.

| Purpose | Tools |
|---|---|
| Search and navigation | `search`, `find_nodes`, `query_graph`, `topic_tree` |
| Sources and structure | `list_sources`, `list_relations`, `get_metacontexts` |
| Time and history | `query_timeline`, `graph_as_of`, `query_changes` |
| Checking decisions | `check_conflicts`, `review` |

See [read settings](CONFIGURATION.md#read-limits) to adjust the
allowance or window.

## Choosing the right history

| Question | Option |
|---|---|
| Which database do we use now? | Set `include_historical=False` for current claims. |
| What did we use before? | Historical claims come back by default. Check `status` and `earlier_versions`. |
| What did we once believe that proved wrong? | Add `include_corrected=True`. |
| Which database was in use on Monday? | Supply `valid_as_of` with a date and, for another clock, `timeline_id`. |
| What had we recorded by Monday? | Use `graph_as_of`. Use `query_changes` for a period. |

When several versions of a claim match, the replacement usually gets one
result slot. Earlier versions appear under `earlier_versions` with ID,
preview and status. This happens before the final result limit. Two active
versions keep separate slots. For a cycle with no last version, the
highest-ranked member holds the rest.

### What was true at a particular time?

With `valid_as_of`, each result has a `valid_at` label. The response also
groups IDs under `valid_at`. **Valid** means at least one source places
the claim at that moment. **Unknown** means the available dates cannot
establish that, including dates on other clocks. Both groups remain visible.
An earlier version supported at that moment keeps its own slot.

Read `validity` for the separate periods each source supplied.
[When a claim was true](VALIDITY.md) explains why they stay separate.

## Limiting a search to one world

Use `metacontexts=["the-real"]` for real history. To compare it with a
novel, include that world's ID too. Results may belong to **any** named
metacontext. An omitted list searches them all. An unknown ID causes a
refusal. Older nodes without a metacontext appear only in unrestricted
searches. A person can assign one with `epimemer metacontexts declare`.

A shared topic, such as a city name, may connect fiction and history.
A scoped search returns only matching nodes, edges between returned
nodes and passages that supplied at least one claim in scope. Passages
with no extracted material can appear in an unrestricted search.

A fictional world can name a base with `based_on` or
`set_metacontext_base`, and a divergence with `diverges`. Check
`metacontext_bases` for that information. To include shared history,
request both worlds explicitly and check the divergence date.
`find_nodes` with `variants_in` lists facts linked by `variant_of` to
the base.

| Tool | What `metacontexts` limits |
|---|---|
| `find_nodes` | Filters nodes before applying `limit`. |
| `query_graph` | Keeps the specified starting node and filters neighbours and connecting edges. |
| `topic_tree` | Keeps the named topic. Skips an excluded ancestor and removes an excluded subtopic's whole branch. |

## How many sources agree?

Set `include_corroboration=True` when source independence matters.
This extra calculation can be expensive. Check the publishers and
contributing nodes behind the count before citing it.

- Two documents from one publisher count once. Names must match exactly.
  “BBC” and “BBC News” count separately. Each unnamed document counts
  separately too. Check `unattributed_documents`.
- The calculation includes the claim and facts linked by a standing
  `one_claim` [verdict](REFLECTION.md#recording-a-pair). Withdrawing that
  verdict removes its contribution. Corrected claims cannot corroborate.
  Historical claims can still support their own period.
- A similar claim about a demonstrably separate period appears in
  `adjacent_periods`. For example, a report that a city was called
  Leningrad in 1980 cannot corroborate its name in 2000. Missing dates
  or different clocks may prevent that distinction.
- Two inferences can agree without adding a witness. Look for them in
  `agreeing_inferences`.

The count can change with new evidence. `confidence` records a reader's
assessment of how strongly the source backs the claim.

## How search ranks results

Embedding similarity finds paraphrases. Keyword search (BM25) favours
rare words and identifiers. Epimemer combines these rankings using
reciprocal rank fusion, so each list contributes positions on a common
scale. The best match for each explicit term survives the ranking step.
If you omit `terms`, search uses the query's words without that guarantee.

`graph_hops` defaults to one. Expansion follows active neighbours through
topic, tag, support and relationship edges. It skips history, review,
source and attribution edges. To follow specific links, supply
`edge_types` to `query_graph`. That list replaces the defaults. Retired
edges stay out of every traversal.

## What gets recorded

By default `search` stamps `retrieved_at` on returned nodes. This helps
`reflect` identify unused material and leaves ranking unchanged.
`EPIMEMER_RECORD_RETRIEVAL=false` disables the stamp and makes that
check less reliable.

The visualiser can highlight the nodes a tool returned. Choose a retrieval
record to dim other nodes. A declared empty result dims everything. A call
that supplied no node list leaves the view alone. For example, choosing
a reflection shows its nominees even if it inspected the whole graph.

The server keeps a limited history of these records, with caps on node IDs
and response text. A `direct` label here means a tool such as `find_nodes`
returned a node without ranking it.

[Tool list](../INTEGRATION.md#available-tools) · [User guides](README.md)
