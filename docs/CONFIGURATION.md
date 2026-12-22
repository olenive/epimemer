# Configure Epimemer

[Storage](#storage) · [Read limits](#read-limits) · [Reflection](#reflection-and-merges) ·
[Backups](#backups) · [Judges](#judges) · [Visualiser](#visualiser) · [Logs](#logs)

The command line and the MCP server read settings at startup. After a
change, restart the server in your [MCP client](../INTEGRATION.md).
Environment variables take precedence over project settings, which take
precedence over personal settings.

## Where to put a setting

Put **project settings** in `epimemer.toml` where you run Epimemer.
The project can set only `storage_backend`, `graph`, `sqlite_dir`,
`surrealdb_url` and `surrealdb_namespace`.

```toml
storage_backend = "sqlite"
graph = "my-project"
```

Put **personal defaults** in `~/.epimemer/config.toml`. For TOML keys,
drop `EPIMEMER_` from the variable name and use lower case. This example
gives each graph its own log and keeps its ten newest backups.

```toml
log_file = "~/.epimemer/{graph}.log"
backup_destination = "~/.epimemer-backups/"
backup_keep = 10
```

Set **credentials** (`EPIMEMER_SURREALDB_USER`, `EPIMEMER_SURREALDB_PASS`,
`EPIMEMER_POSTGRES_DSN`) in the environment only. The same restriction
applies to `EPIMEMER_CLIENT_SESSION_ID`, `EPIMEMER_VIZ_BUNDLE_DIR` and
the two variables that select settings files.

| Variable | Default file | Use |
|---|---|---|
| `EPIMEMER_CONFIG` | `epimemer.toml` in the working directory | Point a client started elsewhere at your project file. |
| `EPIMEMER_USER_CONFIG` | `~/.epimemer/config.toml` | Choose a different personal file. |

Both files are optional. If you explicitly name a file, it must exist.
Epimemer rejects a file with unknown keys, misplaced settings or invalid
values. A leading `~` in a local path stands for your home directory.

## Storage

See [choosing a backend](STORAGE.md) for installation and migration, and
[which graph opens](../INTEGRATION.md#which-graph-a-server-opens) for the
effect of restarting a server.

| Variable | Default | Use |
|---|---|---|
| `EPIMEMER_STORAGE_BACKEND` | `memory` | Choose `sqlite`, `postgres`, `surrealdb` or `memory`. In-memory data disappears on exit. |
| `EPIMEMER_GRAPH` | unset | Name the graph to open. The fallback is `default` unless SurrealDB names another database. |
| `EPIMEMER_SQLITE_DIR` | `~/.epimemer/graphs` | Directory containing one `<graph>.sqlite` file per graph. |
| `EPIMEMER_POSTGRES_DSN` | unset | Required for Postgres. Use a URL or libpq `key=value` pairs. |
| `EPIMEMER_SURREALDB_URL` | `ws://localhost:8000/rpc` | Server address or embedded engine URL. |
| `EPIMEMER_SURREALDB_NAMESPACE` | `epimemer` | Namespace containing one database per graph. |
| `EPIMEMER_SURREALDB_DATABASE` | `default` | Graph to open on SurrealDB when `graph` is unset. |
| `EPIMEMER_SURREALDB_USER` | `root` | Username. The default credentials are for local testing only. |
| `EPIMEMER_SURREALDB_PASS` | `root` | Password. |

## Read limits

By default, agents on one MCP connection share **500,000 characters per
rolling hour**, across graphs. Each reply stops counting an hour after
delivery. Your client’s token count may differ.

At 50,000 characters or half the limit, whichever comes first, the agent
must explain what it is reading and check with you before continuing.
Epimemer withholds a reply that would exceed the allowance. Try a narrower
question or wait until earlier reads expire. `reflect` stays available.
See [retrieval](RETRIEVAL.md).

| Variable | Default | Use |
|---|---|---|
| `EPIMEMER_READ_BUDGET_CHARS` | `500000` | Maximum characters in graph read replies. Use a positive integer. |
| `EPIMEMER_READ_BUDGET_WINDOW_SECONDS` | `3600` | How far back to count replies, in seconds. Use a positive integer. |
| `EPIMEMER_TOOL_TIMEOUT_SECONDS` | `30.0` | Positive time limit in seconds for a tool operation. Waiting for judge approval is exempt. |

To change the allowance for your projects, set `read_budget_chars` in
`~/.epimemer/config.toml` and restart the MCP server. A larger allowance
can increase what your agent spends on reading.

## Ingest and search

| Variable | Default | Use |
|---|---|---|
| `EPIMEMER_SEGMENTATION_STRATEGY` | `paragraph` | Split [passages](INGEST.md) by paragraph or choose `semantic` to detect changes of subject. |
| `EPIMEMER_EMBEDDING_PROVIDER` | `sentence-transformers` | Local embeddings. Use `mock` only for tests. |
| `EPIMEMER_EMBEDDING_MODEL_ID` | `all-MiniLM-L6-v2` | Model used for embeddings. [Export and import](ADMINISTRATION.md) to rebuild an existing graph with another model. |
| `EPIMEMER_EMBEDDING_DIMENSION` | `384` | Vector size for `mock` only. Real models supply their own size. |
| `EPIMEMER_RECORD_RETRIEVAL` | `true` | Mark returned nodes with `retrieved_at`. Turning this off makes “never retrieved” unreliable for archival. Ranking stays the same. |

## Reflection and merges

`graph_stats` shows when [reflection](REFLECTION.md) is due. Only a
complete `reflect` without `only` clears the store count. It advances
the round if there were new stores. Partial and selective passes leave
both unchanged.

| Variable | Default | Use |
|---|---|---|
| `EPIMEMER_REFLECT_THRESHOLD` | `10` | Stores before Epimemer suggests reflection. Override per graph with `configure_reflection`. |
| `EPIMEMER_DEFERRAL_FIRST_WAIT` | `2` | Rounds to wait after first deferring archival of a never-retrieved node. Minimum 1. |
| `EPIMEMER_DEFERRAL_CAP` | `32` | Each deferral doubles the wait up to this many rounds. Choose between the first wait and 1,024. |
| `EPIMEMER_MERGE_UNDO_DEPTH` | `10` | How many levels of merges stay reversible. Older merges become permanent. Minimum 1. |
| `EPIMEMER_MERGE_CYCLE_LIMIT` | `2` | Merge and reversal cycles per node before the next merge needs human review. Minimum 1. |
| `EPIMEMER_IMPORTANCE_STEP` | `0.25` | Fraction of the distance to 1 or 0 that `judge_importance` moves a score up or down. |

Use `configure_deferral` or `configure_merge` to override the corresponding
pair of settings for one graph.

## Backups

Epimemer suggests [backups](ADMINISTRATION.md). You decide when to run
one. A successful `backup_graph` clears the backup count for that graph.

| Variable | Default | Use |
|---|---|---|
| `EPIMEMER_BACKUP_THRESHOLD` | `50` | Stores before the next suggestion. Override per graph with `configure_backup`. |
| `EPIMEMER_BACKUP_DESTINATION` | unset | Local directory, `gs://` or `s3://` URL. Required for `backup_graph`. |
| `EPIMEMER_BACKUP_KEEP` | unset | Keep all dated bundles unless you set a positive count per graph. |

The server controls the destination and retention for every graph it
opens. The agent cannot change them. With a retention count, each new
backup removes older bundles of the same graph by filename date, oldest
first. Directories exported with `--plain` are left alone.

## Judges

| Variable | Default | Use |
|---|---|---|
| `EPIMEMER_APPROVED_AGENTS` | none | Comma-separated names to approve in every graph this server opens. Personal TOML also accepts a list of strings. |
| `EPIMEMER_REQUIRE_JUDGE` | `false` | Refuse writes without a judge. Override per graph with `epimemer agents require`. |
| `EPIMEMER_CLIENT_SESSION_ID` | `CLAUDE_CODE_SESSION_ID` if present | Conversation identifier for recognising a returning judge. |
| `EPIMEMER_CLIENT_STATE_DIR` | `~/.epimemer/client-state` | Where the [optional hook](../INTEGRATION.md#record-the-model-claude-code-hook) records the model. Pass the same directory to the hook with `--dir`. |

For approval in a single graph, see [managing judges](JUDGES.md).

## Visualiser

1. Run `epimemer viz fetch` to download the version of
   [epimemer-bevy](https://github.com/olenive/epimemer-bevy) paired with
   this release. Epimemer verifies the download against its SHA-256
   checksum and installs it under `~/.epimemer/viz`. Repeat after upgrades.
2. Connect your agent. Open [the visualiser](http://127.0.0.1:8765)
   and select a session and graph in the top bar.
3. If your session is missing, ask your agent to run `viz_status`. Compare
   the URL and session ID with the page.

| Variable | Default | Use |
|---|---|---|
| `EPIMEMER_VIZ_ENABLED` | `true` | Publish this session’s events to the visualiser. |
| `EPIMEMER_VIZ_HOST` | `127.0.0.1` | Host for the visualiser service. Keep it local for privacy. |
| `EPIMEMER_VIZ_PORT` | `8765` | Port shared by the browser and the publishing sessions. |
| `EPIMEMER_VIZ_AUTOSPAWN` | `true` | Start the service automatically if it is absent. |
| `EPIMEMER_VIZ_BUNDLE_DIR` | unset | Serve a custom build from a directory containing `index.html`. |

The service runs separately and can outlive an MCP session. To manage it
yourself, use `epimemer-viz`, `epimemer-viz --status` or
`epimemer-viz --stop`. These commands read the host and port from
environment variables. Stopping the service affects every connected session.

**Privacy.** Anyone who can reach the service can read graph data. It has
no sign-in. On the default local address, retrieval records can retain
queries and responses after an MCP session exits. On a non-loopback
address, the service strips that text from retrieval records. The graph
itself remains visible.

## Logs

| Variable | Default | Use |
|---|---|---|
| `EPIMEMER_LOG_LEVEL` | `INFO` | Choose `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| `EPIMEMER_LOG_FILE` | standard error | File path in an existing writable directory. `{graph}` expands to the graph opened at startup. |

If your client only reports a connection failure, set a log file and
restart. Look for the version, backend and embedding provider. In a source
checkout, [check_server_starts.py](../scripts/check_server_starts.py)
can also diagnose startup with the Python interpreter your server uses.
