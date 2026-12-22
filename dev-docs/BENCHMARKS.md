# Benchmarks

A record of measurements, taken with `scripts/bench.py` (`make bench`) and
`scripts/corpus_measure.py`.

Superseded runs are deleted rather than kept; `git log` holds them.

**When a change moves one of these numbers, measure before and after on the
same machine in the same session, then replace the numbers here with the new
ones.** Machine state moves results by tens of percent, so a same-session pair
with unchanged controls is trustworthy and a cross-run comparison is not.

## MCP catalog size

Run `uv run --no-sync python scripts/measure_catalog.py` to measure every
registered tool offline. Add tool names to measure a selection. The script
reads definitions without starting the server or opening a graph.

```sh
uv run --no-sync python scripts/measure_catalog.py reflect search
```

`catalog_chars` includes the brackets and commas in the compact JSON list.
`instructions_chars` counts the rules separately. `field_chars` measures each
field's JSON value. Description lengths count the text itself. Escaping
counts toward the rest of the schema. Compare the same tools and FastMCP
version before and after a change. These figures measure characters and
cannot tell you how many tokens a client sends.

Checked in Codex CLI 0.179.0 on 22 December 2026. Run this separately in a
session with `ALL_TOOLS`. It counts discovery descriptions, including generated
declarations and repeated rules. Leave `names` empty for the full catalog.

```js
const names = new Set()
const prefix = "mcp__epimemer__"
const matches = ALL_TOOLS.filter(t => t.name.startsWith(prefix) &&
  (!names.size || names.has(t.name.slice(prefix.length))))
text({tools: matches.length, chars: matches.reduce((n, t) => n + [...t.description].length, 0)})
```

## How to read these

- **Embeddings are mocked** (`mock-384`, genuinely 384-wide) unless a row says
  otherwise. Model inference is a constant per text that would dominate and
  hide the graph costs this exists to expose. In the 2,400-node test below,
  ingest took **7.8× longer** with `all-MiniLM-L6-v2`.
- **Survival rates depend on the corpus and the text length, and every row
  says which.** The mock builds vectors from hash bytes, so under it every
  pair sits near 0.75 cosine and almost nothing clears the 0.80 bar at 384
  dimensions (0.05%). Under the real model, pair similarity is dominated by
  text length: over a fixed 17-word vocabulary it climbs from 0.62% of pairs
  clearing 0.80 at 4 words, through 1.11% at 8 (fact length, what `reflect`
  scores), to 74.9% at a paragraph. A survival rate is meaningless without
  the text length it was measured at.
- The seeded runs use four nodes per segment and five segments per document.
- **All network numbers are loopback.** A remote SurrealDB is worse by the RTT
  difference times the round-trip count.
- **Absolute SurrealDB figures are soft.** They move with whatever else the
  machine is doing; the shapes and the ratios are the durable part.

## Where things stand

On 21 December 2026 we ran the working tree with the bounded reads changes
on an Apple M4 Max, macOS 27.2.1 and Python 3.14.10. SurrealDB 4.0.1 ran in
memory and PostgreSQL 17.12 used its default storage. Both ran in local containers.
SQLite used a fresh directory for each size.

The scaling run uses the templated corpus and mock embeddings. Times are in
**milliseconds**. Search shows the median and the 19th fastest of 20 calls.
We timed `list_sources` and `reflect` once each. These are direct function
calls. MCP adds response formatting and enforces a time limit.

| Backend | Nodes | Docs/min | Search p50 | Search p95 | `list_sources` | `reflect` |
|---|---:|---:|---:|---:|---:|---:|
| Memory | 2,000 | 6,943 | 101.8 | 103.5 | 33.0 | 242.9 |
| Memory | 4,000 | 7,062 | 196.1 | 199.7 | 66.9 | 559.5 |
| Memory | 8,000 | 7,100 | 375.7 | 386.8 | 174.9 | 1,241.8 |
| SQLite | 2,000 | 6,432 | 63.1 | 67.2 | 18.8 | 175.5 |
| SQLite | 4,000 | 6,619 | 120.8 | 130.7 | 39.2 | 351.7 |
| SQLite | 8,000 | 5,621 | 245.4 | 319.5 | 103.0 | 846.5 |
| SurrealDB | 2,000 | 1,445 | 194.5 | 229.8 | 295.4 | 795.8 |
| SurrealDB | 4,000 | 1,663 | 230.5 | 247.2 | 589.4 | 1,638.6 |
| SurrealDB | 8,000 | 1,523 | 332.9 | 385.6 | 1,244.3 | 3,377.5 |
| PostgreSQL | 2,000 | 3,425 | 142.0 | 159.2 | 93.5 | 321.7 |
| PostgreSQL | 4,000 | 3,618 | 233.9 | 240.8 | 157.1 | 666.8 |
| PostgreSQL | 8,000 | 3,666 | 423.5 | 473.3 | 368.9 | 1,373.9 |

### What the 30-second limit means

In this workload each topic has three items. Split detection needs at least
four, so these rows tell us little about a graph with a few very large topics.
On one such graph, with 3,304 nodes and 23,017 edges, `reflect` timed out on
every attempt. We measured a later [copy of that graph](#timing-reflect-on-an-exported-graph)
before and after the change. Node count alone cannot
predict when a call will hit the limit.

### Where ingest slowed down

We ran each version three times in memory with 200 documents, 4,000 nodes,
17,000 edges and mock embeddings. The table gives median throughput.

| Epimemer | Petritype | Docs/min |
|---|---|---:|
| 0.5.3 | 0.5.0 | 11,900 |
| 0.5.4 | 0.7.0 | 7,332 |
| 0.5.5 | 0.7.0 | 7,432 |
| Working tree | 0.7.0 | 7,335 |

The drop came with the pipeline changes in 0.5.4. In separate timed runs,
executing the edge creation pipeline for those 200 documents went from
77 to 534 ms and segmentation from 18 to 117 ms. Batch writes went from
498 to 507 ms. The August benchmark built only 13,000 edges at this size,
so it gives a different workload.

## Earlier measurements of individual operations

The following experiments used the code available at the time. The scaling
table above gives current timings.

**The exact-content lookup on the write path needs its index named**
(`CONTENT_LOOKUP` in `surrealdb_adapter.py` says why):

| topics | planner's own choice | with a `content` index defined | with the index named |
|---|---|---|---|
| 400 | 1.05 ms | 1.08 ms | |
| 1,200 | 2.63 ms | 2.04 ms | |
| 3,000 | 4.02 ms | 4.30 ms | **0.53 ms** |

The index's write cost is +4.6% on a 3,000-node seed, inside run-to-run
spread, cheap enough that ingest affords one such lookup per fact, which is
what the verbatim-recurrence check needs.

**In-memory endpoint indexes cost about 102 bytes per edge** (3.2 MiB at
32,500 edges), roughly what the `edges` dict's own table and keys cost.

**In the templated run, `reflect` spent most of its time moving data on
SurrealDB.** In-memory
it is arithmetic: both pair phases compare every pair, which is genuine work
rather than redundancy, done as block-wise matrix products, and batching the
storage reads buys nothing there (1.03 to 1.10×, noise). On SurrealDB it is
payload.

In an earlier 4,000-node run, `reflect` spent 1,840 of 2,032 ms inside 87
queries. Reading fact and topic vectors took 894 ms, edges took 430 ms and
nodes took 349 ms. The first phase to use shared data pays for reading it.

### What the soundness check and boundary proposals add to `reflect`

In-memory, mock embeddings, median of three, each measured against the same
graph with that one phase stubbed out:

| nodes | soundness check | boundary proposals |
|---|---|---|
| 1,000 | **10.1 ms** (of 95.7) | **9.7 ms** (of 101.4) |
| 3,000 | **27.7 ms** (of 295.4) | **25.6 ms** (of 324.2) |

Both linear, and about 10% of a call each at both sizes, nearly all of it
batched reads: the graph measured carries no intervals, so both phases pay
their floor and report nothing, which is the common case.

**Ordering the reads is worth a third of the soundness check.** Fetching
every premise fact and then discarding the undated ones cost 41.0 ms at 3,000
nodes; reading validity first and fetching only the premises that can still
form a pair costs 27.7 ms. On an undated graph no nodes are fetched at all.

### What retrieval reinforcement costs

`search` writes every returned node back with a fresh `retrieved_at`, k extra
writes per call, on by default (`EPIMEMER_RECORD_RETRIEVAL=true`). Measured
with `--skip-reflect`: +5% in-memory, +8 to 12% on SurrealDB (+14 to 17 ms).
Flat in graph size, since k does not grow with the graph. It changes no
crossing, and it is the only per-node write left in the read path.

### What corroboration costs, and why it is opt-in

Median ms per call, over the node set a real `search(k=10, graph_hops=1)`
returns, localhost SurrealDB 3.0.5 and the in-memory store, mock embeddings:

| backend | nodes | sim/fact | sim edges | result set | `review_labels_for` | `validity_for` | `corroboration_for` | `search` p50 |
|---|---|---|---|---|---|---|---|---|
| memory | 400 | 0 | 0 | 37 | 0.11 | 0.29 | **1.46** | 18.2 |
| memory | 400 | 3 | 595 | 55 | 0.16 | 0.39 | **5.36** | 19.8 |
| memory | 400 | 10 | 1,991 | 100 | 0.42 | 0.76 | **17.3** | 23.1 |
| memory | 2000 | 0 | 0 | 37 | 0.09 | 0.23 | **1.28** | 83.1 |
| memory | 2000 | 3 | 3,000 | 46 | 0.13 | 0.32 | **5.37** | 86.1 |
| memory | 2000 | 10 | 9,993 | 107 | 0.51 | 0.84 | **34.0** | 89.8 |
| surrealdb | 400 | 0 | 0 | 36 | 9.48 | 3.17 | **30.1** | 139 |
| surrealdb | 400 | 3 | 595 | 56 | 14.4 | 4.78 | **52.1** | 182 |
| surrealdb | 400 | 10 | 1,991 | 93 | 29.7 | 10.0 | **109** | 267 |
| surrealdb | 2000 | 0 | 0 | 37 | 33.1 | 10.8 | **108** | 346 |
| surrealdb | 2000 | 3 | 3,000 | 51 | 63.5 | 19.6 | **235** | 420 |
| surrealdb | 2000 | 10 | 9,993 | 111 | 41.6 | 37.4 | **540** | 545 |

The `search` column is the plain call, without corroboration.

**Two costs, and they are separable.** With no similarity edges it is about
3× `review_labels_for` on SurrealDB, which is round-trips: twelve batched
queries against that function's four. With edges it is the fan-out into each
node's similarity neighbourhood, which nothing bounds; at degree 10 it is
nearly the whole call.

**Default-off rests on the round-trip cost alone**: the degree-0 column is
still several times every other annotation, so `include_corroboration` is
false by default and the cost is stated in the tool description. The
similarity edges here are synthetic (`--similarity-degree`); real ones are
written one `one_claim` verdict at a time, so real degree stays far below 10
for a long while. Corroboration does not read `assessed` edges, so if this
cost climbs, `assessed` in the neighbourhood walk is a bug. Re-measure against
real degrees when a graph has a few dozen judged pairs.

Collapsing the six typed neighbourhood queries into one untyped
`get_edges_for` per direction trades round-trips for bytes: the degree-0
column argues for it and the degree-10 one against.

---

## What real text looks like

Two questions turned on what real text does rather than generated text, so
these were taken from graphs of real ingested content (`epimemer/notes`, 568
nodes and 80 segments at the time; `epimemer/petritype-server`, 136 nodes and
28 segments), read without opening a storage backend, since those namespaces
must not be written to. `scripts/corpus_measure.py`.

### Node text does not reach the embedding window, and segments are never embedded

`all-MiniLM-L6-v2` truncates at 256 word-pieces. Tokenised lengths over both
graphs:

| corpus | n | median | p95 | max | over 256 |
|---|---|---|---|---|---|
| fact | 350 | 30 | 56 | 81 | **0** |
| inference | 124 | 38 | 56 | 63 | **0** |
| topic | 150 | 20 | 38 | 69 | **0** |
| **segment** | **108** | **148** | **305** | **496** | **12 (11.1%)** |

Nodes have 3× headroom at their worst, and graph growth does not change
that: a fact is one sentence by construction. Segments cross the window
routinely and are never embedded; BM25 indexes the whole field. Anyone adding
segment embedding meets this precondition on `EmbeddingRecord.item_id`.

### `reflect`'s surviving-pair rate on real prose is about 0.01%

Same model, the real 0.80 threshold, and the stored vectors written at ingest,
so this is the distribution `reflect` sees:

| corpus | items | pairs | survivors | rate | median pair similarity | p99.9 |
|---|---|---|---|---|---|---|
| bench fact text (control) | 400 | 79,800 | 887 | 1.11% | 0.500 | 0.883 |
| real facts, `notes` | 277 | 38,226 | 4 | **0.0105%** | **0.164** | 0.683 |
| real facts, `petritype-server` | 73 | 2,628 | 0 | **0.0%** | 0.160 | 0.720 |
| real topics, `notes` | 112 | 6,216 | 1 | 0.0161% | 0.153 | 0.707 |

Read the distribution, not the rate: four survivors is too few to trust as a
rate, but 38,226 pairs locate the distribution, and it sits nowhere near the
threshold. At about 580 bytes per surviving pair that projects to about 210
pairs and 0.1 MB at 2,000 facts, 5,200 pairs and 3 MB at 10,000.

Three things this does not establish:

- **A claim-duplicate corpus is the worst case, and it is a different thing.**
  The same news story from fifty outlets is claim-duplicate; dev notes are
  subject-similar, which is much weaker. Planting (below) makes the shape
  measurable.
- **The rate's behaviour with size is unmeasured.** Subsets at n = 50, 100
  and 200 produced 0, 0 and 1 survivors, too few to fit a trend. If mutual
  similarity rises as a graph fills in one domain, the projection is a floor.
- **The nomination cap is a response bound, not a memory bound.** The pair
  lists are truncated to `max_nominations` for readability; nothing caps the
  pairs computed before that.

---

## The corpus is an input

`bench.py` generates its corpus, and the corpus decides every figure that
scales with surviving pairs. Every emitted record names its corpus and its
provider, because a cost figure is only comparable with a later one if the
corpus it was taken over is recorded beside it.

### Widening the vocabulary does not produce prose

400 sentences, the real model, the fact threshold:

| corpus | survivors / 79,800 | rate | median pair |
|---|---|---|---|
| 17-word bag, 8 words per sentence | 903 | 1.13% | 0.495 |
| 17-word bag, 12 words per sentence | 2,761 | 3.46% | 0.603 |
| 200-word bag | 0 | **0.0%** | 0.316 |
| 2,000-word bag | 0 | 0.0% | 0.306 |
| 20,000-word bag | 0 | 0.0% | 0.303 |
| this repository's own `dev-docs` prose | 1 / 46,056 | 0.0022% | 0.130 |

There is nothing between 1.13% and zero, and real prose sits at about 0.01%.
What survives a pair scorer is shared phrasing: a narrow bag makes every
sentence a near-copy of every other, a wide bag makes none a copy of any, and
real prose is mostly unrelated claims plus a few genuine restatements. A
corpus drawn from six domains of subject, verb and qualifier phrases still
survived at 0.48%, because two sentences sharing a subject and a verb differ
only by a qualifier.

### The diverse corpus, and planting

`--corpus diverse` (the default) builds sentences from slots wide enough that
two draws rarely share phrasing, and `--duplicate-groups` /
`--duplicate-size` plant restatement clusters, one claim as several sources
would put it. 1,200 facts, real embeddings:

| corpus | surviving pairs / 719,400 | rate | planted |
|---|---|---|---|
| templated | 8,413 | 1.17% | |
| diverse | 9 | **0.0013%** | 0 |
| diverse, 60 clusters of 10 | 2,712 | 0.377% | 2,700 |

Real facts in the `notes` graph sit at 0.0105%, so the diverse base is on the
right side of real prose. The planting is exact: 2,700 planted gives 2,712
survivors, 80 gives 81, one clique of 50 (1,225 planted) gives 1,226, so the
generator contributes a residue in the single digits and a survivor count can
be chosen before the run.

### What a near-duplicate corpus costs

1,200 facts, in-memory, real embeddings, median of three seeds:

| corpus | surviving pairs | `reflect` |
|---|---|---|
| diverse | 3–11 | 333 ms |
| diverse, 2,700 planted | 2,706–2,796 | 349 ms |

**A thousandfold more surviving pairs costs 5%.** The extra lands in
`contradiction_detection` (57 to 68 ms); `boundary_proposals` and
`inference_merge_nomination` get cheaper, because planting replaces facts and
a planted corpus holds fewer distinct claims. Survivors are truncated to
`max_nominations` before anything downstream sees them.

### Real embeddings end to end, and embedding on its own

2,400 nodes, in-memory:

| provider | ingest | vs mock |
|---|---|---|
| `mock-384` | 0.52 s | |
| `all-MiniLM-L6-v2` | 4.06 s | **7.8×** |

The table measures ingest. `search` embeds the query, and `reflect` can
embed topic material during split detection. Each needs its own timing.

Embedding on its own, texts per second, 12-word sentences:

| provider | batch 1 | batch 32 | batch 256 |
|---|---|---|---|
| `mock-384` | 37,400 | 38,500 | 38,200 |
| `all-MiniLM-L6-v2` | **174** | 2,300–5,800 | 2,300–5,800 |

Batching is worth 14× to 34×, all of it won by 32. The mock is flat, which
makes it the right baseline.

### Timing `reflect` on an exported graph

On 21 December 2026 we imported the same export into temporary SQLite and
SurrealDB stores. It held 3,790 nodes, 3,298 of them active, and 23,092
edges. We timed one full pass per version and backend after rebuilding
the vectors with `all-MiniLM-L6-v2`. All twelve phases ran.

| Backend | 0.5.5 total | Working tree total | Split detection on 0.5.5 | Split detection on working tree |
|---|---:|---:|---:|---:|
| SQLite | 39.28 s | 1.00 s | 38.84 s | 0.49 s |
| SurrealDB | 39.73 s | 3.31 s | 37.90 s | 0.70 s |

The two largest topics held 1,222 and 1,276 items. In a separate profile,
choosing the two most distant vectors for those topics took 33.78 seconds.
Embedding the material for all four topics took 2.54 seconds. The new code compares vectors
in blocks and reuses stored embeddings.

We also compared the full results on SQLite with the nomination cap raised
above the number of results. Every nomination matched in content and order.
Both versions evaluated four topics and proposed no splits. They assigned
every item to the same cluster, even though the stored and freshly computed
vectors differed.

### A repeatable test with large topics

`--large-topics 2` adds topic links after ingest and keeps the original
links. With 3,300 nodes, the diverse corpus and real embeddings, we measured
1,238 and 1,237 items in the two topics. The watched in-memory pass took
1.15 seconds, including 0.55 seconds for split detection.
The generated graph approximates the topic sizes without using private data.

### Phase timings on the templated corpus

`--reflect-phases` times a second pass and records each phase. The table
shows milliseconds at 4,000 nodes with mock embeddings. The totals include
work outside the phases.

| Phase | Memory | SQLite | SurrealDB | PostgreSQL |
|---|---:|---:|---:|---:|
| `pending_review` | 44.9 | 41.1 | 69.1 | 75.5 |
| `archival_nomination` | 75.8 | 45.8 | 269.1 | 105.0 |
| `enrichment_scan` | 53.5 | 33.0 | 177.8 | 56.7 |
| `topic_consolidation` | 43.8 | 32.5 | 185.3 | 70.5 |
| `similar_inference_nomination` | 79.5 | 34.6 | 262.0 | 65.9 |
| `soundness_check` | 37.9 | 21.2 | 92.7 | 59.4 |
| `inference_merge_nomination` | 22.7 | 13.1 | 39.8 | 21.8 |
| `relation_consolidation` | 37.0 | 38.2 | 56.0 | 38.8 |
| `boundary_proposals` | 33.4 | 17.9 | 53.8 | 32.9 |
| `contradiction_detection` | 98.2 | 73.5 | 400.2 | 139.5 |
| `recurrence_detection` | 0.1 | 0.1 | 0.1 | 0.2 |
| `split_detection` | 0.2 | 0.2 | 0.2 | 0.2 |
| **Total** | 533.5 | 357.9 | 1,617.0 | 674.8 |

### A corpus that carries intervals, and what the soundness check really costs

`--dated-share` gives documents a period and their facts the same one, on the
`sourced_from` edge where a period lives. `find_unsound_inferences` on its
own, 1,200 facts and 600 inferences:

| corpus | soundness |
|---|---|
| undated | 22.5 ms |
| dated, 1,200 dated premises, two per inference | **46.4 ms** |

The early-out is worth half the phase: an undated graph fetches no premise
nodes at all.

The quadratic part, holding the dated fact count at 1,200 and varying how
many of them one inference rests on:

| dated premises per inference | comparisons | overhead over undated |
|---|---|---|
| 2 | 600 | 24.7 ms |
| 5 | 2,400 | 25.8 ms |
| 10 | 5,400 | 26.9 ms |
| 20 | 11,400 | 32.2 ms |
| 40 | 23,400 | 42.8 ms |

39× the comparisons buys 1.7× the overhead. A premise pair costs about 0.8 µs
against a 20 µs per-premise fetch, so the fetch dominates until an inference
carries a couple of hundred dated premises.

---

## What defining the full-text index costs, once

`DEFINE INDEX ... FULLTEXT` backfills every existing row, and `_setup_schema`
runs inside `connect()`, which has no progress reporting. Measured against
SurrealDB 3.0.5 over ws://localhost, indexes dropped and redefined three
times per size, median reported. Each node carries a 14-word sentence and each
segment a 40-word one; both corpora are indexed.

| Nodes | Segments | Documents indexed | First connect | Steady connect |
|---|---|---|---|---|
| 1,000 | 1,000 | 2,000 | **1.0 s** | 31 ms |
| 3,000 | 3,000 | 6,000 | **3.8 s** | 30 ms |
| 10,000 | 10,000 | 20,000 | **19 s** (13–24 s) | 59 ms |

Roughly 0.5 to 1 ms per indexed document, with a spread at 10,000 wider than
the gap between the first two sizes: "seconds, growing with the graph" rather
than a clean linear law. It happens once per graph; `ISSUES.md` carries the
trigger and the fix.

---

## Before optimising anything here

**Profile first**: seed via `bench._seed`, wrap one `await reflect(...)` in
`cProfile`, sort by cumulative time.

On a networked backend, **count round-trips before timing anything**: wrap
`SurrealDBStorage._query` in a counter and attribute each call to its caller,
cheap enough at 400 nodes. Attribute to the reflect phase as well by
subscribing to the pipeline event bus; the phase boundaries are exact because
`reflect` is sequential. The first phase to use the topic material pays for gathering it.

**Then check the query plan, not just the call count.** A call count says
which site is hot; `EXPLAIN` says whether each call is O(1) or O(table).
`EXPLAIN` output is a nested `children` tree; walk it for `IndexScan` and the
`index` attribute, and treat no index attribute as a full scan.

---

## Not yet measured

- **A remote (non-loopback) SurrealDB.** Every network number here is
  localhost. A round-trip over a real link is not a round-trip over a socket,
  and `contradiction_detection`'s share is what would move.
- **A claim-duplicate corpus that was ingested rather than planted.** Planted
  clusters are as similar as the substitution table makes them, which is a
  choice made here and observed nowhere.
- **Whether the surviving-pair rate moves with graph size.** The diverse
  corpus's accidental survivors grow sub-linearly in pairs (2 to 9 as pairs
  went 79,800 to 719,400), but a generator with no topical fill-in cannot
  speak to a real graph filling in one domain.
- **`query_changes` with lifecycle episodes.** The window predicate adds two
  array-filter scans per row on top of the existing full scan, on SurrealDB.
  Correct, unindexed, unmeasured, and probably irrelevant at current sizes.

---

## Reproduction

```bash
make bench BENCH_N=2000,4000,8000 BENCH_ARGS="--sqlite --corpus templated --reflect-phases"
make bench BENCH_N=3300 BENCH_ARGS="--large-topics 2 --real-embeddings --reflect-phases"
uv run --no-sync python scripts/bench.py --reflect-bundle PATH --real-embeddings
```

The first command runs memory and SQLite. To include the two server backends,
set `EPIMEMER_BENCH_URL` to the WebSocket URL of a disposable SurrealDB
server, such as `ws://127.0.0.1:8123/rpc`, and `EPIMEMER_BENCH_POSTGRES_DSN`
to a connection string for a disposable PostgreSQL database. The PostgreSQL
user needs permission to create schemas. Each size gets its own SurrealDB
database in `epimemer_bench` and its own PostgreSQL schema. The script drops
them when the run ends unless you pass `--keep`.

The second command uses the default diverse corpus. Run it with the server
variables unset to time memory alone. The third takes an exported graph
in place of `PATH` and runs only on temporary SQLite storage. Real embeddings
use the local sentence transformer model.

The script writes one JSON record per operation to standard output. For
`reflect`, `returned` counts the entries in each list and `truncated` names
the lists the cap shortened. An incomplete pass fails the benchmark.

### The real-corpus figures

These two examples assume copies of the named graphs in a disposable
SurrealDB namespace called `bench_copies`.

```bash
uv run --no-sync python scripts/corpus_measure.py --url http://127.0.0.1:8123 --namespace bench_copies \
  --database notes,petritype-server --synthetic-control 400
```

`scripts/corpus_measure.py`'s docstring says why it reads without opening a
storage backend. The numbers are specific to the graphs measured, which is why
every table names its corpus and size.

### Do supplied priors carry a reason?

Whether tool guidance produces a `confidence_basis`, which is asked for
rather than enforced. Over both real graphs, every rated non-default node
carried one (163 of 163), and no node written since confidence became
optional sits at a rated `0.5`: they are stored absent instead. So the
enforcement fallback stays unbuilt.

```bash
uv run --no-sync python scripts/corpus_measure.py --url http://127.0.0.1:8123 --namespace bench_copies \
  --database notes,petritype-server --skip-survival
```

`confidence_basis` is stored in `node.metadata`; querying
`value.confidence_basis` returns a clean 0% that looks like a finding.
