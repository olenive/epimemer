"""FastMCP server for the Epimemer memory system.

Registers every tool and the `guide` prompt over the Model Context Protocol,
and wraps each tool call: the timeout, the graph guard's turn, the response
envelope and the retrieval record. The tools' bodies are in `tools.py`.
"""

import asyncio
import json
import logging
import os
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence, Sized
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastmcp import Context, FastMCP
from fastmcp.server.elicitation import AcceptedElicitation

from epimemer import client_state
from epimemer.core.seat import Seat, seat_changes
from epimemer.core.types import Agent, EpistemicNode, JudgeRef
from epimemer.logging.structured import ToolInvocationLog, log_tool_call, setup_logging
from epimemer.mcp import guidance, read_budget, staleness, tools
from epimemer.mcp.config import (
    ServerConfig,
    create_embedding_provider,
    create_storage,
    deferral_defaults,
    load_config,
    merge_defaults,
    resolve_backup_destination,
    resolve_log_file,
)
from epimemer.mcp.retrieval_records import (
    RetrievalRecord,
    append_record,
    new_record_log,
    next_record_id,
    records_of,
    structural_only,
)
from epimemer.mcp.types import ResponseMeta, ToolResponse
from epimemer.pipelines.reflection.review import SIMILARITY_NOMINATION_THRESHOLD
from epimemer.storage.protocol import ReflectAttempt
from epimemer.visualization.event_bus import create_event_bus
from epimemer.visualization.events import RetrievalRecorded
from epimemer.visualization.exposure import on_loopback
from epimemer.visualization.hub import ensure_hub_running, hub_sessions, probe_health
from epimemer.visualization.hub_client import start_hub_client
from epimemer.visualization.instrumented_storage import instrument_storage
from epimemer.visualization.protocol import SessionInfo


def _parse_utc(value: str) -> datetime:
    """Parse an ISO-8601 string to a tz-aware UTC datetime.

    Naive inputs are assumed to be UTC; offset-aware inputs are converted. This
    keeps every timestamp uniform UTC, which the storage temporal comparisons
    (lexicographic on ISO strings) rely on for correctness.
    """
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_duration(value: str) -> timedelta:
    """Parse a length of time, as ISO-8601 ("P3D", "PT90M") or as seconds.

    Both spellings because both are natural to write: a recurrence every three
    days is `P3D` to anyone who has met the format and `259200` to anyone who
    has not, and refusing one of them would be a spelling test rather than a
    check on the value.
    """
    from pydantic import TypeAdapter

    text = value.strip()
    try:
        return TypeAdapter(timedelta).validate_python(float(text) if _is_number(text) else text)
    except Exception as exc:
        raise ValueError(
            f"{value!r} is not a length of time. Write it as ISO-8601 ('P3D' for "
            f"three days, 'PT90M' for ninety minutes) or as a number of seconds."
        ) from exc


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def _resolve_windows(
    now: datetime,
    *,
    last_hours: float | None = None,
    last_days: float | None = None,
    windows: list[list[str]] | None = None,
) -> list[tuple[datetime, datetime]]:
    """Resolve the ergonomic query_changes args into concrete UTC windows.

    Precedence: explicit `windows` (a missing/empty end means `now`) >
    `last_hours`/`last_days` trailing window > default last 24h. Every bound is
    normalized to UTC and each window is validated as start < end.
    """
    resolved: list[tuple[datetime, datetime]] = []
    if windows:
        for w in windows:
            start = _parse_utc(w[0])
            end = _parse_utc(w[1]) if len(w) > 1 and w[1] else now
            resolved.append((start, end))
    elif last_hours is not None or last_days is not None:
        delta = timedelta(hours=last_hours or 0, days=last_days or 0)
        resolved.append((now - delta, now))
    else:
        resolved.append((now - timedelta(hours=24), now))

    for start, end in resolved:
        if start >= end:
            raise ValueError(
                f"window start {start.isoformat()} must be before end {end.isoformat()}"
            )
    return resolved


def installed_version() -> str:
    """The version of the Epimemer package this process runs.

    One reading serves both places a person sees it: the `serverInfo` of the
    MCP handshake, which a client lists beside the server's name, and the
    opening of every prompt that asks the user to place a judge, because a
    person answering that question wants to know which server put it. Running
    from a source tree with nothing installed has no metadata to read, and
    "unknown" is a truthful answer to a question that costs nothing to get
    wrong.
    """
    return staleness.read_installed_version() or staleness.UNKNOWN_VERSION


def new_connection_state() -> dict:
    """The judge state and recent reads for one connection.

    The judge entries are `judge`, the binding a write without a token is credited to
    (the most recent claim, stored with its seat, or None); `judge_tokens`,
    every claim on the connection keyed by the token it handed back; and
    `judge_confirmed`, the agent id the user confirmed per graph, consulted
    only where the seat is not fully known (REVIEW_MODE.md §2.6).

    All judges share the connection's completed `reads` and the space
    reserved for replies still in progress.

    It lives on the lifespan because the server speaks stdio only, where one
    process serves one client, so the process's state is the connection's.
    FastMCP session state cannot hold it: on the 2026-07-28 protocol era the mcp
    SDK serves every request on a new connection object, and FastMCP keys its
    state store on that object, so a value written on one call is gone on the
    next. That is how Claude Code 2.1.287 came to have every write refused as
    carrying a token this session never issued, one call after `claim_agent`
    handed it out.

    A transport that serves several clients from one process must bring a
    per-client store and plug it in here before it is added; until then, two
    clients would share one judge and one set of tokens.
    `tests/mcp/test_stdio_only.py` holds both entry points to stdio.
    """
    return {
        "judge": None,
        "judge_tokens": {},
        "judge_confirmed": {},
        "reads": [],
        "reserved_chars": 0,
    }


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[dict]:
    """Initialize providers and yield them as lifespan context.

    Everything between the logger and the yield runs inside one try: a client
    whose server never starts shows the user a failed connection and nothing
    else, so the reason has to reach the log file before the process goes.
    """
    config = load_config()
    log_file = resolve_log_file(config)
    setup_logging(config.log_level, log_file)
    # Named, not `__name__`. A client launches this module as
    # `python -m epimemer.mcp.server`, which makes `__name__` equal to
    # "__main__", and a logger by that name is no descendant of "epimemer": it
    # would miss the handler `setup_logging` just attached and go nowhere.
    logger = logging.getLogger("epimemer.mcp.server")
    for settings_file in (config.user_settings_file, config.settings_file):
        if settings_file:
            logger.info("Settings read from %s", settings_file)

    try:
        storage = create_storage(config)

        # Every backend implements connect (no-op where there's nothing to open).
        await storage.connect()

        # Ids the user admitted before this process started (REVIEW_MODE.md §2.3).
        # Seeded here rather than read at every check so that one channel writes the
        # approved list and everything else reads it, and because on an embedded
        # backend this is the *only* channel that reaches the running server, the
        # `epimemer agents confirm` CLI being a separate store.
        await tools.seed_approved_judges(storage, config.approved_agents)

        embedding_provider = create_embedding_provider(config)

        # Which Epimemer the user is talking to, read once here and carried as a
        # value like everything else in this dict. It opens every prompt that asks
        # the user to place a judge, because a person answering that question wants
        # to know which server put it, and every tool call compares it with the
        # version installed by then.
        version = installed_version()

        # The full guide, read once here for the same reason: a package upgraded
        # underneath this process would otherwise have it serve a guide written
        # for code it is not running.
        guide = guidance.guide()

        # Optional: publish visualization events to the standalone hub. This process
        # never binds the viz port itself, it dials out to the hub (auto-spawning one
        # if none is running), so stale MCP orphans become dead sessions rather than a
        # stray server answering on the port with the wrong graph.
        stop_viz_client = None
        event_bus = None
        viz_session = None
        viz_hub_url = None
        # Written at the tool choke point, read by the hub's `retrievals` RPC. It
        # exists whether or not visualization is on: the record is what the agent
        # was handed, and that is worth keeping even with nobody watching.
        retrievals = new_record_log()
        if config.viz_enabled:
            event_bus = create_event_bus()
            raw_storage = storage  # pre-instrumentation, for viz snapshot reads
            storage = instrument_storage(
                storage, event_bus, default_threshold=config.reflect_threshold
            )

            viz_session = SessionInfo(
                session_id=uuid4().hex,
                pid=os.getpid(),
                backend=raw_storage.backend_name,
                active_graph=raw_storage.current_database,
            )
            viz_hub_url = f"http://{config.viz_host}:{config.viz_port}"
            ingest_url = f"ws://{config.viz_host}:{config.viz_port}/ingest"

            reachable = await ensure_hub_running(
                config.viz_host,
                config.viz_port,
                autospawn=config.viz_autospawn,
                log_file=log_file,
                log_level=config.log_level,
            )
            if not reachable:
                logger.warning(
                    "Visualization hub not reachable at %s and not spawned "
                    "(autospawn=%s). Publishing will retry in the background.",
                    viz_hub_url,
                    config.viz_autospawn,
                )
            stop_viz_client = await start_hub_client(
                event_bus,
                raw_storage,
                viz_session,
                ingest_url,
                default_reflect_threshold=config.reflect_threshold,
                default_warning_policy=config.warning_policy,
                records=lambda: [
                    record.model_dump(mode="json") for record in records_of(retrievals)
                ],
            )
            logger.info(
                "Visualization: publishing to hub at %s (session %s)",
                viz_hub_url,
                viz_session.session_id,
            )

        logger.info(
            "Epimemer %s started: storage backend %s (%s), embedding provider %s.",
            version,
            storage.backend_name,
            storage.location,
            config.embedding_provider,
        )
    except Exception as exc:
        # `setup_logging` above is the one step whose failure goes unlogged, and
        # there is nowhere to log it: the handler it was opening is the thing
        # that did not open. Everything after it lands in the file.
        logger.exception("Epimemer failed to start: %s", exc)
        raise

    try:
        yield {
            "storage": storage,
            "embedding_provider": embedding_provider,
            "config": config,
            "version": version,
            # Reads the installed version from disk, on every tool call: the
            # package can be upgraded underneath a running server.
            "read_installed_version": staleness.read_installed_version,
            "guide": guide,
            "event_bus": event_bus,
            "viz_session": viz_session,
            "viz_hub_url": viz_hub_url,
            "retrievals": retrievals,
            # The judge binding, tokens and confirmations for the one client this
            # stdio process serves; `new_connection_state` says why they live here.
            "connection_state": new_connection_state(),
        }
    finally:
        if stop_viz_client is not None:
            await stop_viz_client()
        await storage.close()


# The instructions string reaches every client on connect, so it carries the
# rules that must hold on every call; the full guide is the `guide` prompt
# below for a person and the `guide` tool for an agent, pulled when the work
# calls for it. The version travels in the same
# handshake, where a client's server listing shows it: left out, FastMCP
# reports its own library version there in Epimemer's name.
mcp = FastMCP(
    "epimemer",
    instructions=guidance.rules(),
    version=installed_version(),
    lifespan=app_lifespan,
)


@mcp.prompt(
    name="guide",
    description="The full guide to using Epimemer well: when to ingest, search, "
    "reflect and review, how to record verdicts, and what each warning means. "
    "Read it before nontrivial memory work; the per-call rules are already in "
    "the server instructions.",
)
def guide_prompt(ctx: Context) -> str:
    return ctx.lifespan_context["guide"]


def _stale_warning(deps: dict) -> dict | None:
    """The `stale_server` entry for a response built now, or None.

    Every response a tool hands back is built by `_build_response` or
    `_error_response`, and both take this entry as a required argument, so a
    response that leaves a tool by another route than `_run_with_timeout`
    still says when the server is stale.
    """
    return staleness.stale_server_entry(deps["version"], deps["read_installed_version"]())


def _build_response(
    result: dict, meta: ResponseMeta, latency_ms: float, warning: dict | None
) -> str:
    """Build a JSON-serialized ToolResponse with timing.

    `warning`, from `_stale_warning`, goes in the result's `warnings`.
    """
    meta.latency_ms = latency_ms
    response = ToolResponse(result=staleness.with_warning(result, warning), meta=meta)
    return response.model_dump_json(by_alias=True)


def _log(
    tool_name: str,
    input_summary: str,
    output_summary: str,
    meta: ResponseMeta,
    response_text: str,
    error: str | None = None,
) -> None:
    """Emit a structured log entry for a tool call."""
    log_tool_call(
        ToolInvocationLog(
            tool_name=tool_name,
            timestamp=datetime.now(UTC),
            input_summary=input_summary,
            output_summary=output_summary,
            latency_ms=meta.latency_ms,
            nodes_touched=meta.nodes_returned,
            response_chars=len(response_text),
            error=error,
        )
    )


def _error_response(result: dict, latency_ms: float, warning: dict | None) -> str:
    """Build a JSON error response, carrying the time the call took.

    The latency is required rather than defaulted: a failure's time is as much
    a fact about the call as a success's, and a default would report 0 for
    every caller that forgot it. `warning`, from `_stale_warning`, is required
    for the same reason and goes in the response's `warnings`.
    """
    meta = ResponseMeta(latency_ms=latency_ms)
    body = staleness.with_warning(result, warning)
    return json.dumps({**body, "_meta": meta.model_dump()})


def _length(value: object) -> str:
    """The length of an argument, for a call's log line, or `?` where it has none.

    The log line is written before the call runs, so it must not be the place
    a malformed argument raises: the call itself refuses it, with a response.
    """
    return str(len(value)) if isinstance(value, Sized) else "?"


def _elapsed_ms(start: float) -> float:
    """Milliseconds since `start`, a `time.monotonic()` reading."""
    return (time.monotonic() - start) * 1000


_tool_logger = logging.getLogger("epimemer.mcp.tools")


async def _record_response(
    deps: dict,
    tool_name: str,
    input_summary: str,
    response_text: str,
    meta: ResponseMeta,
    *,
    graph: str | None = None,
) -> None:
    """Keep what this call handed the agent (`RETRIEVAL_PROVENANCE.md` §3).

    One insertion here covers every tool, including ones not written yet — the
    alternative was six wrappers that drift, and the census of which six was
    wrong twice. What it cannot do by construction is know the *ids*: those are
    declared on `meta` by each tool, and `retrieved is None` means a tool never
    declared, which the record carries as a visible gap rather than an
    indistinguishable empty list (§2.1).

    Failures write nothing: there is no response to record, and the selector
    lists what the agent was handed.
    """
    record = RetrievalRecord(
        record_id=next_record_id(deps["retrievals"]),
        tool=tool_name,
        query=input_summary,
        graph=deps["storage"].current_database if graph is None else graph,
        retrieved=meta.retrieved,
        response_text=response_text,
    )
    append_record(deps["retrievals"], record)

    bus = deps["event_bus"]
    if bus is None:
        return
    # The guard is the **bind**, not the process (§3.2). A hub bound to
    # loopback is reachable only from this machine, so the mirror carries the
    # whole record and survives session death; a hub anyone can reach gets
    # structural metadata only, and the payload stays here. The hub cuts its
    # mirror and the `retrievals` RPC down the same way, by its own bind,
    # because the host named here and the one the hub binds can differ.
    exposed = record if on_loopback(deps["config"].viz_host) else structural_only(record)
    await bus.publish(
        RetrievalRecorded(
            graph=record.graph,
            record=exposed.model_dump(mode="json"),
        )
    )


# The tools that move the active graph, and so take the guard's mover turn
# rather than a user's. `delete_graph` removes a graph without pointing anything
# at it, and every other tool works against wherever the server already is.
# Naming them here rather than at each call site keeps the list readable as a
# list — the invariant is *these and no others*.
#
# `review` is here for a reason worth stating, because it is a **read**: its
# `elsewhere` locator counts the journal in every other graph, and on
# SurrealDB that means borrowing the connection. To move the graph you must
# exclude the calls using it, and you cannot do that while being one — a
# `moving()` taken inside a `using()` raises rather than deadlocking. So the
# mover turn is taken at the boundary, for the whole call, and review reads a
# single instant as a consequence. The cost is that a review excludes other
# tool calls and viz snapshots for its duration; reviews are rare, human-driven
# and read-only, and a review racing a write was reading a moving target anyway.
MOVES_THE_GRAPH = frozenset({"epimemer.use_graph", "epimemer.review"})

# The tools that need no `expected_graph`, because none of them works in a
# graph: `list_graphs` asks which exist, `use_graph` and `delete_graph` take the
# graph as their argument, and `viz_status` and `guide` are server-level. Every
# other tool must name the graph it means, and a tool absent from both this list
# and the parameter is a hole — `tests/mcp/test_graph_gate.py` reads this set
# and asserts the complement.
NAMES_ITS_OWN_GRAPH = frozenset(
    {
        "epimemer.list_graphs",
        "epimemer.use_graph",
        "epimemer.delete_graph",
        "epimemer.viz_status",
        "epimemer.guide",
    }
)


def _graph_turn(deps: dict, tool_name: str, waits_for_user: bool):
    """The guard turn this tool call takes, if any.

    **A call that waits on a person takes none.** `claim_agent` blocks until
    somebody answers an elicitation, and a user's turn held across that would
    stall every snapshot behind a prompt nobody has read yet — turning *the
    dashboard is a few seconds stale* into *the dashboard is down*. The residue
    is stated rather than hidden: a snapshot borrow landing mid-elicitation can
    still redirect that one call's write, which is a graph's `agent` table, and
    the trade is deliberate.
    """
    if waits_for_user:
        return nullcontext()
    guard = deps["storage"].graph_guard
    return guard.moving() if tool_name in MOVES_THE_GRAPH else guard.using()


def _wrong_graph_summary(result: dict, meta: ResponseMeta) -> str:
    """The log line for a call the graph gate refused.

    Its own function because the alternative is asking thirty-seven summarisers
    to each know about a refusal none of them produces — which is how the
    refusal message got swallowed before the gate moved to the boundary.
    """
    return f"refused: expected graph {result['expected_graph']} but on {result['active_graph']}"


async def _run_with_timeout(
    tool_name: str,
    coro: Callable[[], Awaitable[tuple[dict, ResponseMeta]]],
    ctx: Context,
    input_summary: str,
    output_summary_fn: Callable[[dict, ResponseMeta], str],
    waits_for_user: bool = False,
    expected_graph: str | None = None,
    on_timeout: Callable[[], Awaitable[str]] | None = None,
    pending_retrievals: list[EpistemicNode] | None = None,
) -> str:
    """Run a tool coroutine with timeout, logging, and error handling.

    `waits_for_user` drops the timeout, and only a call that puts a question to
    a person through `ctx.elicit` may set it. The budget bounds work the server
    is doing; a human reading a prompt is not that, and killing the request at
    30s would turn *the user was still reading* into *the client cannot elicit*
    — which is the difference between a claim refused and an identity admitted.

    **This is also where a call takes its turn over the active graph.** One tool
    call is one logical operation, and the invariant the guard exists for is that the
    graph does not move underneath one — so the turn has to be taken here, at
    the boundary, rather than inside the storage calls that make up the work.

    **And it is the single home of the wrong-graph gate**. Every content
    tool accepts `expected_graph` and forwards it here; nothing checks it on its
    own account, so the policy has one declaration and the message one wording.
    The comparison happens **inside** the turn, which is what makes its answer
    still true when the work runs — outside it, a `use_graph` landing between
    the check and the call would leave a call that passed the gate running in
    another graph, which is the defect the gate exists to close.

    **Absent is a refusal**, and unconditionally — there is no setting, per graph
    or per server. A per-graph one would be read from whichever graph the call is
    *actually* in, so landing in the wrong graph would switch the guard off in
    exactly the case it exists for; and a gate that turned itself on once a
    second graph appeared would change what a working call does, based on state
    the agent never touched. `NAMES_ITS_OWN_GRAPH` is the only exemption and it
    is about *shape*, not policy.

    **And every response it builds says when the server is stale**: running
    another Epimemer than the one installed now, because the package was
    upgraded underneath it. Failures and refusals included, since a failure is
    often how a stale server first shows.
    """
    deps = ctx.lifespan_context
    timeout = None if waits_for_user else deps["config"].tool_timeout_seconds
    start = time.monotonic()
    _mark_client_records_used(deps["config"])
    stale = _stale_warning(deps)
    summary = None
    deadline = None
    limits = read_budget.ReadLimits(
        chars=deps["config"].read_budget_chars,
        window_seconds=deps["config"].read_budget_window_seconds,
    )
    state = deps["connection_state"]
    charge = False
    reservation = 0

    def render(result: dict, build: Callable[[dict], str]) -> str | None:
        nonlocal reservation
        if not charge:
            return build(result)
        # Another read may have finished during the call. Take the latest
        # count and update it without yielding, before publishing the reply.
        text, state["reads"] = read_budget.read_response(
            tool_name,
            state["reads"],
            result,
            build,
            limits,
            now=time.monotonic(),
            reserved=state["reserved_chars"],
        )
        if text is not None:
            # Keep the space until delivery even if a stamp takes longer
            # than the entire window. No lock is held across an await.
            _, reservation = state["reads"].pop()
            state["reserved_chars"] += reservation
        return text

    def settle(*, sent: bool) -> None:
        nonlocal reservation
        if reservation:
            state["reserved_chars"] -= reservation
            if sent:
                state["reads"].append((time.monotonic(), reservation))
            reservation = 0

    async def withhold(latency: float, graph_name: str) -> str:
        # Record only what the agent receives, including an empty set of node IDs.
        refusal = read_budget.oversized_reply(
            tool_name,
            state["reads"],
            limits,
            now=time.monotonic(),
            reserved=state["reserved_chars"],
        )
        empty = ResponseMeta(retrieved=[])
        text = _build_response(refusal, empty, latency, stale)
        await _record_response(deps, tool_name, input_summary, text, empty, graph=graph_name)
        _log(tool_name, input_summary, "read budget exceeded", empty, text)
        return text

    try:
        async with _graph_turn(deps, tool_name, waits_for_user):
            graph_name = deps["storage"].current_database
            mismatch = (
                None
                if tool_name in NAMES_ITS_OWN_GRAPH
                else tools.wrong_graph(deps["storage"], expected_graph)
            )
            if mismatch is not None:
                result, meta = mismatch
                # **The tool's own summariser cannot describe this**, and that
                # is not a nicety. It was written against the tool's success
                # shape, so it reads keys a refusal does not carry, raises
                # `KeyError` inside `_log`, and the agent receives
                # `{"error": "'segments'"}` instead of the sentence telling it
                # to call `use_graph`. The gate's whole value is a message the
                # agent can act on, so a refusal produced *outside* the tool
                # brings its own summary in.
                summary = _wrong_graph_summary(result, meta)
            elif refusal := read_budget.read_refusal(
                tool_name,
                state["reads"],
                limits,
                now=time.monotonic(),
                reserved=state["reserved_chars"],
                render_empty=lambda body: _build_response(body, ResponseMeta(), 0.0, stale),
            ):
                result, meta = refusal, ResponseMeta(retrieved=[])
                summary = "read budget exhausted"

            if summary is not None:
                latency = _elapsed_ms(start)
                response_text = _build_response(result, meta, latency, stale)
            else:
                charge = tool_name in read_budget.METERED_TOOLS
                async with asyncio.timeout(timeout) as deadline:
                    result, meta = await coro()
                    latency = _elapsed_ms(start)
                    summary = output_summary_fn(result, meta)
                    response_text = render(
                        result, lambda body: _build_response(body, meta, latency, stale)
                    )
                    if response_text is not None and pending_retrievals:
                        for node in pending_retrievals:
                            await deps["storage"].store_node(node)
                        # The reply size is fixed before stamping. Include the
                        # time spent on those writes in the log.
                        meta.latency_ms = _elapsed_ms(start)
            graph_name = deps["storage"].current_database
        if response_text is None:
            return await withhold(latency, graph_name)
        await _record_response(
            deps, tool_name, input_summary, response_text, meta, graph=graph_name
        )
        _log(tool_name, input_summary, summary, meta, response_text)
        settle(sent=True)
        return response_text
    except Exception as e:
        settle(sent=False)
        latency = _elapsed_ms(start)
        # A provider or the store may raise TimeoutError before our own limit.
        if isinstance(e, TimeoutError) and deadline is not None and deadline.expired():
            summary = "TIMEOUT"
            error_msg = (
                f"{tool_name} timed out after {timeout}s. The user can raise the limit with "
                "`EPIMEMER_TOOL_TIMEOUT_SECONDS` or `tool_timeout_seconds` in their settings file. "
                "Tell the user."
            )
            if on_timeout is not None:
                error_msg += " " + await on_timeout()
                latency = _elapsed_ms(start)
            _tool_logger.error(error_msg)
        else:
            summary = "ERROR"
            error_msg = str(e)
            _tool_logger.exception(f"{tool_name} failed: {e}")
        meta = ResponseMeta(latency_ms=latency)
        response_text = render(
            {"error": error_msg}, lambda body: _error_response(body, latency, stale)
        )
        if response_text is None:
            # Keep the error shape and error log without writing a retrieval
            # record or returning an unbounded error body past the read limit.
            refusal = read_budget.oversized_reply(
                tool_name,
                state["reads"],
                limits,
                now=time.monotonic(),
                reserved=state["reserved_chars"],
            )
            short_error = (
                f"{tool_name} timed out after {timeout}s and the full error exceeded "
                "the graph read limit."
                if summary == "TIMEOUT"
                else f"{tool_name} failed and the error message exceeded the graph read limit."
            )
            response_text = _error_response({"error": short_error, **refusal}, latency, stale)
            _log(tool_name, input_summary, summary, meta, response_text, error=error_msg)
            return response_text
        _log(tool_name, input_summary, summary, meta, response_text, error=error_msg)
        settle(sent=True)
        return response_text
    finally:
        # A cancelled request never reaches either return above.
        settle(sent=False)


# --- Tools ---


@mcp.tool(name="segment")
async def memory_segment(
    content: str,
    ctx: Context,
    source: str | None = None,
    source_type: str | None = None,
    published_by: str | None = None,
    published_at: dict | None = None,
    metadata: dict | None = None,
    segmentation_strategy: str | None = None,
    cuts: list[str] | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Segment text and store the document. Returns segment IDs for you to decompose.

    This is step 1 of the two-step ingest flow. Each segment includes an ID and
    char_count. Use your copy of the original text to extract topics, facts,
    and inferences for each segment, then call store_decomposition.

    The result's `doubts` lists reasons the server thinks its own cut is poor,
    each a `{kind, detail}`, such as a long document left as one passage or a
    cut in the middle of a sentence; it is empty when the cut looks sound. A
    doubt refuses nothing and the passages are stored. When a doubt is right,
    or a passage spans two subjects or splits a sentence from what qualifies
    it, call `resegment` with your own cuts before you decompose; otherwise
    decompose as usual.

    Topics: distinct themes discussed (1-5 sentence descriptions).
    Facts: atomic, verifiable, grounded statements.
    Inferences: higher-level interpretive derivations (explicitly provisional).

    Args:
        content: The text to segment and store.
        source: Name of the originating document, e.g. "ISSUES.md", "stripe-api",
            "chat#4012". Every node decomposed from it gets a `sourced_from` edge
            to this document.
        source_type: Free label for the kind of source (suggested: document,
            api, chat).
        published_by: Optional publishing/authoring entity (e.g. "BBC"). Resolved-
            or-created as an entity Topic and linked to the document.
        published_at: When the document was published, as an imprecise instant:
            {"instant_kind": "precise", "at": "1970-06-01"} for a date, or
            {"instant_kind": "named", "label": "spring 1970"} for a phrase the
            text gives without a date. Omit it when the document carries no
            publication date — it is deliberately **not** defaulted to now, since
            an undated document must not end up claiming its facts were witnessed
            on the day you happened to ingest it. Supply only what the document
            says, never a date you know from elsewhere.
        metadata: Optional metadata to attach to the document.
        segmentation_strategy: "paragraph" or "semantic". Uses server default if omitted.
            Refused together with `cuts`.
        cuts: Your own cut, for a document you already know the rules will cut
            badly: a transcript, a contract, a long note with no blank lines.
            One anchor per passage, in order: the text the passage begins with,
            copied exactly from the document, at least three words or twelve
            characters. Each is found at its first occurrence after the end of
            the one before, so lengthen an anchor to reach a later occurrence.
            The first must begin the document, since text before it would
            belong to no passage, and one anchor alone makes the document one
            passage. A malformed list is refused whole, every problem named,
            and nothing is written. Omit it to let the server cut, which is
            right for ordinary prose.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.segment"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.segment",
        lambda: tools.segment_text(
            content=content,
            storage=deps["storage"],
            embedding_provider=deps["embedding_provider"],
            config=deps["config"],
            source=source,
            source_type=source_type,
            published_by=published_by,
            published_at=published_at,
            metadata=metadata,
            segmentation_strategy=segmentation_strategy,
            cuts=cuts,
            event_bus=deps.get("event_bus"),
            judge=judge,
        ),
        ctx,
        f"content_length={len(content)}" + (f" cuts={len(cuts)}" if cuts is not None else ""),
        lambda r, m: f"graph={r['active_graph']} segments={len(r['segments'])}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="resegment")
async def memory_resegment(
    document_id: str,
    cuts: list[str],
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Replace a document's passages with your own cut, before you decompose it.

    Call it after `segment` and before `store_decomposition`, when the server's
    cut is wrong: a `doubts` entry you agree with, a passage that spans two
    subjects, or a sentence cut off from what qualifies it. When the cut is
    right, leave it. The old passages are deleted and the new ones take their
    place; the document records the cut it replaced, and the result lists the
    new passage ids to decompose against.

    Possible only while no claim cites any of the document's passages. Once
    `store_decomposition` has run they are provenance, and the call is refused
    with `resegmented: false` and the count in `citing_nodes`, having changed
    nothing. To cut a decomposed document differently, ingest it again as a
    new document with `segment(cuts=...)`.

    Args:
        document_id: The document ID `segment` returned.
        cuts: One anchor per passage, in order: the text the passage begins
            with, copied exactly from the document, at least three words or
            twelve characters. Each is found at its first occurrence after the
            end of the one before, so lengthen an anchor to reach a later
            occurrence. The first must begin the document, since text before it
            would belong to no passage, and one anchor alone makes the document
            one passage. A malformed list is refused whole, every problem
            named, and nothing is written.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.resegment"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.resegment",
        lambda: tools.resegment(
            document_id=document_id,
            cuts=cuts,
            storage=deps["storage"],
            judge=judge,
        ),
        ctx,
        f"doc={document_id} cuts={len(cuts)}",
        lambda r, m: (
            f"graph={r['active_graph']} segments={len(r['segments'])} replaced={r['replaced']}"
            if r["resegmented"]
            else f"refused: {r['citing_nodes']} citing nodes"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="store_decomposition")
async def memory_store_decomposition(
    document_id: str,
    segments: list[dict],
    metacontext_id: str,
    ctx: Context,
    tags: list[str] | None = None,
    tag_descriptions: dict[str, str] | None = None,
    timeline_id: str | None = None,
    propose_timepoints: bool = True,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Store your decomposition of segments into topics, facts, and inferences.

    This is step 2 of the two-step ingest flow. Call this after segment
    with your extracted nodes.

    The response includes stores_since_reflect and reflect_threshold. When
    reflect_suggested is true, suggest running reflect to the user. The count
    belongs to the active graph, so it accumulates across reconnects and follows
    a use_graph switch.

    It also includes **historical_twins**: facts you just stored that are
    word-for-word a claim the graph previously retired as `historical`. That is
    a recurrence — the same claim true again — and the fix is `restore` with the
    named `historical_id`, not two nodes saying the same thing. It only catches
    verbatim matches; run check_conflicts for the ones phrased differently,
    which is most of them.

    Args:
        document_id: The document ID returned by segment.
        segments: List of decomposed segments. Each entry:
            segment_id: str — from segment result
            topics/facts/inferences: each item is either a content string, or
              an object {"content": str, "tags": ["billing", ...],
              "importance": 0.8, "confidence": 0.9, "confidence_basis": "...",
              "claim_kind": "state", "description": "..."} to attach per-node
              tags, either value prior, (on facts) the condition-or-occurrence
              judgment, and (on topics) prose saying what the topic covers.
            importance: 0.0–1.0, default 0.5. Set it only when you already know
              a node is unusually consequential or unusually disposable —
              importance is properly judged at reflect time, and
              `judge_importance` is how it changes later.
            confidence: 0.0–1.0 — how well the record would back this claim up
              if it were challenged. A property of the evidence, not of how far
              you agree with the conclusion, and not of how much it matters.
              **Omit it** unless one of these fits; omitting means "stated
              plainly, no specific reason to doubt or specially trust it", and
              is recorded as unrated rather than as a middling score.
                0.3 — the source hedges ("reportedly", "one account says"), is
                     partisan on this point, or the claim is your reading of
                     the text rather than something it states
                0.7 — stated as established, by a source in a position to know
                0.9 — a primary or authoritative source *for this claim*: the
                     person about their own preference, the spec about its own
                     behaviour, the original announcement
              Rate per node, never per document — one message can carry a 0.9
              preference and a 0.3 guess from the same person. Inside a
              metacontext the metacontext is the record, so a fictional fact can
              honestly be 0.9. Never lower it for contradiction or for age:
              record_contradiction and created_at carry those already, and
              unlike a frozen prior they stay current.
            confidence_basis: one line saying why. Asked for whenever you
              supply a confidence other than the 0.5 default — a high prior
              nobody can review later is worth little — but never required.
            description: **topics only**, and supplying it on a fact or an
              inference is an error. A sentence or two saying what the topic
              covers, kept beside `content` rather than folded into it, because
              `content` is the name tags and `find_nodes` resolve by. Worth
              writing wherever the name alone would not tell a reader what the
              topic is about. A claim carries no description: its wording is the
              claim.
            claim_kind: "state" or "event" — **facts only**, and supplying it on
              a topic or inference is an error. Ask what kind of thing is being
              claimed, not how strongly:
                "state" — a condition that holds over a period, and can hold
                     again later. "Labour is in government", "the city is called
                     Leningrad", "the service runs on port 8080"
                "event" — something that happened on an occasion. "Labour won
                     the election", "the city was renamed", "the deploy failed
                     at 14:02"
              This is the judgment fact deduplication is gated on, and it is the
              one nothing downstream can make: two documents years apart yield
              near-identical sentences, and merging them is right for a state
              (one condition, two periods) and fabricates history for an event
              (two elections become one twenty-seven-year victory). You have the
              document in front of you — the tense, the sentences either side,
              whether "the election" is a particular one — and a later merge
              sees two stripped sentences with none of it.
              **Omit it when you genuinely cannot tell.** Omitted means unjudged,
              and the fact does not merge until `rejudge` supplies a kind,
              which costs a tidier graph; guessing costs corroboration that
              was never earned.
            validity: when *this document* says the claim was true. A list,
              because one source can assert several separate periods ("Labour
              governed 1997–2010, and again from 2024"). It is recorded against
              this document, so two sources may disagree without either being
              overwritten. **Omit it entirely unless the text tells you** — that
              is the common case and costs nothing.
              Each entry: {"start": <instant>, "end": <instant>, "basis":
              "stated" | "inferred", "witnessed_at": <instant>, "timeline_id":
              "..."}. An <instant> is one of:
                {"instant_kind": "precise", "at": "1924-01-31"} — a date given
                {"instant_kind": "named", "label": "during the Renaissance"} —
                     a period the text names but does not date. Store the words;
                     do not convert them to a date yourself
                {"instant_kind": "unknown"} — there is a boundary and the text
                     does not give it. The default for a missing endpoint
                {"instant_kind": "unbounded"} — there is no boundary at all
                     ("water is H₂O"). Never use it for "not stated"
              `unknown` and `unbounded` are the distinction the whole field
              exists for: *"the city is named Leningrad"* has an unknown start,
              and guessing either way invents information.
              basis: "stated" if the dates are in the text; "inferred" if you
              read them off tense or context ("the city *is* called Leningrad"
              in a 1970 document leaves the end open). Both are honest; **a date
              you know from world knowledge and the document does not give is
              neither, and must not be supplied at all** — an invented interval
              is indistinguishable from a documented one once stored.
              witnessed_at: a moment the document asserts the claim held at
              ("as of March 1990…"). Worth giving when the period itself is
              unknown: it is the only thing that lets two undated facts be shown
              to have held at the same time.
              timeline_id: omit for real-world dates. Give it for in-universe
              time (a novel's chronology), so fictional and real dates are never
              compared as though they shared a clock.
        metacontext_id: **Required** — the metacontext every claim in this document
            is asserted in, applied to every node in it. Pass `the-real` for
            real-world claims: that is the conventional id and the ordinary
            answer, and it is what you want whenever the claims would hold in
            every other metacontext here. Like any metacontext, it has to exist in this
            graph first — `create_metacontext` takes a chosen id. Pass a
            metacontext id for fiction, a named source, or a perspective.
            It is required because a claim has to say which world it is about.
            A node with no metacontext is one nobody spoke for: nothing compares it,
            nothing merges it, and no scoped search returns it. A stated metacontext
            carries your judge and is named on the ingest journal row, so a
            wrong one is findable with `review` and fixable with `reassign_metacontext`.
            Nothing here prevents a wrong metacontext; it makes one recoverable.
            **One metacontext per call, so split a mixed document into two.** A
            discussion of a novel that also states a fact about its real author
            is two calls: the in-world claims in the novel's metacontext, the
            author's biography in `the-real`.
            A stated id must already exist **in this graph**: ids are per
            graph, so one carried over from another names nothing here, and a
            node standing in an id that resolves nowhere shares a metacontext
            with no other node, so it is never compared, never merged, and
            missing from every metacontext-scoped search including the
            metacontext you meant. A wrong id is refused, and the refusal lists
            the metacontexts that do exist.
        tags: Optional document-level tag names applied to every node. Each tag
            becomes (or reuses) a Topic linked by a tagged_with_topic edge. Every node
            also gets a sourced_from edge to the document. Where no topic
            node created from a tag answers, a tag also reuses a topic that
            was not created from one: a stored topic with exactly the tag's
            content, or, where neither name has a space in it, a topic of
            the same name up to case and separators, stored or among this
            call's `topics`. The response then warns with
            `tag_joined_topic`, giving that topic's description, so check it
            is what the tag means. A topic already merged with a tag of the
            same name raises no warning: that merge made the check.
        tag_descriptions: {tag name: one line saying what the tag covers}.
            **Required for every tag in this call that does not exist yet, both
            document-level and per-node; the call is refused without them and
            nothing is written.** The refusal names the tags that need a line,
            so add them and resend. Write what somebody reading the tag a month
            from now would need: "the 11 September 2026 development session" for
            `dev-session-2026-09-11`, "how a claim's period is recorded, per
            source" for `validity`. Without one a tag is embedded on its own
            characters, so two dated sessions score 0.99 against each other and
            every reflect asks you to merge two different days of work.
            One dict for the whole call, covering both places a tag can appear.
            Names match up to case and separators, the way tags themselves
            resolve. An entry for a tag this graph already describes is **not**
            written and comes back in `warnings`: changing a live description is
            enrichment, through apply_reflection. An entry for an existing tag
            that has no description yet **is** written, so a graph fills in as
            it is used. The same holds for a topic a tag reuses: its own
            description stands, and one without a description takes yours. A
            call that creates no tags needs no dict.
        timeline_id: Optional timeline to propose timepoints onto — use it when
            the document belongs to a timeline you have already created (a
            novel's chronology, a project history). It must exist. Omitted,
            proposals go to the shared "Extracted" timeline.
        propose_timepoints: Dates stated in node content ("on 12 March 1997",
            "the 1990s") become timepoints linked by TIMELINK, so content-time
            mode has something to show. Vague expressions stay undated rather
            than being guessed at. Set false to skip.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.store_decomposition"
    )
    if refused is not None:
        return refused

    async def _do() -> tuple[dict, ResponseMeta]:
        attempt = await tools.reflect_attempt_for_warning(deps["storage"])
        result, meta = await tools.store_decomposition(
            document_id=document_id,
            segments=segments,
            storage=deps["storage"],
            embedding_provider=deps["embedding_provider"],
            metacontext_id=metacontext_id,
            tags=tags,
            tag_descriptions=tag_descriptions,
            timeline_id=timeline_id,
            propose_timepoints=propose_timepoints,
            event_bus=deps.get("event_bus"),
            judge=judge,
            warning_policy=deps["config"].warning_policy,
        )
        count = await deps["storage"].bump_reflect_counter()
        threshold = await tools.effective_reflect_threshold(
            deps["storage"], deps["config"].reflect_threshold
        )
        result["stores_since_reflect"] = count
        result["reflect_threshold"] = threshold
        if count >= threshold:
            result["reflect_suggested"] = True
        # The backup counter moves with the reflect counter, store for store.
        # Two counters rather than one because the two are zeroed by different
        # acts: reflecting clears one, a successful backup clears the other.
        await deps["storage"].bump_backup_counter()
        result.update(await tools.backup_pressure(deps["storage"], deps["config"].backup_threshold))
        return tools.with_reflect_warning(attempt, result), meta

    return await _run_with_timeout(
        "epimemer.store_decomposition",
        _do,
        ctx,
        f"doc={document_id} segments={len(segments)}",
        lambda r, m: (
            f"graph={r['active_graph']} nodes={m.nodes_returned} "
            f"edges={r['edges_created']} timepoints={r['timepoints_proposed']} "
            f"reflect={r['stores_since_reflect']}/{r['reflect_threshold']}"
            + (f" tags_created={r['tags_created']}" if r["tags_created"] else "")
            + (f" described={r['tags_described']}" if r["tags_described"] else "")
            + (f" warnings={len(r['warnings'])}" if r.get("warnings") else "")
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="search")
async def memory_search(
    query: str,
    ctx: Context,
    k: int = 10,
    node_types: list[str] | None = None,
    graph_hops: int = 1,
    metacontexts: list[str] | None = None,
    terms: list[str] | None = None,
    include_historical: bool = True,
    include_corrected: bool = False,
    valid_as_of: str | None = None,
    timeline_id: str | None = None,
    include_corroboration: bool = False,
    expected_graph: str | None = None,
) -> str:
    """Search the epistemic memory graph.

    Hybrid retrieval: embedding similarity and keyword matching run
    independently and are fused by rank, then graph expansion pulls in what the
    winners connect to. Results always include metacontext labels and computed
    review labels (superseded_candidate / evidence_stale / evidence_merged /
    contested) so you can see when a node may be outdated, have stale evidence,
    rest on a premise that absorbed another claim, or be contested before relying
    on it.

    **Pass identifiers, names and exact phrases you care about as `terms`.** A
    ticket id, an error code, a person's name, a filename. Embeddings shred
    those — `JIRA-4417` becomes word pieces pooled with the rest of the
    sentence, so every other ticket id scores about as well — and keyword
    matching supplies the term rarity similarity has no notion of. A declared
    term's best hit is kept even if rank fusion would otherwise have cut it.

    Each returned node carries `provenance`: `lexical` (a term matched its
    content), `segment` (a term matched the passage it came from), `vector`
    (similarity), or `expanded` (reached by an edge from one of those). The
    response also carries `segments` — the passages that matched, which answer
    *where did I read that?* rather than *what do I believe?*

    **Read each result's `status` before leaning on it.** `active` is a current
    claim. `historical` is one the world moved past — still right of its period,
    which is why it is returned, and wrong to quote as current. `corrected` is
    one concluded false, and only appears if you asked for it.

    A claim's retired versions do not each take a slot. When a retired node and
    the claim that replaced it both match, the replacement is the result and the
    retired one comes back as `earlier_versions` on it — id, a content preview
    and its status — so one answer arrives with its history attached instead of
    four near-identical rows.

    **`validity` says when a claim was true, per source.** Each entry is one
    source and the periods it asserts; two sources may disagree and neither is
    overwritten. Most nodes have none, and its absence means nobody dated the
    claim — not that the claim is undated in the world.

    **`valid_as_of` asks what was true then, and answers with groups.** Every
    result gets `valid_at`: `valid` (some source asserts it held then) or
    `unknown` (nobody says), with the same split repeated as id lists at the top
    level. Nothing is excluded, and that is deliberate — an interval says what a
    source asserts and asserts nothing about the outside, so a moment nobody
    dated is unknown rather than false. A filter would turn a missing date into a
    confident "no", which is the one answer this memory must not invent.

    **`include_corroboration` asks how many independent sources back a claim.**
    Off by default because it is expensive, not because it is unimportant. Turn
    it on when independence is the question — *is this one report repeated, or
    several outlets agreeing?* — and expect the search to take noticeably
    longer.

    Read the number for what it counts: **distinct publishers**, not strength of
    evidence. Three hedged reports from three outlets score 3, exactly as three
    confident ones would, so it does not interact with `confidence` and neither
    substitutes for the other. Documents naming no publisher stand as their own
    source, and `unattributed_documents` says how many did — a graph ingested
    without attribution scores lower for that reason alone. Every source names
    the nodes and documents behind it, so an implausible number can be checked
    rather than taken on trust.

    **`adjacent_periods` is not a rejection list — read it.** A claim whose
    stated periods provably fall clear of this one's is about a *different*
    stretch of time, so it is not a second witness and does not count; it comes
    back here instead, with its publisher and its own periods. Both claims are
    true and both remain in the graph. Where your search returned one of the
    pair and not the other, this is the only place the other appears — so treat
    an entry as *"the graph also knows what was true next door"*, and follow it
    if the period matters to the question you were asked.

    **`agreeing_inferences` lists inferences judged to draw the same
    conclusion as this one.** They are not counted, since two conclusions
    agreeing is not a second witness to either. Report them as agreement.

    For provenance/topic listings (which nodes came from X / are about Y), use
    find_nodes, not search.

    Args:
        query: Natural language search query.
        k: Maximum number of results per retrieval arm.
        node_types: Filter to specific types: "topic", "fact", "inference".
        graph_hops: Number of graph traversal hops from the fused results.
        metacontexts: Optional — the metacontexts to search, as a list. Results are
            nodes standing in **any** of them, and no metacontext inherits another: a
            question about a novel's world read against real history names both
            (`["world-of-anarres", "the-real"]`), and one about only what the
            novel says names one. Omit the list to search every metacontext, which is
            a coherent question rather than an unstated assumption — the reason
            this is optional where the metacontext on ingest is not. Every id must
            exist in this graph; one that does not resolve is refused rather
            than quietly narrowing the search to the metacontexts that do.
            Scoping applies to the whole response, not the node list alone:
            `edges` keeps only edges between nodes you were shown, and
            `segments` keeps only passages with something extracted from them
            standing in a metacontext you named. So a scoped search drops a
            passage nothing was extracted from, where an unscoped one returns
            every passage that matched. A named metacontext that builds on
            another appears in `metacontext_bases`, with the base and where the
            two diverge; name the base too when you want the history they share.
        terms: Exact strings that matter — identifiers, names, phrases. Matched
            whole and ORed; each matches only documents containing all of its
            words. Omit and the keyword arm falls back to the query's own words,
            which still finds rare ones but guarantees nothing.
        include_historical: Claims the world moved past. On by default —
            knowledge that is not current is still knowledge. Turn it off when
            you want only what holds now.
        include_corrected: Claims concluded wrong. Off by default. Turn it on
            for "what did we believe about X that turned out wrong?", and expect
            to see things the graph has already ruled against.
        valid_as_of: ISO datetime to judge validity at — *when the claim was
            true*, not when the graph learned it. For "is this current" inside a
            fictional or otherwise separate timeline, pass that timeline's own
            reference time: its present is a fact about that world, not the wall
            clock.
        timeline_id: The clock `valid_as_of` is read against. Omit for the
            wall-clock timeline, which is what real-world facts use. Periods
            recorded on another clock are not comparable and count as unknown.
        include_corroboration: How many independent sources back each result.
            Off by default on cost — it is several times the price of every
            other annotation and rises with how much the graph has been
            reflected over. Turn it on when you need to weigh independence.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    pending_retrievals: list[EpistemicNode] = []
    return await _run_with_timeout(
        "epimemer.search",
        lambda: tools.search(
            query=query,
            storage=deps["storage"],
            embedding_provider=deps["embedding_provider"],
            k=k,
            node_types=node_types,
            graph_hops=graph_hops,
            metacontexts=metacontexts,
            terms=terms,
            include_historical=include_historical,
            include_corrected=include_corrected,
            valid_as_of=_parse_utc(valid_as_of) if valid_as_of else None,
            timeline_id=timeline_id,
            include_corroboration=include_corroboration,
            record_retrieval=deps["config"].record_retrieval,
            pending_retrievals=pending_retrievals,
            event_bus=deps.get("event_bus"),
        ),
        ctx,
        f"query={query[:50]}",
        lambda r, m: f"nodes={m.nodes_returned}",
        expected_graph=expected_graph,
        pending_retrievals=pending_retrievals,
    )


@mcp.tool(name="link")
async def memory_link(
    src_id: str,
    dst_id: str,
    ctx: Context,
    edge_type: str | None = None,
    relation: str | None = None,
    kind: str = "relationship",
    weight: float = 1.0,
    metadata: dict | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Create an edge between two existing nodes.

    Give either a known engine `edge_type` or a free `relation` label (open
    vocabulary — anything you need, e.g. "refuted_in", "funded_by").

    Each engine edge type joins particular kinds of node and says one thing
    about them: `supports` is a fact backing an inference, `subtopic_of` is one
    topic under another. **Any other pairing is refused**, and the refusal names
    the pairs that type does join plus any type that does join the two nodes you
    named. Where the relationship is one the engine does not define, `relation`
    is what to reach for. `based_on` joins two metacontexts and is written by
    `set_metacontext_base` or `create_metacontext`, so `link` refuses it.

    Args:
        src_id: Source node ID.
        dst_id: Destination node ID.
        edge_type: A known engine edge type (e.g. "supports", "subtopic_of").
        relation: A free user-defined relationship label (creates a RELATED edge).
        kind: For a user relation — "relationship" (followed in retrieval) or
            "attribution" (where it came from / who said it; not followed). A
            label already in use reuses its kind (classified once per label).
        weight: Edge weight (default 1.0).
        metadata: Optional metadata for the edge.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.link"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.link",
        lambda: tools.link(
            src_id=src_id,
            dst_id=dst_id,
            storage=deps["storage"],
            edge_type=edge_type,
            relation=relation,
            kind=kind,
            weight=weight,
            metadata=metadata,
            judge=judge,
        ),
        ctx,
        f"{src_id}->{dst_id}:{relation or edge_type}",
        lambda r, m: f"edge={r['edge_id']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="update")
async def memory_update(
    node_id: str,
    new_content: str,
    because: str,
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Update a node by creating a new version (immutable history).

    The old node is retired and a new node is created, joined by a lineage edge
    that names which of the two retirements happened: `superseded_by` for a
    correction, `temporally_followed_by` for a world-change. The second states
    temporal order rather than replacement, so a claim that becomes true again
    later does not contradict it.

    Note on world-changes: the replacement's sources are its own, and this tool
    writes content *you* authored, so a world-change resolved here can leave the
    new node with no source at all. Prefer ingesting the document that reports
    the change and resolving with `supersede_by` against the fact it produced.
    Reach for `update` with "the_world_changed" when you can genuinely attribute
    the new content; if you cannot say where it came from, that is worth
    noticing rather than working around.

    Args:
        node_id: ID of the node to update.
        new_content: The updated content.
        because: Why the old version is being retired — one of:
            "it_was_wrong" — the old content was mistaken, and should not have
                been believed. The node is kept as an audit trail.
            "the_world_changed" — the old content was correct and **remains
                correct of its period**; it is simply no longer current. A city
                renamed, a government replaced, a price that has since moved.
            There is no default, because the two are opposite claims about the
            old node and picking one silently mislabels the other. A graph that
            files world-changes as errors forgets its own history.

            **If you cannot tell which happened, do not pick one.** Two undated
            claims and no knowledge of which came first is not enough to judge,
            and a guessed `because` reads afterwards as a judgment someone made.
            Record a `record_contradiction` instead and leave the pair contested
            for whoever can resolve it.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.update"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.update",
        lambda: tools.update(
            node_id=node_id,
            new_content=new_content,
            because=because,
            storage=deps["storage"],
            embedding_provider=deps["embedding_provider"],
            judge=judge,
        ),
        ctx,
        f"node={node_id}",
        lambda r, m: f"new={r['new_node_id']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="rename_topic")
async def memory_rename_topic(
    topic: str,
    name: str,
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Give a topic node a new name, keeping everything else about it.

    A topic's name is a label rather than a claim, so use this rather than
    `update` when only the name is wrong or out of date: a tag spelled badly,
    a project that was renamed, a heading that reads better another way. The
    topic keeps its id, its status, its description and description history,
    its sources and every edge, so the facts and inferences under it stay
    under it. The old name is kept on the node in `metadata.previous_names`
    with your judge and the time, and the topic is re-embedded so search
    finds it by the new name.

    After the rename the old name no longer finds the topic: `find_nodes` and
    every other lookup by name answer to the new name only, and a document
    tagged with the old name afterwards creates a new topic node.

    Use `update` instead when the topic node states something that was wrong
    or has stopped being true, since that is a new version of a claim.

    Refused, with nothing written: an empty name, the name the topic already
    has, a node that is not a topic, a topic that is no longer active, and a
    name another active topic already has, ignoring case and separators. In
    the last case the response names that topic; if the two are one topic,
    merge them through `reflect` and `apply_reflection` rather than renaming
    one onto the other.

    Args:
        topic: The topic's id, or its current name.
        name: The new name.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.rename_topic"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.rename_topic",
        lambda: tools.rename_topic(
            topic,
            deps["storage"],
            deps["embedding_provider"],
            name=name,
            judge=judge,
        ),
        ctx,
        f"topic={topic}",
        lambda r, m: f"status={r['status']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="supersede_by")
async def memory_supersede_by(
    old_id: str,
    existing_id: str,
    because: str,
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Supersede a node by an already-existing node (resolve outdated/contradiction).

    Marks old_id retired and joins it to existing_id with the lineage edge that
    matches `because` — `superseded_by` for a correction,
    `temporally_followed_by` for a world-change. Flags inferences that depended
    on old_id as evidence_stale, and clears any supersession candidacy on it.
    The existing node is unchanged. Use when the current truth is already in the
    graph; use `update` when you have new content.

    On "the_world_changed", the retired node keeps its own sources, tags and
    relationships: it is still true of its period, and what its sources said
    about it stays said about it. `existing_id` is untouched, since its
    provenance is its own.

    Args:
        old_id: The node being retired.
        existing_id: The existing node that supersedes it.
        because: Why old_id is being retired — "it_was_wrong" (it was mistaken)
            or "the_world_changed" (it was correct and remains correct of its
            period, just not current). No default, and no guessing: if you
            cannot tell the two apart, `record_contradiction` and leave the pair
            contested rather than inventing a reason. See `update`.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.supersede_by"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.supersede_by",
        lambda: tools.supersede_by(
            old_id=old_id,
            existing_id=existing_id,
            because=because,
            storage=deps["storage"],
            judge=judge,
        ),
        ctx,
        f"old={old_id} by={existing_id}",
        lambda r, m: f"superseded={r['superseded_id']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="judge_importance")
async def memory_judge_importance(
    node_id: str,
    direction: str,
    reason: str,
    ctx: Context,
    related_id: str | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Record that a node matters more — or less — than its importance says.

    Judge **up** when you learn something raising an existing node's standing:
    new evidence supporting it, a decision that turned out to hinge on it, a
    fact that keeps proving load-bearing.

    Judge **down** when a node's importance has expired rather than its truth —
    an error record that mattered until the bug was fixed, a decision that has
    since been superseded by circumstances. Importance is what protects a node
    from the archival sweep, so a stale high judgment keeps junk alive
    indefinitely; judging it down is how you hand it back to review without
    asserting it should be archived outright.

    Retrieval already records that a node was used, so there is no need to
    judge a node up merely because you read it.

    Each call moves importance asymptotically toward its bound — repeated calls
    approach 1.0 or 0.0 without reaching either — and appends the reason to the
    node's judgment trail. There is no way to set the number directly, because
    an unattributable judgment cannot be reviewed later, and because a raw value
    would overwrite every judgment that came before it.

    Args:
        node_id: The node being judged.
        direction: "up" or "down".
        reason: Why — this is read by whoever reviews the judgment.
        related_id: Optional — the node whose arrival triggered the
            reassessment.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.judge_importance"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.judge_importance",
        lambda: tools.judge_importance(
            node_id=node_id,
            direction=direction,
            reason=reason,
            storage=deps["storage"],
            related_id=related_id,
            importance_step=deps["config"].importance_step,
            judge=judge,
        ),
        ctx,
        f"node={node_id} direction={direction} related={related_id}",
        lambda r, m: f"importance={r['importance']:.3f} judgments={r['judgments']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="check_conflicts")
async def memory_check_conflicts(
    fact_ids: list[str],
    ctx: Context,
    threshold: float = SIMILARITY_NOMINATION_THRESHOLD,
    k: int = 5,
    expected_graph: str | None = None,
) -> str:
    """Find existing facts that may conflict with the given facts (you then judge).

    Recall stage of the review loop: for each fact, returns similar facts above
    `threshold` with their similarity score, **status**, metacontext labels, and
    a same_metacontext flag. Similarity only nominates — classify each candidate
    yourself and record the verdict. Run this on freshly-ingested fact ids to
    catch outdated or conflicting knowledge.

    **Read the candidate's `status` first — it decides which verdicts are even
    available.**

      `active`      — the graph currently asserts it. Any verdict below applies.
      `historical`  — it was retired because the world moved on, and it may be
                      true again. This is the one that makes `recurs` possible.

    The verdicts:

      redundant   — an *active* candidate says the same thing. The action is
                    merge_facts, or a `similarity` edge where it refuses.
      supersedes  — your new fact replaces the candidate. Call supersede_by,
                    and say which happened: it_was_wrong, or the_world_changed.
      recurs      — a *historical* candidate says what your new fact says: the
                    same claim, true again. Call restore with node_ids=[that
                    candidate] and sourced_from=<your document id>, rather than
                    letting a second node be stored alongside it. Labour out of
                    government in 2010 and back in 2024 is one claim recurring.
      contradicts — both claim to hold now and they cannot both. Call
                    record_contradiction.
      cross-metacontext — same words, different metacontexts (fiction vs. reality). Call
                    record_variant.
      compatible  — related but not in tension. Nothing to record.

    `recurs` and `supersedes` are the pair worth getting right, and the question
    that separates them is which node the new source agrees with. If the new
    fact says what the historical one said, it recurs. If it says something
    *different* that follows it, it supersedes.

    Args:
        fact_ids: Fact node ids to check (e.g. facts just stored).
        threshold: Minimum cosine similarity for a candidate (default 0.80 —
            the one nomination bar; `merge_facts` refuses below the same
            number, so anything nominated here is mergeable).
        k: Max candidates returned per fact.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.check_conflicts",
        lambda: tools.check_conflicts(
            fact_ids=fact_ids,
            storage=deps["storage"],
            embedding_provider=deps["embedding_provider"],
            threshold=threshold,
            k=k,
        ),
        ctx,
        f"facts={len(fact_ids)} threshold={threshold}",
        lambda r, m: f"candidates={m.nodes_returned}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="record_contradiction")
async def memory_record_contradiction(
    a_id: str,
    b_id: str,
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Record a genuine contradiction between two facts (both stay active).

    Creates one `contradiction` edge (idempotent per pair). The response includes
    notify_user — when true (a same-metacontext contradiction), surface it to the user
    in conversation and ask how to resolve it. If the facts are in different
    metacontexts it is not a real contradiction; prefer record_variant.

    Args:
        a_id: One fact id.
        b_id: The other fact id.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.record_contradiction"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.record_contradiction",
        lambda: tools.record_contradiction(
            a_id=a_id,
            b_id=b_id,
            storage=deps["storage"],
            judge=judge,
            warning_policy=deps["config"].warning_policy,
            event_bus=deps.get("event_bus"),
        ),
        ctx,
        f"{a_id}<->{b_id}",
        lambda r, m: f"created={r['created']} notify={r['notify_user']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="record_variant")
async def memory_record_variant(
    a_id: str,
    b_id: str,
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Record that two facts are the same proposition resolved differently per metacontext.

    Creates one `variant_of` edge (idempotent per pair) so a cross-metacontext
    divergence (e.g. real history vs. a fiction metacontext) is queryable. Both facts
    stay active. Use for facts in different metacontexts; if they share a metacontext
    and conflict, use record_contradiction instead — recording a variant between
    two facts in one metacontext comes back with a `warning` saying so, and is
    recorded as a decision taken against advice.

    Args:
        a_id: One fact id.
        b_id: The other fact id.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.record_variant"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.record_variant",
        lambda: tools.record_variant(
            a_id=a_id,
            b_id=b_id,
            storage=deps["storage"],
            judge=judge,
            warning_policy=deps["config"].warning_policy,
            event_bus=deps.get("event_bus"),
        ),
        ctx,
        f"{a_id}<->{b_id}",
        lambda r, m: f"created={r['created']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="merge_facts")
async def memory_merge_facts(
    source_ids: list[str],
    content: str,
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Collapse facts that restate one claim into a single node.

    The action for the `redundant` verdict: two documents assert the same thing
    in different words, and the graph should hold one fact with both sources
    rather than two facts each with one. The survivor keeps a sourced_from edge
    per contributing document, with each document's own validity periods, so
    provenance becomes plural rather than being overwritten — which is what
    makes corroboration mean anything.

    **Merge only what you would defend as the same proposition.** A wrong merge
    is worse than a missed one and not symmetrically so: two distinct claims
    fused into one node with two independent sources read as *better supported*
    than either was, so the mistake does not lose information, it manufactures
    agreement. When unsure, keep both and record nothing: nothing downstream is
    harmed by two nodes saying one thing. A link(edge_type="similarity") keeps
    both too, but corroboration then counts the second fact's sources, so use
    it only where you are sure they are one claim.

    Merges are refused, with a reason, when: any fact is not active (a
    recurring historical twin is `restore`, not a merge); the facts do not stand
    in exactly the same metacontexts (that is `record_variant`); any of them is an
    **event** rather than a state; any of them was ingested without a
    `claim_kind`; or a pair falls below the similarity nomination bar. A refusal
    comes back as `merged: false` with `refused` — read it, it says which.

    The event rule is the one worth understanding. "Labour won the election"
    from a 1997 document and from a 2024 one are two victories that look like
    one sentence; merging unions their periods into a single win spanning both.
    Facts stored as "state" — conditions that hold over a period — are the ones
    a merge is safe for, because their periods genuinely do union.

    Args:
        source_ids: Two or more fact ids to collapse. All are retired as MERGED
            and linked to the survivor by merged_into, so nothing is lost.
        content: The claim as the surviving fact should state it. Write the
            clearest phrasing of the shared claim rather than picking one
            source's wording — this is new text and it is what gets embedded.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.merge_facts"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.merge_facts",
        lambda: tools.merge_facts(
            source_ids=source_ids,
            content=content,
            storage=deps["storage"],
            embedding_provider=deps["embedding_provider"],
            judge=judge,
            merge_defaults=merge_defaults(deps["config"]),
        ),
        ctx,
        f"sources={len(source_ids)}",
        lambda r, m: (
            f"merged={r['fact_id']} from={r['sources_retired']}"
            if r["merged"]
            else f"refused: {r['refused']}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="merge_inferences")
async def memory_merge_inferences(
    source_ids: list[str],
    content: str,
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Collapse inferences that state one conclusion into a single node.

    The sibling of merge_facts, for the population fact merges create: when four
    near-identical facts become one, the inferences drawn on them all land on
    that survivor and each carries an evidence_merged flag naming the wording it
    lost. Reflect nominates those pairs in inference_merge_candidates.

    **The survivor rests on the union of the sources' premises.** Usually that
    is two pieces of evidence for one conclusion. Where the premises are dated
    and provably fall clear of each other, it is a claim over premises no source
    puts in one period — the response says so in `warnings`, and so does the
    nomination, *before* you write the content. That is the moment to act on it:
    narrow the wording or the period, or merge only the inferences whose
    premises overlap. The merge is not refused for it, because the fix is
    something you write rather than something the graph can do for you.

    **Merge only what you would defend as one conclusion.** Two inferences
    agreeing may be two readings worth keeping rather than redundancy. When
    unsure, use link(edge_type="similarity") and keep both; corroboration lists the
    partner as agreement without counting it.

    Merges are refused, with a reason, when: fewer than two distinct nodes are
    named; any of them is not active; they do not stand in exactly the same
    metacontexts; a pair falls below the similarity nomination bar; or the sources
    have already been merged and un-merged up to the graph's cycle limit. A
    refusal comes back as `merged: false` with `refused` — read it, it says
    which. There is no claim_kind gate here: whether combining premises is
    legitimate is answered in the content you write, not by a stored field.

    Args:
        source_ids: Two or more inference ids to collapse. All are retired as
            MERGED and linked to the survivor by merged_into, so nothing is lost.
        content: The conclusion as the surviving inference should state it.
            Write it over the combined premises rather than copying either
            source — this is new text and it is what gets embedded.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.merge_inferences"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.merge_inferences",
        lambda: tools.merge_inferences(
            source_ids=source_ids,
            content=content,
            storage=deps["storage"],
            embedding_provider=deps["embedding_provider"],
            judge=judge,
            warning_policy=deps["config"].warning_policy,
            event_bus=deps.get("event_bus"),
            merge_defaults=merge_defaults(deps["config"]),
        ),
        ctx,
        f"sources={len(source_ids)}",
        lambda r, m: (
            f"merged={r['inference_id']} from={r['sources_retired']} "
            f"warnings={len(r.get('warnings', []))}"
            if r["merged"]
            else f"refused: {r['refused']}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="reverse_merge")
async def memory_reverse_merge(
    survivor_id: str,
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Undo a merge: restore the merged facts and remove the survivor.

    Use it when a merge turns out to have collapsed two claims that were not the
    same one. The sources come back active with their own sources and edges, and
    the graph is left as it was before the merge — including the case where two
    of them cited the same document, which the merge had collapsed into one
    edge.

    **This is the only action that destroys a node**, and only this node: a
    merge survivor's wording was written by an agent rather than drawn from a
    document, and every claim it carried goes back to the facts it came from.
    Nothing else here deletes anything — a wrong claim is `update`, a claim the
    world moved past is `update` with because="the_world_changed", and both keep
    the old node as history.

    Refused, with a reason, when the fact was not made by a merge, when the
    record needed to replay it has aged out (permanent), when the survivor has
    since been merged again, or when **anything has been added to it since the
    merge** — a contradiction, a tag, a similarity verdict. In that last case
    the edges would be destroyed along with the node, so deal with them first.

    If you merge, reverse, and merge the same facts repeatedly, the merge will
    refuse and ask you to bring in the user. That is deliberate: it means the
    judgment is contested and another round trip will not settle it.

    Args:
        survivor_id: The id of the fact a merge produced — the one `merge_facts`
            returned as `fact_id`.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.reverse_merge"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.reverse_merge",
        lambda: tools.reverse_merge(
            survivor_id=survivor_id,
            storage=deps["storage"],
            judge=judge,
        ),
        ctx,
        f"survivor={survivor_id}",
        lambda r, m: (
            f"restored={len(r['restored_ids'])} edges={r['edges_restored']}"
            if r["reversed"]
            else f"refused: {r['refused']}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="configure_merge")
async def memory_configure_merge(
    ctx: Context,
    undo_depth: int | None = None,
    cycle_limit: int | None = None,
    clear: bool = False,
    expected_graph: str | None = None,
) -> str:
    """Read or change this graph's merge settings.

    Called with no arguments it reports what is in force. Ask the user before
    changing either — both are policy about how much the graph keeps and how
    hard it argues back, which is not the agent's call to make alone.

    Args:
        undo_depth: How far back along a chain of merges the graph keeps what a
            reversal needs (the server default, 10 unless the server sets
            another). **Lowering this cannot be undone**: the record it drops
            exists only at merge time, so a merge made under a lower setting is
            permanently irreversible.
        cycle_limit: How many times one fact may be merged and un-merged before
            the next merge refuses and asks for a human (the server default, 2
            unless the server sets another). Raise it when a refusal is wrong
            and the merge is right.
        clear: Return both to the server defaults.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.configure_merge",
        lambda: tools.configure_merge(
            storage=deps["storage"],
            undo_depth=undo_depth,
            cycle_limit=cycle_limit,
            clear=clear,
            merge_defaults=merge_defaults(deps["config"]),
        ),
        ctx,
        f"undo_depth={undo_depth} cycle_limit={cycle_limit} clear={clear}",
        lambda r, m: f"undo_depth={r['merge_undo_depth']} cycle_limit={r['merge_cycle_limit']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="configure_deferral")
async def memory_configure_deferral(
    ctx: Context,
    first_wait: int | None = None,
    cap: int | None = None,
    clear: list[str] | None = None,
    expected_graph: str | None = None,
) -> str:
    """Read or change how long a deferred archival nominee waits on this graph.

    `apply_reflection(deferred=[...])` puts a `never_retrieved` nominee off:
    it is left out of `archival_candidates` for a number of reflect rounds, and
    each further deferral of the same node doubles the wait. A round is a
    reflect that completes with at least one store since the previous reflect.
    Called with no arguments it reports what is in force and the graph's
    current round. Ask the user before changing either: both are policy about
    how long the graph keeps a question from its reviewers, which is not the
    agent's call to make alone.

    Args:
        first_wait: Reflect rounds a node waits after its first deferral
            (default 2). At least 1.
        cap: The longest any wait may grow to, in reflect rounds (default 32).
            At least `first_wait`, and at most 1024: a deferral promises the
            node is reviewed again, so the cap cannot be set to amount to never.
        clear: Settings to return to the process default, e.g. ["first_wait"]
            or ["first_wait", "cap"]. A setting you leave out keeps whatever it
            was set to.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.configure_deferral",
        lambda: tools.configure_deferral(
            storage=deps["storage"],
            first_wait=first_wait,
            cap=cap,
            clear=clear,
            deferral_defaults=deferral_defaults(deps["config"]),
        ),
        ctx,
        f"first_wait={first_wait} cap={cap} clear={clear}",
        lambda r, m: f"first_wait={r['deferral_first_wait']} cap={r['deferral_cap']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="configure_warnings")
async def memory_configure_warnings(
    ctx: Context,
    surface: bool | None = None,
    actions: dict[str, str] | None = None,
    clear: bool = False,
    expected_graph: str | None = None,
) -> str:
    """Read or change what this graph does about warnings.

    Called with no arguments it reports what is in force. Ask the user before
    changing anything here — it is policy about what the graph tells you, which
    is not the agent's call to make alone.

    A warning is what the system knows and you cannot compute: that a merge
    would rest on premises no source puts in one period, or that a pair you
    called a contradiction stands in two different metacontexts. It arrives before you
    decide, and nothing here refuses on one.

    Args:
        surface: The global mute (default true). **It does not stop warnings
            being recorded**: with this off, an operation that went ahead
            against one is still journalled and still shows up in
            review(mode="warning"). Turning it off makes the graph quiet, not
            clean. A kind explicitly set to "flag" outranks it and still
            reaches you; a kind following the default does not. To silence a
            flagged kind, set that kind to "proceed".
        actions: Per-kind overrides, e.g. {"same_metacontext_contradiction":
            "proceed"}. "proceed" surfaces the warning; "flag" also sets
            notify_user, meaning you are expected to raise it with the user.
            Merged over what is already set rather than replacing it.
        clear: Return every setting to the process default.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.configure_warnings",
        lambda: tools.configure_warnings(
            storage=deps["storage"],
            default_warning_policy=deps["config"].warning_policy,
            surface=surface,
            actions=actions,
            clear=clear,
        ),
        ctx,
        f"surface={surface} actions={actions} clear={clear}",
        lambda r, m: f"surface={r['surface']} actions={r['actions']}",
        expected_graph=expected_graph,
    )


# Reserve time for the timeline read and for building the response.
REFLECT_BUDGET_SHARE = 0.8


@mcp.tool(name="reflect")
async def memory_reflect(
    ctx: Context,
    similarity_threshold: float = 0.85,
    relation_similarity_threshold: float = 0.9,
    max_nominations: int = tools.MAX_NOMINATIONS,
    expected_graph: str | None = None,
    only: list[str] | None = None,
) -> str:
    """Analyse the memory graph and return candidates for you to act on.

    Reads only — nothing here changes the graph. Identifies:
    - similar_pairs: similar topic pairs that could be consolidated under a
      parent (this also covers duplicate source/tag/entity Topics). Answer
      one with apply_reflection `merges`, `parents`, or a verdict in
      `similarities`. A pair of one name, both written without a space and
      equal up to case and separators, such as a tag `table-sessions` beside
      a topic `table_sessions`, is listed whatever its similarity and carries
      `same_name: true`. Merge it or record a verdict in `similarities`;
      unjudged, it comes back on every reflect
    - split_candidates: topics with high internal variance that could be
      split. A topic somebody stood behind since its material last moved (a
      description confirmed or written, a split declined) is not offered
      again until it moves. Answer each one with `splits` or
      `splits_declined`; unanswered, it returns
    - enrichment_candidates: topics whose description wants writing or
      re-reading. A topic somebody has already described is nominated when
      material under it was **created, archived or superseded** since that
      moment, and the nomination shows `since`, the `changed_material` itself
      (newest first, at most 20 of them) and `changed_count`. A topic nobody
      has described yet has no moment to measure from, so it arrives with
      `since: null` and a `sample` of its material instead. Either way
      `material_count` says how much the description stands over. Answer each
      one with apply_reflection — `enrichments` with a new sentence, or
      `descriptions_confirmed` with the topic id where the description still
      fits. One you leave unanswered comes back on every reflect
    - contradictions: potential contradictions between facts (same-metacontext
      only), both sides active, since that is what makes them rivals. Resolve
      one with supersede_by or record_contradiction, or record a verdict in
      apply_reflection `similarities` where the two do not conflict
    - inference_merge_candidates: two near-identical active inferences resting
      on at least one premise in common, the shape a fact merge produces,
      each with `shared_premises`, a `similarity` and any `warnings` about
      the merge that would result. Merge them with merge_inferences where
      they are one conclusion, or judge the pair in apply_reflection
      similarities: "distinct" where they are two, "one_claim" where they
      agree and are worth keeping as two readings. Unjudged, the pair comes
      back on every reflect
    - temporal_contradictions: open disputes about the order of timepoints, on
      the same terms as the contradictions between claims. Answer each with
      resolve_temporal_contradiction; one left unanswered comes back on every
      reflect until it is answered or held
    - recurrences: a live fact saying what a `historical` one said, meaning the
      claim is true again rather than in conflict. Resolve with restore
      (node_ids=[the historical id], sourced_from=<the document>) — not with
      supersede_by, and not by leaving two nodes saying the same thing
    - boundary_proposals: where a succession lets one claim's period close and
      the next one's open — the successor's own start date moved onto the
      predecessor, which no single document could supply. Each shows `current`
      and `proposed` for the period it would change, and the claim and source
      that license it. Accept the ones you agree with via
      apply_reflection(boundaries=[...]); the basis becomes `inferred`, and
      nothing is written until you ask. Decline the rest via
      apply_reflection(boundaries_declined=[...]) with a reason: a decline is
      what stops a proposal returning on every reflect
    - unsound_inferences: an inference whose premises no source puts in the same
      period — *"X was true 1997–2010"* and *"Y was true from 2024"*, combined
      into a conclusion. It reports the pairs and their dates, never a verdict:
      decide whether the inference survives, narrow it to a period, or retire it
      with supersede_by. It stays silent unless both premises carry dates and
      those dates provably fall clear, so it says *no source asserts these were
      ever both true* — not that they never were
    - similar_inferences: two active inferences saying nearly the same thing
      from premises they do not share, each side shown with its premises.
      Judge each pair with apply_reflection similarities: "one_claim" where
      they draw the same conclusion, "distinct" where they only look alike.
      Between inferences a `similarity` edge is listed by corroboration as
      agreement and not counted. Unjudged, the pair comes back on every reflect
    - archival_candidates: nodes worth setting aside, each with a `reason`:
      `evidence_stale`, `never_retrieved` or `stale_judgment`, at most 20 a
      pass. Ask the user before archiving any with
      apply_reflection archivals. A `never_retrieved` nominee (a node nothing
      links to and no search has returned) has three answers: `archivals`,
      `retained`, which keeps it for good, and `deferred`, which puts it off
      for a number of reflect rounds that doubles each time. A deferred node
      whose wait is over comes back first in its class carrying `deferred`:
      how many times it was put off, the round of the last time, how many
      rounds it has waited, why, by whom, and `next_wait`, the rounds another
      deferral would hold it back for. `stale_judgment` asks for a judgment,
      not an archival. Unanswered, a nominee comes back on every reflect
    - pending_review: active nodes already flagged for resolution
      (superseded_candidate / evidence_stale / evidence_merged / contested),
      with the related ids to act on via apply_reflection supersessions /
      supersede_by. evidence_merged asks for a re-read rather than a
      resolution: the premise absorbed another claim, so check the inference
      still says what the survivor's wording supports, then record the
      re-read with apply_reflection retained, covers naming the absorbed ids
      it lists. Unrecorded, it comes back on every reflect
    - similar_relations: likely-synonymous user relationship labels. Judge each
      one with apply_reflection relation_verdicts, recording
      "distinct"/"synonymous". Nothing rewrites an edge either way — a label is
      a word this graph uses, and recording what you decided about two of them
      is the whole action. A pair you leave unjudged comes back on every
      reflect, for ever
    - relation_pairs_suppressed: how many label pairs standing relation
      verdicts kept out of similar_relations this pass — an empty list beside a
      non-zero count means already judged, not nothing similar; `list_relations`
      shows the verdicts themselves
    - truncated: the names of any lists that hit `max_nominations` and were cut
      to their highest-scoring entries. Empty on an ordinary graph. When a list
      is named here, treat it as *this graph is denser than one pass can
      report*: act on what came back and reflect again, rather than reaching for
      a bigger number — the remainder is the weakest end of the ranking

    An empty list means the check ran and found nothing. If time runs out,
    `partial` is true. `not_reached` names the requested lists that are missing,
    including `cut_short`, the list interrupted during its check. `cut_short` is
    null if no check was interrupted. Act on the nominations you received,
    then follow `retry`. If a check used the whole time, tell the user and
    run only the independent checks that remain. `temporal_contradictions` is
    always present. Only a complete call without `only` clears the store count.

    Review the candidates and call apply_reflection with your decisions.

    On a large graph the response is long. A subagent can judge the nominations
    this call returned, which keeps the decisions out of your main context.
    If this call fails, tell the user. Never ask a subagent to do the work
    of `reflect` in its place.

    Args:
        similarity_threshold: Cosine similarity threshold for finding similar pairs.
        relation_similarity_threshold: Similarity bar for proposing relationship-
            label consolidations.
        max_nominations: Most entries returned in any one pair list. This only
            shortens the response. It saves no analysis time, so a lower
            number does not make a slow reflect faster.
        only: Run just the checks for these result lists, for example
            `["pending_review", "archival_candidates"]`. Asking for `recurrences`
            also runs contradiction detection.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    progress = tools.ReflectProgress()

    async def _on_timeout() -> str:
        # A graph switch may have taken the turn between cancellation and
        # this report. Never write the previous graph's failure into the new one.
        try:
            async with asyncio.timeout(min(1.0, deps["config"].tool_timeout_seconds)):
                async with _graph_turn(deps, "epimemer.reflect", False):
                    if tools.wrong_graph(deps["storage"], expected_graph) is None:
                        unreached = tuple(
                            key
                            for key in progress.planned[progress.finished :]
                            if key in progress.selected
                        )
                        await deps["storage"].set_last_reflect_attempt(
                            ReflectAttempt(
                                outcome="timed_out",
                                at=datetime.now(UTC),
                                not_reached=unreached,
                            )
                        )
        except Exception:
            _tool_logger.exception("Could not record the reflect timeout")
        running = (
            f"`{progress.running}` was running." if progress.running else "No phase was running."
        )
        return (
            f"{running} {progress.finished} of {len(progress.planned)} phases finished. "
            "Do not read the graph through with `find_nodes`, `topic_tree` or repeated "
            "searches in place of this call."
        )

    async def _do() -> tuple[dict, ResponseMeta]:
        # Reserve the last tenth of the deadline for returning finished lists.
        loop = asyncio.get_running_loop()
        history_deadline = loop.time() + 0.9 * deps["config"].tool_timeout_seconds
        result, meta = await tools.reflect(
            progress=progress,
            only=only,
            budget_seconds=REFLECT_BUDGET_SHARE * deps["config"].tool_timeout_seconds,
            storage=deps["storage"],
            embedding_provider=deps["embedding_provider"],
            similarity_threshold=similarity_threshold,
            relation_similarity_threshold=relation_similarity_threshold,
            max_nominations=max_nominations,
            warning_policy=deps["config"].warning_policy,
            event_bus=deps.get("event_bus"),
            deferral_defaults=deferral_defaults(deps["config"]),
        )
        # A partial or selected pass must not age a deferral.
        if only is None and not result["partial"]:
            # The counter and the completed attempt are one storage write.
            completion = await deps["storage"].complete_reflect_round()
            result["stores_since_last_reflect"] = completion.stores_cleared
        else:
            # History is useful on the next call, but losing it should never
            # cost this one its nominations. Neither step changes the round.
            storage = deps["storage"]
            try:
                async with asyncio.timeout_at(min(history_deadline, loop.time() + 1.0)):
                    result["stores_since_last_reflect"] = await storage.get_reflect_counter()
                    prior = await storage.get_last_reflect_attempt()
                    await storage.set_last_reflect_attempt(
                        tools.next_reflect_attempt(
                            prior,
                            only=only,
                            partial=result["partial"],
                            not_reached=result["not_reached"],
                            now=datetime.now(UTC),
                        )
                    )
            except Exception:
                _tool_logger.exception("Could not record the reflect attempt")
                message = (
                    "Epimemer could not confirm that it saved this reflect attempt. "
                    "You can use the results. Tell the user that later warnings may be out of date."
                )
                entry = {
                    "kind": "reflect_history_unavailable",
                    "message": message,
                    "subjects": [],
                    "detail": {},
                }
                result = staleness.with_warning(result, entry)
                result["warning"] = result["warnings"][0]["message"]
                result["notify_user"] = True
        return result, meta

    return await _run_with_timeout(
        "epimemer.reflect",
        _do,
        ctx,
        f"threshold={similarity_threshold}",
        # The count of stores is graph state, so the log line takes it from the
        # result, which is built inside the call's turn and past the graph gate.
        lambda r, m: (
            f"stores_since={r.get('stores_since_last_reflect', '?')} partial={r['partial']}"
            + "".join(
                f" {label}={len(r[key])}"
                for label, key in (
                    ("pairs", "similar_pairs"),
                    ("pending", "pending_review"),
                    ("relations", "similar_relations"),
                )
                if key in r
            )
            # A cut response should say so where the operator reads, not only
            # where the agent does.
            + (f" truncated={','.join(r['truncated'])}" if r["truncated"] else "")
        ),
        expected_graph=expected_graph,
        on_timeout=_on_timeout,
    )


@mcp.tool(name="apply_reflection")
async def memory_apply_reflection(
    ctx: Context,
    parents: list[dict] | None = None,
    splits: list[dict] | None = None,
    enrichments: list[dict] | None = None,
    descriptions_confirmed: list[str] | None = None,
    splits_declined: list[str] | None = None,
    merges: list[dict] | None = None,
    supersessions: list[dict] | None = None,
    archivals: list[str] | None = None,
    retained: list[dict] | None = None,
    deferred: list[dict] | None = None,
    judgments: list[dict] | None = None,
    relation_verdicts: list[dict] | None = None,
    boundaries: list[dict] | None = None,
    boundaries_declined: list[dict] | None = None,
    similarities: list[dict] | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Apply your reflection decisions to the memory graph.

    Call this after reviewing reflect results. All arguments optional.

    Args:
        similarities: What you decided about a pair reflect nominated
            (similar_pairs, contradictions, similar_inferences and the like)
            that you are **not** otherwise acting on; without a verdict the
            same pairs keep coming back. Each: {pair: [a_id, b_id], verdict: "one_claim" |
            "distinct", because: str}.
            Use "one_claim" when the two really do say the same thing and
            something blocked the merge — an event, or an unjudged claim_kind;
            it writes a `similarity` edge, which **corroboration counts** between
            facts and lists as agreement between inferences, plus an `assessed`
            edge. For a similar_inferences pair, use "one_claim" where the two
            draw the same conclusion.
            Use "distinct" when they merely look alike; it writes `assessed`
            only, and writes nothing corroboration reads. Recording a decline as
            a similarity is how a graph starts manufacturing its own support, so
            reach for "one_claim" only when you would have merged.
            Either way the pair stops being nominated. `because` is required.
            Pairs that could not be recorded come back in `similarities_refused`
            with a reason. Across metacontexts only "one_claim" is refused, and
            wants record_variant instead; "distinct" is recorded.
        parents: Consolidate similar topics under a new parent (non-destructive;
            children stay active). Each: {children_ids: [str], content: str}
            content = your synthesized parent description. The parent inherits
            the metacontext its children **all** stand in; a group standing in
            different metacontexts is refused into `parents_refused`, because a
            parent drawn from a fiction claim and a real one would assert in
            both worlds. Synthesise within a metacontext, or `reassign_metacontext` the odd one out.
            A parent over nothing but topic nodes created from tags takes the
            union instead: it gathers names, and a name stands in every
            metacontext it is used from.
        splits: Split a broad topic into subtopics.
            Each: {topic_id: str, subtopics: [str]}
            subtopics = list of subtopic description strings. Each subtopic
            inherits the parent's metacontext — same content, refined.
        splits_declined: The other answer to a split nomination, as a list of
            topic ids: *I read the material, and it is one topic*. The detector
            is a recall device, so most nominations end here. It records that
            somebody looked, on the same stamp a description confirmation uses,
            and the topic is not nominated for splitting again until its
            material moves. Unanswered, it comes back on the next reflect.
        enrichments: Describe a topic from its associated material.
            Each: {topic_id: str, description: str}.
            **The description is written beside the topic's name, never over
            it**, so the name tags and `find_nodes` resolve by stays exactly
            where it is: the node keeps its id, its content and every edge. A
            topic node created from a tag is the case this is most worth doing
            for, since a bare tag name says nothing about what the topic covers.
            Write what the material shows the topic to be about, in a sentence
            or two. Replacing a description keeps the previous wording on the
            node, so nothing is lost by improving one.
            An enrichment also records that you have just read the topic, so
            reflect measures the next change from now.
        descriptions_confirmed: The other answer to an enrichment nomination, as
            a list of topic ids: *I read the description against what changed,
            and it still covers the topic*. Use it whenever the nomination's
            `changed_material` does not make the existing description wrong or
            incomplete — which, once a topic is described, is the common case.
            It writes no text and touches no history; it records that somebody
            looked, and the topic is not nominated again until its material
            moves. **Answer every nomination with one or the other.** An
            unanswered one comes back on the next reflect unchanged, exactly as
            an unjudged pair does.
        merges: Fuse near-duplicate topics into one combined topic; the sources
            are retired as MERGED history. Each: {source_ids: [str], content: str}.
            A merge is applied only if every pair of sources is at least 0.92
            similar, a fixed bar this call does not change, else it is
            rejected: counted in `merges_rejected` and listed in
            `topic_merges_refused` with the lowest-scoring `pair`, its
            `similarity` and the `threshold` it fell below. Sources of one name
            merge whatever their similarity: a pair reflect marks `same_name`,
            or tags whose names differ only in case and separators. Use this
            only for true duplicates, and `parents` for merely related topics.
            Sources standing in different metacontexts are refused into
            `topic_merges_refused`: the survivor stands in every metacontext its
            sources stood in, so a cross-metacontext merge asserts in one world
            what was only ever claimed in another. A merge of nothing but
            topic nodes created from tags is not refused: it gathers names,
            and a name stands in every metacontext it is used from.
        supersessions: Resolve flagged/contested nodes from reflect's
            pending_review by superseding the losing node with an existing one.
            Each: {old_id: str, by_id: str, because: str}, where `because` is
            "it_was_wrong" (a correction) or "the_world_changed" (the old claim
            still holds of its period — a renamed city, a change of government).
            There is no default: filing a world-change as an error is how the
            graph forgets its own history. Atomic; the winner is unchanged and
            dependent inferences are flagged evidence_stale.
        archivals: Archive trivial nodes from reflect's archival_candidates, as
            a list of node ids. **Ask the user before passing anything here** —
            archival is a human-approved verdict, like resolving a
            contradiction. Nothing is deleted: the response carries an
            archive_data export, and `restore` puts a node back. Never archive
            an inference on your own initiative; a flagged one means its evidence
            changed, which is a reason to re-derive it. Only an active node is
            archived: any other id comes back in `archivals_skipped` with the
            reason: unknown, already archived, or not active, with its status.
        retained: *Reviewed, and it stands* — the verdict opposite to
            `archivals`, for a nominee you looked at and decided to keep. Each:
            {node_id: str, because: str, covers: [str] | None}.
            **`covers` must be exactly the node's outstanding reasons.** They
            are stored on the verdict, so a later change is a reason no
            confirmation covers and the node is nominated again. Missing ids
            are refused, and surplus ids are refused too: an anchor on a reason
            nobody named would pre-cover a change nobody has seen, which is the
            one thing anchoring exists to prevent. The ids are the ones
            `reflect` shows beside the node in `pending_review` under
            `evidence_stale` or `evidence_merged`, and only the ones still
            listed: a reason a standing keep already anchors to is dropped
            from the worklist and refused here.
            **Omit `covers` where the nomination names no reason**, a node
            nothing links to and nothing has retrieved. The node is then kept
            for its own sake, and passing any id for such a node is refused.
            **That keep is permanent**: with no reason to cover, nothing that
            happens later can be a reason it failed to cover, so the node is
            not offered again unless `reopen` withdraws the keep. Where you
            mean *not now* rather than *keep it*, use `deferred`.
            **Not `judgments`.** Use that where the importance was wrong; use
            this where the importance is right and the node has simply been
            re-read. Raising importance to stop a nomination is how one field
            comes to mean both *how consequential this is* and *do not nominate
            this*. Nothing here refuses the batch: every entry not recorded
            comes back in `retained_skipped` with the reason, including a node
            named in both `archivals` and `retained`, where archival wins, and
            one named in both `retained` and `deferred`, which is refused in
            both.
        deferred: *Not now, ask again later*, the third answer to a
            `never_retrieved` nominee from reflect's archival_candidates. Each:
            {node_id: str, because: str}. `because` is required. The node is
            left out of archival_candidates for a number of reflect rounds: 2
            after the first deferral, doubling each time after it, up to 32
            (`configure_deferral` changes both). A round is a reflect that
            completes with at least one store since the previous reflect.
            When the wait is over it comes back first among the
            never_retrieved nominees carrying `deferred`, with what you said.
            Accepted only for a node the nominator's test counts as a
            `never_retrieved` nominee right now, which a node past the 20-item
            limit still is. Everything else comes back in `deferred_skipped`
            with the
            reason, including a node also named in `archivals` (archival wins)
            or in `retained` (refused in both). `deferrals_recorded` lists each
            one written as {node_id, count, due_after_rounds}.
            `reopen(node_ids=[node_id])` withdraws a deferral still waiting.
        judgments: Re-judge importance, typically for `stale_judgment` nominees
            from reflect's archival_candidates. Each: {node_id: str, direction:
            "up"|"down", reason: str, related_id: str | None}. Unlike archivals
            this is yours to decide — a change of degree, not a status verdict —
            and it is the right answer whenever a nominee should be kept but no
            longer treated as important. Judging it up is equally valid and
            equally useful: either way the judgment clock moves and the node
            leaves the stale set.
        relation_verdicts: What you decided about a pair from reflect's
            similar_relations. The only thing to do with one: nothing rewrites
            an edge, so the judgment is the whole action. Each: {pair:
            [label_a, label_b], kind: str, verdict: "distinct" | "synonymous",
            because: str} — copy `kind` from the nomination; it has no default,
            so an entry omitting it is refused rather than judged against a
            kind you never stated.
            Use "distinct" when the two name different relationships that
            happen to look alike: a servant *works for* a master in a world with
            no employment relation, while a corporation *employs* a consultant
            who does very little work. Near-identical strings, opposite
            meanings, and the nominator sees only strings.
            Use "synonymous" when they really are one relationship written two
            ways. Nothing acts on it — no edge is relabelled and no label stops
            existing — and recording it is still worth doing: it is a judgment,
            and the alternative is being asked again. Use `describe_relation` to
            say in each label's own description that the other is the same
            relationship; a described vocabulary is what stops the third and
            fourth synonym being coined.
            **Either way the pair is not nominated again** unless
            `reopen(relation_labels=[a, b], reason=...)` puts it back, so judge
            it rather than clearing the list. `because` is required. Entries
            that could not be recorded come back in `relation_verdicts_refused`
            with a reason — a pair you have already judged the same way is one
            of them.
        boundaries: Accept boundary proposals from reflect's
            `boundary_proposals` — where one claim's period ends and the next
            begins. Each: {node_id, source_id, endpoint: "start"|"end", at: ISO
            datetime, timeline_id: str | None}, copied from the proposal you
            agree with. **Read the proposal's `current` and `proposed` before
            passing it**: the period's basis becomes `inferred`, so an interval
            whose other end a document *stated* stops being reportable as
            stated. Change nothing you cannot defend from the two documents
            named — a date you know and neither document gives must not be
            passed here. Requests that no longer name exactly one open period
            come back under `boundaries_refused` with a reason rather than being
            applied to something adjacent.
        boundaries_declined: The other answer to a boundary proposal: *that
            date is not when this period ended or began*. Each: {node_id,
            source_id, endpoint, at, timeline_id: str | None, reason: str},
            with the first five copied from the proposal. `reason` is required
            and must say why: you are setting aside evidence the graph shows,
            and the next reader is owed the argument. The period stays open and
            one journal row records the decline, which is what stops this
            proposal coming back; unanswered, it returns on every reflect. A
            proposal for another date or the other endpoint is a different
            question and is still offered. The two claims can still be offered
            as a similar or contradictory pair, since nothing is written
            between them. Entries naming an unknown claim or source, an
            endpoint that is not "start" or "end", or a proposal already
            declined come back under `boundaries_declined_refused` with a
            reason. `reopen(boundary=...)` withdraws a decline.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.

    A **malformed** entry — one missing a required key, or not an object at all
    — refuses the whole call and writes nothing, listing every problem it found
    so you can fix them in one pass. Resend the corrected batch; nothing in it
    landed. This is separate from a refused *judgment*, which costs only its own
    entry and comes back in the matching `*_refused` list.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.apply_reflection"
    )
    if refused is not None:
        return refused

    async def _do() -> tuple[dict, ResponseMeta]:
        attempt = await tools.reflect_attempt_for_warning(deps["storage"])
        result, meta = await tools.apply_reflection(
            storage=deps["storage"],
            embedding_provider=deps["embedding_provider"],
            parents=parents,
            splits=splits,
            enrichments=enrichments,
            descriptions_confirmed=descriptions_confirmed,
            splits_declined=splits_declined,
            merges=merges,
            supersessions=supersessions,
            archivals=archivals,
            retained=retained,
            deferred=deferred,
            judgments=judgments,
            relation_verdicts=relation_verdicts,
            boundaries=boundaries,
            boundaries_declined=boundaries_declined,
            similarities=similarities,
            judge=judge,
            deferral_defaults=deferral_defaults(deps["config"]),
            merge_defaults=merge_defaults(deps["config"]),
        )
        # Reported, not moved. Applying a reflection is the moment an agent is
        # already thinking about the state of the graph, which makes it the
        # right place to see that a backup is due — but the counter counts
        # stores, and this is not one.
        result.update(await tools.backup_pressure(deps["storage"], deps["config"].backup_threshold))
        return tools.with_reflect_warning(attempt, result), meta

    return await _run_with_timeout(
        "epimemer.apply_reflection",
        _do,
        ctx,
        f"parents={len(parents or [])} splits={len(splits or [])} "
        f"enrichments={len(enrichments or [])} "
        f"confirmed={len(descriptions_confirmed or [])} "
        f"splits_declined={len(splits_declined or [])} merges={len(merges or [])} "
        f"supersessions={len(supersessions or [])} archivals={len(archivals or [])} "
        f"retained={len(retained or [])} "
        f"deferred={len(deferred or [])} "
        f"judgments={len(judgments or [])} "
        f"relation_verdicts={len(relation_verdicts or [])} "
        f"boundaries={len(boundaries or [])} "
        f"boundaries_declined={len(boundaries_declined or [])} "
        f"similarities={len(similarities or [])}",
        # A refusal should reach the operator's log, not only the agent's
        # response — a decision silently not recorded is the whole defect.
        lambda r, m: (
            f"applied={m.nodes_returned}"
            + (
                f" similarities_refused={len(r['similarities_refused'])}"
                if r["similarities_refused"]
                else ""
            )
            + (
                f" relation_verdicts_refused={len(r['relation_verdicts_refused'])}"
                if r["relation_verdicts_refused"]
                else ""
            )
            + (f" parents_refused={len(r['parents_refused'])}" if r["parents_refused"] else "")
            + (f" deferred_skipped={len(r['deferred_skipped'])}" if r["deferred_skipped"] else "")
            + (
                f" archivals_skipped={len(r['archivals_skipped'])}"
                if r["archivals_skipped"]
                else ""
            )
            + (
                f" topic_merges_refused={len(r['topic_merges_refused'])}"
                if r["topic_merges_refused"]
                else ""
            )
            + (
                f" boundaries_declined_refused={len(r['boundaries_declined_refused'])}"
                if r["boundaries_declined_refused"]
                else ""
            )
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="reopen")
async def epimemer_reopen(
    reason: str,
    ctx: Context,
    node_ids: list[str] | None = None,
    relation_labels: list[str] | None = None,
    boundary: dict | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Put a question somebody already answered back in front of a judge.

    Recording a verdict suppresses the pair or the node from every future
    `reflect`, which is what stops the same question coming back for ever. This
    is how a suppression is taken back when later evidence says the question is
    worth asking again.

    **It asserts nothing.** It does not record the opposite of the earlier
    verdict and it does not say the earlier judge was wrong: it only makes
    `reflect` offer the question again, with the reopening attached so the next
    judge can see the history. The earlier verdict stays in the record.

    Name exactly one target:

    - `node_ids` with **two** ids: a fact, inference or topic pair judged
      `distinct` through `apply_reflection(similarities=[...])`.
    - `relation_labels` with **two** label names: a pair judged through
      `apply_reflection(relation_verdicts=[...])`.
    - `node_ids` with **one** id: a node kept through
      `apply_reflection(retained=[...])`, or one put off through
      `apply_reflection(deferred=[...])` and still waiting. Either is
      withdrawn, and the node is offered on the next reflect if it still
      qualifies. A deferral whose wait is over holds nothing back, so it is
      refused like a node nothing suppresses.
    - `boundary`: a boundary proposal declined through
      `apply_reflection(boundaries_declined=[...])`.

    Refused when nothing is suppressed for the target, and the refusal says what
    it looked for. Refused too where the pair carries a standing `similarity`,
    `contradiction` or `variant_of` edge: those assert something about the pair
    rather than declining it, and withdrawing one is a verdict rather than a
    question. Use `apply_reflection(similarities=[...])` with `distinct` to
    withdraw a standing `one_claim`.

    Args:
        reason: Why the earlier answer is worth revisiting. Required, and
            recorded on the journal row and on the next nomination.
        node_ids: One node to withdraw a keep or a deferral, or two to withdraw
            a pair's assessment.
        relation_labels: The two relation label names whose verdict to withdraw.
        boundary: The declined boundary proposal to offer again: {node_id,
            source_id, endpoint, at, timeline_id: str | None}, as the decline
            named it. Only a decline of that endpoint, at that date, on that
            clock is withdrawn.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.reopen"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.reopen",
        lambda: tools.reopen(
            storage=deps["storage"],
            node_ids=node_ids,
            relation_labels=relation_labels,
            boundary=boundary,
            reason=reason,
            judge=judge,
            deferral_defaults=deferral_defaults(deps["config"]),
        ),
        ctx,
        f"{node_ids or relation_labels or boundary}",
        lambda r, m: (
            f"reopened={','.join(r['subjects'])} layer={r['layer']}" if r["reopened"] else "refused"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="review")
async def epimemer_review(
    ctx: Context,
    mode: str = "all",
    agent_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    certainty_ceiling: float | None = None,
    max_results: int = tools.REVIEW_MAX_RESULTS,
    expected_graph: str | None = None,
) -> str:
    """Read this graph's decision journal back, shakiest decisions first.

    Every judgment the graph has recorded — what was decided, about which nodes,
    by whom, and when — ordered so the calls most worth a second look arrive at
    the top. Read-only: acting on what you find goes through `apply_review`,
    `rejudge`, and the ordinary decision tools.

    **Modes select; every other argument narrows whatever was selected**, so
    "what did agent-1 decide yesterday, that nobody has checked" is one call:
    `mode="unreviewed", agent_id="agent-1", since=...`.

    - `all` — the full audit
    - `by_agent` — needs `agent_id`; check everything one judge did
    - `since` — needs `since`; add `until` for a closed window (exclusive)
    - `unreviewed` — decisions no other record points back at
    - `warning`: operations that went ahead against an objecting warning

    Ordering is two tiers and never one blended score. A decision whose agent
    declared a low `certainty` comes first; everything unrated follows, ordered
    by how many *derived* difficulty signals it carries:

    - `thin_source` — a subject's own `confidence` is below 0.5
    - `wide_merge` — three or more sources collapsed into one node
    - `open_contradiction` — recorded, both sides still active
    - `ground_moved` — a subject was retired after the decision was made

    An unrated decision never outranks one an agent actually flagged: a blank
    `certainty` means *unrated*, not *doubtful*.

    `certainty_ceiling` is for **counting**, not browsing — ordering already
    covers browsing. *"Is anything below 0.5 still outstanding before I stop?"*
    is a gate, and it wants a number. It is inclusive, and it excludes unrated
    decisions, since blank cannot be told from ordinary. `unrated_count` is
    taken before the ceiling narrows the list, so it still says how many
    decisions the ceiling could not judge.

    Read the counts beside the results — three shaky rows out of four hundred
    unrated is not the same answer as three out of four. `truncated` says the
    list was cut at `max_results`; act on what came back and review again rather
    than raising the number.

    **The answer covers this graph only, and `graph` names which.** For another,
    `use_graph` and ask again.

    **`elsewhere` tells you whether there is anything to go and see** — a count
    of journal rows per other graph, no rows and no ids, so a decision made
    somewhere else stops being something you have to think to look for. It
    counts by `agent_id`, `since` and `until` only: `mode` and
    `certainty_ceiling` are not applied there, so a graph counted at 12 may list
    fewer than 12 once you switch to it. Wider, never narrower.

    Args:
        mode: all | by_agent | since | unreviewed | warning.
        agent_id: Restrict to one judge. Required by mode="by_agent".
        since: ISO-8601 lower bound on when the decision was made, inclusive.
        until: ISO-8601 upper bound, exclusive.
        certainty_ceiling: Keep only decisions declared at or below this.
        max_results: Cap on decisions returned (default 200).
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.review",
        lambda: tools.review(
            storage=deps["storage"],
            mode=mode,
            agent_id=agent_id,
            since=_parse_utc(since) if since else None,
            until=_parse_utc(until) if until else None,
            certainty_ceiling=certainty_ceiling,
            max_results=max_results,
        ),
        ctx,
        f"mode={mode} agent_id={agent_id} max_results={max_results}",
        lambda r, m: (
            f"refused mode={mode}"
            if "refused" in r
            else f"decisions={m.nodes_returned}/{r['decisions_scanned']} "
            f"graph={r['graph']} unrated={r['unrated_count']} "
            f"unreviewed={r['unreviewed_count']} "
            f"elsewhere={r['elsewhere']['total']}" + (" truncated" if r["truncated"] else "")
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="apply_review")
async def epimemer_apply_review(
    ctx: Context,
    confirmations: list[dict] | None = None,
    dissents: list[dict] | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Record that you checked decisions `review` returned, and what you concluded.

    **Confirming costs something, or the treadmill moves up a level.** If you
    check a decision and agree and nothing records that, the next agent does the
    same work again. A confirmation is what makes `review(mode="unreviewed")`
    shrink.

    **Neither list changes the graph, and a dissent least of all.** Undoing a
    merge is `reverse_merge`; an archival, `restore`; a `one_claim` verdict, a
    `distinct` through `apply_reflection`; a wrong ingest prior, `rejudge`. A
    dissent records the *finding* — say in `because` what should happen, then
    make that call. It is most useful exactly where the undo was refused: a
    merge whose survivor has since been contradicted cannot be reversed at all,
    and this is where that finding goes.

    Each entry is `{decision_id, because, subject_ids?, certainty?,
    certainty_basis?}`.

    - `because` is required. A review with no reason is a rubber stamp, and it
      costs more than nothing: it marks the decision checked, so the next
      reviewer skips it.
    - `subject_ids` narrows the review to what you actually looked at. One
      pointer at an ingest record covering forty-four facts otherwise tells the
      graph you checked forty-four when you checked six. Omit for all of them.
    - `certainty` is how sure you are of *this review*, on the same ladder as
      `confidence` (0.3 / 0.5 / 0.7 / 0.9). Omit for the ordinary case; omitting
      stores *unrated*, which is deliberately not a rated 0.5.

    Repeating your own confirmation or dissent of a decision is refused over
    the subjects it already covers: a second identical row would read as a
    second opinion, and it is the same one. Naming other subjects of the
    decision, or the other verdict, is accepted.

    Args:
        confirmations: Decisions you checked and agree with.
        dissents: Decisions you checked and think are wrong.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.apply_review"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.apply_review",
        lambda: tools.apply_review(
            storage=deps["storage"],
            confirmations=confirmations,
            dissents=dissents,
            judge=judge,
        ),
        ctx,
        f"confirmations={len(confirmations or [])} dissents={len(dissents or [])}",
        lambda r, m: (
            f"confirmed={r['confirmations']} dissented={r['dissents']} "
            f"refused={len(r['refused'])} graph={r['graph']}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="rejudge")
async def epimemer_rejudge(
    node_id: str,
    because: str,
    ctx: Context,
    claim_kind: str | None = None,
    confidence: float | None = None,
    confidence_basis: str | None = None,
    certainty: float | None = None,
    certainty_basis: str | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Revise a judgment you made at ingest, without changing the claim itself.

    `claim_kind`, `confidence` and `confidence_basis` are supplied by whoever
    read the material, and nothing downstream re-makes them. This is the only
    way to correct one.

    **Not a correction, and not a supersession.** Use `update` when the claim
    was wrong or the world moved. Use this when the claim is fine and the
    *judgment about* it was wrong — a fact labelled `state` that is really an
    `event`, a confidence set too high. Nothing here retires a node, moves an
    edge, or writes lineage.

    **`confidence` and `certainty` are different numbers on the same ladder.**
    `confidence` is about the *material* — how well the record would back this
    claim up if challenged. `certainty` is about *this act of re-judging* — how
    sure you are the original was wrong. Omit either for the ordinary case.

    **Three ingest judgments are revised elsewhere, and the split is about how
    each is addressed rather than about tidiness.** `importance` →
    `judge_importance`, which is already this tool for that one field. A **metacontext**
    → `reassign_metacontext`, because withdrawing a metacontext moves an edge and changes what
    merges, what corroborates and what a metacontext-scoped search returns — which this
    tool promises not to do. A **validity interval** → `correct_interval`,
    because an interval belongs to a (node, source) pair rather than to a node.
    Going to `supersede_by` for any of the three would file a true claim as an
    error.

    Args:
        node_id: The node whose judgment you are revising.
        because: Why the original judgment was wrong. Required.
        claim_kind: "state" or "event". Facts only.
        confidence: Revised prior about the material, 0.0-1.0.
        confidence_basis: One line on why that value.
        certainty: How sure you are of this revision, 0.0-1.0.
        certainty_basis: One line on why that value.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.rejudge"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.rejudge",
        lambda: tools.rejudge(
            node_id=node_id,
            storage=deps["storage"],
            because=because,
            claim_kind=claim_kind,
            confidence=confidence,
            confidence_basis=confidence_basis,
            certainty=certainty,
            certainty_basis=certainty_basis,
            judge=judge,
        ),
        ctx,
        f"node_id={node_id}",
        lambda r, m: (
            f"refused node={node_id}"
            if not r["rejudged"]
            else f"rejudged={node_id} changed={','.join(r['changed'])} reviews={r['reviews']}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="reassign_metacontext")
async def memory_reassign_metacontext(
    node_id: str,
    withdraw: str,
    because: str,
    ctx: Context,
    assign: str | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Withdraw a metacontext from a node, optionally putting another in its place.

    Without this, a metacontext assignment would be one-way, and a fact wrongly
    assigned to a fiction metacontext would stay there for ever. That is not
    cosmetic: it would be permanently unmergeable with its own twin, it would
    stop corroborating the real copy, and a metacontext-scoped search would miss
    it where it belongs while returning it where it does not. All three fail
    silently.

    Not a supersession: the claim is unchanged and the world has not moved, so
    nothing is retired. Use `update` when the claim itself was wrong.

    Args:
        node_id: The node whose metacontext you are revising.
        withdraw: The metacontext id to remove. The node must currently hold it.
        because: Why the original assignment was wrong. Required.
        assign: A metacontext id to put in its place, applied in the same call.
            **Use this whenever the claim belongs in another metacontext.**
            Withdrawing first and linking later is not a route: a withdrawal
            that would leave no metacontexts is refused outright, because a
            node without a metacontext shares a metacontext with nothing, so it
            is never compared, never merged, and returned by no scoped search.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.reassign_metacontext"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.reassign_metacontext",
        lambda: tools.reassign_metacontext(
            node_id=node_id,
            storage=deps["storage"],
            withdraw=withdraw,
            because=because,
            assign=assign,
            judge=judge,
        ),
        ctx,
        f"node_id={node_id}",
        lambda r, m: (
            f"refused node={node_id}"
            if not r["reassigned"]
            else (
                f"reassigned={node_id} withdrew={r['withdrew']} "
                f"metacontexts_now={len(r['metacontexts_now'])}"
            )
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="correct_interval")
async def memory_correct_interval(
    node_id: str,
    source_id: str,
    intervals: list[dict],
    because: str,
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Replace what one source is recorded as asserting about when a claim held.

    For an endpoint that is **present and wrong**. `reflect`'s
    `boundary_proposals` fills one that is *open*, where a succession implies it;
    nothing can derive that a stated date was misread, so this is a separate act
    on separate evidence.

    A wrong interval moves a count as well as a date: corroboration reads
    intervals to decide whether a look-alike witnesses the same period or is the
    neighbouring truth.

    Not a supersession — the claim is unchanged.

    Args:
        node_id: The claim whose period you are correcting.
        source_id: The document whose assertion is being corrected. Periods are
            per source, so this names one edge.
        intervals: The **complete** replacement list for that (node, source)
            pair — an interval is a position in a list and has no id of its own.
            Each: {start?, end?, timeline_id?, witnessed_at?, basis}. `basis` has
            no default and must be "stated" or "inferred". An empty list is
            allowed, and is the correction for a period that was invented.
        because: Why the recorded period was wrong. Required.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.correct_interval"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.correct_interval",
        lambda: tools.correct_interval(
            node_id=node_id,
            storage=deps["storage"],
            source_id=source_id,
            intervals=intervals,
            because=because,
            judge=judge,
        ),
        ctx,
        f"node_id={node_id} source_id={source_id}",
        lambda r, m: (
            f"refused node={node_id}"
            if not r["corrected"]
            else f"corrected={node_id} periods={len(r['now'])}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="query_graph")
async def memory_query_graph(
    node_id: str,
    ctx: Context,
    hops: int = 1,
    edge_types: list[str] | None = None,
    metacontexts: list[str] | None = None,
    expected_graph: str | None = None,
) -> str:
    """Traverse the graph from a node, returning the local subgraph.

    Every returned node carries its `metacontexts` label, so you can see which
    world each neighbour is a claim about without asking again per node.

    Args:
        node_id: Starting node ID.
        hops: Number of traversal hops (default 1).
        edge_types: If provided, only traverse these edge types.
        metacontexts: Optional — the metacontexts to walk in, as a list. Results
            are nodes standing in **any** of them, and no metacontext inherits
            another, exactly as on `search`. Every id must exist in this graph;
            one that does not resolve is refused rather than quietly narrowing
            the walk to the metacontexts that do. Scope this walk whenever the
            starting node is shared across worlds: a topic node created from a
            tag stands in every metacontext it is used from and gathers
            everything tagged with it, so an unscoped walk from one hands you a
            novel's claims beside real ones. The starting node comes back
            either way, because you named
            it; its neighbours are filtered, and the edges returned are only
            those between nodes you were shown.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.query_graph",
        lambda: tools.query_graph(
            node_id=node_id,
            storage=deps["storage"],
            hops=hops,
            edge_types=edge_types,
            metacontexts=metacontexts,
        ),
        ctx,
        f"node={node_id} hops={hops}",
        lambda r, m: f"nodes={m.nodes_returned}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="topic_tree")
async def memory_topic_tree(
    topic_id: str,
    ctx: Context,
    depth: int = 2,
    metacontexts: list[str] | None = None,
    expected_graph: str | None = None,
) -> str:
    """Drill into a topic hierarchy: its ancestors and its subtopics.

    Returns ids and short content previews only — never the underlying
    material — so you can pick a branch and then search or query_graph just
    that. Use it when search returns a topic carrying `subtopics`, or to see
    how a broad topic was split. Each entry carries the `metacontexts` its
    topic stands in.

    Use this for provenance and navigation. Use `reflect` to audit or tidy a graph.

    Args:
        topic_id: The topic to centre the tree on.
        depth: Levels of subtopics to descend (default 2; 1 is direct
            subtopics only). A subtopic cut off by the limit that has children
            of its own is flagged `has_more`.
        metacontexts: Optional — the metacontexts to walk in, as a list. Topics
            standing in **any** of them are shown, and no metacontext inherits
            another, exactly as on `search`. Every id must exist in this graph;
            one that does not resolve is refused. The topic you named comes
            back either way; an ancestor outside the scope is left out and the
            rest are still ancestors, and a subtopic outside it takes its
            branch with it.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.topic_tree",
        lambda: tools.topic_tree(
            topic_id=topic_id,
            storage=deps["storage"],
            depth=depth,
            metacontexts=metacontexts,
        ),
        ctx,
        f"topic={topic_id} depth={depth}",
        lambda r, m: f"ancestors={len(r['ancestors'])} subtopics={len(r['subtopics'])}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="graph_as_of")
async def memory_graph_as_of(
    at: str,
    ctx: Context,
    node_types: list[str] | None = None,
    expected_graph: str | None = None,
) -> str:
    """Snapshot what the graph *held* at a past instant.

    Returns the nodes that existed and were still active at `at` (an ISO
    datetime, normalized to UTC). This is a node-lifecycle snapshot only — edges,
    metacontext, and review labels are not time-versioned and are omitted, since
    they would reflect the present graph rather than the graph at `at`. For the
    *changes* across a span (births + retirements), use query_changes instead.

    **This is not "what was true then".** It answers *what did this memory
    believe on that date* — a node created last week is absent from a snapshot of
    last year even if the claim it makes has been true for a century. For when a
    claim was true, use `search` with `valid_as_of`.

    Args:
        at: ISO datetime to snapshot at.
        node_types: Optional filter to "topic"/"fact"/"inference".
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.graph_as_of",
        lambda: tools.graph_as_of(
            at=_parse_utc(at),
            storage=deps["storage"],
            node_types=node_types,
        ),
        ctx,
        f"at={at}",
        lambda r, m: f"nodes={m.nodes_returned}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="query_changes")
async def memory_query_changes(
    ctx: Context,
    last_hours: float | None = None,
    last_days: float | None = None,
    windows: list[list[str]] | None = None,
    node_types: list[str] | None = None,
    expected_graph: str | None = None,
) -> str:
    """What changed (births + retirements) in one or more time windows.

    Returns nodes whose creation or retirement fell inside each half-open window
    [start, end), each tagged with the lifecycle event(s) and enriched with
    metacontext/review labels. Distinct from `graph_as_of`, which snapshots state
    at a single instant; this reports the *deltas* across a span.

    Each event carries a `kind` — created, corrected, historical, merged,
    archived, restored — and, where something replaced the node, the
    `counterpart` id that did. A node that retired, came back and retired again
    reports all three events, not only the last.

    Specify windows one of three ways, in this order of precedence: `windows`,
    then `last_hours` / `last_days`, then nothing, which defaults to the last 24
    hours. All times are normalized to UTC.

    Args:
        last_hours: A single trailing window of this many hours, ending now.
            Read when `windows` is empty.
        last_days: A single trailing window of this many days, ending now. Read
            when `windows` and `last_hours` are both empty.
        windows: Explicit windows, [[startISO, endISO], ...]; a missing or empty
            end means now. Takes precedence over the trailing windows above.
        node_types: Filter to "topic"/"fact"/"inference".
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.query_changes",
        lambda: tools.query_changes(
            windows=_resolve_windows(
                datetime.now(UTC),
                last_hours=last_hours,
                last_days=last_days,
                windows=windows,
            ),
            storage=deps["storage"],
            node_types=node_types,
        ),
        ctx,
        f"windows={len(windows or [])} last_hours={last_hours} last_days={last_days}",
        lambda r, m: f"changes={m.nodes_returned}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="find_nodes")
async def memory_find_nodes(
    ctx: Context,
    sourced_from: str | None = None,
    tagged_with_topic: str | None = None,
    variants_in: str | None = None,
    node_types: list[str] | None = None,
    status: str = "active",
    metacontexts: list[str] | None = None,
    limit: int = 50,
    expected_graph: str | None = None,
) -> str:
    """Find nodes connected to a source node or a topic node by graph traversal.

    Unlike search (vector similarity), this returns exactly the nodes linked to
    that node: find_nodes(sourced_from="ISSUES.md") returns everything that came
    from that document; find_nodes(tagged_with_topic="billing") returns nodes
    about billing. Every returned node carries its `metacontexts` label. Give
    exactly one of `sourced_from`, `tagged_with_topic` and `variants_in`.

    Use this for provenance and navigation. Use `reflect` to audit or tidy a graph.

    Args:
        sourced_from: A document id or its `source` name: return the nodes
            extracted from it. A publisher is linked to documents, not to nodes,
            so it is not a target here.
        tagged_with_topic: A Topic id or name — return nodes tagged with that concept.
        variants_in: A metacontext id: return where it departs from the
            metacontext it is based on. Each result is a fact standing in it
            with a `variant_of` edge to a fact standing in the base, and carries
            that base fact as `varies_from`. Refused when the metacontext has no
            base.
        node_types: Filter to "topic"/"fact"/"inference".
        status: Node status to list (default "active").
        metacontexts: Optional — the metacontexts to list from, as a list.
            Results are nodes standing in **any** of them, and no metacontext
            inherits another, exactly as on `search`. Every id must exist in
            this graph; one that does not resolve is refused rather than
            quietly narrowing the listing to the metacontexts that do. Scope
            this whenever the node you name is shared across worlds: a topic
            node created from a tag stands in every metacontext it is used from
            and gathers everything tagged with it, so an unscoped listing mixes
            a novel's claims with real ones. The filter runs before `limit`, so a full
            page is a full page of what you asked for. A named metacontext that
            builds on another appears in `metacontext_bases`.
        limit: Maximum nodes to return.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.find_nodes",
        lambda: tools.find_nodes(
            storage=deps["storage"],
            sourced_from=sourced_from,
            tagged_with_topic=tagged_with_topic,
            variants_in=variants_in,
            node_types=node_types,
            status=status,
            metacontexts=metacontexts,
            limit=limit,
        ),
        ctx,
        (
            f"sourced_from={sourced_from} tagged_with_topic={tagged_with_topic} "
            f"variants_in={variants_in}"
        ),
        lambda r, m: f"nodes={m.nodes_returned}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="list_sources")
async def memory_list_sources(
    ctx: Context,
    expected_graph: str | None = None,
    name_contains: str | None = None,
    max_results: int | None = None,
) -> str:
    """Discover the distinct source/origin nodes in the active graph.

    Returns the documents nodes are `sourced_from`, plus publishing entities,
    each with how many nodes reference it, so you can see what exists. The
    documents are what find_nodes(sourced_from=...) takes; a publisher is
    linked to documents rather than to nodes.

    Args:
        name_contains: Only show sources whose names contain this text.
            Capitalisation does not matter.
        max_results: Show at most this many matching sources, most cited first.
            Choose at least 1. If more match, `truncated` is true.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.list_sources",
        lambda: tools.list_sources(
            storage=deps["storage"], name_contains=name_contains, max_results=max_results
        ),
        ctx,
        "",
        lambda r, m: f"sources={len(r['sources'])}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="list_relations")
async def memory_list_relations(
    ctx: Context,
    expected_graph: str | None = None,
    name_contains: str | None = None,
    max_results: int | None = None,
) -> str:
    """Discover the distinct user-defined relationship labels in the active graph.

    Returns each label with its kind (relationship/attribution) and usage count —
    useful before coining a new label or proposing consolidations. Each label
    also carries the standing relation verdicts that name it — the other label,
    the verdict, the reason, who judged it and when — so a pair reflect no
    longer nominates can be read back rather than re-asked.

    Args:
        name_contains: Only show labels that contain this text.
            Capitalisation does not matter.
        max_results: Show at most this many matching labels, most used first.
            Choose at least 1. If more match, `truncated` is true.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.list_relations",
        lambda: tools.list_relations(
            storage=deps["storage"], name_contains=name_contains, max_results=max_results
        ),
        ctx,
        "",
        lambda r, m: f"relations={len(r['relations'])}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="describe_relation")
async def memory_describe_relation(
    name: str,
    description: str,
    ctx: Context,
    kind: str = "relationship",
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Say what one of this graph's relationship labels means here.

    Guidance the next agent reads before coining a label, free to say "in
    the Court context this means X; for corporate contracts use Y". Nothing
    enforces it — it describes the shared label, not any one edge.

    Refused for a label no edge in this graph carries, and for a `kind` the
    edges do not carry: the kind decides whether retrieval follows the edge, so
    it is set by use and only mirrored here.

    Args:
        name: The relation label, exactly as edges carry it.
        description: What this graph means by it. Blank leaves existing prose
            alone rather than clearing it.
        kind: "relationship" or "attribution" — must match what the edges carry.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.describe_relation"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.describe_relation",
        lambda: tools.describe_relation(
            name=name,
            storage=deps["storage"],
            description=description,
            kind=kind,
            judge=judge,
        ),
        ctx,
        f"name={name[:50]}",
        lambda r, m: "described" if r.get("described") else "refused",
        expected_graph=expected_graph,
    )


@mcp.tool(name="archive")
async def memory_archive(
    ctx: Context,
    max_age_days: int = 90,
    expected_graph: str | None = None,
) -> str:
    """Find and export old superseded/merged nodes for cold storage.

    Does NOT delete nodes — only exports them in a serializable format.

    Args:
        max_age_days: Minimum days since supersession/merge for archival.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.archive",
        lambda: tools.archive(
            storage=deps["storage"],
            max_age_days=max_age_days,
        ),
        ctx,
        f"max_age={max_age_days}d",
        lambda r, m: f"archived={r['nodes_archived']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="restore")
async def memory_restore(
    ctx: Context,
    archive_data: dict | None = None,
    node_ids: list[str] | None = None,
    sourced_from: str | None = None,
    validity: list[dict] | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Bring nodes back — from an archive, or when a retired claim is true again.

    Two uses. Pass `archive_data` to reverse an `archive` sweep or reimport
    cold storage. Pass `node_ids` to **reactivate** a claim a new source says is
    true again: this is how you record the `recurs` verdict from
    check_conflicts, where a candidate whose status is `historical` says the
    same thing your new fact does. Labour out of government in 2010 and back in
    2024 is one claim recurring — reactivate it rather than storing a second
    node that says what the first one said.

    A node whose status is `corrected` cannot come back. It was retired for
    being *wrong*, and there is no evidence that makes a past error un-happen;
    if the graph now says otherwise, supersede the correction instead.

    Args:
        archive_data: The archive dict (as returned by archive).
        node_ids: Nodes to reactivate by id. Anything already active is skipped.
        sourced_from: **Required when reactivating a `historical` node** — the
            document id that asserts the claim again. A claim the graph states
            but cannot attribute is exactly what this system exists not to
            produce. It gets a new `sourced_from` edge, written in the same
            transaction as the reactivation; the node's earlier provenance and
            its lineage record are left untouched.
        validity: What that document says about *when* the claim is true again,
            in the same form `store_decomposition` takes. Omit it when the
            document gives no dates — the common case, and better than a guess.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.restore"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.restore",
        lambda: tools.restore(
            storage=deps["storage"],
            archive_data=archive_data,
            node_ids=node_ids,
            sourced_from=sourced_from,
            validity=validity,
            judge=judge,
        ),
        ctx,
        f"nodes={_length((archive_data or {}).get('nodes', []))} reactivate={len(node_ids or [])}",
        lambda r, m: f"restored={r['nodes_restored']}",
        expected_graph=expected_graph,
    )


# --- Timeline tools ---


@mcp.tool(name="create_timeline")
async def memory_create_timeline(
    name: str,
    ctx: Context,
    description: str = "",
    reference_time: str | None = None,
    expected_graph: str | None = None,
) -> str:
    """Create a new timeline for tracking temporal relationships.

    Args:
        name: Name of the timeline (e.g., "History of AI").
        description: Optional description.
        reference_time: ISO-8601 instant that counts as this timeline's
            "now" — set it for a fictional or historical timeline whose present
            is not today ("the novel opens in May 1897"). Leave it unset for a
            timeline that tracks real time; that is not the same as passing
            today's date, which would freeze its present at this moment.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.create_timeline",
        lambda: tools.create_timeline(
            name=name,
            storage=deps["storage"],
            description=description,
            reference_time=_parse_utc(reference_time) if reference_time else None,
        ),
        ctx,
        f"name={name} reference_time={reference_time}",
        lambda r, m: f"id={r['timeline_id']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="set_reference_time")
async def memory_set_reference_time(
    timeline_id: str,
    ctx: Context,
    reference_time: str | None = None,
    expected_graph: str | None = None,
) -> str:
    """Set or clear a timeline's "now".

    A timeline's reference time is what a reader centres on and measures past
    and future against. Set it once you know when a fictional or historical
    timeline is anchored — that is usually after ingesting enough of the source
    to say, which is why this is separate from create_timeline.

    Args:
        timeline_id: The timeline to anchor.
        reference_time: ISO-8601 instant. **Omit to clear it**, returning the
            timeline to real time.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.set_reference_time",
        lambda: tools.set_reference_time(
            timeline_id=timeline_id,
            storage=deps["storage"],
            reference_time=_parse_utc(reference_time) if reference_time else None,
        ),
        ctx,
        f"timeline={timeline_id} reference_time={reference_time}",
        lambda r, m: f"reference_time={r['reference_time']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="add_timepoint")
async def memory_add_timepoint(
    timeline_id: str,
    ctx: Context,
    start: str | None = None,
    end: str | None = None,
    label: str | None = None,
    recurrence_id: str | None = None,
    occurrence_start: str | None = None,
    expected_graph: str | None = None,
) -> str:
    """Add a timepoint to a timeline, by its dates or as one occurrence of a rule.

    A timepoint is one of three kinds, and the response says which it turned out
    to be: an **instant** (`start` alone), an **interval** (`start` and `end`),
    or a **vague** point (`label` alone, "during the Renaissance"), which has no
    place on the axis until something orders it. The kind is read off the dates,
    so it is not something to pass in. Dated points are kept in order of start.

    An `end` with no `start` is refused, because `start` is where the mark goes,
    and so is a point with neither a date nor a label.

    **To put one occurrence of a recurrence on the timeline**, pass
    `recurrence_id` and `occurrence_start` instead of dates. The rule says when
    the occurrence is, so the point takes its dates and its words from the rule.
    Do this when a fact is about that one occurrence ("the 1897 service was
    moved to the hall"); a fact true of every occurrence links to the rule
    instead. Asking twice gives the same point back.

    Adding a **dated** point re-checks the timeline's stated order, because a
    new date can contradict an order a source asserted. Any contradiction that
    opens comes back in `temporal_contradictions`; the point is still added.

    Args:
        timeline_id: The timeline to add to.
        start: Optional ISO datetime string for the start.
        end: Optional ISO datetime string for the end (for intervals).
        label: Optional descriptive label (e.g., "during the Renaissance").
        recurrence_id: The rule this point is one occurrence of, from
            `add_recurrence` or `query_timeline`.
        occurrence_start: ISO datetime — which occurrence, named by the start
            the rule gives it. `query_timeline` reports it beside every
            occurrence. For an occurrence that moved, this is still the start
            the rule gave, and the point lands on the date it moved to.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.add_timepoint",
        lambda: tools.add_timeline_timepoint(
            timeline_id=timeline_id,
            storage=deps["storage"],
            start=_parse_utc(start) if start else None,
            end=_parse_utc(end) if end else None,
            label=label,
            recurrence_id=recurrence_id,
            occurrence_start=_parse_utc(occurrence_start) if occurrence_start else None,
        ),
        ctx,
        f"timeline={timeline_id}",
        lambda r, m: f"tp={r['timepoint_id']} kind={r['kind']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="query_timeline")
async def memory_query_timeline(
    timeline_id: str,
    ctx: Context,
    target: str | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
    k: int = 5,
    between: list[str] | None = None,
    before: str | None = None,
    after: str | None = None,
    basis: str = "all",
    include_contested: bool = True,
    include_recurrences: bool = True,
    occurrence_cap: int | None = None,
    next_after: str | None = None,
    expected_graph: str | None = None,
) -> str:
    """Query timepoints on a timeline, by date or by stated order.

    Find nearest to a target datetime, get all in a range, or ask what the
    order puts before, after or between named points. Passing none of them
    returns every point on the timeline.

    Each returned point carries its `kind`: `instant`, `interval`, or `vague`
    for one that only a label places. A range query answers in chronological
    order and includes intervals that began before the window and were still
    running when it opened. Vague points have no coordinate, so a range or
    nearest query leaves them out, but the ordering modes answer for them and
    give them `earliest` and `latest` where the order could derive a position.

    `contested` on a point means the order around it is in dispute, which is a
    statement about the order and not about the point's date: a contested point
    keeps any date it has and gets no derived position. The response also
    carries the timeline's `reference_time`, its own "now", which is null when
    it follows the clock.

    **Occurrences of recurrence rules are computed into the answer**, marked
    with the rule they came from, the `occurrence_start` that names them, and
    `materialised_id`, which is null until something has made that occurrence a
    point of its own. A range query enumerates each rule inside the window, a
    nearest query gives the nearest occurrence of each, and a query with no
    window gives the next one after this timeline's present, so a timeline
    anchored in May 1897 answers in 1897.

    **Every point and every occurrence names the facts attached to it.**
    `linked` lists what was dated to that point. On an occurrence,
    `linked_via_rule` lists what was linked to the rule, which holds at every
    occurrence and so repeats down the answer, and `linked` lists what was
    attached to that occurrence alone, which is possible only once it is
    materialised. The two lists stay apart: only `linked` says anything about
    that one date. Retired facts and retired links are left out, and a
    cancelled occurrence is absent altogether.

    Args:
        timeline_id: The timeline to query.
        target: ISO datetime — find k nearest timepoints to this.
        range_start: ISO datetime — start of range query.
        range_end: ISO datetime — end of range query.
        k: Number of nearest results (default 5).
        between: Two timepoint ids — the points the order puts after the first
            and before the second. A point that neither reaches is not between
            them.
        before: A timepoint id — the points the order puts before it.
        after: A timepoint id — the points the order puts after it.
        basis: "all" (default) or "stated". "stated" builds the order from what
            sources said in words, leaving out what a judge read off tense or
            context. Ask for it when two accounts disagree and you want to see
            only what was actually asserted.
        include_contested: Pass false to leave out points whose order is in
            dispute.
        include_recurrences: Pass false to leave out computed occurrences and
            answer from stored points alone.
        occurrence_cap: How many occurrences of one rule to return, at most.
            There is a ceiling, and asking for more than it gets the ceiling:
            a rule can produce occurrences without end, and the response says
            `truncated` per rule with the window it did cover.
        next_after: ISO datetime — measure "the next occurrence" from this
            moment instead of from the timeline's own present.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.query_timeline",
        lambda: tools.query_timeline(
            timeline_id=timeline_id,
            storage=deps["storage"],
            target=_parse_utc(target) if target else None,
            range_start=_parse_utc(range_start) if range_start else None,
            range_end=_parse_utc(range_end) if range_end else None,
            k=k,
            between=between,
            before=before,
            after=after,
            basis=basis,
            include_contested=include_contested,
            include_recurrences=include_recurrences,
            occurrence_cap=occurrence_cap,
            next_after=_parse_utc(next_after) if next_after else None,
        ),
        ctx,
        f"timeline={timeline_id}",
        lambda r, m: f"timepoints={m.nodes_returned}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="order_timepoints")
async def memory_order_timepoints(
    timeline_id: str,
    pairs: list[dict],
    source_id: str,
    basis: str,
    ctx: Context,
    because: str | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Record that a source says these timepoints came in this order.

    This is how a point nobody dated gets a place in time: "the fire came before
    the flood" from a source that dated neither still puts the fire between
    whatever the flood comes after and whatever it comes before.

    Nothing here lets the graph assert an order no source stated. The source
    says it, you record that it said it, and `basis` says which of those two it
    was.

    Recording an order that cannot hold does not fail the call. The graph keeps
    both sides of the disagreement and opens a temporal contradiction, which
    comes back in the response and which `reflect` will nominate until a judge
    answers it with `resolve_temporal_contradiction`.

    Args:
        timeline_id: The timeline the points sit on.
        pairs: The orderings this source states, each
            `{"earlier_id": ..., "later_id": ...}`. A list rather than one pair
            because a source that states an order usually states several at
            once, and one reading of one source is one judgment.
        source_id: The document or node that asserts the order. The source says;
            you read the source and decided that it said this, and the two are
            different people.
        basis: "stated" or "inferred", with no default. "stated" means the
            source says the order in words. "inferred" means you read it off
            tense or context. A source that narrates the fire and then the flood
            has not stated which came first: narrative order is not
            chronological order.
        because: One line on how you read the source, optional.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.order_timepoints"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.order_timepoints",
        lambda: tools.order_timepoints(
            timeline_id=timeline_id,
            storage=deps["storage"],
            pairs=pairs,
            source_id=source_id,
            basis=basis,
            because=because,
            judge=judge,
        ),
        ctx,
        f"timeline={timeline_id} pairs={len(pairs)}",
        lambda r, m: (
            f"refused timeline={timeline_id}"
            if not r["ordered"]
            else f"pairs={len(r['pairs'])} contradictions={len(r['temporal_contradictions'])}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="resolve_temporal_contradiction")
async def memory_resolve_temporal_contradiction(
    timeline_id: str,
    contradiction_id: str,
    verdict: str,
    because: str,
    ctx: Context,
    constraint_id: str | None = None,
    point_id: str | None = None,
    constraints_to_move: list[str] | None = None,
    nodes_to_move: list[str] | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Answer a temporal contradiction: two orderings that cannot both hold.

    Three verdicts, and `because` is required for all of them because the
    sentence is the judgment.

    **retire_constraint** — one source's assertion should not be believed. The
    three real reasons are that the source was misread, that the source is
    unreliable, or that the order it gives is narrative rather than
    chronological. Needs `constraint_id`.

    **not_the_same_event** — both sources are right, and the point is really two
    events. A new point takes the original's label, the constraints you name
    move to it, and so do the facts you name. Needs `point_id` and
    `constraints_to_move`.

    **hold** — the sources genuinely disagree and nothing you have settles it.
    The contradiction stays open and the point stays contested, but reflect
    stops nominating it until a new constraint touching one of its points
    arrives. That is what a hold waits for: a new dated point alone does not
    lift it, and nothing reopens it on a schedule.

    Nothing is deleted and nothing is edited in place. A constraint that moves
    is retired and a fresh one written, linked to it.

    Args:
        timeline_id: The timeline holding the contradiction.
        contradiction_id: Which contradiction you are answering, from
            `query_timeline`, `reflect`, or the response that opened it.
        verdict: "retire_constraint", "not_the_same_event", or "hold".
        because: Why. Required, and it is the judgment rather than a note about
            it.
        constraint_id: For retire_constraint, the constraint you are
            withdrawing.
        point_id: For not_the_same_event, the point that is really two events.
        constraints_to_move: For not_the_same_event, the constraints that follow
            the new point.
        nodes_to_move: For not_the_same_event, the facts whose date moves to the
            new point. Facts move one by one, by your decision: a fact's date is
            part of what it claims. Anything you do not name stays where it is.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx,
        expected_graph,
        judge_token=judge_token,
        tool_name="epimemer.resolve_temporal_contradiction",
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.resolve_temporal_contradiction",
        lambda: tools.resolve_temporal_contradiction(
            timeline_id=timeline_id,
            storage=deps["storage"],
            contradiction_id=contradiction_id,
            verdict=verdict,
            because=because,
            constraint_id=constraint_id,
            point_id=point_id,
            constraints_to_move=constraints_to_move,
            nodes_to_move=nodes_to_move,
            judge=judge,
        ),
        ctx,
        f"timeline={timeline_id} contradiction={contradiction_id} verdict={verdict}",
        lambda r, m: (
            f"refused contradiction={contradiction_id}"
            if not r["resolved"]
            else f"verdict={verdict} live_again={len(r['returned_to_live'])}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="merge_timepoints")
async def memory_merge_timepoints(
    timeline_id: str,
    survivor_id: str,
    merged_id: str,
    because: str,
    ctx: Context,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Two timepoints are one moment: fold one into the other.

    Extraction makes one point per distinct phrase, so "the launch" and "the
    go-live" out of two documents are two marks for one event. This says they
    are one. Every constraint naming the retired point moves to the survivor,
    and every fact dated to it moves as well: a merge asserts the two are one,
    so every fact about either is a fact about it.

    Refused when a live constraint orders the two against each other. A source
    that said one came before the other said they are not one moment, and that
    constraint has to be retired with a reason first.

    Args:
        timeline_id: The timeline holding both points.
        survivor_id: The point that stays.
        merged_id: The point that retires into it. It is kept, marked with the
            survivor it became, and takes no further part in queries.
        because: Why these are one moment. Required.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.merge_timepoints"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.merge_timepoints",
        lambda: tools.merge_timepoints(
            timeline_id=timeline_id,
            storage=deps["storage"],
            survivor_id=survivor_id,
            merged_id=merged_id,
            because=because,
            judge=judge,
        ),
        ctx,
        f"timeline={timeline_id} {merged_id}->{survivor_id}",
        lambda r, m: (
            f"refused merge={merged_id}"
            if not r["merged"]
            else f"survivor={survivor_id} links={len(r['links_written'])}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="add_recurrence")
async def memory_add_recurrence(
    timeline_id: str,
    label: str,
    ctx: Context,
    duration: str | None = None,
    anchor: str | None = None,
    period: str | None = None,
    rrule: str | None = None,
    bounds_start: str | None = None,
    bounds_end: str | None = None,
    source_id: str | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Record a rule for something that happens over and over.

    A market every seventh day, a service every Sunday, a festival on the second
    Tuesday of each month. The rule is stored once and its occurrences are
    worked out when someone asks, so nothing here writes a list of dates that
    could later disagree with the rule that made them.

    Two kinds of rule, and one call gives exactly one of them:

    **By arithmetic** — `anchor` and `period`. "Every third day from the
    founding" needs no calendar, so this works on an invented timeline as well
    as a real one.

    **By the calendar** — `rrule`, an RFC 5545 string such as
    `DTSTART:18900105T090000Z\\nRRULE:FREQ=MONTHLY;BYDAY=2TU`. Use it for
    anything said in months and weekdays.

    A fact can attach at two levels, and they mean different things. Linked to
    the **rule**, it holds at every occurrence ("the service is at the parish
    church"). Linked to **one occurrence**, which `add_timepoint` materialises,
    it is about that one ("the 1897 service was moved to the hall").

    The response previews the first few occurrences. Read it: an rrule string is
    easy to mistype in a way that still parses, and the preview is where that
    shows up.

    Args:
        timeline_id: The timeline the rule belongs to.
        label: What the recurrence is called, in the source's words
            ("the Sunday service", "market day").
        duration: How long one occurrence lasts, as ISO-8601 ("PT1H", "P3D") or
            a number of seconds. Omit it for something instantaneous.
        anchor: ISO datetime — one occurrence the arithmetic counts from. Every
            other occurrence is a whole number of periods from it, before or
            after.
        period: How long between occurrences, ISO-8601 or seconds.
        rrule: An RFC 5545 recurrence rule, instead of anchor and period.
        bounds_start: ISO datetime — the first occurrence, if the source says
            when the pattern began.
        bounds_end: ISO datetime — the last one. To end a rule later, use
            `end_recurrence`, which keeps the history of what was thought before.
        source_id: The document or node that says this recurs. The source says;
            you read the source and decided that it said this.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.add_recurrence"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.add_recurrence",
        lambda: tools.add_recurrence(
            timeline_id=timeline_id,
            storage=deps["storage"],
            label=label,
            duration=_parse_duration(duration) if duration else timedelta(0),
            anchor=_parse_utc(anchor) if anchor else None,
            period=_parse_duration(period) if period else None,
            rrule=rrule,
            bounds_start=_parse_utc(bounds_start) if bounds_start else None,
            bounds_end=_parse_utc(bounds_end) if bounds_end else None,
            source_id=source_id,
            judge=judge,
        ),
        ctx,
        f"timeline={timeline_id} label={label}",
        lambda r, m: (
            f"refused timeline={timeline_id}"
            if not r["added"]
            else f"recurrence={r['recurrence_id']} preview={len(r['preview'])}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="end_recurrence")
async def memory_end_recurrence(
    timeline_id: str,
    recurrence_id: str,
    because: str,
    ctx: Context,
    ends_at: str | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Say when a recurrence stopped applying.

    The rule is not retired and nothing is overwritten. "Christmas is 24 to 26
    December, annually" never stops being true, so a rule has no lifecycle: what
    a later reading changes is where it ends.

    Each change is appended and the most recent one is in force, so a second
    correction shows what it corrected: "we thought it stopped in 1990, then
    learned it was 1993" reads as two entries rather than as one answer that
    quietly replaced another. The response gives the whole history.

    Args:
        timeline_id: The timeline holding the rule.
        recurrence_id: The rule that stopped.
        because: What says so. Required, and it is the judgment rather than a
            note about it.
        ends_at: ISO datetime of the last occurrence. Omit it to say the rule
            has no end after all, which is how an end recorded in error is
            taken back.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx, expected_graph, judge_token=judge_token, tool_name="epimemer.end_recurrence"
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.end_recurrence",
        lambda: tools.end_recurrence(
            timeline_id=timeline_id,
            storage=deps["storage"],
            recurrence_id=recurrence_id,
            ends_at=_parse_utc(ends_at) if ends_at else None,
            because=because,
            judge=judge,
        ),
        ctx,
        f"timeline={timeline_id} recurrence={recurrence_id} ends_at={ends_at}",
        lambda r, m: (
            f"refused recurrence={recurrence_id}"
            if not r["ended"]
            else f"ends={r['effective_end']} changes={len(r['bound_changes'])}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="record_recurrence_exception")
async def memory_record_recurrence_exception(
    timeline_id: str,
    recurrence_id: str,
    occurrence_start: str,
    kind: str,
    ctx: Context,
    moved_to: str | None = None,
    source_id: str | None = None,
    because: str | None = None,
    expected_graph: str | None = None,
    judge_token: str | None = None,
) -> str:
    """Record one occurrence that did not happen, or happened at another time.

    Without this, a rule that held except for one year would force a choice
    between recording something false and abandoning the rule to write every
    occurrence by hand. The second is worse: the recurrence is then lost.

    A **moved** occurrence keeps the start the rule gave it as its identity and
    is reported at its new date, so materialising it before and after the move
    gives one point rather than two.

    Args:
        timeline_id: The timeline holding the rule.
        recurrence_id: The rule this occurrence belongs to.
        occurrence_start: ISO datetime — which occurrence, named by the start
            the rule gives it, as `query_timeline` reports it. A start the rule
            does not produce is refused.
        kind: "cancelled" for one that did not happen, "moved" for one that
            happened at another time.
        moved_to: ISO datetime — where a moved occurrence actually was.
            Required for "moved".
        source_id: The document or node that says so.
        because: One line on how you read the source, optional.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
        judge_token: The token your `claim_agent` returned, so this write is credited to
            your judge.
    """
    deps = ctx.lifespan_context
    judge, refused = await _judge_for_write(
        ctx,
        expected_graph,
        judge_token=judge_token,
        tool_name="epimemer.record_recurrence_exception",
    )
    if refused is not None:
        return refused
    return await _run_with_timeout(
        "epimemer.record_recurrence_exception",
        lambda: tools.record_recurrence_exception(
            timeline_id=timeline_id,
            storage=deps["storage"],
            recurrence_id=recurrence_id,
            occurrence_start=_parse_utc(occurrence_start),
            kind=kind,
            moved_to=_parse_utc(moved_to) if moved_to else None,
            source_id=source_id,
            because=because,
            judge=judge,
        ),
        ctx,
        f"timeline={timeline_id} recurrence={recurrence_id} {kind}={occurrence_start}",
        lambda r, m: (
            f"refused recurrence={recurrence_id}"
            if not r["recorded"]
            else f"recurrence={recurrence_id} kind={kind}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="create_timelink")
async def memory_create_timelink(
    node_id: str,
    timeline_id: str,
    ctx: Context,
    timepoint_id: str | None = None,
    recurrence_id: str | None = None,
    expected_graph: str | None = None,
) -> str:
    """Link a node to one timepoint, or to a recurrence rule, on a timeline.

    A fact attaches at one of two levels. Give `timepoint_id` for a fact about
    one moment, or `recurrence_id` for one that holds at every occurrence of a
    rule, such as "market day is held in the square". Exactly one of the two.

    For a point the response names its `kind`, the bounds the stated order
    derived for it, and whether it is contested, so a fact just dated can be
    checked against what it was dated to without a second call. Linking to a
    contested point is fine: what is in dispute is where the point sits, not the
    fact's relation to it. For a rule the response names the rule's label and
    the bounds it is in force between.

    Args:
        node_id: The node to link.
        timeline_id: The timeline holding the timepoint or the rule.
        timepoint_id: The one timepoint the fact is about.
        recurrence_id: The rule the fact holds at every occurrence of.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.create_timelink",
        lambda: tools.create_timelink(
            node_id=node_id,
            timeline_id=timeline_id,
            timepoint_id=timepoint_id,
            recurrence_id=recurrence_id,
            storage=deps["storage"],
        ),
        ctx,
        f"{node_id}->{timeline_id}:{timepoint_id or recurrence_id}",
        lambda r, m: (
            f"edge={r['edge_id']} recurrence={r['recurrence_id']}"
            if r["level"] == "recurrence"
            else f"edge={r['edge_id']} kind={r['kind']}"
        ),
        expected_graph=expected_graph,
    )


# --- Metacontext tools ---


@mcp.tool(name="create_metacontext")
async def memory_create_metacontext(
    content: str,
    ctx: Context,
    description: str = "",
    metacontext_id: str | None = None,
    based_on: str | None = None,
    diverges: dict | None = None,
    expected_graph: str | None = None,
) -> str:
    """Create a new metacontext for epistemic framing.

    Metacontexts disambiguate different takes, sources, or interpretations.
    Examples: "Real historical events", "World of Darkness universe",
    "Reporting by the BBC".

    Args:
        content: Short name for the metacontext.
        description: Optional longer explanation.
        metacontext_id: An id to create it under, instead of a minted one. Use
            `the-real` for the metacontext holding real-world claims — that is the
            conventional name every graph should use for it, so that two graphs
            do not end up with the same metacontext under two strings. It is an
            ordinary metacontext in every other respect, and a graph has to create it
            once before anything can be ingested into it. Re-creating an
            existing id replaces its prose and keeps its base unless `based_on`
            is passed.
        based_on: The id of a metacontext this one builds on: an alternate
            history based on `the-real`, a sequel's world based on the
            original's. One base per metacontext. Nothing flows along it: a
            search scoped to this metacontext returns only what stands in it,
            and reports the base so you can name both when you want the shared
            history.
        diverges: Where this metacontext parts from its base, as a date
            (`{"instant_kind": "precise", "at": "1990-01-01"}`) or a named
            moment (`{"instant_kind": "named", "label": "the late 1980s"}`).
            The base's claims hold here only up to it. Needs `based_on`.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.create_metacontext",
        lambda: tools.create_metacontext(
            content=content,
            storage=deps["storage"],
            description=description,
            metacontext_id=metacontext_id,
            based_on=based_on,
            diverges=diverges,
        ),
        ctx,
        f"content={content[:50]} based_on={based_on}",
        lambda r, m: f"id={r['metacontext_id']}",
        expected_graph=expected_graph,
    )


@mcp.tool(name="set_metacontext_base")
async def memory_set_metacontext_base(
    metacontext_id: str,
    ctx: Context,
    base_id: str | None = None,
    diverges: dict | None = None,
    expected_graph: str | None = None,
) -> str:
    """Set, replace or withdraw the metacontext an existing one builds on.

    A metacontext can share its history with another up to a point: a fictional
    world that follows real history until it diverges. One base per
    metacontext, so setting one replaces the last. Nothing flows along it, and
    no judge is needed: like creating the metacontext, this is structure rather
    than a claim. The response's `replaced` names the base this replaced.

    Args:
        metacontext_id: The metacontext whose base you are setting.
        base_id: The metacontext it builds on. Leave it out to withdraw the
            base. A metacontext cannot build on itself, and a base that already
            builds on this metacontext, directly or through others, is refused
            as a cycle.
        diverges: Where the two part, as a date
            (`{"instant_kind": "precise", "at": "1990-01-01"}`) or a named
            moment (`{"instant_kind": "named", "label": "the late 1980s"}`).
            The base's claims hold here only up to it. Needs `base_id`.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.set_metacontext_base",
        lambda: tools.set_metacontext_base(
            metacontext_id=metacontext_id,
            storage=deps["storage"],
            base_id=base_id,
            diverges=diverges,
        ),
        ctx,
        f"metacontext_id={metacontext_id} base_id={base_id}",
        lambda r, m: (
            f"metacontext={r['metacontext_id']} "
            f"based_on={r['based_on']['metacontext_id'] if r['based_on'] else None} "
            f"replaced={r['replaced']}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="get_metacontexts")
async def memory_get_metacontexts(
    node_id: str,
    ctx: Context,
    expected_graph: str | None = None,
) -> str:
    """Get all metacontexts associated with a node.

    Each carries `based_on`: the metacontext it builds on and where the two
    diverge, or null.

    Args:
        node_id: The node to get metacontexts for.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.get_metacontexts",
        lambda: tools.get_metacontexts_for_node(
            node_id=node_id,
            storage=deps["storage"],
        ),
        ctx,
        f"node={node_id}",
        lambda r, m: f"metacontexts={m.nodes_returned}",
        expected_graph=expected_graph,
    )


# --- Graph management tools ---


@mcp.tool(name="graph_stats")
async def epimemer_graph_stats(
    ctx: Context,
    expected_graph: str | None = None,
) -> str:
    """Summary statistics for the active knowledge graph.

    Returns total node and edge counts, a breakdown by node type
    (topic/fact/inference) and edge type, and metacontext/timeline totals.
    Use this to gauge how much is stored before searching or reflecting.

    Also reports stores_since_reflect against reflect_threshold for the active
    graph. When reflect_suggested is true, suggest running reflect to the user.
    reflect_threshold_overridden says whether that threshold was set for this
    graph via configure_reflection or comes from the server default.

    stores_since_backup, backup_threshold and backup_suggested say the same
    about backing the graph up. When backup_suggested is true, raise it with the
    user and call backup_graph if they agree.

    Args:
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.graph_stats",
        lambda: tools.graph_stats(
            storage=deps["storage"],
            default_reflect_threshold=deps["config"].reflect_threshold,
            default_backup_threshold=deps["config"].backup_threshold,
        ),
        ctx,
        "",
        lambda r, m: (
            f"nodes={r['total_nodes']} edges={r['total_edges']} "
            f"mc={r['metacontexts']} graph={r['graph']} "
            f"reflect={r['stores_since_reflect']}/{r['reflect_threshold']} "
            f"backup={r['stores_since_backup']}/{r['backup_threshold']}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="configure_reflection")
async def epimemer_configure_reflection(
    ctx: Context,
    threshold: int | None = None,
    expected_graph: str | None = None,
) -> str:
    """Set how many stores this graph takes before a reflect is suggested.

    The setting belongs to the active graph and persists — use it when one
    graph deserves a different rhythm from the server default (a scratchpad
    that should consolidate often, a reference graph that should not).

    To reflect sooner, just call reflect; to defer, raise the threshold. There
    is deliberately no way to zero the counter without reflecting, which would
    throw the signal away rather than postpone it.

    Args:
        threshold: Stores before a reflect is suggested (at least 1). Omit it
            to clear this graph's setting and follow the server default again.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.configure_reflection",
        lambda: tools.configure_reflection(
            storage=deps["storage"],
            threshold=threshold,
            default_threshold=deps["config"].reflect_threshold,
        ),
        ctx,
        f"threshold={threshold}",
        lambda r, m: (
            f"graph={r['graph']} threshold={r['reflect_threshold']} overridden={r['overridden']}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="configure_backup")
async def epimemer_configure_backup(
    ctx: Context,
    threshold: int | None = None,
    expected_graph: str | None = None,
) -> str:
    """Set how many stores this graph takes before a backup is suggested.

    configure_reflection for the other counter. The setting belongs to the
    active graph and persists — use it when one graph deserves a different
    rhythm from the server default (a scratchpad nobody would miss, a graph
    holding months of work).

    This cannot say **where** a backup goes. The destination is the server's,
    set by the user in EPIMEMER_BACKUP_DESTINATION, and backup_graph takes no
    path of its own.

    Args:
        threshold: Stores before a backup is suggested (at least 1). Omit it
            to clear this graph's setting and follow the server default again.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.configure_backup",
        lambda: tools.configure_backup(
            storage=deps["storage"],
            threshold=threshold,
            default_threshold=deps["config"].backup_threshold,
        ),
        ctx,
        f"threshold={threshold}",
        lambda r, m: (
            f"graph={r['graph']} threshold={r['backup_threshold']} overridden={r['overridden']}"
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="backup_graph")
async def epimemer_backup_graph(
    ctx: Context,
    expected_graph: str | None = None,
) -> str:
    """Write the active graph out as a bundle, to the destination the server
    was configured with.

    Call this when backup_suggested is true **and the user has agreed**, or
    when they ask for a backup. It takes no path: where a graph goes is the
    user's decision, made once in EPIMEMER_BACKUP_DESTINATION. If none is
    configured this refuses and says so — raise that with the user rather than
    looking for another way to write a file.

    The bundle holds everything except the vectors, which are recomputed on
    import. Restoring one is `epimemer graphs import`, a command the user runs.

    Returns where it was written and how many rows of each kind went into it,
    and zeroes the backup counter.

    Args:
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.backup_graph",
        lambda: tools.backup_graph(
            storage=deps["storage"],
            destination=resolve_backup_destination(deps["config"]),
            backup_keep=deps["config"].backup_keep,
            embedding_provider=deps["config"].embedding_provider,
            embedding_model_id=deps["config"].embedding_model_id,
            default_backup_threshold=deps["config"].backup_threshold,
        ),
        ctx,
        "",
        lambda r, m: (
            f"graph={r['graph']} status={r['status']}"
            + (f" to={r['written_to']}" if r.get("written_to") else "")
        ),
        expected_graph=expected_graph,
    )


@mcp.tool(name="list_graphs")
async def epimemer_list_graphs(
    ctx: Context,
) -> str:
    """List available knowledge graphs and show which is active.

    Each graph is an isolated knowledge base. Use use_graph to switch.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.list_graphs",
        lambda: tools.list_graphs(storage=deps["storage"]),
        ctx,
        "",
        lambda r, m: f"graphs={len(r['graphs'])} active={r['active_graph']}",
    )


def _client_identity(ctx: Context) -> tuple[str | None, str | None]:
    """The client's name and version from the MCP initialize handshake.

    Both None where there is no session, no handshake, or a client that sent no
    `clientInfo`; unknown is a value a seat can hold, never an error.
    """
    try:
        params = ctx.session.client_params
    except Exception:
        return None, None
    # The SDK model names the field `client_info`; `clientInfo` is only its
    # wire alias, so reading the alias off the object finds nothing.
    info = (
        getattr(params, "client_info", None) or getattr(params, "clientInfo", None)
        if params is not None
        else None
    )
    if info is None:
        return None, None
    name = getattr(info, "name", None)
    version = getattr(info, "version", None)
    return (name or None) if isinstance(name, str) else None, (
        (version or None) if isinstance(version, str) else None
    )


def _client_state_file(ctx: Context) -> str | None:
    """Where the model for this conversation is looked for, for a message."""
    config = ctx.lifespan_context["config"]
    if not config.client_session_id:
        return None
    path = client_state.client_state_path(
        client_state.client_state_dir(config.client_state_dir), config.client_session_id
    )
    return str(path) if path is not None else None


def _mark_client_records_used(config: ServerConfig) -> None:
    """Mark this conversation's client state files as used now.

    Called on every tool call. Those files are offered for deletion once they
    have gone long enough unused, and a hook writes one only when a
    conversation starts, compacts, clears or switches model, so a conversation
    that goes on using Epimemer would otherwise come to look abandoned.
    """
    directory = client_state.client_state_dir(config.client_state_dir)
    records = client_state.read_client_records(directory, config.client_session_id)
    if records is not None:
        client_state.refresh_client_records(directory, records)


def _current_seat(ctx: Context) -> Seat:
    """The seat this call is made from, resolved now (REVIEW_MODE.md §2.6).

    Resolved afresh on every claim and every write, because the model and
    the conversation can change under a running server: a client hook
    rewrites the live record when the user switches model or runs `/clear`,
    and nothing else would tell the server. The conversation is the live
    record's where there is one, else the one the server was spawned in.
    """
    config = ctx.lifespan_context["config"]
    name, version = _client_identity(ctx)
    live = client_state.live_client_state(
        client_state.client_state_dir(config.client_state_dir), config.client_session_id
    )
    return Seat(
        session_id=live.session_id if live is not None else config.client_session_id,
        client_name=name,
        client_version=version,
        model=live.model if live is not None else None,
    )


def _with_seat(judge: JudgeRef, seat: Seat) -> dict:
    """A judge as the connection state stores it: the judge, and the seat it was claimed in.

    `JudgeRef` ignores the extra key on the way back in, so every reader that
    wants only the judge still gets exactly that.
    """
    return {**judge.model_dump(mode="json"), "seat": seat.model_dump(mode="json")}


def _changed_seat_refusal(stored: object, seat: Seat) -> str | None:
    """Why a write from this seat is refused, or None where the seat is unchanged.

    **Any difference refuses**, known to unknown and unknown to known
    included: the claim vouched for whoever sat in the seat it was made from,
    and a write from a different seat is somebody the user was never asked
    about. Stored state with no seat recorded reads as a seat where nothing was
    known, so it is held to the same comparison rather than let through.
    """
    if not isinstance(stored, dict):
        return None
    then = Seat.model_validate(stored.get("seat") or {})
    changes = seat_changes(then, seat)
    if not changes:
        return None
    return (
        "; ".join(changes) + " since this judge was claimed; this write was refused; call "
        "claim_agent again and the user will be asked which judge "
        + ("the new model is." if then.model != seat.model else "this seat is.")
    )


async def _approved_judge(ctx: Context, stored: object) -> JudgeRef | None:
    """A stored judge, re-checked against the graph this write lands in.

    **Approval is re-checked here, on every write.** `use_graph` checks too, and
    this is what keeps that from being a single point of failure: a
    revoked id, or a graph reached by any route that check missed, must not go
    on stamping decisions. A judge the active graph does not approve reads as
    *unknown* rather than raising — recording the name would assert an approval
    that no longer exists, and refusing would be the graph-level policy talking,
    which is not this function's to hold (§3.3).

    One function for both ways a write names a judge, the session binding and a
    token, so the two cannot come to disagree about what approval means.
    """
    if stored is None:
        return None
    judge = JudgeRef.model_validate(stored)
    if not await tools.judge_is_approved(ctx.lifespan_context["storage"], judge):
        _tool_logger.warning(
            "judge %r is not approved in graph %r; recording this write as "
            "unknown. Call claim_agent again.",
            judge.agent_id,
            ctx.lifespan_context["storage"].current_database,
        )
        return None
    return judge


async def _bound_judge(ctx: Context) -> JudgeRef | None:
    """The judge bound to this connection, or None if nothing has claimed one.

    Nothing claimed is genuinely no binding, so it reads as None rather than
    as an error: a graph switch must not fail over an identity feature the
    caller never used.

    This is the *most recent* claim on the connection, which is what a write
    carrying no `judge_token` is credited to.
    """
    return await _approved_judge(ctx, await _judge_state(ctx))


async def _judge_state(ctx: Context) -> object:
    """What this connection holds as its judge, before any approval check.

    Separated from `_bound_judge` because two callers want different things
    from it: a write wants a judge the active graph still approves, and the
    picker wants to report the binding as it stands. Both read it from here, so
    they cannot come to disagree about where the binding lives.

    Stored as JSON, the `JudgeRef` and its seat as a dict, and validated on the
    way out. It is per connection and never a module global: two connections
    must not be able to inherit each other's judge (`new_connection_state`).
    """
    return ctx.lifespan_context["connection_state"]["judge"]


async def _judge_tokens(ctx: Context) -> dict[str, dict]:
    """Every judge claimed on this connection, by the token that names the claim.

    One connection carries several agents: Claude Code gives a subagent the
    same MCP connection its parent is already using, so both claim here and a
    single binding can hold only the last of them. A token names one claim, so
    a write that carries one is credited to the judge that claimed it rather
    than to whoever claimed most recently.

    Per connection like the binding, and for the same reason: a token another
    connection could resolve would be a bearer credential for an identity the
    user approved for somebody else.
    """
    return dict(ctx.lifespan_context["connection_state"]["judge_tokens"])


async def _mint_judge_token(ctx: Context, judge: JudgeRef, seat: Seat) -> str:
    """Mint a token for this claim and remember which judge it names, and where.

    The seat the claim was made from is kept with it, so a write carrying the
    token from a different seat is refused (REVIEW_MODE.md §2.6).

    Opaque and random, because it travels out through the agent and back. A
    token derived from the judge would let an agent write as any judge whose id
    it could guess, which is the approval gate opened from the other side.

    Kept per claim rather than per connection: the point is that the agent that
    claimed first goes on writing as itself after its neighbour claims.
    """
    token = secrets.token_urlsafe(24)
    ctx.lifespan_context["connection_state"]["judge_tokens"][token] = _with_seat(judge, seat)
    return token


# What a write carrying a token nobody issued is told. It names the way out,
# because the agent reading it can do nothing else about it.
_UNKNOWN_JUDGE_TOKEN = (
    "judge_token is not one this session issued. Call claim_agent and pass the "
    "judge_token it returns on every write. A token names one claim on this "
    "connection, so one from another session, or from before a reconnect, "
    "cannot be resolved here. This write was refused rather than credited to "
    "whichever judge claimed most recently."
)


async def _bind_judge(ctx: Context, judge: JudgeRef | None, seat: Seat | None = None) -> None:
    """Bind (or clear) this connection's judge.

    The seat the claim was made from is stored with the judge, so a write
    relying on the binding from a different seat is refused. A binding stored
    without one is compared as a seat where nothing was known.
    """
    payload = None if judge is None else _with_seat(judge, seat or Seat())
    ctx.lifespan_context["connection_state"]["judge"] = payload


async def _confirmed_judge_here(ctx: Context) -> str | None:
    """The judge this connection has already had confirmed for the active graph.

    The cadence memo, for a seat that is not fully known. The picker goes up on
    every bind, which is what stops an already-approved id binding with nobody
    watching, and repeating the question for a claim this connection has
    already answered would train the user to dismiss it, so a re-claim of the
    same judge in the same graph is silent. A complete seat is decided instead
    by the confirmations persisted on the backend, so a reconnect in the same
    seat binds without asking (REVIEW_MODE.md §2.6); this memo dies with the
    process, and a reconnect from an incompletely known seat asks.

    **Keyed on the identity, never on the connection alone.** A memo meaning
    *this connection confirmed something* would let an agent be approved as one
    judge and then bind as another without a word.

    **The id, not a yes-or-no.** The proposal `claim_agent` receives is a
    handle, and only that tool can resolve it against this graph's judges, so
    the comparison has to happen there. Returning a boolean here would
    mean comparing a handle to an id and calling them equal.
    """
    confirmed = ctx.lifespan_context["connection_state"]["judge_confirmed"]
    return confirmed.get(ctx.lifespan_context["storage"].current_database)


async def _remember_judge_confirmed(ctx: Context, agent_id: str) -> None:
    """Record that the user confirmed `agent_id` for the active graph.

    Per graph rather than one value, because a connection that works across two
    graphs has answered two separate questions: approval is per graph, so a
    single slot would let the answer for one stand in for the other.
    """
    database = ctx.lifespan_context["storage"].current_database
    ctx.lifespan_context["connection_state"]["judge_confirmed"][database] = agent_id


async def _judge_for_write(
    ctx: Context,
    expected_graph: str | None = None,
    *,
    judge_token: str | None = None,
    tool_name: str,
) -> tuple[JudgeRef | None, str | None]:
    """The judge for this write, or the refusal to return instead of doing it.

    One gate for every write path, and the only place the per-graph
    require-a-judge policy is read (§3.3.1). A backend that refused on its own
    account would be a second home for the policy, and the two could differ
    without anybody noticing.

    **Which claim, when one connection carries several agents.** Claude Code
    hands a subagent the MCP connection its parent is already using, so both
    claim here and the session binding holds only whichever claimed last. The
    rule:

    - A `judge_token` this session issued is credited to that claim's judge,
      approval re-checked exactly as the binding's is, so a judge the active
      graph no longer approves reads as unknown either way.
    - A `judge_token` this session never issued **refuses the write**. It never
      falls back to the binding: falling back silently is the defect the token
      exists to close, and it would credit one agent's writes to another's
      judge.
    - No `judge_token` takes the session binding, which is the most recent
      claim. That is what every client did before tokens existed, and it still
      does it.

    **A write from a changed seat is refused** (REVIEW_MODE.md §2.6). The token
    and the binding both remember the seat their claim was made from, the
    conversation, the client and the model, and the seat is resolved again
    here on every write. Any difference refuses and names what changed, because
    the user vouched for whoever sat in the old seat. Reads are not gated.

    Absent and *permitted* is the default and not a degraded mode: the write
    goes through and records an unknown judge, which is what blank has always
    meant (§3.3).

    **Which graph, before who**. This runs in the tool body, so it would
    otherwise finish before `_run_with_timeout`'s gate ever ran — and everything
    it reads is graph state: the approved-agent list a bound judge is checked
    against, and the `require_judge` setting. On a wrong-graph call that is
    twice misleading. The agent is refused with *claim an agent* rather than
    *wrong graph*, which sends it to `claim_agent`; and the operator gets a
    warning that a judge *"is not approved in graph Y"* — a revocation that
    never happened, about a graph nobody meant to be in.

    Never a wrong write either way, since the boundary gate refuses afterwards.
    It is the messages that were wrong, and a guard that reads state it has not
    established it should be reading is a gap worth closing even where the
    consequence is only a bad sentence.

    `tools.wrong_graph` stays the single declaration — this is a second call
    site of one function, not a second policy, and the boundary keeps the
    backstop for the tools that never come through here.
    """
    # A refusal from here is the whole of the call, so its latency is the time
    # this check took, measured as the choke point measures a tool's, it
    # carries the stale-server warning the choke point would have added, and it
    # is written to the tool log here, under the name of the tool that asked.
    # The log line says whether a token came with the call and never the token.
    start = time.monotonic()
    deps = ctx.lifespan_context
    gate_input = f"judge_token={'absent' if judge_token is None else 'given'}"

    def refuse(error: str) -> tuple[None, str]:
        latency = _elapsed_ms(start)
        response = _error_response({"error": error}, latency, _stale_warning(deps))
        _log(
            tool_name,
            gate_input,
            "REFUSED",
            ResponseMeta(latency_ms=latency),
            response,
            error=error,
        )
        return None, response

    mismatch = tools.wrong_graph(deps["storage"], expected_graph)
    if mismatch is not None:
        result, meta = mismatch
        response = _build_response(result, meta, _elapsed_ms(start), _stale_warning(deps))
        # Logged and recorded as the boundary does its own wrong-graph refusal,
        # so the same refusal reads the same from a write as from a read.
        _log(tool_name, gate_input, _wrong_graph_summary(result, meta), meta, response)
        await _record_response(
            deps, tool_name, gate_input, response, meta, graph=result["active_graph"]
        )
        return None, response
    if judge_token is None:
        stored = await _judge_state(ctx)
    else:
        tokens = await _judge_tokens(ctx)
        if judge_token not in tokens:
            return refuse(_UNKNOWN_JUDGE_TOKEN)
        stored = tokens[judge_token]
    if stored is not None:
        refusal = _changed_seat_refusal(stored, _current_seat(ctx))
        if refusal is not None:
            return refuse(refusal)
    judge = await _approved_judge(ctx, stored)
    if judge is not None:
        return judge, None
    if not await tools.judge_required(
        deps["storage"], process_default=deps["config"].require_judge
    ):
        return None, None
    storage = deps["storage"]
    approved = await storage.get_approved_agent_ids()
    return refuse(
        tools.judge_required_reason(tools.approved_labels(approved, await storage.list_agents()))
    )


_NO_CHANNEL = tools.ApprovalOutcome(channel_available=False)
_DECLINED = tools.ApprovalOutcome()


def _prompt_opening(version: str, first_line: str) -> str:
    """The first line of a prompt the user reads, opening with the version.

    The user asked to see which Epimemer they are talking to while they are
    placing a judge. It goes before the question rather than after the prose
    because it is short and a terminal truncates the end of a long message
    rather than the start: put first it displaces nothing, put last it is the
    first thing lost.

    One helper for every prompt in the claim flow, so they cannot drift into a
    version on some and not the others, which a user reads as a difference
    between the prompts rather than as one server answering.
    """
    return f"Epimemer {version}. {first_line}"


def _proposal_label(agents: Sequence[Agent], proposed: str) -> str:
    """What to call the handle an agent proposed, in a prompt a person reads.

    A claim hands back an opaque key, and an agent that passes that key back on
    its next claim is proposing an id rather than a name. A user shown a UUID
    has nothing to recognise a judge by: one of them read
    `An agent proposing '5124f64a...' asks which judge it is` and picked the
    wrong judge. So the handle is resolved the way `claim_agent` resolves it, by
    key, by name, and by any key the judge used to be recorded under, and shown
    under the name the roster shows.

    A handle that resolves to nothing is shown as it came. A graph that has
    never seen it has no name to put in its place, which covers both a name
    nobody has claimed yet and a key from somewhere else.

    Every prompt that names the proposal goes through here, so none of them can
    drift into showing a key while the others show a name.
    """
    holder = tools.resolve_agent(agents, proposed)
    return tools.agent_name(holder) if holder is not None else proposed.strip()


async def _connection_judge_line(ctx: Context, proposed: str) -> str | None:
    """What this connection already judges as, for the user reading the prompt.

    One MCP connection carries several agents: Claude Code hands a subagent the
    connection the agent that spawned it is already using, and each of them
    claims. The prompt on its own says only that *an agent* is asking, so a
    user watching a subagent claim beside its parent could not tell which of
    the two the question came from. Naming the judge the connection holds gives
    them that, and says which of the two cases this is: a second agent arriving
    beside the first, or the first one claiming again.

    **The raw binding rather than `_bound_judge`.** The sentence reports
    what the connection holds, and a judge the active graph has stopped
    approving is still what it holds. Re-checking approval here would drop the
    line exactly where the user most needs to be told that something is odd.

    None where nothing has claimed yet, which is the ordinary first claim and
    calls for no sentence at all.
    """
    stored = await _judge_state(ctx)
    if stored is None:
        return None
    bound = JudgeRef.model_validate(stored)
    agents = await ctx.lifespan_context["storage"].list_agents()
    # Resolved the way `claim_agent` resolves the handle it is handed, so the
    # prompt and the claim behind it agree about when two handles are one judge.
    # An approved id nothing has claimed has no record to resolve, so it stands
    # in as its own key and its own name, which is what `approved_labels` shows.
    holder = tools.resolve_agent(agents, bound.agent_id)
    name = _proposal_label(agents, bound.agent_id)
    held = holder.id if holder is not None else bound.agent_id
    claimed = tools.resolve_agent(agents, proposed)
    claiming = claimed.id if claimed is not None else proposed.strip()
    already = f"This connection already judges as '{name}', so this is "
    if claiming.casefold() == held.casefold():
        return f"{already}a re-claim of the same judge."
    return f"{already}most likely a second agent beside it."


async def _elicit_judge_name(
    ctx: Context,
    proposed: str,
    description: str,
    *,
    first_line: str,
    empty_is_the_proposal: bool,
) -> tools.ApprovalOutcome:
    """The free-text half: type a name for a judge that does not exist yet.

    Kept off the common path, which is the point: free text is what let one
    keystroke mint a permanent second judge.

    **What comes back is a handle, not a decision to mint.** Typing the name of
    a judge that already exists joins it, because `claim_agent` resolves the
    answer the same way it resolves the proposal, which is right, and is the
    case this prompt used to get wrong.

    **A raise here is the elicitation-less client**, and it is reported as
    *unavailable* rather than as a refusal, because the two have opposite
    consequences for a judge the user already approved out of band.

    It names the judge this connection already holds for the same reason the
    picker does, and in the same words: a user told who is asking in one prompt
    and not the other learns to trust neither. The proposal is shown through
    `_proposal_label` for the same reason, so a handle that came in as a key
    reads as a name here too.

    `empty_is_the_proposal` says what an accepted but empty answer means, and
    the two callers below mean opposite things by it. Each says why.
    """
    already = await _connection_judge_line(ctx, proposed)
    try:
        answer = await ctx.elicit(
            _prompt_opening(ctx.lifespan_context["version"], first_line)
            + (f"\n{already}" if already else "")
            + f"\n\nA name can be changed later and the decisions follow it, "
            f"so it does not have to be right for ever.\n\nIt describes itself "
            f"as: {description}",
            response_type=str,
        )
    except Exception:
        _tool_logger.info("claim_agent: no elicitation channel to the user for '%s'", proposed)
        return _NO_CHANNEL
    if not isinstance(answer, AcceptedElicitation):
        return _DECLINED
    typed = (answer.data or "").strip()
    if typed:
        return tools.ApprovalOutcome(chosen=typed)
    if empty_is_the_proposal:
        # The handle goes back rather than the label shown, and `claim_agent`
        # resolves the two to the same judge.
        return tools.ApprovalOutcome(chosen=proposed)
    return _DECLINED


async def _elicit_new_judge_name(
    ctx: Context, proposed: str, description: str
) -> tools.ApprovalOutcome:
    """Name a new judge where no picker was drawn: an empty Accept takes the proposal.

    Reached only from the `except` arm of a picker, which is a client that
    cannot render a choice schema. Every picker in this flow now carries the
    proposed name on a line of its own, so where the choices did render the
    user takes the proposal by choosing it and this prompt is never put. Where
    they did not, its prompt offers the proposal and a bare Accept is the only
    gesture such a client has left for *yes, that name*: reading an empty
    answer as a blank name would refuse what the user just approved.
    """
    agents = await ctx.lifespan_context["storage"].list_agents()
    label = _proposal_label(agents, proposed)
    return await _elicit_judge_name(
        ctx,
        proposed,
        description,
        first_line=f"Name the new judge. Accept to use '{label}', or type another name.",
        empty_is_the_proposal=True,
    )


async def _elicit_typed_judge_name(
    ctx: Context, proposed: str, description: str
) -> tools.ApprovalOutcome:
    """Name a new judge after the user chose to type one: an empty answer declines.

    Reached from the entry that asks for a typed name in either picker, *Type
    another name* where the graph has no judges yet and *a new judge, with a
    name you type* where it has, so the proposal was on the screen a moment ago
    and the user passed it over, or it resolves to a judge already on the
    roster. Answering nothing is a refusal to name anything, and binding the
    proposal on it would bind the name they had just declined.

    The prompt asks for a name and promises nothing about Accept, because
    Claude Code draws a bare string as a required field, so `Accept to use 'X'`
    would name a gesture the client does not let the user make.
    """
    return await _elicit_judge_name(
        ctx,
        proposed,
        description,
        first_line="Type the name for the new judge.",
        empty_is_the_proposal=False,
    )


async def _elicit_first_judge(
    ctx: Context, proposed: str, description: str, reason: str = ""
) -> tools.ApprovalOutcome:
    """Which judge, in a graph that has none yet: the proposal, or a name to type.

    A picker rather than a text box, and the same shape as the main one, because
    the empty graph was the one place this question was free text: `Accept to
    use 'X', or type another name` promised an Accept that Claude Code refuses,
    rendering a bare string as a required field. Two choices say the same thing
    in a gesture every client that draws a picker can make.

    Every arm returns, so `_PICKER_ROUNDS` is none of its business: nothing here
    renames or reinstates, and those are the two answers that put a picker back
    up. A client that cannot draw it lands on the free text this replaced.
    """
    storage = ctx.lifespan_context["storage"]
    label = _proposal_label(await storage.list_agents(), proposed)
    choices: dict[str, dict[str, str]] = {
        tools.PROPOSED_JUDGE_CHOICE: {"title": f"Use '{label}'"},
        tools.NEW_JUDGE_CHOICE: {"title": "Type another name"},
    }
    already = await _connection_judge_line(ctx, proposed)
    message = (
        _prompt_opening(
            ctx.lifespan_context["version"],
            f"An agent proposing '{label}' asks which judge it is, in graph "
            f"'{storage.current_database}'.",
        )
        + (f"\n{already}" if already else "")
        + _asked_because_line(reason)
        + f"\n\nThis graph has no judges yet, so this claim starts one. Decline "
        f"to refuse it an identity. Nothing verifies what an agent says about "
        f"itself; it is recorded as a claim, not a credential.\n\nIt describes "
        f"itself as: {description}"
    )
    try:
        answer = await ctx.elicit(message, response_type=choices)
    except Exception:
        _tool_logger.info(
            "claim_agent: could not offer the first-judge picker; falling back to free text"
        )
        return await _elicit_new_judge_name(ctx, proposed, description)
    if not isinstance(answer, AcceptedElicitation):
        return _DECLINED
    if str(answer.data or "") == tools.PROPOSED_JUDGE_CHOICE:
        # The handle as it came rather than the label shown: `claim_agent`
        # resolves the two to one judge, and the handle is what the agent holds.
        return tools.ApprovalOutcome(chosen=proposed)
    # *Type another name*, and anything else a client sends back, which is
    # safest read as the answer that asks rather than the one that binds.
    return await _elicit_typed_judge_name(ctx, proposed, description)


async def _elicit_rename(ctx: Context, roster: list[tools.JudgeChoice]) -> str | None:
    """Rename a judge, from inside the picker. Returns a note for the log, or None.

    **The one channel that can rename**, alongside the CLI, for the reason
    approval is kept off every tool: a handle an agent could rename is a
    handle an agent could point at another judge's history (§2.2). It lives here
    rather than only in the CLI because the CLI cannot reach an in-memory or
    embedded store at all, and the picker is where a user *sees* the wrong name.

    Three prompts at most, and only ever after the user asked for this: which
    judge, what to call it, and — if that name is taken — whether the two are
    the same judge. That last one is the repair for a split history, arriving
    exactly where the split is visible.
    """
    version = ctx.lifespan_context["version"]
    choices = {choice.key: {"title": choice.title} for choice in roster}
    try:
        picked = await ctx.elicit(
            _prompt_opening(version, "Which judge should be renamed?"), response_type=choices
        )
    except Exception:
        return None
    if not isinstance(picked, AcceptedElicitation):
        return None
    handle = tools.selected_judge_id(str(picked.data or ""))
    if handle is None:
        return None

    try:
        typed = await ctx.elicit(
            _prompt_opening(version, "What should it be called?"), response_type=str
        )
    except Exception:
        return None
    if not isinstance(typed, AcceptedElicitation):
        return None
    name = (typed.data or "").strip()
    if not name:
        return None

    storage = ctx.lifespan_context["storage"]
    result = await tools.rename_judge(storage, handle=handle, name=name)
    if result["status"] != "same_judge_needed":
        return result.get("message") or result.get("reason")

    try:
        same = await ctx.elicit(
            _prompt_opening(version, result["reason"]) + "\n\nAccept if they are the same judge.",
            response_type=None,
        )
    except Exception:
        return result["reason"]
    if not isinstance(same, AcceptedElicitation):
        return "Left both judges as they were."
    merged = await tools.rename_judge(storage, handle=handle, name=name, same_judge=True)
    return merged.get("message") or merged.get("reason")


async def _elicit_reinstate(ctx: Context, retired: list[tools.JudgeChoice]) -> str | None:
    """Bring a retired judge back, from inside the picker. A note for the log, or None.

    **Two gestures, never one.** This reinstates and returns; the main picker
    then goes back up with the judge on it, and choosing it is a separate
    answer. A judge somebody deliberately took out of use must not come back
    and be bound by the same keystroke, which is the whole difference between
    this entry and an ordinary roster line.

    Declining leaves every judge as it was and returns to the main picker,
    because *A retired judge…* is a question the user opened, not one they were
    asked.
    """
    choices = {choice.key: {"title": choice.title} for choice in retired}
    try:
        picked = await ctx.elicit(
            _prompt_opening(
                ctx.lifespan_context["version"],
                "Which retired judge should be brought back? It returns to the "
                "list, and you then choose it there.",
            ),
            response_type=choices,
        )
    except Exception:
        return None
    if not isinstance(picked, AcceptedElicitation):
        return None
    handle = tools.selected_judge_id(str(picked.data or ""))
    if handle is None:
        return None

    result = await tools.reinstate_judge(ctx.lifespan_context["storage"], handle=handle)
    return result.get("message") or result.get("reason")


# A picker that renames or reinstates has to put itself up again afterwards,
# because neither is an answer to *which judge is this*. Bounded so that a
# client answering "rename" for ever cannot spin: three is more rounds than
# anyone wants and far fewer than a loop, and it is exactly enough to bring a
# judge back, rename it, and pick it.
_PICKER_ROUNDS = 3


def _asked_because_line(reason: str) -> str:
    """The line saying why the user is asked, or nothing where there is no reason.

    A person asked after a reconnect needs to tell an expected question, a
    seat the server cannot fully see, from a real change such as a new model
    behind the name. Placed after the question and before the description, so
    a terminal that cuts the end loses the prose first.
    """
    return f"\nAsked because {reason}." if reason else ""


async def _elicit_agent_id(
    ctx: Context, proposed: str, description: str, reason: str = ""
) -> tools.ApprovalOutcome:
    """Ask the **user** which judge this agent may be, in this graph (§2.3).

    `ctx.elicit` inverts the direction of an MCP call — the server asks, and the
    answer comes back from the user through their own client's UI. That is what
    lets `confirmed_at` mean what it says: no path exists by which the agent
    alone sets it.

    **A picker over the judges this graph already knows**, then the name the
    agent proposed where the graph has never seen it, then a new judge the user
    names, then renaming and any retired judge. A free-text box naming only the
    proposed id would make the one place a human chooses an identity the one
    place the existing identities are invisible, and what the user typed would
    have to match an existing judge character for character or silently become
    a second one with a permanently separate history.
    That is how `Opus 5 Judge` and `Opus 5` both came to exist on this
    repository's own graph. `list_agents` had the answer the whole time and no
    consumer outside the CLI.

    **Lines carry names, never ids.** Since the three-layer split the key is a
    UUID, and a picker offering those would be unusable, which is why the
    earlier proposal rejected an opaque id and why the picker had to come first.
    That holds for the handle the agent proposes too: a claim hands back a key
    and an agent may propose that key on its next claim, so it is resolved
    through `_proposal_label` before any line names it. A handle this graph has
    never seen is shown as it came, since there is nothing else to show.

    **The version, then the question, and the self-description last**, because
    the terminal cuts the end: what gets lost is prose the user may weigh, never
    the thing being asked. The proposed name rides in that first line rather
    than beside the description, since it is short and is the one thing a
    truncated message must not lose: with several agents on one connection, the
    name being proposed is how a user tells a subagent's claim from its
    parent's. The server version goes ahead of even the question, through
    `_prompt_opening`, because the user asked to see which Epimemer is asking
    and it costs a few characters at the end that nothing is holding.

    **A picker that fails degrades to free text rather than to a refusal.**
    Rendering a choice schema is the client's business and not every client will
    do it, so the fallback is a free-text question. What
    must not degrade is *asking*: every failure below reads as **no answer**,
    and no answer refuses.
    """
    storage = ctx.lifespan_context["storage"]
    for _ in range(_PICKER_ROUNDS):
        roster = await tools.judge_roster(storage)
        # Offered only where there is something behind it. An entry opening an
        # empty list is a dead end shown on every bind, and the picker's cost is
        # paid every time.
        retired = await tools.retired_judge_roster(storage)
        if not roster and not retired:
            # A graph nobody has judged in yet: nothing to pick from, so the
            # question is the proposal or a name the user types.
            return await _elicit_first_judge(ctx, proposed, description, reason)

        # Re-read each round rather than once: a rename from inside the picker
        # changes both the name the proposal is shown under and the name the
        # binding is.
        agents = await storage.list_agents()
        label = _proposal_label(agents, proposed)

        choices: dict[str, dict[str, str]] = {
            choice.key: {"title": choice.title} for choice in roster
        }
        # A proposal the graph already knows is on the list above as itself, so
        # a second line offering that name as new would invite the user to mint
        # a second record with it, which is the split this picker exists to
        # stop. Where the graph has never seen the handle, the name the agent
        # proposed gets its own line: rolled into *a new judge* it led to a text
        # box, and a client is free to draw free text as a required field, as
        # Claude Code does, so taking the proposed name meant retyping it.
        known = tools.resolve_agent(agents, proposed)
        if known is None:
            choices[tools.PROPOSED_JUDGE_CHOICE] = {"title": f"A new judge: '{label}'"}
        # *A new judge* stays either way, since naming one is still an answer,
        # and it asks for a name rather than offering one that is taken.
        choices[tools.NEW_JUDGE_CHOICE] = {"title": "A new judge, with a name you type"}
        if roster:
            choices[tools.RENAME_JUDGE_CHOICE] = {
                "title": "Rename a judge: decisions follow the new name"
            }
        if retired:
            choices[tools.RETIRED_JUDGE_CHOICE] = {
                "title": "A retired judge…, reinstate one and pick it"
            }
        already = await _connection_judge_line(ctx, proposed)
        message = (
            _prompt_opening(
                ctx.lifespan_context["version"],
                f"An agent proposing '{label}' asks which judge it is, in graph "
                f"'{storage.current_database}'.",
            )
            + (f"\n{already}" if already else "")
            + _asked_because_line(reason)
            + f"\n\nDecline to refuse it an identity. Nothing verifies what an "
            f"agent says about itself; it is recorded as a claim, not a "
            f"credential.\n\nIt describes itself as: {description}"
        )
        try:
            answer = await ctx.elicit(message, response_type=choices)
        except Exception:
            _tool_logger.info(
                "claim_agent: could not offer a judge picker; falling back to free text"
            )
            return await _elicit_new_judge_name(ctx, proposed, description)
        if not isinstance(answer, AcceptedElicitation):
            return _DECLINED
        key = str(answer.data or "")
        if key == tools.PROPOSED_JUDGE_CHOICE:
            # The handle as it came rather than the label shown: `claim_agent`
            # resolves the two to one judge, and the handle is what the agent
            # holds.
            return tools.ApprovalOutcome(chosen=proposed)
        if key == tools.RENAME_JUDGE_CHOICE:
            note = await _elicit_rename(ctx, roster)
            _tool_logger.info("claim_agent: rename from the picker: %s", note)
            # Renaming answered a different question, so the picker goes back up
            # — now showing the name the user just chose.
            continue
        if key == tools.RETIRED_JUDGE_CHOICE:
            note = await _elicit_reinstate(ctx, retired)
            _tool_logger.info("claim_agent: reinstate from the picker: %s", note)
            # Same round trip, and for a stronger reason: the reinstated judge
            # is now on the main list, and choosing it is the user's second,
            # separate gesture.
            continue
        chosen = tools.selected_judge_id(key)
        if chosen is None:
            # *A new judge, with a name you type*, and anything else a client
            # sends back, which is safest read as the answer that asks rather
            # than the one that binds.
            return await _elicit_typed_judge_name(ctx, proposed, description)
        return tools.ApprovalOutcome(chosen=chosen)
    return _DECLINED


async def _elicit_description_confirmation(ctx: Context, name: str, description: str) -> bool:
    """Ask the user to vouch for a *new* self-description under a known judge.

    Softer than the id question by design: declining costs the confirmation, not
    the claim. The version is recorded either way, and *self-described,
    unconfirmed* is a different epistemic object rather than a failure (§2.4).

    `claim_agent` hands this the judge's name rather than its key, so this line
    carries a name like every other line the user reads.
    """
    try:
        answer = await ctx.elicit(
            _prompt_opening(ctx.lifespan_context["version"], f"'{name}' now describes itself as:")
            + f"\n\n{description}\n\n"
            f"Accept to record this description as confirmed by you. Decline and "
            f"it is still recorded, marked self-reported — only your "
            f"confirmation is at stake.",
            response_type=None,
        )
    except Exception:
        return False
    return isinstance(answer, AcceptedElicitation)


@mcp.tool(name="claim_agent")
async def memory_claim_agent(
    agent_id: str,
    description: str,
    ctx: Context,
    expected_graph: str | None = None,
) -> str:
    """Say which judge you are, so later review can tell your decisions apart.

    Propose a name and describe yourself; the **user** approves, and may hand
    back a different judge. One the user has not approved is refused — the
    identity is theirs to assign, and that is what makes *"a different agent
    reviewed this"* something a graph can show rather than something an agent
    asserts.

    **Expect to be answered with a different judge, and do not argue with it.**
    The user is shown the judges this graph already knows and picks one, so the
    commonest outcome of proposing a new name is being told which existing judge
    you are. `new_agent` in the response says which happened: `true` means you
    created a judge with no history rather than joining one, and it is worth
    telling the user, since a graph accumulating near-duplicate judges is how a
    review of *this agent's decisions* starts returning half the answer.

    **Read `name` back, not `agent_id`.** The response carries both: `name` is
    what to call this judge when you speak to the user, and `agent_id` is an
    opaque key for `review(mode="by_agent")`. The name can be changed later —
    by the user, from this prompt or the CLI — and every decision already made
    follows it, so nobody has to name a judge perfectly on first contact.

    **Your description is a claim, not a credential.** Nothing verifies it. It
    is recorded like a fact you ingest, and a later reader is entitled to weigh
    it as self-reported prose. Describe what you are in a way that would let
    someone tell you from another agent — the model or harness you run in, the
    role you were given — and do not overstate it.

    Re-describing appends a version and never edits one, because a decision made
    last week was made by whatever you claimed to be last week. Approval is per
    graph, so switching graphs can unbind you; claim again after a use_graph.

    **Carry the `judge_token` this returns on every write.** It names this
    claim, and a write that passes it is credited to the judge you just
    claimed. Several agents can share one MCP connection, a subagent beside the
    agent that spawned it, and each claims its own judge and carries its own
    token. A write that carries none is credited to the most recent claim on
    the connection, which is what a single agent has always got.

    Args:
        agent_id: What you propose to be called, or the `agent_id` a previous
            claim handed back. Either works: it is resolved against this
            graph's judges by name, by key, and by any key a judge used to be
            recorded under. Ask the user what they want you called rather than
            inventing something; a refusal names the judges this graph already
            approved.
        description: What you are, in your own words. One or two sentences.
        expected_graph: Required: the graph you mean. The call is refused when another
            graph is active.
    """
    deps = ctx.lifespan_context

    async def claim() -> tuple[dict, ResponseMeta]:
        seat = _current_seat(ctx)
        result, meta = await tools.claim_agent(
            storage=deps["storage"],
            agent_id=agent_id,
            description=description,
            approve_id=lambda proposed, text, reason: _elicit_agent_id(ctx, proposed, text, reason),
            confirm_description=lambda claimed_name, text: _elicit_description_confirmation(
                ctx, claimed_name, text
            ),
            confirmed_identity=await _confirmed_judge_here(ctx),
            seat=seat,
            client_state_file=_client_state_file(ctx),
        )
        if result["status"] == "claimed":
            # The binding is the point of the call, and it is written only after
            # the record is, so a failed upsert cannot leave a session judging
            # under an agent the graph does not have.
            judge = JudgeRef(agent_id=result["agent_id"], digest=result["digest"])
            await _bind_judge(ctx, judge, seat)
            # And a token naming this claim, so an agent sharing the connection
            # with another can write as itself after that one has claimed too.
            result["judge_token"] = await _mint_judge_token(ctx, judge, seat)
            # Remembered under the id that was *chosen*, which the picker may
            # have made a different one from the id proposed.
            await _remember_judge_confirmed(ctx, result["agent_id"])
        return result, meta

    return await _run_with_timeout(
        "epimemer.claim_agent",
        claim,
        ctx,
        f"agent_id={agent_id}",
        lambda r, m: (
            f"status={r['status']}"
            + (f" name={r['name']} digest={r['digest']}" if r["status"] == "claimed" else "")
        ),
        # This call can be waiting on a person to read a prompt.
        waits_for_user=True,
        expected_graph=expected_graph,
    )


@mcp.tool(name="use_graph")
async def epimemer_use_graph(
    name: str,
    ctx: Context,
    confirm: bool = False,
) -> str:
    """Switch to a different knowledge graph, or create a new one.

    If the graph doesn't exist, returns a confirmation prompt with similar
    graph names in case of typos. Call again with confirm=true to create it.

    Args:
        name: Name of the graph to switch to (or create).
        confirm: Set to true to confirm creation of a new graph.
    """
    deps = ctx.lifespan_context
    judge = await _bound_judge(ctx)

    async def switch() -> tuple[dict, ResponseMeta]:
        result, meta = await tools.use_graph(
            name=name,
            storage=deps["storage"],
            confirm=confirm,
            judge=judge,
            seed_agent_ids=deps["config"].approved_agents,
        )
        if result.get("judge_cleared"):
            # The binding goes and the tokens stay. Approval is per graph and
            # every write re-checks the judge behind a token against the graph
            # it lands in, so a token carried into a graph that does not approve
            # its judge already records unknown, exactly as the binding would.
            # Clearing them would refuse writes from an agent whose judge the
            # new graph does approve, and the only cure for a cleared token is
            # claiming again, which that agent can do in either case.
            await _bind_judge(ctx, None)
        return result, meta

    return await _run_with_timeout(
        "epimemer.use_graph",
        switch,
        ctx,
        f"name={name} confirm={confirm}",
        lambda r, m: (
            f"status={r.get('status', 'error')}"
            + (" judge_cleared" if r.get("judge_cleared") else "")
        ),
    )


@mcp.tool(name="delete_graph")
async def epimemer_delete_graph(
    name: str,
    ctx: Context,
    confirm: bool = False,
) -> str:
    """Permanently delete a knowledge graph and all its data.

    Cannot delete the currently active graph — switch away first.
    Requires confirm=true to proceed.

    Args:
        name: Name of the graph to delete.
        confirm: Must be true to actually delete. False returns a confirmation prompt.
    """
    deps = ctx.lifespan_context
    return await _run_with_timeout(
        "epimemer.delete_graph",
        lambda: tools.delete_graph(
            name=name,
            storage=deps["storage"],
            confirm=confirm,
        ),
        ctx,
        f"name={name} confirm={confirm}",
        lambda r, m: f"status={r.get('status', 'error')}",
    )


@mcp.tool(name="viz_status")
async def epimemer_viz_status(ctx: Context) -> str:
    """Report where this session publishes visualization events, and whether the
    hub can see it.

    The durable answer to "I opened the visualizer but can't find my graph": the
    returned session_id / backend / active_graph name the session to pick in the
    UI's session selector. Because this runs inside the very process you are
    driving, its answer is authoritative for *this* session.
    """
    deps = ctx.lifespan_context

    async def _do() -> tuple[dict, ResponseMeta]:
        session = deps.get("viz_session")
        hub_url = deps.get("viz_hub_url")
        if session is None or hub_url is None:
            return {"viz_enabled": False}, ResponseMeta()

        from urllib.parse import urlparse

        parsed = urlparse(hub_url)
        host, port = parsed.hostname, parsed.port
        health = await asyncio.to_thread(probe_health, host, port)
        sessions = await asyncio.to_thread(hub_sessions, host, port) if health else None

        connected = False
        for s in sessions or []:
            if s.get("session_id") == session.session_id:
                connected = bool(s.get("connected"))
                break

        result = {
            "viz_enabled": True,
            "hub_url": hub_url,
            "hub_reachable": health is not None,
            "connected": connected,
            "session_id": session.session_id,
            "backend": session.backend,
            "active_graph": deps["storage"].current_database,
            "sessions_on_hub": len(sessions) if sessions is not None else 0,
        }
        return result, ResponseMeta()

    return await _run_with_timeout(
        "epimemer.viz_status",
        _do,
        ctx,
        "",
        lambda r, m: f"reachable={r.get('hub_reachable')} connected={r.get('connected')}",
    )


@mcp.tool(name="guide")
async def epimemer_guide(ctx: Context, section: str | None = None) -> str:
    """Read the guide to using Epimemer well, one section at a time.

    The guide says when to ingest, search, reflect and review, how to answer
    what reflect nominates, and what each warning means. Call this with no
    arguments for the overview and the list of sections, then with a section's
    key for its text. Read the section for a kind of work before you first do
    that work in a session. The rules that hold on every call are in the server
    instructions.

    Args:
        section: A key from the list of sections, or "all" for the whole guide.
    """

    async def _do() -> tuple[dict, ResponseMeta]:
        return guidance.guide_response(section, ctx.lifespan_context["guide"]), ResponseMeta()

    return await _run_with_timeout(
        "epimemer.guide",
        _do,
        ctx,
        f"section={section}",
        lambda r, m: "refused" if "refused" in r else f"section={r.get('section', 'contents')}",
    )


if __name__ == "__main__":
    # Named rather than defaulted: FastMCP reads its default transport from the
    # environment, and the judge state is per process on the strength of stdio
    # serving one client (`new_connection_state`).
    mcp.run(transport="stdio")
