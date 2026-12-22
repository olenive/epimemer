# Epimemer

**Long-term memory for AI agents.**

Ask your agent, “Why did we choose Postgres?” A useful answer tells you what
the team decided, where the decision came from and whether it still holds.

Epimemer keeps that history across conversations. Agents that use the same
graph can share it, even when they use different models or clients. They can
look up the evidence for a decision without rereading months of chat.

Your agent decides what to remember. Epimemer connects those claims to their
sources, records corrections and flags disagreements for review. It runs
locally, speaks the [Model Context Protocol](https://modelcontextprotocol.io)
(MCP) and makes no LLM calls of its own.

**[Explore the history of computing](https://olenive.github.io/epimemer-bevy/)**
in eight interactive chapters. Follow a claim back to its source, move through
the timeline and see what happens when new evidence arrives.
[Download the tour or present it to a group](https://github.com/olenive/epimemer/blob/main/docs/TOUR.md).

## Install

You'll need Python 3.14 or later and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install "epimemer[sentence-transformers]"
```

You can also use `pip install "epimemer[sentence-transformers]"` in a virtual
environment. The first server start downloads a local embedding model
(`all-MiniLM-L6-v2`, about 80 MB). Epimemer uses it to find related ideas
even when the wording differs.

## Keep your first memory

### 1. Choose a graph

Create `epimemer.toml` in your project directory.

```toml
storage_backend = "sqlite"
graph = "my-project"
```

Give each project its own graph name. SQLite keeps this graph in
`~/.epimemer/graphs/my-project.sqlite`. It needs no separate database server.
**Without a storage setting, the default is memory. Its contents disappear
when the server exits.**

From the project directory, run `epimemer graphs list`. Check that the backend
is SQLite and the active graph is `my-project`.

### 2. Connect your agent

Register `epimemer serve` as a local stdio server in your MCP client.

- [Claude Code](https://github.com/olenive/epimemer/blob/main/INTEGRATION.md#claude-code)
- [Codex CLI](https://github.com/olenive/epimemer/blob/main/INTEGRATION.md#codex-cli)
- [Antigravity](https://github.com/olenive/epimemer/blob/main/INTEGRATION.md#antigravity)

If the client starts in a different directory, set `EPIMEMER_CONFIG` in its
server settings to the absolute path of your project file. Ask the agent
which graph is active. It should match the one you saw in the terminal.

### 3. Store a decision

Try this in a test project.

> Remember in my-project that we chose SQLite for the prototype because
> it needs no separate server. Record this conversation as the source.
> Use `the-real` for real-world claims. Create it if it’s missing.

Before the first write, approve the name the agent will use to sign its
decisions. Epimemer calls this identity a **judge**. If your client can't
show an approval prompt, run the following command yourself in the project
directory, then ask the agent to try again.

```bash
epimemer agents confirm "<name proposed by the agent>"
```

### 4. Check what survived

Restart the MCP server and open a fresh conversation. Ask the agent to look
in `my-project`.

> Which database did we choose for the prototype? Why? Show me the source.

You should get the decision, the reason and a reference to the conversation.
Now try recording a change.

> We moved to Postgres today because several servers need to share the
> graph. Keep the earlier decision as history.

Ask what changed. The original decision was true at the time. Epimemer
distinguishes that from correcting a mistake, so you can retrieve earlier
decisions without treating them as current advice.

## Keep the graph useful

For long sessions, you can ask a client that supports recurring prompts
to run a check every 30 minutes. Each run uses model tokens.

> What decisions have we made since the last check? Save a short summary
> of any new decisions in my-project, with the reasons behind them.

When Epimemer suggests a review, ask the agent to
[check for duplicate or conflicting claims](https://github.com/olenive/epimemer/blob/main/docs/REFLECTION.md).
You can also ask [who made a decision](https://github.com/olenive/epimemer/blob/main/docs/ATTRIBUTION.md)
and whether anyone checked it.

## Visualization

While your agent is connected, run `epimemer viz fetch` and open
[the visualiser](http://127.0.0.1:8765). Select your session and graph.
Click a node to inspect it. Press **1** for the graph, **2** for the
timeline and **3** for the 3D view. Press **?** for the controls.

Run the fetch command again after an upgrade. If your graph is missing,
ask your agent to call `viz_status` and check the session ID.
[Visualiser setup and privacy](https://github.com/olenive/epimemer/blob/main/docs/CONFIGURATION.md#visualiser)

## Persistence

Use SQLite for a local project, Postgres for a team sharing a graph, or
SurrealDB if you already run it. Set an explicit disk path for SurrealDB
so your graph survives a restart.
[Storage setup, Docker and migration](https://github.com/olenive/epimemer/blob/main/docs/STORAGE.md)

## Configuration

The CLI and server read the same settings. Environment variables take
precedence over the project's `epimemer.toml`, which takes precedence over
your personal `~/.epimemer/config.toml`.
[All settings, defaults and troubleshooting](https://github.com/olenive/epimemer/blob/main/docs/CONFIGURATION.md)

## Administration

[Back up, verify and restore a graph](https://github.com/olenive/epimemer/blob/main/docs/ADMINISTRATION.md)
or [manage approved judges](https://github.com/olenive/epimemer/blob/main/docs/JUDGES.md).
Epimemer can suggest a backup. You decide when to run it.

## Documentation

- [How memory works](https://github.com/olenive/epimemer/blob/main/SUMMARY.md)
- [Guides by task](https://github.com/olenive/epimemer/blob/main/docs/README.md)
- [Client setup and MCP tools](https://github.com/olenive/epimemer/blob/main/INTEGRATION.md)
- [Contributing](https://github.com/olenive/epimemer/blob/main/CONTRIBUTING.md) · [Report an issue](https://github.com/olenive/epimemer/issues) · [MIT licence](https://github.com/olenive/epimemer/blob/main/LICENSE)
