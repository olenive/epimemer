"""Rolling character counts for one connection, using monotonic timestamps."""

import math
from collections.abc import Callable

from pydantic import BaseModel, PositiveInt

from epimemer.mcp.staleness import with_warning

METERED_TOOLS = frozenset(
    {
        "epimemer.check_conflicts",
        "epimemer.find_nodes",
        "epimemer.get_metacontexts",
        "epimemer.graph_as_of",
        "epimemer.list_relations",
        "epimemer.list_sources",
        "epimemer.query_changes",
        "epimemer.query_graph",
        "epimemer.query_timeline",
        "epimemer.review",
        "epimemer.search",
        "epimemer.topic_tree",
    }
)

# List these explicitly so registering a new tool requires a decision about
# the budget. Reflect stays available when the session has spent its budget.
UNMETERED_TOOLS = frozenset(
    {
        "epimemer.add_recurrence",
        "epimemer.add_timepoint",
        "epimemer.apply_reflection",
        "epimemer.apply_review",
        "epimemer.archive",
        "epimemer.backup_graph",
        "epimemer.claim_agent",
        "epimemer.configure_backup",
        "epimemer.configure_deferral",
        "epimemer.configure_merge",
        "epimemer.configure_reflection",
        "epimemer.configure_warnings",
        "epimemer.correct_interval",
        "epimemer.create_metacontext",
        "epimemer.create_timeline",
        "epimemer.create_timelink",
        "epimemer.delete_graph",
        "epimemer.describe_relation",
        "epimemer.end_recurrence",
        "epimemer.graph_stats",
        "epimemer.guide",
        "epimemer.judge_importance",
        "epimemer.link",
        "epimemer.list_graphs",
        "epimemer.merge_facts",
        "epimemer.merge_inferences",
        "epimemer.merge_timepoints",
        "epimemer.order_timepoints",
        "epimemer.reassign_metacontext",
        "epimemer.record_contradiction",
        "epimemer.record_recurrence_exception",
        "epimemer.record_variant",
        "epimemer.reflect",
        "epimemer.rejudge",
        "epimemer.rename_topic",
        "epimemer.reopen",
        "epimemer.resegment",
        "epimemer.resolve_temporal_contradiction",
        "epimemer.restore",
        "epimemer.reverse_merge",
        "epimemer.segment",
        "epimemer.set_metacontext_base",
        "epimemer.set_reference_time",
        "epimemer.store_decomposition",
        "epimemer.supersede_by",
        "epimemer.update",
        "epimemer.use_graph",
        "epimemer.viz_status",
    }
)


class ReadLimits(BaseModel, frozen=True):
    chars: PositiveInt
    window_seconds: PositiveInt


type Reads = list[tuple[float, int]]


def _active(reads: Reads, limits: ReadLimits, now: float) -> Reads:
    return [read for read in reads if read[0] + limits.window_seconds > now]


def _wait_seconds(at: float, window_seconds: int, now: float) -> int:
    """Whole seconds from `now` until an entry stamped `at` leaves the window."""
    wait = max(1, math.ceil(window_seconds - (now - at)))
    while at + window_seconds > now + wait:
        if now + (wait + 1) == now + wait:
            break
        wait += 1
    while wait > 1 and at + window_seconds <= now + (wait - 1):
        wait -= 1
    return wait


def _warning_threshold(limits: ReadLimits) -> int:
    """Keep the halfway warning for small budgets and warn by 50,000 for larger ones."""
    return min(50_000, (limits.chars + 1) // 2)


def _empty_room_limit(limits: ReadLimits, render_empty: Callable[[dict], str] | None) -> int:
    """Largest `occupied` count where an empty reply still fits, or -1 if none."""
    if render_empty is None:
        return limits.chars - 1
    # A few hundred characters left can be too little for the required
    # warning alone. Compute the threshold once before checking active reads.
    base_len = len(render_empty({}))
    threshold = _warning_threshold(limits)
    unwarned_max = threshold - 1 - base_len
    warn_full = len(render_empty(_warn({}, limits.chars, limits)))
    candidates = [unwarned_max, min(limits.chars - 1, limits.chars - warn_full)]
    if limits.chars >= 10:
        # When `limits.chars` sits just above a power of ten, a warned reply with
        # one fewer digit in `used` is two characters shorter and can fit one
        # character higher.
        lower_bound = 10 ** (len(str(limits.chars)) - 1) - 1
        if lower_bound >= threshold:
            warn_lower = len(render_empty(_warn({}, lower_bound, limits)))
            cand = min(limits.chars - 1, lower_bound - warn_lower)
            if cand >= 0 and _fit({}, render_empty, limits, cand) is not None:
                candidates.append(cand)
    best = max(candidates)
    if best < 0:
        return -1
    if _fit({}, render_empty, limits, best) is None:
        return unwarned_max if unwarned_max >= 0 else -1
    return best


def read_refusal(
    tool: str,
    reads: Reads,
    limits: ReadLimits,
    *,
    now: float,
    reserved: int = 0,
    render_empty: Callable[[dict], str] | None = None,
) -> dict | None:
    """Return a refusal before starting work. Reads are in completion order."""
    if tool not in METERED_TOOLS:
        return None
    active = _active(reads, limits, now)
    used = sum(size for _, size in active)
    max_occupied = _empty_room_limit(limits, render_empty)

    if used + reserved <= max_occupied:
        return None

    # Pending replies have no expiry until delivery. Do not promise a time
    # while we are waiting for one of them to finish.
    wait = None
    remaining = used
    for at, size in active:
        remaining -= size
        if remaining + reserved <= max_occupied:
            wait = _wait_seconds(at, limits.window_seconds, now)
            break
    if wait is not None and reserved:
        guidance = (
            f"Another graph read is still in progress ({reserved} characters reserved). "
            f"More space becomes available in {wait} seconds."
        )
    elif wait is not None:
        guidance = f"More space becomes available in {wait} seconds."
    elif reserved:
        guidance = (
            f"Another graph read is still in progress ({reserved} characters reserved). "
            "Wait for it to finish."
        )
    else:
        guidance = "The limit is too small for even an empty reply."
    return {
        "refused": (
            f"You have read {used} characters in the last {limits.window_seconds} seconds. "
            f"The limit is {limits.chars}. Stop and tell the user what you were trying to do. "
            "Do not audit or tidy a graph by reading it through. Use `reflect` and `review` "
            "to tidy it. Use `search` to answer specific questions. The user controls "
            "`read_budget_chars` and `read_budget_window_seconds`. "
            f"{guidance}"
        ),
        "notify_user": True,
        "remaining_chars": max(0, limits.chars - used - reserved),
        **({"retry_after_seconds": wait} if wait is not None else {}),
    }


def oversized_reply(
    tool: str, reads: Reads, limits: ReadLimits, *, now: float, reserved: int = 0
) -> dict:
    active = _active(reads, limits, now)
    used = sum(size for _, size in active)
    guidance = ""
    retry = {}
    if tool in {"epimemer.list_sources", "epimemer.list_relations"}:
        name = tool.removeprefix("epimemer.")
        guidance += f" For `{name}`, try `name_contains` or a smaller `max_results`."
    if reserved:
        guidance += " Another graph read is still in progress. Wait for it to finish."
    elif active:
        wait = _wait_seconds(active[0][0], limits.window_seconds, now)
        retry = {"retry_after_seconds": wait}
        guidance += f" More space becomes available in {wait} seconds."
    return {
        "refused": (
            "This reply would exceed the graph read limit. "
            f"You have read {used} of {limits.chars} characters in the last "
            f"{limits.window_seconds} seconds. Stop and tell the user what you are trying to do. "
            "Ask whether a narrower request would answer their question. "
            f"Use `reflect` to tidy the graph.{guidance}"
        ),
        "notify_user": True,
        "remaining_chars": max(0, limits.chars - used - reserved),
        **retry,
    }


def _warn(result: dict, used: int, limits: ReadLimits) -> dict:
    entry = {
        "kind": "read_budget",
        "message": (
            f"You have read {used} of {limits.chars} characters in the last "
            f"{limits.window_seconds} seconds. This is an unexpectedly large amount of reading. "
            "Tell the user what you are trying to do and ask whether you are on the right track "
            "before reading more. Use `reflect` and `review` to tidy the graph."
        ),
        "subjects": [],
        "detail": {"used": used, "limit": limits.chars, "window_seconds": limits.window_seconds},
    }
    warned = with_warning(result, entry)
    warned["warning"] = warned["warnings"][0]["message"]
    warned["notify_user"] = True
    return warned


def read_response(
    tool: str,
    reads: Reads,
    result: dict,
    render: Callable[[dict], str],
    limits: ReadLimits,
    *,
    now: float,
    reserved: int = 0,
) -> tuple[str | None, Reads]:
    """Count the final text including warnings. None withholds a reply that cannot fit."""
    if tool not in METERED_TOOLS:
        return render(result), reads
    active = _active(reads, limits, now)
    previous = sum(size for _, size in active) + reserved
    text = _fit(result, render, limits, previous)
    if text is None:
        return None, active
    return text, [*active, (now, len(text))]


def _fit(
    result: dict, render: Callable[[dict], str], limits: ReadLimits, previous: int
) -> str | None:
    text = render(result)
    used = previous + len(text)
    if used > limits.chars:
        return None
    if used >= _warning_threshold(limits):
        # The warning gives the total including itself. With a fixed JSON
        # envelope its length changes only when the total gains another digit.
        while True:
            text = render(_warn(result, used, limits))
            if previous + len(text) > limits.chars:
                return None
            if used == previous + len(text):
                break
            used = previous + len(text)
    return text
