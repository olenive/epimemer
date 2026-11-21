"""The `epimemer` command: what only a user may do.

Every group here exists because of a rule rather than for convenience. Approving
an agent id is the act that makes review provable (`dev-docs/REVIEW_MODE.md`
§2.2), so no MCP tool may perform it: a tool the agent can call cannot establish
that the *user* called it. The channels that terminate at a person are
`ctx.elicit`, which the server raises in-band, this command, which the agent
cannot run, and `EPIMEMER_APPROVED_AGENTS`, which the server reads at start.
`metacontexts declare` and `tags repair` are here on the same grounds: both
state something about a graph's past that nothing in the graph can derive, and
an agent asserting it about its own writes would be marking its own homework.

`graphs` is here for reach rather than for a rule. An
agent can back a graph up: `backup_graph` writes to the destination the server
was configured with, and takes no path of its own, so it can act on a prompt
without choosing where a graph goes. Naming a path, importing a bundle, and
verifying one are the parts a person does, and they have to work when the server
is not running. `viz fetch` is here for reach too: it downloads the browser
visualiser into the user's home, and touches no graph.

**It does not work against every backend, and that is checked rather than
hoped.** Approvals live in per-graph settings *inside the storage backend*, and
an embedded store (`mem://`, `file://`, `surrealkv://`, or the in-memory
backend) lives inside the server process — a second connection to `mem://` is a
separate store, not a second view of one. Writing there would
report success into a store the running server will never read, so it refuses
and names `EPIMEMER_APPROVED_AGENTS`, which the server reads at connect. A
SQLite graph is a file that a second process can write beside the server, and
Postgres and a served SurrealDB are databases this command reaches as the server
does, so these commands work on all three.
"""

import argparse
import asyncio
import json
import os
import secrets
import shlex
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from epimemer import client_state
from epimemer.core.types import (
    BASE_METACONTEXT_ID,
    QUARANTINE_METACONTEXT_ID,
    Agent,
    DecisionKind,
    JudgeRef,
    RelationLabel,
    Topic,
    agent_name,
    current_description,
    resolve_agent,
    retired_agents,
    retired_at,
    serving_agents,
)
from epimemer.mcp.config import (
    SETTINGS_FILE_NAME,
    ConfigFileError,
    ServerConfig,
    create_storage,
    load_config,
)
from epimemer.mcp.tools import (
    approved_labels,
    delete_judge,
    judge_deletion_scan,
    reinstate_judge,
    rename_judge,
    retire_judge,
    seed_approved_judges,
)
from epimemer.pipelines.transfer import BUNDLE_FORMAT_VERSION
from epimemer.storage.protocol import SchemaTooNew, StorageBackend, resolve_require_judge
from epimemer.storage.surrealdb_adapter import is_embedded_url


def unreachable_store(config: ServerConfig, *, unset_command: str | None = None) -> str | None:
    """Why this command cannot reach the server's store, or None if it can.

    Prose rather than a flag, and returned rather than raised, because the two
    ways to fail here look identical from the outside and want different
    advice.

    `unset_command` is the command as it was typed, given when no backend was
    named for it. A server holds its settings in the client's registration, so
    a command typed in a terminal has none of them and lands on the in-memory
    default: the likely fix is to repeat them, and the reason says so.
    """
    if config.storage_backend == "memory" and unset_command is not None:
        return (
            "No storage backend is named for this command, so it is using the "
            "in-memory store, which lives inside a server process: nothing "
            "written here reaches a server.\n\n"
            "If your server keeps its graph in SurrealDB, SQLite or Postgres, "
            "give this command the EPIMEMER_ settings the server was "
            "registered with. For a SurrealDB server:\n"
            "    EPIMEMER_STORAGE_BACKEND=surrealdb "
            "EPIMEMER_SURREALDB_URL=ws://localhost:8000/rpc "
            f"{unset_command}\n"
            f"A {SETTINGS_FILE_NAME} in the project directory holds those "
            f"settings for the server and for this command alike."
        )
    if config.storage_backend == "memory":
        return (
            "This server uses the in-memory backend, which lives inside the "
            "server process — nothing this command writes can reach it."
        )
    if config.storage_backend == "sqlite":
        # One file per graph, and SQLite's write-ahead log lets a second process
        # read and write it beside the server, so this command reaches the same
        # store the server reads.
        return None
    if config.storage_backend == "postgres":
        # A served database, reached by this command as the server reaches it.
        return None
    if is_embedded_url(config.surrealdb_url):
        return (
            f"EPIMEMER_SURREALDB_URL is {config.surrealdb_url!r}, an embedded "
            f"store: it lives inside the server process, and a second "
            f"connection to it is a separate store rather than a second view "
            f"of the same one."
        )
    return None


def _embedded_advice(
    reason: str, agent_id: str | None, action: str, *, backend_unset: bool = False
) -> str:
    """What to do instead, named for the thing the user was trying to do.

    Each refused command has its own way forward: approving an id and requiring
    a judge each have an environment variable the server reads at start, and
    the others have none, so one generic message would send most of its readers
    the wrong way.

    With no backend named, the reason already gives the likely fix, and what
    follows is marked as the answer for a server that does run in memory.
    """
    if backend_unset:
        reason = f"{reason}\n\nIf the server does run on the in-memory store:"
    if action == "backfill":
        # The one command here whose refusal costs nothing, and the message has
        # to say so — otherwise a user reads it as a graph they cannot fix.
        return (
            f"{reason}\n\n"
            f"Nothing is lost: every write path that names a label creates its "
            f"record, so this graph's vocabulary fills in as it is used. This "
            f"command only exists to do it in one go on a long-lived graph, "
            f"and it is never a precondition for anything."
        )
    if action == "declare":
        # An embedded graph cannot be declared from out here, and it does not
        # need to be: it lives and dies with the server process, so it is
        # rebuilt rather than migrated. Saying that is the whole message —
        # otherwise this reads as a graph stuck in a state nothing can fix.
        return (
            f"{reason}\n\n"
            f"An embedded graph is rebuilt rather than declared: it lives "
            f"inside the server process, so start again with a fresh one and "
            f"every node will name its metacontext at ingest. This command is "
            f"for long-lived graphs on a served store."
        )
    if action == "repair":
        # The damage this repairs was done by an enrichment on a long-lived
        # graph, and an embedded one does not live long enough to hold any:
        # enrichment cannot reach a name any more, so a graph started since is
        # not a graph waiting to be fixed.
        return (
            f"{reason}\n\n"
            f"An embedded graph has nothing to repair: it is rebuilt with each "
            f"server process, and enrichment writes a description beside a "
            f"topic's name rather than over it, so no name can be displaced in "
            f"one. This command is for long-lived graphs on a served store."
        )
    if action in ("retire", "reinstate", "delete"):
        # No environment variable stands in for these: whether a judge is
        # retired is state on its record inside the graph, and the graph is
        # inside the server process. Saying which channel is left is the whole
        # message — the picker runs in there and can reinstate.
        return (
            f"{reason}\n\n"
            f"Whether a judge is retired lives on its record inside the graph, "
            f"so there is nothing out here to write it to. On a served "
            f"SurrealDB, a SQLite graph or Postgres this command works. On an "
            f"embedded store the judges go "
            f"with the process, and the one channel that reaches them is the "
            f"prompt claim_agent raises, whose *A retired judge…* entry can "
            f"bring one back."
        )
    if action == "require":
        return (
            f"{reason}\n\n"
            f"Set the policy where the server will read it instead — set\n"
            f"    EPIMEMER_REQUIRE_JUDGE=true\n"
            f"before starting the server. It applies to every graph this server "
            f"opens, which a per-graph setting written here would not."
        )
    ids = shlex.quote(agent_id) if agent_id else "<id>"
    return (
        f"{reason}\n\n"
        f"Approve the id where the server will read it instead — set\n"
        f"    EPIMEMER_APPROVED_AGENTS={ids}\n"
        f"before starting the server, or answer the prompt that claim_agent "
        f"raises in a client that supports elicitation."
    )


async def _with_storage(config: ServerConfig, graph: str | None, run):
    """Open the configured backend, land on `graph`, run, and close."""
    storage: StorageBackend = create_storage(config)
    await storage.connect()
    try:
        if graph:
            await storage.switch_database(graph)
        return await run(storage)
    finally:
        await storage.close()


def _printed(config: ServerConfig, graph: str | None, run) -> int:
    """`_with_storage`, with what it returns printed, and an exit status.

    A graph a newer Epimemer wrote is refused when it is opened, and the
    refusal already says which versions disagree and what to do about it, so
    it is printed as it stands rather than as a traceback.
    """
    try:
        print(asyncio.run(_with_storage(config, graph, run)))
    except SchemaTooNew as refused:
        print(str(refused), file=sys.stderr)
        return 2
    return 0


async def _confirm(storage: StorageBackend, handle: str) -> str:
    """Admit the judge `handle` names to the active graph, and say what changed.

    **A handle, because a person types names.** Since the three-layer split the
    approved list holds opaque keys, so a name is resolved to the judge
    that holds it — otherwise approving an existing judge by name would admit a
    second, empty identity keyed on its name. A handle matching nothing is
    admitted as itself, which is what seeding a judge that has not claimed yet
    has always meant.

    The confirmation is stamped on the judge's **current description version**
    where one exists, because that is what the user is vouching for — the
    wording in front of them, not the identity in the abstract (§2.3). One
    approved before the agent has ever claimed it is admitted with nothing to
    stamp, which is the ordinary case: the refusal is what tells the user it
    exists.
    """
    agents = await storage.list_agents()
    agent = resolve_agent(agents, handle)
    approved = await seed_approved_judges(storage, [handle])
    labels = ", ".join(approved_labels(approved, agents))
    if agent is None:
        return (
            f"Approved '{handle}' in graph '{storage.current_database}'. "
            f"No judge here answers to it yet; its next claim_agent "
            f"will be recorded.\nApproved judges: {labels}"
        )

    name = agent_name(agent)
    version = current_description(agent)
    if version is None or version.confirmed_at is not None:
        return (
            f"Approved '{name}' in graph '{storage.current_database}'.\nApproved judges: {labels}"
        )

    confirmed = version.model_copy(update={"confirmed_at": datetime.now(UTC)})
    await storage.upsert_agent(
        agent.model_copy(update={"descriptions": [*agent.descriptions[:-1], confirmed]})
    )
    return (
        f"Approved '{name}' in graph '{storage.current_database}' and "
        f"confirmed its current description ({version.digest}):\n"
        f"  {version.text}\n"
        f"Approved judges: {labels}"
    )


async def _rename(storage: StorageBackend, handle: str, name: str, same: bool) -> str:
    """Rename a judge, or consolidate two that were always one.

    Here for the reason approval is here: a handle an agent could rename is a
    handle an agent could point at another judge's history (§2.2). `--same-judge`
    is the answer to the question a name collision raises, given up front
    because a command has nowhere to ask it — the elicitation prompt does ask,
    and that is the other channel this reaches from.
    """
    result = await rename_judge(storage, handle=handle, name=name, same_judge=same)
    if result["status"] == "same_judge_needed":
        return (
            f"{result['reason']}\n\nIf they are the same judge, run this again with --same-judge."
        )
    return result.get("message") or result.get("reason", result["status"])


async def _retire(storage: StorageBackend, handle: str) -> str:
    """Take a judge out of use, without asking twice.

    No confirmation prompt, because retiring costs nothing that reinstating
    does not give straight back: the record, the descriptions and every
    decision stay exactly as they are. Deleting is the one that asks.
    """
    result = await retire_judge(storage, handle=handle)
    return result.get("message") or result.get("reason", result["status"])


async def _reinstate(storage: StorageBackend, handle: str) -> str:
    """Put a retired judge back in use. The other half of `retire`."""
    result = await reinstate_judge(storage, handle=handle)
    return result.get("message") or result.get("reason", result["status"])


async def _delete(storage: StorageBackend, handle: str, assume_yes: bool) -> str:
    """Remove a judge that has never judged anything, after showing the scan.

    **The scan is printed before anything is asked**, because *this judge has
    judged nothing* is the whole basis for deleting one and the user is the
    party entitled to disbelieve it. A judge that has judged something is
    refused here with the counts: the journal is append-only, so a deleted
    record would leave rows naming an id nothing resolves to a name, and
    retiring is the answer instead.
    """
    scan = await judge_deletion_scan(storage, handle=handle)
    if scan["status"] != "deletable":
        return scan["reason"]

    print(scan["message"])
    if not assume_yes and not _confirmed(f"Delete the judge '{scan['name']}'? [y/N] "):
        return f"Left '{scan['name']}' as it was."

    result = await delete_judge(storage, handle=handle)
    return result.get("message") or result.get("reason", result["status"])


async def _require(storage: StorageBackend, setting: str, default: bool) -> str:
    """Set, clear, or read this graph's require-a-judge policy (§3.3.1).

    Here rather than in an MCP tool for the reason approvals are: a gate the
    agent can open is decoration. `default` restores *follow the server's
    setting*, which is deliberately not the same as writing today's value of it.
    """
    required = {"on": True, "off": False, "default": None}[setting]
    await storage.set_require_judge(required)

    effective = resolve_require_judge(await storage.get_require_judge(), default)
    graph = storage.current_database
    if required is None:
        return (
            f"Graph '{graph}' now follows the server setting for requiring a "
            f"judge, which is currently {'on' if default else 'off'}."
        )
    if not required:
        return f"Graph '{graph}' no longer requires a judge on writes."

    approved = await storage.get_approved_agent_ids()
    if not approved:
        # Said now rather than discovered by the next write failing: this is the
        # one setting that can make a working graph refuse everything.
        return (
            f"Graph '{graph}' now requires a judge on every write — and **no id "
            f"is approved here**, so every write will be refused until one is. "
            f"Run `epimemer agents confirm <id>`, or set "
            f"EPIMEMER_APPROVED_AGENTS before starting the server."
        )
    return (
        f"Graph '{graph}' now requires a judge on every write. Approved ids: "
        f"{', '.join(approved)}. Effective: {'on' if effective else 'off'}."
    )


def _agent_lines(agent: Agent) -> list[str]:
    """One judge as `agents list` shows it: the handle, the keys, the claim."""
    seen = agent.last_seen_at.isoformat() if agent.last_seen_at else "never"
    since = retired_at(agent)
    head = f"(last seen {seen}, {len(agent.descriptions)} version(s))"
    if since is not None:
        head = f"(retired {since.date().isoformat()}, last seen {seen}, "
        head += f"{len(agent.descriptions)} version(s))"
    lines = [f"{agent_name(agent)}  {head}"]
    # The key and the ids consolidated into it, on their own line: not for
    # reading, but this is the only place they can be seen at all, and a
    # reviewer chasing a `judged_by` out of an old row needs them.
    lines.append(f"    key {agent.id}")
    if agent.former_ids:
        lines.append(f"    also recorded as {', '.join(agent.former_ids)}")
    version = current_description(agent)
    if version is not None:
        # Said plainly on every listing: the description is the agent's own
        # assertion, and the only part carrying human weight is whether a
        # person confirmed it (§2.4).
        mark = (
            f"confirmed {version.confirmed_at.isoformat()}"
            if version.confirmed_at is not None
            else "self-reported, unconfirmed"
        )
        lines.append(f"    {version.text}")
        lines.append(f"    [{version.digest}] {mark}")
    return lines


async def _list(storage: StorageBackend) -> str:
    approved = await storage.get_approved_agent_ids()
    stored = await storage.list_agents()
    serving = sorted(serving_agents(stored), key=agent_name)
    out_of_use = sorted(retired_agents(stored), key=agent_name)
    override = await storage.get_require_judge()
    lines = [
        f"graph: {storage.current_database}",
        "approved judges: "
        + (", ".join(approved_labels(approved, stored)) if approved else "(none)"),
        "requires a judge: "
        + ("follows the server setting" if override is None else ("yes" if override else "no")),
        "",
    ]
    if not serving and not out_of_use:
        lines.append("No agent has claimed an identity in this graph.")
    for agent in serving:
        lines.extend(_agent_lines(agent))
    # A heading of their own rather than a marker in the main list: these are
    # judges nothing may be claimed as, and the reason to read the listing at
    # all is to see which is which.
    if out_of_use:
        lines.extend(["", "retired judges:"])
        for agent in out_of_use:
            lines.extend(_agent_lines(agent))
        lines.append("")
        lines.append("Bring one back with `epimemer agents reinstate <name>`.")
    return "\n".join(lines)


async def _backfill_relations(storage: StorageBackend) -> str:
    """Give every label already in use a record, and say how many were new.

    **A convenience, never a precondition**. Every write path that names a
    label creates its record, so a graph that has been touched since this
    shipped needs nothing from here — this is for a long-lived graph that wants
    its whole vocabulary at once. It matters that it is not the only remedy:
    this command **refuses embedded backends**, which is the default development
    configuration, and an agent cannot run it at all.

    **No judge.** A backfilled record is not a claim that anyone introduced the
    label; it is the record catching up with edges that already exist. Only
    `link` records a coiner.

    Idempotent, and it never touches a record that exists — a label already
    described must not lose its description to a rerun.
    """
    from epimemer.pipelines.reflection.relation_consolidation import (
        related_edges_of_active_nodes,
    )

    seen: list[tuple[str, str]] = []
    for edge in await related_edges_of_active_nodes(storage):
        pair = (edge.label or "", edge.kind)
        if pair[0] and pair not in seen:
            seen.append(pair)

    created = 0
    for name, kind in seen:
        if await storage.get_relation_label(name, kind) is None:
            await storage.store_relation_label(RelationLabel(name=name, kind=kind))
            created += 1

    if not seen:
        return (
            f"Graph '{storage.current_database}' uses no user-tier relation "
            f"labels, so there is nothing to record."
        )
    return (
        f"Graph '{storage.current_database}': {len(seen)} label(s) in use, "
        f"{created} newly recorded, {len(seen) - created} already had a record.\n"
        + "\n".join(f"  {name}  ({kind})" for name, kind in seen)
    )


def _judge_ref(agents: Sequence[Agent], handle: str | None) -> JudgeRef | None:
    """The judge a `--judge` handle names, or None when none was given.

    A handle nothing answers to is recorded as itself, which is what seeding a
    judge that has not claimed yet has always meant here.
    """
    if handle is None:
        return None
    agent = resolve_agent(agents, handle)
    return JudgeRef(
        agent_id=agent.id if agent is not None else handle.strip(),
        digest=(
            version.digest if agent is not None and (version := current_description(agent)) else ""
        ),
    )


def _confirmed(prompt: str) -> bool:
    """Ask on stdin, and read *no stdin at all* as a no.

    A shell that hands the command no terminal, a `!` line in an agent harness
    for one, raises `EOFError` inside `input()`. A write command must not die
    half-way through its prompts on that; it treats the missing answer as the
    default one and says how to answer without a terminal.
    """
    try:
        answer = input(prompt)
    except EOFError:
        print(
            "\nNo terminal to answer on: treating that as no. "
            "Pass --yes to confirm without a prompt."
        )
        return False
    return answer.strip().lower() in ("y", "yes")


async def _declare_metacontext(
    storage: StorageBackend, metacontext: str, handle: str | None, assume_yes: bool
) -> str:
    """Stamp `metacontext` on every node in this graph that carries no metacontext at all.

    **The user's act, which is why it is here and not a tool.** Nothing derives
    the answer from the content: somebody is stating that the claims in a graph
    written before metacontexts were required were always about one world, and
    owning having said so. An agent asserting that about its own past writes
    would be marking its own homework, which is the reasoning that keeps judge
    approval on this side of the wall too.

    It asks before writing, because the sweep is not reversible in one step: a
    wrong metacontext comes off one node at a time with `reassign_metacontext`,
    and the count is the only thing that tells the user how big the claim they
    are about to make actually is.
    """
    from epimemer.mcp.tools import create_metacontext
    from epimemer.pipelines.metacontexts import declare_metacontext

    without_metacontext = await storage.count_nodes_without_metacontext()
    graph = storage.current_database
    if without_metacontext == 0:
        return f"Graph '{graph}': every node already names a metacontext. Nothing to declare."

    judge = _judge_ref(await storage.list_agents(), handle)

    if not assume_yes:
        if not _confirmed(
            f"Declare {without_metacontext} node(s) with no metacontext in "
            f"graph '{graph}' as '{metacontext}'? This states that they were "
            f"always claims in that metacontext. [y/N] "
        ):
            return f"Nothing declared in graph '{graph}'."

    # The metacontext is created here when it is missing, and only here. The
    # sweep itself refuses a metacontext that does not exist, since a bulk stamp
    # pointing at nothing is the isolation failure this is meant to end, but a
    # person declaring *this graph is about the real world* is also entitled to
    # say that metacontext exists. No agent reaches this path.
    created = ""
    if await storage.get_metacontext(metacontext) is None:
        await create_metacontext(
            metacontext.replace("-", " ").title(),
            storage,
            metacontext_id=metacontext,
            description=f"Declared for graph '{graph}'.",
        )
        created = f"Created metacontext '{metacontext}', which this graph did not have.\n"

    result = await declare_metacontext(storage, metacontext=metacontext, judge=judge)
    by = f" by '{handle}'" if handle else " with no judge recorded"
    return (
        created + f"Graph '{graph}': declared {result.declared} node(s) as "
        f"'{result.metacontext}'{by}; {result.already_in_metacontext} already "
        f"named a metacontext and were left alone.\n"
        f"One journal row records the sweep. Check completeness with "
        f"graph_stats: nodes_without_metacontext should now be 0."
    )


async def _repair_tag_names(
    storage: StorageBackend,
    config: ServerConfig,
    handle: str | None,
    assume_yes: bool,
) -> str:
    """Put back the names an old enrichment overwrote on topic nodes from tags.

    **A user's act, for the reason `declare` is one.** The repair reads a
    sentence an agent wrote and asserts that the words in front of it are a tag's
    name rather than what the tag is about. Nothing derives that: the two
    wordings are both prose in the same field, and only a person who knows what
    the tag was for can say which is which. So it prints both and asks, one node
    at a time.

    Nothing is created and nothing is retired. Each repaired node keeps its id
    and every edge, so the count of nodes carrying the tag is the same before and
    after; what changes is that the name resolves to the node holding them again.
    """
    from epimemer.mcp.config import create_embedding_provider
    from epimemer.mcp.tools import journal
    from epimemer.pipelines.reflection.tag_name_repair import (
        displaced_tag_names,
        repaired,
    )
    from epimemer.pipelines.reflection.topic_enrichment import reembedded

    graph = storage.current_database
    displaced = await displaced_tag_names(storage)
    if not displaced:
        return (
            f"Graph '{graph}': no topic node created from a tag is holding a "
            f"name an enrichment overwrote. Nothing to repair."
        )

    judge = _judge_ref(await storage.list_agents(), handle)
    embedding_provider = create_embedding_provider(config)

    restored: list[str] = []
    skipped: list[str] = []
    for entry in displaced:
        if not assume_yes:
            if not _confirmed(
                f"\n{entry.topic_id}\n"
                f"  now reads: {entry.displaced_by}\n"
                f"  restore name: {entry.name}\n"
                f"  the sentence becomes this topic's description; "
                f"{entry.tagged_nodes} node(s) tagged with it keep their edges.\n"
                f"Repair it? [y/N] "
            ):
                skipped.append(entry.name)
                continue

        topic = await storage.get_node(entry.topic_id)
        if not isinstance(topic, Topic):
            skipped.append(entry.name)
            continue
        fixed = repaired(topic, entry, judge=judge)
        await storage.store_node(fixed)
        await storage.store_embedding(await reembedded(fixed, storage, embedding_provider))
        await journal(storage, DecisionKind.NAME_RESTORATION, [fixed.id], judge=judge)
        restored.append(entry.name)

    by = f" by '{handle}'" if handle else " with no judge recorded"
    lines = [
        f"Graph '{graph}': restored {len(restored)} name(s){by}"
        + (f", left {len(skipped)} alone" if skipped else "")
        + "."
    ]
    lines.extend(f"  restored {name}" for name in restored)
    lines.extend(f"  skipped  {name}" for name in skipped)
    if restored:
        lines.append(
            "Each repaired node kept its id and its edges. Check one with "
            "find_nodes(tagged_with_topic=<name>): it should return the nodes "
            "that were tagged before the enrichment and the ones tagged since."
        )
    return "\n".join(lines)


def _bundle_destination(to: str, graph: str, *, plain: bool) -> str:
    """Where the bundle actually lands, given what the user typed after `--to`.

    A destination that is an existing local directory, or that ends in a slash,
    is a folder to write *into* and gets the default name. Anything else is
    taken literally, so a user who names a file gets that file.
    """
    from epimemer.pipelines.transfer import default_bundle_name

    looks_like_a_folder = to.endswith("/") or Path(to).is_dir()
    if not looks_like_a_folder:
        return to
    name = default_bundle_name(graph, datetime.now(UTC), plain=plain)
    return f"{to.rstrip('/')}/{name}"


def _installed_version() -> str:
    """The installed package's version, or a plain statement that there is none.

    A checkout run without being installed has no distribution to ask, and
    that is worth saying rather than raising from a `--version` flag.
    """
    try:
        return version("epimemer")
    except PackageNotFoundError:
        return "unknown (not installed as a package)"


async def _list_graphs(storage: StorageBackend) -> str:
    """The backend, where its graphs live, and the graphs: the first thing to
    ask a server you have just configured.

    The same answer `list_graphs` gives an agent, for the person at the
    terminal. Opening the configured backend lands on its configured graph and
    creates it if absent, as every command here does and as the server itself
    does at startup, so the graph `EPIMEMER_GRAPH` names is always listed.
    """
    graphs = await storage.list_databases()
    return "\n".join(
        [
            f"backend: {storage.backend_name}",
            f"location: {storage.location}",
            f"graphs: {', '.join(graphs) or '(none)'}",
            f"active graph: {storage.current_database}",
        ]
    )


async def _export_bundle(
    storage: StorageBackend, config: ServerConfig, graph: str, to: str, plain: bool
) -> str:
    """Write the active graph out as a bundle, and say where it went.

    The embedding provider and model are recorded from config rather than read
    off the vectors: what a graph was embedded with is a fact about the server
    that wrote it, and a graph with no nodes yet has no vector to ask.
    """
    from epimemer.pipelines.transfer import (
        export_graph,
        section_counts,
        unreachable_destination,
        write_bundle,
    )

    # Landing on a graph creates it, so switching first and exporting what is
    # there would turn a mistyped name into an empty bundle and a success
    # message. The check comes before the switch.
    existing = await storage.list_databases()
    if graph not in existing:
        raise ValueError(
            f"Graph '{graph}' does not exist on this server, so there is nothing "
            f"to export. Graphs here: {', '.join(sorted(existing)) or 'none'}."
        )
    await storage.switch_database(graph)
    destination = _bundle_destination(to, graph, plain=plain)
    unreachable = unreachable_destination(destination)
    if unreachable is not None:
        raise ValueError(unreachable)

    bundle = await export_graph(
        storage,
        embedding_provider=config.embedding_provider,
        embedding_model_id=config.embedding_model_id,
    )
    written = write_bundle(bundle, destination, plain=plain)
    counts = section_counts(bundle)
    rows = ", ".join(f"{section} {count}" for section, count in counts.items() if count)
    return (
        f"Wrote graph '{graph}' to {written}.\n"
        f"  {rows}\n"
        f"  Vectors are not in the bundle: import re-embeds with whatever "
        f"provider the importing server is configured with."
    )


def _import_summary(report) -> list[str]:
    """The lines every restore prints, whether it was asked for or verified."""
    lines = [f"  {report.nodes_embedded} node(s) re-embedded with '{report.embedding_model_id}'."]
    if report.reembedded_with_a_different_model:
        lines.append(
            f"  The bundle was embedded with "
            f"'{report.bundle_embedding_model_id}', so every vector in the "
            f"restored graph is new. Search results will differ."
        )
    if report.older_format:
        lines.append(
            f"  The bundle is in format version {report.format_version} and this "
            f"Epimemer writes {BUNDLE_FORMAT_VERSION}. Anything the older format "
            f"did not carry took its default."
        )
    return lines


async def _import_bundle(
    storage: StorageBackend, config: ServerConfig, path: str, graph: str
) -> str:
    """Rebuild a bundle as a new graph, and say what landed."""
    from epimemer.mcp.config import create_embedding_provider
    from epimemer.pipelines.transfer import import_graph, read_bundle

    bundle = read_bundle(path)
    report = await import_graph(bundle, storage, create_embedding_provider(config), graph=graph)
    rows = ", ".join(f"{section} {count}" for section, count in report.counts.items() if count)
    return "\n".join(
        [
            f"Imported {path} as graph '{graph}'.",
            f"  {rows}",
            *_import_summary(report),
        ]
    )


def _destination_config(
    config: ServerConfig,
    to: str,
    *,
    directory: str | None,
    url: str | None,
    namespace: str | None,
    user: str | None,
    password: str | None,
    dsn: str | None,
) -> ServerConfig:
    """The configuration of the backend a graph is converted onto.

    A second config rather than a second code path: `create_storage` already
    knows how to open every backend from one of these, so convert only has to
    say which fields differ from the server's own. Anything not named on the
    command line is inherited, so converting onto SQLite in the configured
    directory needs no flag at all.
    """
    if to == "memory":
        raise ValueError(
            "--to memory would convert into a store that goes when this command "
            "exits. Name a persistent backend: sqlite, surrealdb or postgres."
        )
    overrides: dict[str, object] = {"storage_backend": to, "graph": ""}
    if directory is not None:
        overrides["sqlite_dir"] = directory
    if url is not None:
        overrides["surrealdb_url"] = url
    if namespace is not None:
        overrides["surrealdb_namespace"] = namespace
    if user is not None:
        overrides["surrealdb_user"] = user
    if password is not None:
        overrides["surrealdb_pass"] = password
    if dsn is not None:
        overrides["postgres_dsn"] = dsn
    return config.model_copy(update=overrides)


async def _convert_graph(
    storage: StorageBackend,
    config: ServerConfig,
    graph: str,
    destination: ServerConfig,
    target: str,
) -> str:
    """Rebuild `graph` on another backend in one step: export, import, no file.

    The bundle is built in memory and handed straight to the import, so the
    rules of a file import hold unchanged: the destination graph must not exist,
    every record lands verbatim, and vectors are recomputed with the embedding
    provider this command is configured with. The source is left as it was.
    """
    from epimemer.mcp.config import create_embedding_provider
    from epimemer.pipelines.transfer import export_graph, import_graph

    existing = await storage.list_databases()
    if graph not in existing:
        raise ValueError(
            f"Graph '{graph}' does not exist on this server, so there is nothing "
            f"to convert. Graphs here: {', '.join(sorted(existing)) or 'none'}."
        )
    await storage.switch_database(graph)
    bundle = await export_graph(
        storage,
        embedding_provider=config.embedding_provider,
        embedding_model_id=config.embedding_model_id,
    )
    other: StorageBackend = create_storage(destination)
    await other.connect()
    try:
        report = await import_graph(bundle, other, create_embedding_provider(config), graph=target)
        where = other.location
    finally:
        await other.close()
    rows = ", ".join(f"{section} {count}" for section, count in report.counts.items() if count)
    return "\n".join(
        [
            f"Converted graph '{graph}' from {config.storage_backend} to "
            f"'{target}' on {destination.storage_backend}, {where}.",
            f"  {rows}",
            *_import_summary(report),
            "  The source graph is untouched.",
        ]
    )


async def _verify_bundle(storage: StorageBackend, config: ServerConfig, path: str) -> str:
    """Import into a scratch graph, compare, drop it, and say what was found.

    **The comparison is the whole bundle, not the counts.** Import already
    checks its own counts against the manifest, so a verify that stopped there
    would only be running the same check twice. Exporting the restored graph and
    comparing the files is what tells a user their backup would come back as the
    graph they wrote — which is exactly the round-trip property, run on their
    own data.

    The scratch graph is dropped whether the comparison passed or not: a graph
    left behind under a name nobody chose is worse than no verification.
    """
    from epimemer.mcp.config import create_embedding_provider
    from epimemer.pipelines.transfer import (
        bundle_bytes,
        export_graph,
        import_graph,
        read_bundle,
    )

    bundle = read_bundle(path)
    scratch = f"verify-{secrets.token_hex(4)}"
    report = await import_graph(bundle, storage, create_embedding_provider(config), graph=scratch)
    original = storage.current_database
    try:
        await storage.switch_database(scratch)
        restored = await export_graph(
            storage,
            embedding_provider=bundle.manifest.embedding_provider,
            embedding_model_id=bundle.manifest.embedding_model_id,
            exported_at=bundle.manifest.exported_at,
        )
        before = bundle_bytes(bundle)
        after = bundle_bytes(restored)
        # The manifest carries the graph name, which a scratch import is bound
        # to differ on. Everything else is the graph itself.
        differing = sorted(
            name for name in before if name != "manifest.json" and before[name] != after[name]
        )
    finally:
        await storage.switch_database(original)
        await storage.delete_database(scratch)

    lines = [
        f"Verified {path} by importing it as '{scratch}' and dropping it again.",
        f"  graph '{bundle.manifest.graph}', written by Epimemer "
        f"{bundle.manifest.epimemer_version} on "
        f"{bundle.manifest.exported_at.date().isoformat()}",
        *_import_summary(report),
    ]
    if differing:
        lines.append(
            f"  MISMATCH: {', '.join(differing)} came back different. This bundle "
            f"would not restore the graph it was written from."
        )
    else:
        lines.append("  Every section came back byte for byte. The bundle is sound.")
    return "\n".join(lines)


def _hook_state_dir(given: str | None) -> Path:
    """Where the client-state hook writes: `--dir`, else the server's setting.

    Read through `load_config` so the hook and the server agree on the
    directory by construction. A configuration the server itself would refuse
    must not fail the hook, so any error there falls back to the default.
    """
    if given:
        return client_state.client_state_dir(given)
    try:
        configured = load_config().client_state_dir
    except Exception:
        configured = ServerConfig.model_fields["client_state_dir"].default
    return client_state.client_state_dir(configured)


def _record_client_state(given_dir: str | None, raw: str, given_pid: str | None = None) -> int:
    """Run as a Claude Code hook: record the model behind this conversation.

    **Always exits 0 and prints no plain text on stdout.** A `SessionStart`
    hook's plain stdout is put into the agent's context, and a hook that fails
    must never break the session it runs in. Where nothing was written, one
    line on stderr says why.

    The one thing it may print is a JSON object holding a `systemMessage`,
    which Claude Code shows to the user and keeps out of the agent's context:
    the notice that old records are waiting for `epimemer client-state prune`.

    `--client-pid` that is not a positive integer, such as a literal `$PPID`
    a shell did not expand, gets its own stderr line and recording goes on
    without it.
    """
    client_pid, note = client_state.parse_client_pid(given_pid)
    if note is not None:
        print(note, file=sys.stderr)
    try:
        directory = _hook_state_dir(given_dir)
        reason = client_state.record_from_hook(directory, raw, client_pid=client_pid)
        notice = client_state.hook_notice(directory, raw)
    except Exception as error:
        reason, notice = f"epimemer client-state: nothing recorded: {error}", None
    if reason is not None:
        print(reason, file=sys.stderr)
    if notice is not None:
        print(json.dumps({"systemMessage": notice}))
    return 0


def _prune_client_state(given_dir: str | None, older_than: int, yes: bool) -> int:
    """Delete conversation records unused for `older_than` days, after asking.

    The only thing that deletes them. It says how many there are and how old
    the oldest is before it asks, and no answer is a no.
    """
    if older_than < 1:
        print("--older-than takes a number of days, 1 or more.", file=sys.stderr)
        return 2
    directory = _hook_state_dir(given_dir)
    old = client_state.old_client_state_files(directory, older_than_days=older_than)
    if not old:
        print(f"No conversation records in {directory} have gone {older_than} days unused.")
        return 0
    try:
        oldest = datetime.fromtimestamp(old[0].stat().st_mtime, tz=UTC).date().isoformat()
    except OSError:
        oldest = "unknown"
    print(
        f"{len(old)} conversation records in {directory} have gone {older_than} days "
        f"unused; the oldest was last used on {oldest}."
    )
    print(
        "A conversation whose record is deleted is asked to confirm its judge "
        "again if it is picked up later."
    )
    if not yes and not _confirmed(f"Delete {len(old)}? [y/N] "):
        print("Nothing deleted.")
        return 0
    removed = client_state.prune_client_state(directory, older_than_days=older_than)
    print(f"Deleted {removed}.")
    return 0


def _fetch_visualiser(
    release: str | None,
    sha256: str | None,
    force: bool,
    *,
    home: Path,
    environ: Mapping[str, str],
    opener,
) -> int:
    """Download the browser visualiser into `home`, and say where it went.

    With no release named it fetches the pinned one, whose checksum ships with
    this package. Any other release is checked against the checksum the user
    supplies, so naming one without the other is a usage error. A running hub
    serves the new bundle from its next request, unless `environ` points it at
    a directory of the user's own, which this then says.
    """
    from epimemer.visualization import bundle

    def overridden() -> str:
        override = bundle.bundle_dir_override(environ, home)
        if override is None:
            return ""
        return (
            f"\n{bundle.BUNDLE_DIR_ENV} is set to {override}, so a hub started "
            f"with it serves that directory and not this bundle."
        )

    if release is None and sha256 is None:
        chosen = bundle.PINNED_RELEASE
    elif release is not None and sha256 is not None:
        try:
            chosen = bundle.requested_release(release, sha256)
        except bundle.BundleError as refused:
            print(str(refused), file=sys.stderr)
            return 2
    else:
        print(
            "--release and --sha256 go together. A release other than the pinned "
            f"one ({bundle.PINNED_RELEASE.version}) is checked against the checksum "
            "you supply, which is in that release's .sha256 file.",
            file=sys.stderr,
        )
        return 2

    target = bundle.bundle_dir(home)
    if not force and bundle.already_installed(chosen, home):
        print(
            f"Visualiser {chosen.version} is already fetched, in {target}. "
            f"Pass --force to download it again." + overridden()
        )
        return 0

    print(f"Downloading visualiser {chosen.version} from {bundle.release_url(chosen)}", flush=True)
    try:
        fetched = bundle.fetch_bundle(chosen, home, opener=opener)
    except (bundle.BundleError, OSError) as failed:
        print(f"Could not fetch visualiser {chosen.version}: {failed}", file=sys.stderr)
        return 1
    print(
        f"Fetched visualiser {fetched.version} into {target}. Reload the "
        f"visualization page to see it." + overridden()
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="epimemer", description="Epimemer administration.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {_installed_version()}")
    sub = parser.add_subparsers(dest="group", required=True)

    sub.add_parser(
        "serve",
        help="Run the MCP server on stdio. The command an MCP client is given.",
    )

    agents = sub.add_parser("agents", help="Judges, and which ids may judge.")
    agents_sub = agents.add_subparsers(dest="action", required=True)

    confirm = agents_sub.add_parser("confirm", help="Admit an agent id to a graph, as the user.")
    confirm.add_argument("agent_id")
    confirm.add_argument("--graph", help="Graph to approve in (default: the configured one).")

    rename = agents_sub.add_parser(
        "rename", help="Rename a judge, or consolidate two that are one."
    )
    rename.add_argument("agent_id", help="The judge: its name, key, or a former key.")
    rename.add_argument("name", help="What it should be called from now on.")
    rename.add_argument(
        "--same-judge",
        action="store_true",
        help=(
            "If the new name already belongs to another judge, consolidate the "
            "two: nothing is deleted and no decision is rewritten."
        ),
    )
    rename.add_argument("--graph", help="Graph to write in (default: the configured one).")

    retire = agents_sub.add_parser(
        "retire",
        help="Take a judge out of use. Its decisions and history are untouched.",
    )
    retire.add_argument("agent_id", help="The judge: its name, key, or a former key.")
    retire.add_argument("--graph", help="Graph to write in (default: the configured one).")

    reinstate = agents_sub.add_parser("reinstate", help="Put a retired judge back in use.")
    reinstate.add_argument("agent_id", help="The judge: its name, key, or a former key.")
    reinstate.add_argument("--graph", help="Graph to write in (default: the configured one).")

    delete = agents_sub.add_parser(
        "delete",
        help=(
            "Remove a judge that has never judged anything. Scans the graph "
            "first and refuses with the counts if it has; retire it instead."
        ),
    )
    delete.add_argument("agent_id", help="The judge: its name, key, or a former key.")
    delete.add_argument("--yes", action="store_true", help="Skip the confirmation prompt.")
    delete.add_argument("--graph", help="Graph to write in (default: the configured one).")

    listing = agents_sub.add_parser("list", help="Judges and approvals in a graph.")
    listing.add_argument("--graph", help="Graph to read (default: the configured one).")

    require = agents_sub.add_parser("require", help="Whether writes to a graph must name a judge.")
    require.add_argument(
        "setting",
        choices=("on", "off", "default"),
        help="'default' clears the graph's own answer and follows the server.",
    )
    require.add_argument("--graph", help="Graph to set (default: the configured one).")

    client = sub.add_parser(
        "client-state",
        help="What a client hook records about a conversation, such as its model.",
    )
    client_sub = client.add_subparsers(dest="action", required=True)
    record = client_sub.add_parser(
        "record",
        help=(
            "Read a Claude Code SessionStart or PostModelSwitch hook payload on "
            "stdin and record the conversation's model. Deletes nothing and "
            "always exits 0; its only output is a notice when old records are "
            "waiting for 'prune'."
        ),
    )
    record.add_argument(
        "--dir",
        help=(
            "Directory to write to (default: EPIMEMER_CLIENT_STATE_DIR, else "
            "~/.epimemer/client-state). Must match the server's."
        ),
    )
    record.add_argument(
        "--client-pid",
        help=(
            "The Claude Code process id, passed as $PPID from the hook command. "
            "Links every hook event of one Claude Code process, so /clear is followed."
        ),
    )
    prune = client_sub.add_parser(
        "prune",
        help="Delete conversation records that have gone a long time unused, after asking.",
    )
    prune.add_argument(
        "--dir",
        help=(
            "Directory to prune (default: EPIMEMER_CLIENT_STATE_DIR, else "
            "~/.epimemer/client-state)."
        ),
    )
    prune.add_argument(
        "--older-than",
        type=int,
        default=client_state.CLIENT_STATE_OLD_AFTER_DAYS,
        metavar="DAYS",
        help="Days unused before a record is deleted (default: %(default)s).",
    )
    prune.add_argument("--yes", action="store_true", help="Skip the confirmation prompt.")

    viz = sub.add_parser("viz", help="The browser visualiser the hub shows.")
    viz_sub = viz.add_subparsers(dest="action", required=True)
    fetch = viz_sub.add_parser(
        "fetch",
        help=(
            "Download the visualiser into ~/.epimemer/viz, checked against its "
            "sha256. A running hub serves it from the next request."
        ),
    )
    fetch.add_argument(
        "--release",
        metavar="VERSION",
        help="A release other than the pinned one, such as 0.2.0. Needs --sha256.",
    )
    fetch.add_argument(
        "--sha256",
        metavar="HEX",
        help="The checksum of that release's tarball, from its .sha256 file.",
    )
    fetch.add_argument(
        "--force",
        action="store_true",
        help="Download again even when this release is already fetched.",
    )

    relations = sub.add_parser("relations", help="The user-tier relationship vocabulary.")
    relations_sub = relations.add_subparsers(dest="action", required=True)
    backfill = relations_sub.add_parser(
        "backfill",
        help="Give every label already in use a record. Idempotent.",
    )
    backfill.add_argument("--graph", help="Graph to write in (default: the configured one).")

    metacontexts = sub.add_parser(
        "metacontexts", help="Metacontexts: which world a claim is about."
    )
    metacontexts_sub = metacontexts.add_subparsers(dest="action", required=True)
    declare = metacontexts_sub.add_parser(
        "declare",
        help=(
            "State which metacontext the nodes in this graph that have none "
            "were always in. Idempotent; skips any node that already names a "
            "metacontext."
        ),
    )
    declare.add_argument(
        "--metacontext",
        default=BASE_METACONTEXT_ID,
        help=(
            f"Metacontext to declare (default: {BASE_METACONTEXT_ID}). Use "
            f"'{QUARANTINE_METACONTEXT_ID}' for a graph nobody can vouch for — "
            f"no agent may write that one."
        ),
    )
    declare.add_argument(
        "--judge",
        help=(
            "Judge to record as having declared it. Omitted, the edges carry "
            "no judge, which reads as nobody having said so."
        ),
    )
    declare.add_argument("--yes", action="store_true", help="Skip the confirmation prompt.")
    declare.add_argument("--graph", help="Graph to write in (default: the configured one).")

    tags = sub.add_parser("tags", help="Topic nodes created from tags.")
    tags_sub = tags.add_subparsers(dest="action", required=True)
    repair = tags_sub.add_parser(
        "repair",
        help=(
            "Put back the names an old enrichment overwrote on topic nodes "
            "created from tags. Asks per node; idempotent."
        ),
    )
    repair.add_argument(
        "--judge",
        help=(
            "Judge to record as having restored the names. Omitted, the rows "
            "carry no judge, which reads as nobody having said so."
        ),
    )
    repair.add_argument(
        "--yes",
        action="store_true",
        help="Repair every candidate without asking about each one.",
    )
    repair.add_argument("--graph", help="Graph to write in (default: the configured one).")

    graphs = sub.add_parser("graphs", help="Whole graphs: list, export, import, verify, convert.")
    graphs_sub = graphs.add_subparsers(dest="action", required=True)

    graphs_sub.add_parser(
        "list",
        help="The backend, where its graphs live, and the graphs on it.",
    )

    export = graphs_sub.add_parser(
        "export",
        help="Write a graph out as a bundle. Embeddings are recomputed on import.",
    )
    export.add_argument("graph", help="The graph to export.")
    export.add_argument(
        "--to",
        required=True,
        help=(
            "Where to write it: a local path, a gs:// URL, or an s3:// URL. A "
            "directory (or a path ending in '/') gets the default filename, "
            "<graph>-<YYYY-MM-DD>.epimemer.tar.gz. Cloud URLs need the matching "
            "extra installed and read credentials from the provider's own chain."
        ),
    )
    export.add_argument(
        "--plain",
        action="store_true",
        help="Write an uncompressed directory of files, for reading or diffing.",
    )

    importing = graphs_sub.add_parser(
        "import",
        help=(
            "Rebuild a bundle as a new graph. Refuses a graph that exists: "
            "delete it first if replacing it is what you meant."
        ),
    )
    importing.add_argument("bundle", help="Path to a bundle: a .tar.gz or a --plain directory.")
    importing.add_argument("--graph", required=True, help="Name for the new graph.")

    convert = graphs_sub.add_parser(
        "convert",
        help=(
            "Rebuild a graph on another backend in one step. The source is the "
            "configured backend; the destination comes from the --to flags."
        ),
    )
    convert.add_argument("graph", help="The graph to convert, on the configured backend.")
    convert.add_argument(
        "--to",
        required=True,
        choices=["sqlite", "surrealdb", "postgres"],
        help="The destination backend.",
    )
    convert.add_argument(
        "--as",
        dest="target",
        help="Name for the new graph on the destination. Defaults to the same name.",
    )
    convert.add_argument(
        "--to-dir",
        help="For --to sqlite: the directory of graph files. Defaults to EPIMEMER_SQLITE_DIR.",
    )
    convert.add_argument(
        "--to-url", help="For --to surrealdb: the server URL. Defaults to EPIMEMER_SURREALDB_URL."
    )
    convert.add_argument("--to-namespace", help="For --to surrealdb: the namespace.")
    convert.add_argument("--to-user", help="For --to surrealdb: the user.")
    convert.add_argument(
        "--to-pass",
        help="For --to surrealdb: the password. Prefer EPIMEMER_SURREALDB_PASS, which stays "
        "out of the shell history.",
    )
    convert.add_argument(
        "--to-dsn",
        help="For --to postgres: the database, as libpq reads it. Defaults to "
        "EPIMEMER_POSTGRES_DSN.",
    )

    verify = graphs_sub.add_parser(
        "verify",
        help=(
            "Check a bundle by importing it into a scratch graph, comparing it "
            "against itself, and dropping the scratch graph again."
        ),
    )
    verify.add_argument("bundle", help="Path to a bundle: a .tar.gz or a --plain directory.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    # Serving is not administration: it opens no store of its own and goes
    # nowhere near the reachability check below. Imported here so that the
    # administration commands do not pay for the server's dependencies.
    if args.group == "serve":
        from epimemer.mcp.server import mcp

        # Named rather than defaulted: FastMCP reads its default transport from
        # the environment, and the judge state is per process on the strength
        # of stdio serving one client (`new_connection_state`).
        mcp.run(transport="stdio")
        return 0

    # A hook, not administration: it touches no store, and it must not fail on
    # anything the checks below could refuse.
    if args.group == "client-state":
        if args.action == "prune":
            return _prune_client_state(args.dir, args.older_than, args.yes)
        try:
            raw = sys.stdin.read()
        except Exception:
            raw = ""
        return _record_client_state(args.dir, raw, args.client_pid)

    # A download into the user's home: it opens no store and needs no server
    # configuration, so a configuration the server would refuse cannot stop it.
    if args.group == "viz":
        from epimemer.visualization.bundle import open_https

        return _fetch_visualiser(
            args.release,
            args.sha256,
            args.force,
            home=Path.home(),
            environ=os.environ,
            opener=open_https,
        )

    try:
        config = load_config()
    except ConfigFileError as refused:
        print(str(refused), file=sys.stderr)
        return 2
    # The command as typed, kept only when neither the environment nor a
    # settings file named a backend for it.
    typed = shlex.join(["epimemer", *(sys.argv[1:] if argv is None else argv)])
    unset_command = None if "storage_backend" in config.model_fields_set else typed

    if args.action in (
        "confirm",
        "require",
        "rename",
        "retire",
        "reinstate",
        "delete",
        "backfill",
        "declare",
        "repair",
    ):
        unreachable = unreachable_store(config, unset_command=unset_command)
        if unreachable is not None:
            print(
                _embedded_advice(
                    unreachable,
                    getattr(args, "agent_id", None),
                    args.action,
                    backend_unset=unset_command is not None,
                ),
                file=sys.stderr,
            )
            return 2
        if args.action == "confirm":
            run = lambda s: _confirm(s, args.agent_id)
        elif args.action == "rename":
            run = lambda s: _rename(s, args.agent_id, args.name, args.same_judge)
        elif args.action == "retire":
            run = lambda s: _retire(s, args.agent_id)
        elif args.action == "reinstate":
            run = lambda s: _reinstate(s, args.agent_id)
        elif args.action == "delete":
            run = lambda s: _delete(s, args.agent_id, args.yes)
        elif args.action == "backfill":
            run = _backfill_relations
        elif args.action == "declare":
            run = lambda s: _declare_metacontext(s, args.metacontext, args.judge, args.yes)
        elif args.action == "repair":
            run = lambda s: _repair_tag_names(s, config, args.judge, args.yes)
        else:
            run = lambda s: _require(s, args.setting, config.require_judge)
        return _printed(config, args.graph, run)

    if args.group == "graphs" and args.action in ("list", "export", "import", "verify", "convert"):
        # A note rather than the wall above. These are not the user's exclusive
        # act (`backup_graph` exports from inside the server), so refusing here
        # would take away the one channel a user has when the server is not
        # running. What the note is for: an embedded store opened from out here
        # is an empty one, so exporting it writes an empty bundle and importing
        # into it throws the graph away at exit.
        unreachable = unreachable_store(config, unset_command=unset_command)
        if unreachable is not None:
            print(f"Note: {unreachable}\n", file=sys.stderr)
        if args.action == "list":
            run = _list_graphs
        elif args.action == "export":
            run = lambda s: _export_bundle(s, config, args.graph, args.to, args.plain)
        elif args.action == "import":
            run = lambda s: _import_bundle(s, config, args.bundle, args.graph)
        elif args.action == "convert":
            run = lambda s: _convert_graph(
                s,
                config,
                args.graph,
                _destination_config(
                    config,
                    args.to,
                    directory=args.to_dir,
                    url=args.to_url,
                    namespace=args.to_namespace,
                    user=args.to_user,
                    password=args.to_pass,
                    dsn=args.to_dsn,
                ),
                args.target or args.graph,
            )
        else:
            run = lambda s: _verify_bundle(s, config, args.bundle)
        try:
            print(asyncio.run(_with_storage(config, None, run)))
        except (ValueError, OSError, SchemaTooNew) as refused:
            print(str(refused), file=sys.stderr)
            return 2
        return 0

    # Listing an embedded store is not wrong, only empty — it opens a store
    # nobody has written to. Saying so beats printing "(none)" as though it
    # were the server's answer.
    unreachable = unreachable_store(config, unset_command=unset_command)
    if unreachable is not None:
        print(f"Note: {unreachable}\n", file=sys.stderr)
    return _printed(config, args.graph, _list)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
