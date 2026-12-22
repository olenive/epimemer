# How Epimemer remembers

A project note says, “We chose SQLite because the app runs on one laptop.”
Six months later, the team switches to Postgres so several people can work
together. Ask your agent why the team chose SQLite. It should still find the
original reason. Ask which database to connect to today. It should find the
new one.

Epimemer keeps the decisions, the evidence behind them and the order in
which they changed. This page follows one decision through the system.
For setup, see the [quick start](README.md). For individual operations,
see the [user guides](docs/README.md) and [tool list](INTEGRATION.md#available-tools).

## What the agent stores

An agent sends the note to `segment`. Epimemer stores the original document
and divides it into passages. The agent reads those passages and calls
`store_decomposition` with what it found. Epimemer makes no LLM calls.
This split lets you choose which agent interprets the text and check its
interpretation against the original.

| Node | Example | What it means |
|---|---|---|
| Topic | Database choice | A subject that brings related claims together |
| Fact | The team chose SQLite. | A claim the source makes. It can turn out to be wrong. |
| Inference | Concurrent access may change the team's choice. | A conclusion the agent draws from evidence. Other conclusions can coexist. |

A fact can describe an event (the choice) or a state (the app uses SQLite).
Two reports of the same state can be merged. Two similar events might have
happened on different days, so Epimemer keeps them separate. An agent can
leave `claim_kind` open when the text gives too little away.

### Why use a graph?

A graph lets the agent follow a claim back to a source, across to other
claims about the same topic or forward to the inferences that depend on it.
Each connection, or edge, says what the relationship means.

- `sourced_from` connects a claim to its document. The claim's `source_id`
  identifies the passage. A named author or publisher can have a topic node
  of its own. A merge keeps the edges to the contributing documents.
- A tag is a name, such as “storage”. It resolves to a topic node and adds
  a `tagged_with_topic` edge. A new tag needs a description so a search can
  pick up its meaning. A passage can cover several topics.
- `supports` connects evidence to an inference. If a premise changes,
  Epimemer can flag the conclusion for another look.
- `link` adds your own labels. Search follows relationships by default and
  skips attribution links. You can record that two labels mean the same
  thing without rewriting old edges.

See [Storing a document](docs/INGEST.md) for a worked example.

## What happens when you ask a question?

“Why did we pick a local database?” may share very few words with the
original note. Embeddings help match the meaning. A ticket number or error
code calls for an exact match, so `search` also checks keywords in claims
and original passages. It combines the rankings and follows nearby edges.
Each result says how the agent found it.

The graph holds the evidence. The embedding index can be rebuilt. A topic
rename or description change refreshes its vector. Graph exports leave
vectors out, so importing a backup can also move a graph to a different
embedding model. See [Search](docs/RETRIEVAL.md).

### Which world does the answer describe?

Suppose a design exercise asks what would happen if the team chose a
different database. A **metacontext** separates the exercise from real
project history. Topics group related material. Metacontexts say where a
claim applies.

Create each metacontext once with `create_metacontext`. Use `the-real` for
real-world claims. Each `store_decomposition` call names one metacontext,
so split mixed material across calls. A topic node created from a tag can
span all the worlds where the tag is used.

A search can name one or more metacontexts. By default it covers them all
and labels its results. A hypothetical world may name a base and a point of
divergence. To see the shared history, ask for both worlds.

## When did the answer change?

Imagine the team migrated on Monday. Your agent read the report on Friday.

| Question | Where to look |
|---|---|
| What did the graph say on Tuesday? | `graph_as_of` reconstructs the active set from creation, retirement and restoration dates. `query_changes` shows changes over a period. |
| Which database was in use on Tuesday? | `search` with `valid_as_of` checks the [periods stated by each source](docs/VALIDITY.md). Missing dates leave the answer open. |
| Did the migration happen before the outage? | A [timeline](docs/TIMELINES.md) can record an order even when nobody supplied the dates. |

A change in the world makes the earlier claim `historical`. A mistake
makes it `corrected`. The distinction matters because a historical claim
can still answer questions about its period. In either case the graph
keeps the original and links it to its replacement. A restored claim's
history still shows when it was out of use.

## Who checks the memory?

An agent can store the note straight away and revisit the structure later.
`reflect` looks for possible duplicates, contradictions, outdated evidence
and other issues. Similar wording can mean a restatement, a correction or
a change over time. **The agent or a person decides which.** The
[reflection guide](docs/REFLECTION.md) explains how to record each outcome,
including a decision to leave claims separate.

The user chooses a **judge**, the identity credited for an agent's
decisions. A per-graph journal records judgments and subsequent reviews.
`review` helps a second reader check past decisions, starting with the
least certain. See [Attribution and review](docs/ATTRIBUTION.md).

### What the signals mean

| Signal | Question | How it changes |
|---|---|---|
| Confidence | How well does the source back the claim? | The reader supplies a score from 0 to 1 and a reason, or leaves it unrated. `rejudge` can revise it. |
| Importance | How much does this matter? | An explicit judgment moves the score towards 0 or 1. Its date helps identify old assessments. |
| Last retrieval | Has anyone used this claim? | By default `search` records when it returned a node. |
| Corroboration | How many independent publishers support it? | Search computes this on request from the current sources and recorded judgments. |

A merge keeps the highest available importance and confidence, the basis for
the chosen confidence and the most recent dates. Revising a score, renaming
a topic or recording a read leaves the claim itself in place.

## How the parts fit together

- **Connection.** An MCP server opens one graph at a time. `use_graph`
  changes it until the process exits. Each graph-specific call must name
  its [expected graph](INTEGRATION.md#which-graph-a-server-opens).
- **Storage.** Memory, SQLite, SurrealDB and Postgres implement the same
  operations. [Choose a backend](docs/STORAGE.md) based on persistence
  and sharing needs.
- **Processing.** [Petritype](https://github.com/olenive/petritype) runs
  segmentation, edge creation and hybrid search as typed Petri nets. You
  can watch the steps run in the [visualiser](README.md#visualization).
  It can follow several server sessions and show which nodes a call returned.
- **Performance.** The size of individual topics affects reflection time.
  [Benchmarks](dev-docs/BENCHMARKS.md) cover all four backends. Graph
  reads share a [rolling allowance](docs/RETRIEVAL.md#read-limits) per
  connection.
