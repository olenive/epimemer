# Connect your agent to Epimemer

[Claude Code](#claude-code) · [Codex CLI](#codex-cli) ·
[Antigravity](#antigravity) · [Check the connection](#verify-the-connection) ·
[Tool reference](#available-tools)

Your MCP client starts `epimemer serve` as a local process and talks to it
over standard input and output (stdio). Each client can use the same
project settings.

## Set up the project once

[Install Epimemer](README.md#install). A new project needs just two settings
in `epimemer.toml` to keep its memory in a local file.

```toml
storage_backend = "sqlite"
graph = "my-project"
```

Choose a **different graph name for each project**. By default SQLite
keeps one file per graph under `~/.epimemer/graphs`. Two projects that
use the same directory and graph name share the same memory.

If you already have a project file, keep it. Use its graph name in the
examples below. See [storage options](docs/STORAGE.md) and
[configuration](docs/CONFIGURATION.md) for other setups.

Run `epimemer graphs list` in the project directory. Check the backend,
location and active graph. If the backend says `memory`, the data will
disappear when that process exits.

## Add Epimemer to your client

Pick one setup below. Each passes the full path to `epimemer.toml` so the
server finds it even when the client starts elsewhere. Replace
`/path/to/my-project` with your own directory. Keep machine-specific paths
out of shared settings.

### Claude Code

Register Epimemer from the project directory in a POSIX shell.

```bash
claude mcp add --env "EPIMEMER_CONFIG=$PWD/epimemer.toml" \
  --scope local --transport stdio epimemer -- epimemer serve
```

This registration is private to you and applies to this project. Open
`/mcp` to check the connection. For model changes and reconnects, see the
[optional hook](#record-the-model-claude-code-hook).

### Codex CLI

Add an entry for Epimemer in the trusted project’s `.codex/config.toml`.
Use the full path to your own `epimemer.toml`.

```toml
[mcp_servers.epimemer]
command = "epimemer"
args = ["serve"]

[mcp_servers.epimemer.env]
EPIMEMER_CONFIG = "/path/to/my-project/epimemer.toml"
```

Open Codex in that project and run `/mcp` to see the active servers.

### Antigravity

For both the IDE and CLI, use `.agents/mcp_config.json` in the workspace.
Use the full path to your own `epimemer.toml`.
If the file already has an `mcpServers` object, add just the `epimemer`
entry to it.

```json
{
  "mcpServers": {
    "epimemer": {
      "command": "epimemer",
      "args": ["serve"],
      "env": {
        "EPIMEMER_CONFIG": "/path/to/my-project/epimemer.toml"
      }
    }
  }
}
```

In the IDE, open the agent panel’s **…** menu and choose **MCP Servers**.
In the CLI, run `/mcp`.

### Verify the connection

Ask your agent to check where it will store your work.

> Use Epimemer’s `list_graphs` and tell me the active graph, storage
> backend and location.

Compare all three with `epimemer graphs list` in the project directory.
If they differ, check `EPIMEMER_CONFIG` and any environment variables
that override the file. If the server cannot start, check that the
client can find `epimemer`. Use the executable’s absolute path if needed.

To [test a write](README.md#3-store-a-decision), ask the agent to remember
a project decision. You choose a **judge**, the name attached to the
agent’s decisions. If your client cannot show the approval prompt, approve
the name yourself in the project directory. Replace “Project reviewer”
with the name you want.

```bash
epimemer agents confirm "Project reviewer"
```

Ask the agent to claim that name and retry. Restart the server and ask the
agent to search the graph for the decision in a fresh conversation.
See [judge approval](docs/JUDGES.md) and [administration](docs/ADMINISTRATION.md).

### After an upgrade

A running server keeps the code it loaded at startup. If you see a
`stale_server` warning, restart that MCP server in each client. In Claude
Code, select **Reconnect** for Epimemer in `/mcp`. If a Codex daemon still
has the old server open, finish any active work before running
`codex app-server daemon restart` in a terminal. This can interrupt other
sessions. [Check the connection](#verify-the-connection) again.

### Record the model (Claude Code hook)

Optional for POSIX shells. These hooks tell Epimemer which model is active.
They help it recognise the same judge after a reconnect and ask again when
the model changes. Add both hooks to `~/.claude/settings.json`, keeping
any hooks you already have.

```json
{
  "hooks": {
    "SessionStart": [
      { "hooks": [{ "type": "command", "command": "epimemer client-state record --client-pid $PPID" }] }
    ],
    "PostModelSwitch": [
      { "hooks": [{ "type": "command", "command": "epimemer client-state record --client-pid $PPID" }] }
    ]
  }
}
```

The hook needs `epimemer` on its path. If you set
`EPIMEMER_CLIENT_STATE_DIR` on the server, pass the same directory to
both commands with `--dir`. Run `epimemer client-state prune` to review
and remove records unused for 180 days.

### Client references

Client instructions as of 22 December 2026. Setup and menus are reported
by the vendors. The checks below cover local command help.

| Client | Reference and checks |
|---|---|
| Claude Code | [MCP](https://code.claude.com/docs/en/mcp) and [hooks](https://code.claude.com/docs/en/hooks#postmodelswitch) from Anthropic. Checked `mcp add` options in 2.1.354. The model switch hook requires 2.1.251 or later. |
| Codex CLI | [MCP configuration](https://developers.openai.com/codex/mcp/) from OpenAI. Checked the daemon restart command in 0.179.0. |
| Antigravity IDE and CLI | [MCP configuration](https://antigravity.google/docs/mcp/?tab=ide) from Google. The guide reports workspace settings for both clients. CLI 1.5.32 was installed. The IDE version is unknown. |

## Which graph a server opens

Epimemer opens the configured `graph`. You can override it with
`EPIMEMER_GRAPH`. If neither names a graph, SurrealDB uses
`surrealdb_database` if set. The fallback on all backends is `default`.
A switch with `use_graph` lasts until you switch again or restart the server.

Each read and write must include `expected_graph`. The agent should use the
graph you asked for and stop if the server disagrees. Copying a name from
a refusal defeats the check. Only `list_graphs`, `use_graph`, `delete_graph`,
`viz_status` and `guide` omit this argument.

Here is how an agent could use `search` to find a decision in `my-project`.

```json
{
  "expected_graph": "my-project",
  "query": "Why did we choose SQLite?",
  "terms": ["SQLite"],
  "k": 3
}
```

## Agent guidance

Epimemer sends its [rules](epimemer_prompts/RULES.md) when a client connects.
The agent can call `guide` to list sections and request the one it needs.
The [full guide](epimemer_prompts/DEFAULT.md) is also available as the
`guide` MCP prompt.

Each agent on a shared connection claims its own judge with `claim_agent`.
Pass the returned `judge_token` on every write that accepts one. Without
a token, the most recent claim on the connection gets credit. Claim again
after switching graphs, reconnecting or changing models.

## Response format

Epimemer returns `result` and `_meta` (timing and counts). Check
`result.warnings` and `result.refused` before using the data. A failed
call returns `error` in place of `result`. If `notify_user` is true, tell
the user what happened.

- **Large reads.** By default, agents on one connection share 500,000
  characters of graph reads per rolling hour. At 50,000 characters or
  half the limit, whichever comes first, check with the user before
  reading more. Epimemer withholds a reply that would exceed the limit.
  Ask whether a narrower query would help. `reflect` remains available.
  See [retrieval](docs/RETRIEVAL.md).
- **Incomplete reflection.** If `partial` is true, review the nominations
  you received. `not_reached` lists missing checks. Follow `retry` for the
  remaining work. Only a complete pass without `only` clears the store
  count. If the call fails or times out without results, stop and tell
  the user. Never scan the graph to recreate the missing results.
  See [reflection](docs/REFLECTION.md).

## Available tools

This is the canonical list of the 60 tools. Each tool’s MCP definition
gives its arguments.

### Core memory operations

| Tool | Purpose |
|---|---|
| `segment` | Store a document and [split it into passages](docs/INGEST.md). |
| `resegment` | Change the passage boundaries before any claim cites them. |
| `store_decomposition` | Save topics, facts and inferences from the passages. Use `metacontext_id="the-real"` for real-world claims. |
| `search` | Find claims by meaning and keywords. Supply exact names or identifiers in `terms`. |
| `link` | Connect two nodes with a named relationship. |
| `update` | Create a new version of a claim. Say whether it was wrong or the world changed. |
| `rename_topic` | Change a topic’s name while keeping its identity and connections. |
| `supersede_by` | Replace a claim with one already in the graph and record why. |
| `judge_importance` | Raise or lower a node’s importance and explain why. |

### Discovery and statistics

| Tool | Purpose |
|---|---|
| `query_graph` | Follow connections from a node. |
| `topic_tree` | Browse a topic’s parents and subtopics. |
| `find_nodes` | Find nodes linked to a source or topic, or variants in a metacontext. |
| `list_sources` | List sources and their reference counts. Narrow with `name_contains` or `max_results`. |
| `list_relations` | List relationship labels, meanings and usage counts. The same filters apply. |
| `describe_relation` | Define a relationship label for this graph. |
| `graph_stats` | Check counts and see whether reflection or a backup is due. |

### Conflict handling

| Tool | Purpose |
|---|---|
| `check_conflicts` | Find facts that may agree or conflict with the ones you supply. |
| `record_contradiction` | Mark two facts in the same metacontext as conflicting. Both stay active. |
| `record_variant` | Link different accounts of one claim across metacontexts. |
| `merge_facts` | Combine duplicate statements of a state, keeping every source. Events stay separate. |
| `reverse_merge` | Undo an eligible merge and restore the original nodes and edges. |
| `merge_inferences` | Combine statements of the same conclusion and keep all their premises. |
| `configure_merge` | Set how far back merges can be undone and how many times a node can be merged again. |
| `configure_warnings` | Choose which warnings to show. The graph still records them. |

### Reflection

| Tool | Purpose |
|---|---|
| `reflect` | Find possible duplicates, disputed claims, stale evidence and other questions to investigate. |
| `configure_reflection` | Set how many stores prompt a suggestion to reflect. |
| `apply_reflection` | Record decisions, including declines, deferrals and user-approved archivals. |
| `configure_deferral` | Set how long to wait before proposing a deferred archival again. |
| `reopen` | Put a previously settled question back up for review and say why. |

### Review

| Tool | Purpose |
|---|---|
| `review` | Read the [decision journal](docs/ATTRIBUTION.md), least certain first. |
| `apply_review` | Record agreement or dissent. Reversing a decision takes a separate call. |
| `reassign_metacontext` | Remove or replace a node’s metacontext. |
| `correct_interval` | Correct the period for which a source says a claim held. |
| `rejudge` | Revise a claim’s kind, confidence or reasons for confidence. |

### Temporal access

| Tool | Purpose |
|---|---|
| `graph_as_of` | See what the graph held at a past instant. For what was [true then](docs/VALIDITY.md), use `search` with `valid_as_of`. |
| `query_changes` | Find nodes added, retired or restored during a period. |

### Archival

| Tool | Purpose |
|---|---|
| `archive` | Export old corrected and merged nodes without changing the graph. |
| `restore` | Reimport archived nodes or reactivate a claim that holds again. |

### Timeline operations

| Tool | Purpose |
|---|---|
| `create_timeline` | Create a [timeline](docs/TIMELINES.md) for a sequence of events. |
| `set_reference_time` | Set or clear what counts as “now” on a timeline. |
| `add_timepoint` | Add a dated event, an interval, an uncertain date or a specific occurrence of a rule. |
| `order_timepoints` | Record the order a source gives, even without dates. |
| `resolve_temporal_contradiction` | Retire an ordering constraint, split an event or keep the dispute open. |
| `merge_timepoints` | Combine two points that represent the same moment. |
| `query_timeline` | Find events by date or relative order, including recurrences and linked facts. |
| `add_recurrence` | Record a repeating schedule. |
| `end_recurrence` | Record when a schedule stopped applying. |
| `record_recurrence_exception` | Cancel or reschedule one occurrence. |
| `create_timelink` | Date a claim to one event or to every occurrence of a rule. |

### Metacontext operations

A metacontext identifies the world or perspective a claim describes.

| Tool | Purpose |
|---|---|
| `create_metacontext` | Create a metacontext, optionally based on another. |
| `set_metacontext_base` | Set, replace or remove the base and describe where the accounts diverge. |
| `get_metacontexts` | List a node’s metacontexts and their bases. |

### Graph management

| Tool | Purpose |
|---|---|
| `list_graphs` | List graphs and show which is active. |
| `use_graph` | Switch graphs. Creating a missing graph requires `confirm=true`. |
| `delete_graph` | Permanently delete an inactive graph with `confirm=true`. |
| `backup_graph` | With user approval, save a bundle to the configured destination. |
| `configure_backup` | Set how many stores prompt a backup suggestion. |

### Agents

| Tool | Purpose |
|---|---|
| `claim_agent` | Propose an identity for the user to approve. The response names the judge and gives a token for writes. |

### Visualization

| Tool | Purpose |
|---|---|
| `viz_status` | Find the visualiser URL and session ID and check the connection. |

### Guide

| Tool | Purpose |
|---|---|
| `guide` | List the guidance sections or read one by name. |
