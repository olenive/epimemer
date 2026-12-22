# Back up and maintain a graph

## Check the connection

Run `epimemer graphs list` in your project directory. Check the backend,
location and graph name against your agent's `list_graphs` result.
An unexpected `memory` backend or a list containing only `default` often
means the terminal missed your [project settings](CONFIGURATION.md).

A separate command can't reach another process's in-memory graph. For a
running embedded store, use the agent's backup tool. See
[storage options](STORAGE.md) for the differences between backends.

## Export, verify and restore

Run these commands with your own graph name and a private destination.
A bundle contains the original documents, the graph and its decision
history. Treat it as sensitive.

```bash
epimemer graphs export my-project --to my-project.epimemer.tar.gz
epimemer graphs verify my-project.epimemer.tar.gz
epimemer graphs import my-project.epimemer.tar.gz --graph my-project-restored
epimemer graphs list
```

- **Export** checks that the graph exists before writing. If it can't find
  the graph, check the backend and spelling. A directory or trailing slash
  produces a dated filename. Choose a unique path for multiple copies in a day.
- **Verify** imports the bundle into a temporary graph, checks the contents
  and drops the temporary graph. Allow time and space to rebuild the index.
- **Import** creates a new graph and refuses an existing name. A failed
  import cleans up the partial graph. Inspect the new copy before switching
  projects or retiring the original.

A bundle contains a manifest and one JSON Lines file per section.
Use `--plain` on export to inspect the directory directly. Import accepts
both directories and compressed bundles.

Embeddings stay out of the bundle. Import recreates them with the current
model. To switch models, export, change `EPIMEMER_EMBEDDING_MODEL_ID`, then
import under a fresh name. Search rankings may change.
For a direct move, see [converting a graph](STORAGE.md#moving-a-graph).

## Backups through your agent

Set a destination in [your personal settings](CONFIGURATION.md#backups)
and restart the MCP server. Here is an example for your home directory.
Choose a separate disk or cloud destination for protection against disk failure.

```toml
backup_destination = "~/.epimemer-backups/"
backup_keep = 10
```

This example keeps the ten newest dated bundles of each graph locally.
Omit `backup_keep` to retain every bundle. Both CLI export and server
backups can write to `gs://` and `s3://` destinations with the corresponding
[extras](STORAGE.md#installation-extras) and provider credentials.

By default, after 50 stores the agent should ask whether to back up.
You can also ask at any time. With your approval, `backup_graph` writes to
the configured destination and clears the backup count on success.
The threshold controls reminders. It doesn't schedule backups.

## Maintenance

[Manage judges](JUDGES.md) to approve, rename, retire or reinstate an agent.
For older graphs, back up before using these repair commands.

| Command | When to use it |
|---|---|
| `epimemer relations backfill` | Create missing records for relationship labels already in use. Safe to repeat. |
| `epimemer metacontexts declare` | Assign a world to nodes missing one. Check the proposed `the-real` default or supply `--metacontext`. |
| `epimemer tags repair` | Review suggested repairs where a description replaced a topic name. Confirm each correct name. |
