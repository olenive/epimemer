"""Standalone visualization hub — a relay + session registry.

The hub owns the viz port. MCP server processes are *sessions*: each dials out
to the hub (`hub_client.py`), registers, publishes events, and answers snapshot
/ graph-list RPCs against its own storage. Browsers connect to the hub, pick a
session from a selector, and view that session's graph live.

The MCP process never binds the port, so a stale MCP orphan becomes a dead
session rather than a stray server answering on the port with the wrong (empty)
graph.

Run it:

    uv run epimemer-viz            # or: python -m epimemer.visualization.hub
    uv run epimemer-viz --status
    uv run epimemer-viz --stop

Normally an MCP server auto-spawns it on demand; the CLI is for explicit control.
"""

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import signal
import socket
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any
from uuid import uuid4

import uvicorn
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

from epimemer.core.types import NodeType
from epimemer.visualization.bundle import (
    BUNDLE_DIR_ENV,
    INDEX_FILE,
    bundle_candidates,
    bundle_dir_override,
    served_bundle,
)
from epimemer.visualization.exposure import on_loopback, structural_record
from epimemer.visualization.protocol import (
    INGEST_MAX_MESSAGE_BYTES,
    VIZ_SCHEMA_VERSION,
    Register,
    RpcRequest,
    SessionInfo,
    spoken_schema_version,
)
from epimemer.visualization.ring import (
    LOG_RING_CAPACITY,
    RETRIEVAL_RING_CAPACITY,
    backfill,
    remember,
)

logger = logging.getLogger(__name__)

# The two files a browser checks the type of before it will run them. Fixed
# here rather than read from the platform's MIME tables, which on some systems
# name `.js` as text/plain or do not know `.wasm` at all.
PAGE_CONTENT_TYPES = MappingProxyType(
    {".js": "text/javascript; charset=utf-8", ".wasm": "application/wasm"}
)

NO_PAGE_TEXT = (
    "The Epimemer visualization page is not here yet.\n\n"
    "This hub is serving its API and websockets, but it has no page to show.\n"
    "Run `epimemer viz fetch` to download the visualiser, then reload.\n"
)

HUB_SERVICE = "epimemer-viz-hub"  # marker in /api/health, so a probe knows
DISCONNECT_GRACE_SECONDS = 300  # keep a dropped session listed (greyed) this long
RPC_TIMEOUT_SECONDS = 10.0

# The coarse acts the log reads. Selected by `event_type` rather than by
# category: every graph event carries `category: graph`, so a category test
# would remember the firehose EVENT_LOG.md §3 refused to ship.
ACTION_EVENT_TYPE = "graph_action_recorded"

# The warnings the log reads, in the same ring as the acts and never a second
# one. Replay has to reproduce arrival order, and two rings replayed one after
# the other would put every warning after every act
# (`EVENT_LOG.md` §12.3).
ADVISORY_EVENT_TYPE = "advisory_raised"

# Retrieval records, mirrored here so the selector, focus mode and the Response
# tab survive the session's death — the hub keeps disconnected sessions, but
# RPC to one raises, which is exactly the "open the dashboard after noticing"
# case (RETRIEVAL_PROVENANCE.md §3.2). A session strips what it sends when the
# host it names is not loopback; the hub strips again by its own bind, since the
# two can differ, so on a non-loopback bind no record here carries text.
RETRIEVAL_EVENT_TYPE = "retrieval_recorded"

# Both rings hang off `sessions[sid]`; this says which event fills which, and
# how deep. Keeping the pair in one place is what stops a third ring arriving
# with a capacity nobody chose.
_RING_KEYS = {
    ACTION_EVENT_TYPE: "actions",
    ADVISORY_EVENT_TYPE: "actions",
    RETRIEVAL_EVENT_TYPE: "retrievals",
}

# The rings, each named once, in the order a browser replays them. Derived from
# the map above rather than written out again, so a ring cannot be added to one
# and forgotten in the other; two event types sharing a ring appear here once.
_RING_ORDER = tuple(dict.fromkeys(_RING_KEYS.values()))


def _ring_capacity(event_type: str) -> int:
    """Read at call time, not captured — the capacities are module constants a
    test may substitute, and a table built at import would not see it."""
    return RETRIEVAL_RING_CAPACITY if event_type == RETRIEVAL_EVENT_TYPE else LOG_RING_CAPACITY


try:
    from importlib.metadata import version as _pkg_version

    VERSION = _pkg_version("epimemer")
except Exception:  # pragma: no cover - version lookup is best-effort
    VERSION = "dev"


def _now() -> datetime:
    return datetime.now(UTC)


def _structural_event(payload: dict) -> dict:
    """A `retrieval_recorded` event with its record cut to structural metadata."""
    record = payload.get("record")
    return {**payload, "record": structural_record(record if isinstance(record, dict) else {})}


def _structural_records(result: dict) -> dict:
    """A session's `retrievals` answer with every record cut to structural metadata."""
    records = result.get("records")
    return {
        "records": [
            structural_record(record)
            for record in (records if isinstance(records, list) else [])
            if isinstance(record, dict)
        ]
    }


def _pidfile_path() -> Path:
    return Path.home() / ".epimemer" / "viz-hub.pid"


def _no_page_text(override: Path | None) -> str:
    """What `/` says when no bundle holds a page, naming the override if it was the reason."""
    if override is None:
        return NO_PAGE_TEXT
    return NO_PAGE_TEXT + f"\n{BUNDLE_DIR_ENV} is set to {override}, which holds no {INDEX_FILE}.\n"


def _requested_file(route_path: str) -> str:
    """The file a request names inside a bundle, `.` for the root.

    Normalised the way `StaticFiles.get_path` does it. A path that climbs out
    of the bundle survives this as `..` parts, and the lookup refuses it.
    """
    return os.path.normpath(os.path.join(*route_path.split("/")))


def _subscribed(payload: dict) -> Callable[[dict[str, Any]], bool]:
    """Does a browser's subscription cover this payload's session and graph?"""
    session_id = payload.get("session_id")
    event_graph = payload.get("graph", "")

    def _match(st: dict[str, Any]) -> bool:
        if st["session"] is None or st["session"] != session_id:
            return False
        if st["graphs"] is not None and event_graph != "":
            if not isinstance(event_graph, str) or event_graph not in st["graphs"]:
                return False
        return True

    return _match


def _allowed_origin(origin: str | None, *, loopback: bool) -> bool:
    """Validate a WebSocket Origin header against cross-site hijacking.

    On a loopback bind, non-browser clients (missing Origin) and browser pages
    loaded from loopback HTTP(S) origins are allowed; remote browser origins
    and opaque `null` origins are rejected.
    """
    if not loopback or origin is None:
        return True
    parsed = urllib.parse.urlparse(origin)
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False
    try:
        _ = parsed.port
    except ValueError:
        return False
    return parsed.hostname is not None and on_loopback(parsed.hostname)


def _format_host(host: str) -> str:
    """Bracket an IPv6 literal for use in URLs and host:port labels."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _with_page_headers(response: Response, requested: str) -> Response:
    """The strict content types, and `no-cache` on the page itself.

    `no-cache` makes a browser ask again on every load, so a reload after a
    fetch shows the new bundle rather than the page it remembered.
    """
    content_type = PAGE_CONTENT_TYPES.get(os.path.splitext(requested)[1].lower())
    if content_type is not None and isinstance(response, FileResponse):
        response.media_type = content_type
        response.headers["content-type"] = content_type
    if requested == INDEX_FILE:
        response.headers["cache-control"] = "no-cache"
    return response


# ----------------------------------------------------------------------------
# The app: relay + registry, built functionally over closures.
# ----------------------------------------------------------------------------


def create_hub_app(
    *,
    bind_host: str,
    bundle_dirs: Sequence[Path],
    bundle_override: Path | None = None,
) -> Starlette:
    """Build the hub's Starlette app.

    `bind_host` is the address this hub listens on. It decides what the hub
    keeps and hands out of a session's retrieval records, in its mirror and on
    `/api/retrievals` (`exposure.py`), and it is required, so an app cannot be
    built without saying where it is reachable.

    `bundle_dirs` are the directories the page may come from, in the order
    they are tried (`bundle.bundle_candidates`). `bundle_override` is the
    directory `EPIMEMER_VIZ_BUNDLE_DIR` named, if any, so a missing page can
    say why. The page is looked for on every request, so a bundle fetched
    while the hub runs is served from the next request on.

    State lives in two dicts captured by the route closures (single event loop,
    so no locks beyond what each await naturally serializes):

    - ``sessions``: session_id -> {ws, info, schema_version, pending_rpcs,
      connected, last_event_at, drop_handle, actions, retrievals}
    - ``browsers``: WebSocket -> {seq, session, graphs}  (per-connection seq +
      subscription to one session and an optional graph set)

    ``actions`` is the log's bounded ring (EVENT_LOG.md §4.2). It hangs off the
    session because every event already passes through one line here, where the
    hub stamps ``session_id`` before fan-out — so the append is one statement at
    a place that already exists, and a browser gets backfill on subscribe with
    no RPC round-trip and without waking a session process.

    Stated plainly, because it is easy to oversell: this survives browser
    reloads, which is the case that matters. It does **not** survive an MCP
    restart — ``session_id`` is a fresh uuid4 per process, so a restarted server
    registers as a different session with an empty ring. Only ``query_changes``
    (§6) is durable.
    """
    sessions: dict[str, dict[str, Any]] = {}
    browsers: dict[WebSocket, dict[str, Any]] = {}
    background_tasks: set[asyncio.Task[None]] = set()
    loopback = on_loopback(bind_host)
    candidates = tuple(bundle_dirs)

    def _spawn_background(coro) -> None:
        task = asyncio.create_task(coro)
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

    # --- browser fan-out ---

    async def _send(ws: WebSocket, st: dict[str, Any], message: dict) -> bool:
        """One message to one browser, stamped with that browser's own `seq`.

        `seq` is per connection, and the first message on a connection carries
        1. It detects a drop on this socket and says nothing about position in
        any stream, which is why a log entry carries its own `action_id`
        (EVENT_LOG.md §4.1).
        """
        st["seq"] += 1
        try:
            await ws.send_text(json.dumps({**message, "seq": st["seq"]}))
            return True
        except Exception:
            return False

    async def _fanout(message: dict, predicate: Callable[[dict], bool]) -> None:
        if not browsers:
            return
        targets = [(ws, st) for ws, st in browsers.items() if predicate(st)]
        alive = await asyncio.gather(*[_send(ws, st, message) for ws, st in targets])
        for (ws, _), ok in zip(targets, alive, strict=True):
            if not ok:
                browsers.pop(ws, None)

    async def _broadcast_system(message: dict) -> None:
        """Send a system message (session up/down) to every browser."""
        await _fanout(message, lambda st: True)

    async def _broadcast_event(payload: dict) -> None:
        """Send an event to browsers subscribed to its session (and graph)."""
        await _fanout(payload, _subscribed(payload))

    async def _replay(ws: WebSocket, st: dict[str, Any]) -> None:
        """Hand one browser the acts and records it missed, oldest first.

        The same subscription test the live path uses, so a replayed entry can
        never reach a browser a live one would not have — an entry from graph A
        must not highlight into graph B (VISUALISATION.md A.2). Per-session by
        construction: the ring hangs off the session,
        so records from two sessions cannot mix however they interleave in time.
        """
        sess = sessions.get(st["session"] or "")
        if sess is None:
            return
        for ring_key in _RING_ORDER:
            for payload in backfill(sess[ring_key]):
                if _subscribed(payload)(st) and not await _send(ws, st, payload):
                    browsers.pop(ws, None)
                    return

    def _session_public(sid: str, sess: dict[str, Any]) -> dict:
        info: SessionInfo = sess["info"]
        return {
            **info.model_dump(mode="json"),
            # The contract this session speaks, so a client can tell before it
            # asks; `protocol.UNVERSIONED_SCHEMA`, 0, for one whose Register
            # predates the field.
            "schema_version": sess["schema_version"],
            "connected": sess["connected"],
            "last_event_at": sess["last_event_at"].isoformat() if sess["last_event_at"] else None,
        }

    # --- RPC to a session ---

    async def _rpc(session_id: str, method: str, params: dict) -> dict:
        sess = sessions.get(session_id)
        if sess is None or not sess["connected"]:
            raise LookupError(f"session {session_id!r} not connected")

        request_id = uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        sess["pending_rpcs"][request_id] = fut
        try:
            await sess["ws"].send_text(
                RpcRequest(request_id=request_id, method=method, params=params).model_dump_json()
            )
            return await asyncio.wait_for(fut, timeout=RPC_TIMEOUT_SECONDS)
        finally:
            sess["pending_rpcs"].pop(request_id, None)

    # --- session (ingest) socket ---

    async def handle_ingest(ws: WebSocket) -> None:
        if not _allowed_origin(ws.headers.get("origin"), loopback=loopback):
            await ws.close(code=1008)
            return
        await ws.accept()
        # First message must be a Register.
        try:
            first = json.loads(await ws.receive_text())
        except WebSocketDisconnect, json.JSONDecodeError:
            await ws.close(code=1002)
            return
        if not isinstance(first, dict) or first.get("type") != "register":
            await ws.close(code=1002)
            return
        try:
            register = Register.model_validate(first)
        except ValidationError:
            await ws.close(code=1002)
            return

        info = register.info
        sid = info.session_id

        # Reconnect of a known session: cancel any pending drop, fail orphaned
        # RPCs from the superseded socket, and reuse the slot.
        existing = sessions.get(sid)
        if existing is not None:
            if existing.get("drop_handle") is not None:
                existing["drop_handle"].cancel()
            for fut in existing["pending_rpcs"].values():
                if not fut.done():
                    fut.set_exception(ConnectionError("session reconnected"))
            existing["pending_rpcs"].clear()

        sessions[sid] = {
            "ws": ws,
            "info": info,
            "schema_version": spoken_schema_version(register),
            "pending_rpcs": {},
            "connected": True,
            "last_event_at": existing["last_event_at"] if existing else None,
            "drop_handle": None,
            # A reconnecting session keeps both rings: the process is the same
            # one, its ids carry on, and dropping them here would empty the
            # panel on every hub blip.
            "actions": existing["actions"] if existing else (),
            "retrievals": existing["retrievals"] if existing else (),
        }
        logger.info(
            "Session registered: %s (%s:%s pid %s)", sid, info.backend, info.active_graph, info.pid
        )
        await _broadcast_system(
            {"type": "session_connected", "session": _session_public(sid, sessions[sid])}
        )

        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")

                if mtype == "event":
                    raw_payload = msg.get("payload", {})
                    if not isinstance(raw_payload, dict):
                        continue
                    payload = dict(raw_payload)
                    event_type = payload.get("event_type", "")
                    if not isinstance(event_type, str):
                        event_type = ""
                    # Cut here, before the ring and the fan-out, so the live
                    # stream and the replay both carry what this bind allows.
                    if not loopback and event_type == RETRIEVAL_EVENT_TYPE:
                        payload = _structural_event(payload)
                    payload["session_id"] = sid
                    sessions[sid]["last_event_at"] = _now()
                    ring_key = _RING_KEYS.get(event_type)
                    if ring_key is not None:
                        sessions[sid][ring_key] = remember(
                            sessions[sid][ring_key],
                            payload,
                            capacity=_ring_capacity(event_type),
                        )
                    await _broadcast_event(payload)

                elif mtype == "register":
                    # active_graph (or other info) changed: update registry.
                    try:
                        again = Register.model_validate(msg)
                    except ValidationError:
                        continue
                    if again.info.session_id != sid:
                        continue
                    sessions[sid]["info"] = again.info
                    sessions[sid]["schema_version"] = spoken_schema_version(again)
                    await _broadcast_system(
                        {
                            "type": "session_connected",
                            "session": _session_public(sid, sessions[sid]),
                        }
                    )

                elif mtype == "rpc_response":
                    req_id = msg.get("request_id")
                    if not isinstance(req_id, str):
                        continue
                    fut = sessions[sid]["pending_rpcs"].get(req_id)
                    if fut is not None and not fut.done():
                        if msg.get("error"):
                            fut.set_exception(RuntimeError(str(msg["error"])))
                        else:
                            result = msg.get("result")
                            fut.set_result(result if isinstance(result, dict) else {})
        except WebSocketDisconnect:
            pass
        finally:
            await _mark_disconnected(sid, ws)

    async def _mark_disconnected(sid: str, ws: WebSocket) -> None:
        sess = sessions.get(sid)
        # Only act if this ws is still the registered one (guards races with a reconnect).
        if sess is None or sess["ws"] is not ws:
            return
        sess["connected"] = False
        # Fail any in-flight RPCs so callers get a prompt error, not a timeout.
        for fut in sess["pending_rpcs"].values():
            if not fut.done():
                fut.set_exception(ConnectionError("session disconnected"))
        sess["pending_rpcs"].clear()

        loop = asyncio.get_running_loop()

        def _drop() -> None:
            cur = sessions.get(sid)
            if cur is not None and not cur["connected"]:
                sessions.pop(sid, None)
                _spawn_background(_broadcast_system({"type": "session_dropped", "session_id": sid}))

        sess["drop_handle"] = loop.call_later(DISCONNECT_GRACE_SECONDS, _drop)
        logger.info("Session disconnected: %s", sid)
        await _broadcast_system({"type": "session_disconnected", "session_id": sid})

    # --- browser socket ---

    async def handle_browser(ws: WebSocket) -> None:
        if not _allowed_origin(ws.headers.get("origin"), loopback=loopback):
            await ws.close(code=1008)
            return
        await ws.accept()
        browsers[ws] = {"seq": 0, "session": None, "graphs": None}
        logger.info("Browser connected (%d total)", len(browsers))
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError, TypeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                sub = msg.get("subscribe")
                if isinstance(sub, dict):
                    session = sub.get("session")
                    if session is not None and not isinstance(session, str):
                        continue
                    graphs = sub.get("graphs")
                    if graphs is not None:
                        if not isinstance(graphs, list) or not all(
                            isinstance(g, str) for g in graphs
                        ):
                            continue
                        graph_set: set[str] | None = set(graphs)
                    else:
                        graph_set = None
                    st = browsers[ws]
                    st["session"] = session
                    st["graphs"] = graph_set
                    # You open the dashboard *after* noticing the agent did
                    # something, so a live-only stream is empty exactly when it
                    # is wanted (EVENT_LOG.md §4.2).
                    await _replay(ws, st)
        except WebSocketDisconnect:
            pass
        finally:
            browsers.pop(ws, None)
            logger.info("Browser disconnected (%d remaining)", len(browsers))

    # --- HTTP endpoints ---

    async def api_health(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "service": HUB_SERVICE,
                "pid": os.getpid(),
                "version": VERSION,
                "schema_version": VIZ_SCHEMA_VERSION,
                "sessions": len(sessions),
            }
        )

    async def api_sessions(request: Request) -> JSONResponse:
        return JSONResponse([_session_public(sid, s) for sid, s in sessions.items()])

    async def api_graphs(request: Request) -> JSONResponse:
        session_id = request.query_params.get("session")
        if not session_id:
            return JSONResponse({"error": "Missing 'session' query parameter"}, status_code=400)
        return await _rpc_endpoint(session_id, "list_graphs", {})

    async def api_warnings(request: Request) -> JSONResponse:
        """What this session's active graph does about advisories.

        Read-only, and the dashboard's panel is too: a write from the browser
        would be the first write into a graph with no author, and every change
        today is journalled against a session and a judge
        (`EVENT_LOG.md` §12.4).
        """
        session_id = request.query_params.get("session")
        if not session_id:
            return JSONResponse({"error": "Missing 'session' query parameter"}, status_code=400)
        return await _rpc_endpoint(session_id, "warnings", {})

    async def api_snapshot(request: Request) -> JSONResponse:
        session_id = request.query_params.get("session")
        graph = request.query_params.get("graph")
        if not session_id or not graph:
            return JSONResponse(
                {"error": "Missing 'session' or 'graph' query parameter"}, status_code=400
            )
        return await _rpc_endpoint(session_id, "snapshot", {"graph": graph})

    async def api_embeddings(request: Request) -> JSONResponse:
        """The vectors of one graph's active nodes, of one type when asked.

        Its own route rather than part of the snapshot, which would grow
        several times over to carry them (`snapshot.assemble_embeddings`).
        The type is checked here, so a misspelt one is a 400 naming the values
        rather than a round trip to the session.
        """
        session_id = request.query_params.get("session")
        graph = request.query_params.get("graph")
        if not session_id or not graph:
            return JSONResponse(
                {"error": "Missing 'session' or 'graph' query parameter"}, status_code=400
            )
        node_type = request.query_params.get("node_type")
        allowed = [kind.value for kind in NodeType]
        if node_type is not None and node_type not in allowed:
            return JSONResponse(
                {"error": f"Invalid 'node_type' query parameter; allowed: {', '.join(allowed)}"},
                status_code=400,
            )
        return await _rpc_endpoint(
            session_id, "embeddings", {"graph": graph, "node_type": node_type}
        )

    async def api_retrievals(request: Request) -> JSONResponse:
        """This session's retrieval records, asked of the session process.

        On a loopback bind the records come back whole, query and response
        text included. On any other bind every record is cut to structural
        metadata here, before it leaves the hub (`exposure.py`): anyone who can
        reach the hub can call this route, so the text stays in the session
        process and the dashboard does not show it. The hub's own bind
        decides, never a session's configuration, since a hub can be started
        with another host than the one a session names.

        It stops answering when the session exits; the hub's mirror is what
        survives that (§3.2).
        """
        session_id = request.query_params.get("session")
        if not session_id:
            return JSONResponse({"error": "Missing 'session' query parameter"}, status_code=400)
        return await _rpc_endpoint(
            session_id, "retrievals", {}, shape=None if loopback else _structural_records
        )

    async def _rpc_endpoint(
        session_id: str,
        method: str,
        params: dict,
        shape: Callable[[dict], dict] | None = None,
    ) -> JSONResponse:
        """A session's answer to `method`, passed through `shape` where one is given."""
        try:
            result = await _rpc(session_id, method, params)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except TimeoutError:
            return JSONResponse({"error": "session RPC timed out"}, status_code=504)
        except (ConnectionError, RuntimeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(result if shape is None else shape(result))

    async def _page(request: Request) -> Response:
        """A file of the page, from the first bundle that holds an `index.html`.

        The API and both sockets work without a bundle; the page is the only
        thing missing then, and `/` says how to get it. `StaticFiles` does the
        lookup: it refuses a path or a symlink that leads outside the bundle,
        and answers a conditional request with 304.
        """
        requested = _requested_file(request.path_params["path"])
        bundle = await asyncio.to_thread(served_bundle, candidates)
        if bundle is None:
            if requested == ".":
                return PlainTextResponse(_no_page_text(bundle_override), status_code=503)
            return PlainTextResponse("Not Found", status_code=404)
        if requested == ".":
            requested = INDEX_FILE
        static = StaticFiles(directory=bundle, check_dir=False)
        return _with_page_headers(await static.get_response(requested, request.scope), requested)

    # The page's catch-all comes last, so it only sees what no API or socket
    # route claimed.
    routes = [
        Route("/api/health", api_health),
        Route("/api/sessions", api_sessions),
        Route("/api/graphs", api_graphs),
        Route("/api/warnings", api_warnings),
        Route("/api/snapshot", api_snapshot),
        Route("/api/embeddings", api_embeddings),
        Route("/api/retrievals", api_retrievals),
        WebSocketRoute("/ws", handle_browser),
        WebSocketRoute("/ingest", handle_ingest),
        Route("/{path:path}", _page),
    ]

    return Starlette(routes=routes)


# ----------------------------------------------------------------------------
# CLI / process lifecycle
# ----------------------------------------------------------------------------


def _hub_host_port() -> tuple[str, int]:
    return (
        os.environ.get("EPIMEMER_VIZ_HOST", "127.0.0.1"),
        int(os.environ.get("EPIMEMER_VIZ_PORT", "8765")),
    )


def _try_bind(host: str, port: int) -> socket.socket | None:
    """Bind (host, port) and return the socket, or None if the port is taken."""
    bare = host.strip("[]")
    try:
        addr = ipaddress.ip_address(bare)
        family = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
    except ValueError:
        try:
            infos = socket.getaddrinfo(bare, port, type=socket.SOCK_STREAM)
            family = infos[0][0]
        except OSError:
            return None
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((bare, port))
    except OSError:
        sock.close()
        return None
    return sock


def probe_health(host: str, port: int, timeout: float = 0.5) -> dict | None:
    """Return the health JSON iff an epimemer hub answers on (host, port)."""
    url = f"http://{_format_host(host)}:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 (localhost)
            data = json.loads(resp.read().decode())
    except Exception:
        return None
    return data if isinstance(data, dict) and data.get("service") == HUB_SERVICE else None


def _get_json(url: str, timeout: float = 1.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 (localhost)
            return json.loads(resp.read().decode())
    except Exception:
        return None


def hub_sessions(host: str, port: int, timeout: float = 1.0) -> list | None:
    """The hub's live session list, or None if the hub is unreachable."""
    return _get_json(f"http://{_format_host(host)}:{port}/api/sessions", timeout)


def _spawn_detached_hub(host: str, port: int, log_file: str | None, log_level: str) -> None:
    """Launch a hub in a new session so it outlives this MCP process.

    The hub reads its settings from the environment alone, so what the server
    read from a settings file is handed over there.
    """
    import subprocess

    env = dict(os.environ)
    env["EPIMEMER_VIZ_HOST"] = host
    env["EPIMEMER_VIZ_PORT"] = str(port)
    env["EPIMEMER_LOG_LEVEL"] = log_level

    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        out = open(log_file, "a")  # noqa: SIM115
    else:
        out = subprocess.DEVNULL
    try:
        subprocess.Popen(
            [sys.executable, "-m", "epimemer.visualization.hub"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
        )
    finally:
        if log_file:
            out.close()


async def ensure_hub_running(
    host: str,
    port: int,
    *,
    autospawn: bool = True,
    wait: float = 3.0,
    log_file: str | None = None,
    log_level: str = "INFO",
) -> bool:
    """Return True if a hub is reachable, auto-spawning a detached one if not.

    The health probe is blocking, so it runs off the event loop. If two MCP
    processes race to spawn, the loser's hub exits cleanly on the bind conflict
    (see ``run``) — harmless.
    """
    if await asyncio.to_thread(probe_health, host, port) is not None:
        return True
    if not autospawn:
        return False
    _spawn_detached_hub(host, port, log_file, log_level)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        await asyncio.sleep(0.15)
        if await asyncio.to_thread(probe_health, host, port) is not None:
            return True
    return False


def _write_pidfile() -> None:
    path = _pidfile_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()))


def _remove_pidfile() -> None:
    try:
        _pidfile_path().unlink()
    except FileNotFoundError:
        pass


def _read_pidfile() -> int | None:
    try:
        return int(_pidfile_path().read_text().strip())
    except FileNotFoundError, ValueError:
        return None


def run() -> int:
    """Bind the port and serve the hub, forever. Returns a process exit code."""
    host, port = _hub_host_port()
    sock = _try_bind(host, port)
    if sock is None:
        # Someone already holds the port. Lost the spawn race iff it's a hub.
        if probe_health(host, port) is not None:
            print(f"epimemer viz hub already running on {host}:{port}", file=sys.stderr)
            return 0
        print(
            f"port {host}:{port} is held by a non-epimemer process; refusing to start",
            file=sys.stderr,
        )
        return 1

    _write_pidfile()
    formatted_host = _format_host(host)
    logger.info("Visualization hub listening on http://%s:%d", formatted_host, port)
    home = Path.home()
    bundle_dirs = bundle_candidates(os.environ, home)
    logger.info("Serving the page from %s", ", ".join(map(str, bundle_dirs)))
    config = uvicorn.Config(
        create_hub_app(
            bind_host=host,
            bundle_dirs=bundle_dirs,
            bundle_override=bundle_dir_override(os.environ, home),
        ),
        log_level="warning",
        lifespan="off",
        ws_max_size=INGEST_MAX_MESSAGE_BYTES,
    )
    server = uvicorn.Server(config)
    try:
        asyncio.run(server.serve(sockets=[sock]))
    finally:
        _remove_pidfile()
    return 0


def status() -> int:
    host, port = _hub_host_port()
    formatted_host = _format_host(host)
    health = probe_health(host, port, timeout=1.0)
    if health is None:
        print(f"viz hub: not running (nothing healthy on {formatted_host}:{port})")
        return 1
    print(
        f"viz hub: running on {formatted_host}:{port} "
        f"(pid {health.get('pid')}, version {health.get('version')})"
    )
    sessions = _get_json(f"http://{formatted_host}:{port}/api/sessions") or []
    if not sessions:
        print("  sessions: none")
    for s in sessions:
        state = "connected" if s.get("connected") else "disconnected"
        print(
            f"  - {s.get('backend')}:{s.get('active_graph')} "
            f"(pid {s.get('pid')}, session {str(s.get('session_id'))[:8]}, {state})"
        )
    return 0


def stop() -> int:
    pid = _read_pidfile()
    if pid is None:
        print("viz hub: no pidfile; nothing to stop", file=sys.stderr)
        return 1
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print("viz hub: process not running; clearing stale pidfile")
        _remove_pidfile()
        return 0
    for _ in range(30):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            _remove_pidfile()
            print(f"viz hub stopped (pid {pid})")
            return 0
        time.sleep(0.1)
    print(f"viz hub: sent SIGTERM to pid {pid}; still shutting down", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="epimemer-viz", description="Epimemer visualization hub.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--status", action="store_true", help="Report hub + session status and exit."
    )
    group.add_argument("--stop", action="store_true", help="Stop a running hub and exit.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=os.environ.get("EPIMEMER_LOG_LEVEL", "INFO"))
    if args.status:
        return status()
    if args.stop:
        return stop()
    return run()


if __name__ == "__main__":
    sys.exit(main())
