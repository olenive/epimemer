# Using Epimemer

Start with [your first memory](../README.md#keep-your-first-memory) or
[explore an example graph](TOUR.md). For the ideas behind the system,
see [How Epimemer remembers](../SUMMARY.md).

## Set up a project

- [Connect Claude Code, Codex CLI or Antigravity](../INTEGRATION.md)
- [Choose storage or move a graph](STORAGE.md)
- [Configure settings, read limits, logs and the visualiser](CONFIGURATION.md)
- [Approve an agent and manage judges](JUDGES.md)

## Answer a question

| What do you want to know? | Guide |
|---|---|
| How does my agent turn a document into claims? | [Storing a document](INGEST.md) |
| Where did this answer come from? | [Search and evidence](RETRIEVAL.md) |
| Was it true at the time? Did we get it wrong? | [Valid time and corrections](VALIDITY.md) |
| What happened first? | [Timelines and recurring events](TIMELINES.md) |
| How do I deal with conflicting claims or duplicates? | [Reflection](REFLECTION.md) |
| Who made this decision and who checked it? | [Reviewing the decision journal](ATTRIBUTION.md) |
| How can I recover or move my data? | [Backups and maintenance](ADMINISTRATION.md) |

## Terminology

A **graph** stores connected items. Each item is a **node**. An **edge**
describes a relationship between two items.

- A **fact** records what a source says. An **inference** is a conclusion
  drawn from evidence. Either can turn out to be wrong.
- A **source node** identifies where a claim came from. A document node
  represents the original text. A claim can point to a specific passage.
- A **topic node** groups related material. A **tag** is the name used to
  look up or create a topic node. The link groups claims for retrieval
  without adding evidence.
- A **metacontext** identifies the world a claim describes. Use `the-real`
  for real events. A fictional scenario can have its own.
- A **judge** is the identity credited with a decision. The **decision
  journal** keeps the history so another reader can check it.

See the [MCP tool reference](../INTEGRATION.md#available-tools) for
individual operations and [Contributing](../CONTRIBUTING.md) for design
notes and development setup.
