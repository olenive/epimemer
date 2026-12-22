# Choose where to keep your graphs

| Use case | Backend | Where the data lives |
|---|---|---|
| A local project | [SQLite](#sqlite) | One file per graph |
| A team sharing a graph | [Postgres](#postgres) | One schema per graph in an existing database |
| An existing SurrealDB installation | [SurrealDB](#surrealdb) | One database per graph in a namespace |
| A throwaway session | [Memory](#memory) | Inside one server process, lost on exit |

Set the backend and graph name in the project’s `epimemer.toml`. Graph names
accept 1 to 64 ASCII letters, digits, hyphens or underscores. Use a distinct
name for each project.

**Check the store before you write or export.** Run `epimemer graphs list`
in the project directory and compare the backend, location and active graph
with the agent’s `list_graphs` result. A terminal and a client can start
in different directories or have different environment variables. Set
`EPIMEMER_CONFIG` to the same full file path in both if needed.
See [client setup](../INTEGRATION.md) and [settings](CONFIGURATION.md#storage).

## SQLite

Start with SQLite if you want memory to survive restarts without running
a database server.

```toml
storage_backend = "sqlite"
graph = "my-project"
```

Epimemer uses Python’s built-in SQLite driver and creates
`~/.epimemer/graphs/my-project.sqlite` on first use. Set `sqlite_dir` to
choose another directory. File permissions control access.

The CLI can read and write this graph while the server runs. **Close
every connection before deleting a graph.** A process can keep writing
to a deleted file and lose those writes when it exits.

## Postgres

Use Postgres when several Epimemer servers need to work on one graph.
Each server keeps its own active graph and judge claims. The servers share
the stored decisions, settings and graph content.

Install the [Postgres extra](#installation-extras) and put the following
settings in `epimemer.toml`.

```toml
storage_backend = "postgres"
graph = "my-project"
```

Set `EPIMEMER_POSTGRES_DSN` in the environment of both the MCP server and
the CLI. Use a connection URL or libpq `key=value` pairs. This example
uses a password file for credentials.

```bash
export EPIMEMER_POSTGRES_DSN="host=db.example.org dbname=epimemer user=epimemer sslmode=verify-full"
```

The database must already exist. Epimemer creates a schema for each new
graph, so the role needs permission to create schemas. Give each user
write access to the graph’s schema. Even `search` records when it returned
a claim by default.

## SurrealDB

For a server you run yourself, **specify a disk path**. Without one,
`surreal start` defaults to memory and a restart loses your data.
The credentials below are for local testing only. Choose one method.

With SurrealDB installed locally, start it in the directory where you
want to keep the graph.

```bash
surreal start --user root --pass root surrealkv:epimemer.db
```

With Docker, mount a named volume.

```bash
docker run -d --name surrealdb -p 127.0.0.1:8000:8000 \
  --restart unless-stopped -u 0:0 \
  -v surreal-data:/data \
  surrealdb/surrealdb:v4.0.1 \
  start --user root --pass root surrealkv:/data/epimemer.db
```

The named volume keeps the database when the container is removed.
`-u 0:0` lets the process write to the volume. The example binds the
port to the local machine and uses credentials for local testing only.

Point your project at the server in `epimemer.toml`.

```toml
storage_backend = "surrealdb"
surrealdb_url = "ws://localhost:8000/rpc"
graph = "my-project"
```

For another installation, set the URL and `surrealdb_namespace` to match
it. Pass `EPIMEMER_SURREALDB_USER` and `EPIMEMER_SURREALDB_PASS` through
the environment. Keep credentials out of the project file.

### Embedded SurrealDB

The `embedded` extra runs the engine in the Epimemer process. A `mem://`
store disappears on exit. With `file://` or `surrealkv://`, a second
process can run into a file lock. The CLI cannot manage judges on the
running embedded store. Use the [judge settings](CONFIGURATION.md#judges)
or choose a separate database server for concurrent access.

## Memory

The default backend, `memory`, is useful for a disposable graph. Each
process gets its own store. A separate CLI command cannot back up the
running server’s graph. To save it before closing the session, configure a
[backup destination](CONFIGURATION.md#backups) before startup and ask the
agent to use `backup_graph`.

## Moving a graph

To copy a SQLite graph to Postgres, install the Postgres extra and set
`EPIMEMER_POSTGRES_DSN`. Keep the project pointed at SQLite while you run
the conversion. Pause writes so the new graph includes the latest changes.

```bash
epimemer graphs list
epimemer graphs convert my-project --to postgres
```

The destination graph must be new. Use `--as another-name` if needed.
After conversion, update the project’s backend and graph name, restart
the MCP server and check the new location and contents. Keep the original
until you have verified the copy.

To move between machines or keep a portable copy, use
[export and import](ADMINISTRATION.md). Import rebuilds the embeddings
with the destination’s model.

## Installation extras

Combine the extras you need in one install.

```bash
uv tool install "epimemer[sentence-transformers,postgres]"
```

| Extra | When to install it |
|---|---|
| `sentence-transformers` | For local embeddings on every backend. Includes PyTorch. The alternative `mock` is for testing. |
| `postgres` | For Postgres. Installs the psycopg driver with libpq. |
| `embedded` | For SurrealDB running inside Epimemer. |
| `gcs` | For Google Cloud Storage backups (`gs://`) with `gcsfs`. |
| `s3` | For S3 backups (`s3://`) with `s3fs`. |

Cloud storage uses your provider’s normal credentials. If a required
extra is missing, Epimemer names it in the error.
