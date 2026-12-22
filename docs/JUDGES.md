# Managing judges

Use a separate judge for each agent whose decisions you want to review
independently. Judges, approvals and decision journals belong to one
graph. The same name can mean different things in different graphs.
For everyday use, see [choosing a judge and checking decisions](ATTRIBUTION.md).

## Approving a judge

When an agent calls `claim_agent`, choose the judge in your client's
prompt if it offers one. Otherwise, approve a name yourself.

**For SQLite, Postgres or a SurrealDB server**, run these commands from
the project directory with the same configuration as the server.
Check the storage location and active graph first.

```bash
epimemer graphs list
epimemer agents list
epimemer agents confirm meeting-reviewer
```

Ask the agent to claim again. You can approve a name before its first claim.

**For in-memory or embedded SurrealDB storage**, the CLI cannot update
the running server's approved list. Use the client prompt or set
`EPIMEMER_APPROVED_AGENTS` in the server's environment before starting it.
This comma-separated list applies to **every graph that server opens**.
It also works with persistent backends.

Approval belongs to the user. No MCP tool can grant it. `confirmed_at`
records confirmation. An agent's description remains self-reported.

## Names and history

`epimemer agents list` shows names, keys, former keys, descriptions and
retired judges. Commands accepting a handle take a name, key or former
key. Use quotes around names with spaces.

| Command after `epimemer agents` | Effect |
|---|---|
| `rename <handle> <name>` | Changes the displayed name on past and future decisions. |
| `retire <handle>` | Stops new claims. Existing sessions stay bound until their next claim. |
| `reinstate <handle>` | Allows the judge to be claimed again. |
| `delete <handle>` | Removes an unused judge and approval after confirmation. |

Retiring and reinstating take effect without another prompt. The picker
also offers renaming and can bring a retired judge back. Retirement
preserves the record, approval, decision history and dates of retirement
and reinstatement.

**Check before combining names.** If the new name is taken, use
`--same-judge` only if both records really refer to one judge. The
existing judge takes the other's keys as `former_ids`. Both description
histories survive. The absorbed record leaves the picker. A review of
the combined judge includes both histories.

Journal entries keep the original key. A rename changes how that key is
displayed. A changed description creates a new version. Each decision
retains a digest identifying the description in use at the time.

Deletion checks the journal, nodes, edges and relation records. Any
references, or a judge that absorbed another, prevent deletion.
Retire a judge with history instead.

## Requiring attribution

By default, an unnamed writer is recorded as unknown. To require an
approved identity, approve at least one judge first. Then enable the requirement for this graph.

```bash
epimemer agents require on
```

Use `off` to allow anonymous writes or `default` to inherit
`EPIMEMER_REQUIRE_JUDGE` from the server. For embedded stores use that
environment variable. This setting affects future decisions. It cannot
fill in old records. No MCP tool can change it.

The requirement covers claims and decisions, including timeline order,
disputes, merges and recurrence rules. Creating metacontexts and placing
marks on an axis are separate operations. `create_timeline`,
`set_reference_time`, `add_timepoint` and `create_timelink` take no
judge.

## Why did the agent ask again?

A confirmation can carry over after a reconnect if the judge is still
approved and active and the conversation, client and model are known
and unchanged. Epimemer calls this combination a **seat**. Check
`carried_over` or `asked_because` in the claim response. The
[client hook](../INTEGRATION.md#record-the-model-claude-code-hook) supplies model information where
supported. Without it, a reconnect can require another prompt. Each graph
retains the latest 500 confirmations.

A detected change of seat blocks writes until the agent claims again.
Reads still work. A subagent can share the parent's conversation and
model information. Each agent must claim separately and carry its own
`judge_token`. A token from a different connection causes a refusal.

After switching graphs with `use_graph`, claim again. Each write checks
the current graph's approval. A judge without approval here may be
recorded as unknown, or the write refused if a judge is required.

[Attribution and review](ATTRIBUTION.md) · [User guides](README.md)
