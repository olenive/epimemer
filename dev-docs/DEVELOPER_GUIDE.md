# Developer guide

A reference for maintainers: debugging each part, and the rules that changes
to storage and to the tool layer keep.

## Running tests

`CONTRIBUTING.md` has the setup, the default suite, the opt-in SurrealDB and
Postgres targets, and the checks to run before a review. Two additions:

Against a Postgres you started yourself, set the DSN and select the Postgres
tests. `--extra postgres` brings the driver, which `uv sync --extra dev`
leaves out:

```bash
EPIMEMER_TEST_POSTGRES_DSN=postgresql://postgres:epimemer@127.0.0.1:5433/postgres \
    uv run --extra postgres pytest tests -q -k postgres
```

For a persistent local SurrealDB outside the test run, on macOS,
`scripts/start_local_surrealdb.sh` starts one via Colima on disk and registers
the MCP server with Claude Code against it.

## Debugging individual sections

Each pipeline is independently testable. Segmentation, edge creation and
retrieval are Petri nets with typed places and transitions; reflection and the
timeline functions are plain functions.

Rules a fix keeps, whichever part it is in:

- **Repair the class, not today's instances**: a default for the values a
  mapping does not list, so a value added later cannot fall through wrongly.
- **A rule stated for one branch of a conditional is not a rule the code
  applies**: check every branch that carries the same risk.
- **A transaction taking a domain object decides whether the argument is a
  request or a snapshot**, and says which.
- **An enumeration of write paths in a design ages**: the guard is a test that
  exercises every path.
- **A guard that must not miss a site parses the source** and compares what it
  finds against a declared list, in both directions; a guard whose reach is an
  accident of where the code sat fails open.
- **Ask what reads this** of any field: a value nothing consumes is a defect.
- **Run a migration against real data**: a suite that always builds a
  well-formed graph cannot see a defect whose precondition is a graph nobody
  set up.
- **A rule stated only in a comment is a rule the code does not have**: make it
  a structure with a test over it, as `EDGE_SHAPES` is.

### Core types and storage

All Pydantic models live in `epimemer/core/types.py`. Test storage with
`InMemoryStorage`, which has no external dependencies:

```python
import asyncio
from epimemer.storage.memory import InMemoryStorage
from epimemer.core.types import Topic


async def main():
    store = InMemoryStorage()
    t = Topic(content="test topic", source_id="s1")
    await store.store_node(t)
    got = await store.get_node(t.id)
    print(got)


asyncio.run(main())
```

For SurrealDB, use embedded mode (`mem://`); no server needed, and the `dev`
extra brings the engine:

```python
from epimemer.storage.surrealdb_adapter import SurrealDBStorage


async def main():
    store = SurrealDBStorage(url="mem://")
    await store.connect()
    # ... use store ...
    await store.close()
```

### Segmentation

Petritype 0.7's `Runner.run(ctx)` drives a net to quiescence. To inspect
one firing at a time, pass `stop_after_n_firings=1` in sequential mode.
The runner updates `ctx.net` in place. The returned `summary.counts.landed`
counts successful firings in that call.

```python
import asyncio
from petritype import RunContext, Runner
from epimemer.core.types import RawDocument
from epimemer.pipelines.segmentation.paragraph_split import paragraph_split_segmentation_net


async def main():
    doc = RawDocument(content="First paragraph.\n\nSecond paragraph.\n\nThird.")
    graph = paragraph_split_segmentation_net(doc)
    ctx = RunContext(net=graph)

    summary = await Runner.run(ctx, stop_after_n_firings=1)
    print(f"Fired: {summary.counts.landed}")
    segments = graph.place_named("Segments").tokens
    print(f"Segments: {[s.text for s in segments]}")


asyncio.run(main())
```

### Decomposition

Decomposition is the calling agent's job, so there is no in-process net to
debug: `segment` returns passages, the agent extracts nodes, and
`store_decomposition` persists them. To exercise that path, build the nodes by
hand and call `store_decomposition` directly (see *MCP tools* below).

### Query layer

```python
import asyncio
from petritype import RunContext, Runner
from epimemer.embeddings.mock import MockEmbeddingProvider
from epimemer.pipelines.query.hybrid_retrieval import hybrid_retrieval_net
from epimemer.pipelines.query.types import QueryRequest
from epimemer.storage.memory import InMemoryStorage


async def main():
    storage = InMemoryStorage()
    emb = MockEmbeddingProvider(model_id="mock", dimension=8)

    # ... populate storage with nodes and embeddings ...

    request = QueryRequest(query_text="your query", k=5, graph_hops=1, model_id="mock")
    graph = hybrid_retrieval_net(request, emb, storage)
    ctx = RunContext(net=graph)

    # The first firing is plan_retrieval, which forks the request into the two
    # arms; the next two are the arms themselves, in declaration order.
    await Runner.run(ctx, stop_after_n_firings=1)
    print(f"Lexical terms: {graph.place_named('LexicalQuery').tokens[0].terms}")

    await Runner.run(ctx, stop_after_n_firings=2)
    print(f"Vector results: {graph.place_named('VectorResults').tokens}")
    print(f"Lexical results: {graph.place_named('LexicalResults').tokens}")

    # Fusion, lineage collapse, expansion and assembly finish the run.
    await Runner.run(ctx)
    print(f"Result: {graph.place_named('QueryResult').tokens[0]}")


asyncio.run(main())
```

### Reflection

The `reflect` tool composes the analysis functions in
`epimemer/pipelines/reflection/`, every one of which reads only. Results come
back as candidates for the agent to act on via `apply_reflection` or a
resolution tool, and `reflect` itself never changes the graph. Debug the whole
thing through the tool function:

```python
import asyncio
from epimemer.embeddings.mock import MockEmbeddingProvider
from epimemer.mcp.tools import reflect
from epimemer.storage.memory import InMemoryStorage


async def main():
    storage = InMemoryStorage()
    emb = MockEmbeddingProvider(model_id="mock", dimension=8)

    # ... populate storage ...

    result, meta = await reflect(storage, emb, similarity_threshold=0.85)
    print(f"Similar topic pairs: {result['similar_pairs']}")
    print(f"Split candidates: {result['split_candidates']}")
    print(f"Contradictions: {result['contradictions']}")
    print(f"Pending review: {result['pending_review']}")


asyncio.run(main())
```

To isolate one stage, call its module function directly:
`find_similar_topic_pairs` from `topic_consolidation`, or
`nominate_archival_candidates` from `archival`.

**Two rules for any new nominator, and they are a pair.** Every sweep is
recomputed from the graph as it stands:

- **A sweep that records no declines re-offers what an agent already refused,
  on every pass.** Accepting a nomination usually removes its subject from the
  population and refusing does not, so the sweep needs a suppression index it
  reads, separate from the journal that audits it: the `assessed` edge for
  fact pairs, `RelationVerdict` for label pairs, the `retention` journal row
  for single nodes, and the `boundary_declined` journal row for boundary
  proposals. The `deferral` journal row is the one suppression that lapses: it
  holds a `never_retrieved` node back for a number of reflect rounds that
  doubles with each deferral, measured from the row's `at_round`
  (`deferral.py`). The nominator and the tool that accepts a deferral ask one
  predicate, `never_retrieved_exclusion`, so a deferral is accepted only for a
  node the nominator counts as a never-retrieved nominee.
- **A suppression with no way back makes every wrong decline permanent.**
  `reopen` is the way back for each of these indexes: it retires the
  `assessed` edge the way a moved `TIMELINK` is retired, so the pair is
  nominated again and nothing is asserted about the answer (`reopening.py`). A
  one-node reopen clears a keep and a waiting deferral alike. A new nominator
  needs its own way back. The `one_claim` retraction stays one-way, because a
  false unification manufactures agreement while a withdrawal only
  under-counts.

A cycle in a feature nobody has built is a precondition, not a defect: record
it against the thing that would create it rather than in a shared list.

### Timeline functions

Timeline functions are pure: no async, no storage needed.

```python
from datetime import datetime, timezone
from epimemer.core.types import Timeline
from epimemer.pipelines.timeline.functions import add_timepoint, find_nearest, get_in_range

tl = Timeline(name="History of AI")
tl, tp1 = add_timepoint(tl, start=datetime(2023, 3, 14, tzinfo=timezone.utc), label="GPT-4")
tl, tp2 = add_timepoint(tl, start=datetime(2024, 5, 13, tzinfo=timezone.utc), label="GPT-4o")
tl, tp3 = add_timepoint(tl, label="sometime in the future")

print(f"Timepoints: {[(tp.label, tp.start) for tp in tl.timepoints]}")

nearest = find_nearest(tl, datetime(2024, 1, 1, tzinfo=timezone.utc), k=1)
print(f"Nearest to 2024-01-01: {nearest[0].label}")
```

### MCP tools (without server)

```python
import asyncio
from epimemer.embeddings.mock import MockEmbeddingProvider
from epimemer.mcp.config import ServerConfig
from epimemer.mcp.tools import segment_text, search
from epimemer.storage.memory import InMemoryStorage


async def main():
    storage = InMemoryStorage()
    emb = MockEmbeddingProvider(model_id="mock", dimension=8)
    config = ServerConfig(storage_backend="memory", embedding_provider="mock")

    # Step 1: segment
    result, meta = await segment_text("Some text to segment.", storage, emb, config)
    print(f"Segments: {result}")

    # Step 2: search (after store_decomposition populates nodes)
    result, meta = await search("Some text", storage, emb, k=5)
    print(f"Search: {result}")


asyncio.run(main())
```

### A server that will not start

Read `EPIMEMER_LOG_FILE`. A client reports only that the connection failed,
and the process's stderr goes with it; the lifespan writes the reason and the
traceback to that file at ERROR before it re-raises, and one INFO line naming
the version, storage backend and embedding provider when it gets through. An
empty file means the failure came before logging was configured, in practice
that the log path itself could not be opened.

```bash
# Start the server the way a client does, and print what it wrote
python scripts/check_server_starts.py

# Whatever interpreter you want to ask about, including a bare install
/path/to/venv/bin/python scripts/check_server_starts.py
```

The lifespan is built for the first call that needs it rather than at connect,
so a handshake alone proves nothing: the script calls a tool. The same check
runs in `tests/mcp/test_server_starts.py` and, from a plain install with no
optional extras, in the `server-starts` CI job.

### Imports in code the server runs

A server process outlives upgrades of the package, so it must hold every
Epimemer module it will ever use by the time it has started. Import at the top
of the module. An import inside a function is allowed where a cycle forces it
and the module is loaded at startup anyway, and for the storage backend and
embedding provider that configuration chooses. `tests/mcp/test_no_late_imports.py`
fails on any other.

Two things follow for tests. Patch a name where it is used,
`epimemer.mcp.tools.<name>`, since the tools no longer import it afresh on each
call. A lifespan built by hand needs `version` and `read_installed_version`,
and `guide` if the test calls the guide; the `started_deps` fixture in
`tests/mcp/conftest.py` runs the real lifespan.

## Petri net visualisation

Any net renders through Petritype's plotting modules, which need
`petritype[viz]` and the Graphviz `dot` binary on the path, neither of which
Epimemer installs. Run `uv pip install 'petritype[viz]>=0.7.0,<0.8'` in the
venv and `brew install graphviz` or the platform's equivalent.

```python
from petritype.plotting.rustworkx_graph import RustworkxGraph
from petritype.plotting.simple_graphviz import SimpleGraphvizVisualization

from epimemer.core.types import RawDocument
from epimemer.pipelines.segmentation.paragraph_split import paragraph_split_segmentation_net

graph = paragraph_split_segmentation_net(RawDocument(content="Hello.\n\nWorld."))
diagram = SimpleGraphvizVisualization.graph(RustworkxGraph.from_net(graph))
```

The running server publishes the same nets live for a visualiser to draw
(`VISUALISATION.md`, Part C). Petritype reports each launch before the body
starts. The visualiser uses that event to light the transition, then reports
the actual output places and duration when the firing lands. Keep blocking
work off the event loop so the server can deliver those events promptly.

## Adding a new pipeline

1. Create `epimemer/pipelines/your_pipeline/` with `__init__.py`
2. Define intermediate Pydantic token types
3. Write transition functions (async if needed)
4. Decorate the factory with `@petri_net` and return
   `NetOperations.build(..., expect_acyclic=True)`. Declare each transition's
   inputs and outputs with `Arcs`. For zero or more results, use
   `Arcs.output(..., at_most="any")`. Capture live services in the factory's
   local functions. Petritype reserves transition `kwargs` for JSON constants.
5. Write tests in `tests/pipelines/test_your_pipeline.py`
6. If it needs an MCP tool: add the function to `mcp/tools.py`, register it in
   `mcp/server.py`, give it `expected_graph` (see *The active graph holds
   still*) and, if it calls `_judge_for_write`, `judge_token` and the tool's
   own name for the gate to log a refusal under

## Adding a new storage backend

1. Implement **every** method from `epimemer/storage/protocol.py`, with a
   no-op where an operation has nothing to do; there are no capability flags.
   This covers:
   - Core storage operations (documents, segments, nodes, edges, embeddings,
     timelines, metacontexts, the decision journal)
   - The multi-graph interface: `current_database`, `list_databases()`,
     `switch_database()`, `delete_database()`. Every backend supports
     multiple named graphs (default `"default"`); see `InMemoryStorage` for
     the in-process pattern, `SQLiteStorage` for one file per graph and
     `PostgresStorage` for one schema per graph
   - `normalize_for_storage` on write, so `None`-valued dict keys round-trip
     identically across backends: it drops them at every depth, a dict inside
     a nested model included, as SurrealDB does
   - Timestamp comparison by instant, never by text (see *Comparing
     timestamps*)
   - `graph_guard`, with `switch_database` taking its mover turn (see *The
     active graph holds still*). Every backend resolves its graph per call,
     so each needs it whether or not it has a connection
   - If the backend talks over a socket, it owns reconnection: an MCP server
     outlives the databases it talks to, so a dropped connection is rebuilt
     rather than raised forever. See `_reconnect` in `surrealdb_adapter.py`
     and the constraints in its comment, and `_run` in `postgres_adapter.py`
     for the same rules on a driver that reports a lost connection
   - `write_verbatim_tx`, which stores each record exactly as given, plus the
     whole-section reads beside it (`query_documents`, `query_segments`,
     `query_edges`). Graph bundles are built on those four, and
     `GRAPH_BUNDLES.md` §3 says what verbatim rules out
   - If the backend persists, its own versioned schema stepper run on open,
     and `SchemaTooNew` (`storage/protocol.py`) for a graph stamped newer than
     the code, raised before anything is written. A graph reaches a new
     backend through a bundle, at the current version, so a new backend ports
     none of SurrealDB's migrations
2. Add tests in `tests/storage/test_your_backend.py`, and add the backend to
   the fixtures in `tests/conftest.py`, `tests/storage/test_storage_parity.py`
   and `tests/storage/test_differential.py`
3. Add a factory branch in `epimemer/mcp/config.py`

## Comparing timestamps

**A timestamp comparison must be about instants, not about spelling.** If a
backend stores timestamps as text, as SurrealDB does, then `>=` compares two
strings, which is chronologically correct only while every rendering has the
same shape. The writers do not guarantee that: Pydantic omits the fractional
part when it is exactly zero, so a row written on a whole second renders
`…:41Z` while a bound renders `…:41.500000Z`, and `"Z" > "."` sorts the
earlier row *after* the later bound. The `Z` and `+00:00` suffixes differ the
same way. `datetime.now()` essentially never lands on a whole second, so a
test that builds its own timestamps never sees this.

**The rule has two halves, and the index decides which applies.**

| The field is… | Compare how | Who guarantees correctness |
|---|---|---|
| **not indexed** | through `instant()` in `surrealdb_adapter.py`, which wraps both sides in `type::datetime` | the reader |
| **indexed** | plainly, because wrapping the field drops the index scan | the **writer**, which must render one canonical shape (`iso_micros`) |

The measurements behind the split, taken on embedded SurrealDB on
2026-08-23:

- Converting costs about 2.3 µs per row scanned: 1.19× on a realistic
  `query_nodes` window over 10,000 rows, and under 2 ms on the real graphs.
- It costs nothing else at the unindexed sites, because `created_at`,
  `superseded_at` and the `lifecycle` timestamps have no index: both forms
  already plan as `Iterate Table`. Check the plan before assuming an index is
  being given up.
- Where a timestamp *is* indexed the picture inverts. A range over the
  decision journal's `decided_at` went from 6.2 ms to 281 ms at 50,000 rows,
  because wrapping the field turns `Iterate Index` into `Iterate Table`. That
  is why the journal pads on write instead, in `_decision_row`.

So a new comparison of an unindexed timestamp goes through `instant()`. A new
indexed timestamp field takes on the writer's obligation instead, and an index
added to a field something already compares through `instant()` needs the
comparison changed with it, or the index is dead weight.

The SQLite backend has no `instant()` and takes the writer's half everywhere:
every timestamp column and every bound it compares goes through `iso_micros`
in `storage/timestamps.py`, the same function the SurrealDB adapter pads the
journal with. `STORAGE_BACKENDS.md` §2 has the reasoning. The Postgres backend
needs neither half: its timestamp columns are `timestamptz` and its bounds are
passed as datetimes, so nothing is rendered to text.

`EXPLAIN` is how you check which case you are in:

```python
await store._query("SELECT * FROM fact WHERE created_at <= $at EXPLAIN", {"at": at})
# a TableScan child ('Iterate Table' in older plans)  → unindexed, use instant()
# an IndexScan child ('Iterate Index' in older plans) → indexed, pad on write instead
```

## The CLI is not a remedy an agent can reach

`epimemer/cli.py` refuses every embedded backend: `mem://`, `file://`,
`surrealkv://` and the in-memory store all live inside the server process, so
a second connection is a separate store rather than a second view of one
(`is_embedded_url`, `_embedded_advice`). An agent cannot run the CLI at all,
since it is the user's command, and nobody can run it against an embedded
configuration. So *"the user runs `epimemer <thing>`"* is a fallback for one
deployment shape, unavailable to the caller who hit the problem.

The rule: **a remedy the agent cannot issue, on a backend where the command
refuses, is not a remedy.** Where a design needs data to exist before
something works, create it on the write paths that already run.
`RELATION_LABELS.md` §2.3 is the worked example. Mechanical migrations run on
open (`_migrate_schema`), and only migrations that need a person's judgment
(`epimemer metacontexts declare`) stay in the CLI. Settings are different,
because they also have environment variables read at connect.

## The active graph holds still

**The active graph is process state, and one logical operation needs it not
to move.** Every backend resolves it per call, so a switch landing between two
steps of an operation sends the rest of that operation somewhere else.
`storage/active_graph.py` has the guard, and its docstring lists what moves
the graph. Everything else takes the other side:

```python
async with storage.graph_guard.using():  # a tool call, see _run_with_timeout
    ...
```

Users do not exclude each other (the common case is an uncontended lock and
an integer), and movers are preferred, so a busy session cannot starve a
visualiser's reads.

### And every call says which graph it means

The guard stops the graph moving *underneath* a call. It cannot tell you the
call started in the right graph: the agent's belief and `current_database` can
agree while a reconnect has put both somewhere else. That is `expected_graph`,
required on every tool except those *about* graphs, which
`NAMES_ITS_OWN_GRAPH` in `mcp/server.py` names.

Adding a tool means adding the parameter and forwarding it; the oracle in
`tests/mcp/test_graph_gate.py` walks the live registry and fails otherwise.
The check itself is one call to `tools.wrong_graph`, made inside the turn in
`_run_with_timeout` and again in `_judge_for_write`. Add no third call site
and no *setting*: a per-graph flag would be read from whichever graph the call
is actually in, disabling the guard in exactly the case it exists for.

Three rules for anything new:

- **Take the turn at the logical-operation boundary**, because a move only has
  to land between two of the several storage calls one tool makes. The
  boundaries are `_run_with_timeout` and each RPC `hub_client.py` answers.
- **A tool that moves the graph goes in `MOVES_THE_GRAPH`** (`mcp/server.py`).
  Taking `moving()` inside `using()` raises rather than hanging, but the tool
  has to be declared, because the default fails open.
- **A cross-graph read takes a mover's turn**, even though it only reads,
  because it moves the graph to get there. `review` is the worked example: its
  `elsewhere` locator counts the journal in every other graph, so it is in
  `MOVES_THE_GRAPH`, excludes other calls for its duration and reads a single
  instant in exchange.

**Testing concurrency here needs a real suspension point.** With in-memory
storage and the mock embedder every await completes without suspending, so
`asyncio.gather` runs the first call to completion and a test written that way
passes with the guard removed. See `_suspending` in
`tests/mcp/test_graph_turns.py`, and prove any new test fails without the fix
before trusting it.

**And run it on SurrealDB.** The in-memory store reads another graph with a
dict lookup, and SQLite and Postgres read one without moving the active graph,
so a cross-graph test against any of them alone is green whether or not the
mover turn was declared. SurrealDB is the backend that borrows.
`tests/mcp/test_review_locator.py` parameterises its end-to-end fixture over
the in-memory store and SurrealDB for this reason.
