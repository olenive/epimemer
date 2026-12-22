"""Tests for the visualization hub (relay + session registry).

The hub is inherently multi-connection, so these run it under a real uvicorn
server on a random port *inside the test event loop* — ingest sockets, browser
sockets, and HTTP RPC calls are then genuinely concurrent, which the synchronous
Starlette TestClient cannot express (an in-flight HTTP RPC must be answered by a
message the test drives onto the ingest socket).
"""

import asyncio
import http.client
import json
import socket
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
import websockets

from epimemer.core.types import EmbeddingRecord, Fact, RawDocument, Segment, Topic
from epimemer.storage.memory import InMemoryStorage
from epimemer.visualization import hub as hubmod
from epimemer.visualization.bundle import (
    BUNDLE_DIR_ENV,
    bundle_candidates,
    bundle_dir,
    bundle_dir_override,
)
from epimemer.visualization.event_bus import InProcessEventBus
from epimemer.visualization.events import PipelineStarted
from epimemer.visualization.hub import create_hub_app
from epimemer.visualization.hub_client import start_hub_client
from epimemer.visualization.instrumented_storage import instrument_storage
from epimemer.visualization.protocol import (
    INGEST_MAX_MESSAGE_BYTES,
    UNVERSIONED_SCHEMA,
    VIZ_SCHEMA_VERSION,
    PublishEvent,
    Register,
    RpcResponse,
    SessionInfo,
)


def _session(session_id: str, *, backend: str = "surrealdb", graph: str = "memory") -> SessionInfo:
    return SessionInfo(session_id=session_id, pid=1234, backend=backend, active_graph=graph)


def _node_event(graph: str = "memory") -> dict:
    return {
        "category": "graph",
        "event_type": "node_stored",
        "graph": graph,
        "node": {"node_id": "n1", "content": "hi"},
    }


async def _http_get(addr: str, path: str, timeout: float = 10.0) -> tuple[int, str]:
    """Blocking GET run off-loop, so it can be awaited concurrently with ws work."""

    def _do() -> tuple[int, str]:
        try:
            with urllib.request.urlopen(f"http://{addr}{path}", timeout=timeout) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    return await asyncio.to_thread(_do)


async def _wait(pred, timeout: float = 3.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met within timeout")


async def _http_raw(
    addr: str, path: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    """A GET sent with its path exactly as written, run off-loop.

    `http.client` leaves `..` segments and percent escapes alone, so the hub
    sees the request a hostile client would send rather than one a polite
    client had tidied up first.
    """

    def _do() -> tuple[int, dict[str, str], bytes]:
        host, port = addr.split(":")
        conn = http.client.HTTPConnection(host, int(port), timeout=10)
        try:
            conn.request("GET", path, headers=headers or {})
            response = conn.getresponse()
            return (
                response.status,
                {name.lower(): value for name, value in response.getheaders()},
                response.read(),
            )
        finally:
            conn.close()

    return await asyncio.to_thread(_do)


def _write_bundle(directory: Path, files: dict[str, bytes]) -> Path:
    for name, content in files.items():
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_bytes(content)
    return directory


@asynccontextmanager
async def _serving(
    bind_host: str, *, bundle_dirs: tuple[Path, ...] = (), bundle_override: Path | None = None
):
    """A hub told it is bound to `bind_host`, listening on a loopback port.

    The app reads its bind address as a value, so a test can ask what a hub
    bound to every interface would serve without opening one to the network.
    It serves its page from `bundle_dirs`, none unless a test gives some.
    """
    app = create_hub_app(
        bind_host=bind_host, bundle_dirs=bundle_dirs, bundle_override=bundle_override
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    # The ceiling `run()` gives uvicorn, so an oversized answer meets the
    # limit it would meet in a real hub.
    server = uvicorn.Server(
        uvicorn.Config(
            app, log_level="warning", lifespan="off", ws_max_size=INGEST_MAX_MESSAGE_BYTES
        )
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    for _ in range(300):
        if server.started:
            break
        await asyncio.sleep(0.01)
    assert server.started, "hub server did not start"

    addr = f"127.0.0.1:{port}"
    try:
        yield SimpleNamespace(addr=addr, ingest=f"ws://{addr}/ingest", ws=f"ws://{addr}/ws")
    finally:
        server.should_exit = True
        await task


@pytest.fixture
async def hub():
    async with _serving("127.0.0.1") as serving:
        yield serving


@pytest.fixture
async def exposed_hub():
    """A hub bound to every interface, where anyone who can route to it reads it."""
    async with _serving("0.0.0.0") as serving:
        yield serving


async def _register(ws, info: SessionInfo) -> None:
    await ws.send(Register(info=info).model_dump_json())


async def _sessions(addr: str) -> list[dict]:
    _, body = await _http_get(addr, "/api/sessions")
    return json.loads(body)


# --- registry ---


async def test_register_lists_session(hub):
    async with websockets.connect(hub.ingest) as ws:
        await _register(ws, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))
        sessions = await _sessions(hub.addr)
        assert sessions[0]["session_id"] == "s-a"
        assert sessions[0]["backend"] == "surrealdb"
        assert sessions[0]["active_graph"] == "memory"
        assert sessions[0]["connected"] is True


async def _pred_len(addr: str, n: int) -> bool:
    return len(await _sessions(addr)) == n


# --- the contract's version ---


def test_a_register_names_the_contract_it_speaks():
    sent = json.loads(Register(info=_session("s-a")).model_dump_json())

    assert sent["schema_version"] == VIZ_SCHEMA_VERSION


async def test_health_names_the_contract_the_hub_speaks(hub):
    status, body = await _http_get(hub.addr, "/api/health")

    assert status == 200
    assert json.loads(body)["schema_version"] == VIZ_SCHEMA_VERSION


async def test_each_session_is_listed_with_the_contract_it_speaks(hub):
    async with websockets.connect(hub.ingest) as ws:
        await _register(ws, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        [listed] = await _sessions(hub.addr)

    assert listed["schema_version"] == VIZ_SCHEMA_VERSION


async def test_a_session_whose_register_predates_the_field_is_listed_as_0(hub):
    """Listed as a number, so a client compares it like any other version,
    rather than left out or filled in with the version the hub speaks."""
    older = {"type": "register", "info": _session("s-old").model_dump(mode="json")}
    async with websockets.connect(hub.ingest) as ws:
        await ws.send(json.dumps(older))
        await _wait(lambda: _pred_len(hub.addr, 1))

        [listed] = await _sessions(hub.addr)

    assert UNVERSIONED_SCHEMA == 0
    assert listed["schema_version"] == UNVERSIONED_SCHEMA


async def test_a_re_register_updates_the_listed_version(hub):
    async with websockets.connect(hub.ingest) as ws:
        older = {"type": "register", "info": _session("s-a").model_dump(mode="json")}
        await ws.send(json.dumps(older))
        await _wait(lambda: _pred_len(hub.addr, 1))
        await _register(ws, _session("s-a", graph="other"))

        async def _current() -> bool:
            [listed] = await _sessions(hub.addr)
            return listed["schema_version"] == VIZ_SCHEMA_VERSION

        await _wait(_current)


async def test_a_register_that_does_not_parse_is_refused(hub):
    """The same refusal as a first message that is not a Register at all."""
    malformed = {
        "type": "register",
        "info": _session("s-a").model_dump(mode="json"),
        "schema_version": "one",
    }
    async with websockets.connect(hub.ingest) as ws:
        await ws.send(json.dumps(malformed))
        with pytest.raises(websockets.ConnectionClosed) as closed:
            await asyncio.wait_for(ws.recv(), timeout=3)

    assert closed.value.rcvd.code == 1002
    assert await _sessions(hub.addr) == []


async def test_disconnect_marks_session_not_connected(hub):
    async with websockets.connect(hub.ingest) as ws:
        await _register(ws, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))
    # socket closed on exit; session stays listed (grace period) but disconnected

    async def _disconnected() -> bool:
        sessions = await _sessions(hub.addr)
        return len(sessions) == 1 and sessions[0]["connected"] is False

    await _wait(_disconnected)


# --- event fan-out ---


async def test_event_fans_out_with_session_id_and_seq(hub):
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        async with websockets.connect(hub.ws) as browser:
            await browser.send(json.dumps({"subscribe": {"session": "s-a", "graphs": None}}))
            await asyncio.sleep(0.1)  # let the subscription register

            await sess.send(PublishEvent(payload=_node_event()).model_dump_json())
            msg = json.loads(await asyncio.wait_for(browser.recv(), timeout=3))

            assert msg["event_type"] == "node_stored"
            assert msg["session_id"] == "s-a"
            assert msg["seq"] == 1


async def test_browser_only_receives_its_subscribed_session(hub):
    async with websockets.connect(hub.ingest) as sess_a, websockets.connect(hub.ingest) as sess_b:
        await _register(sess_a, _session("s-a"))
        await _register(sess_b, _session("s-b"))
        await _wait(lambda: _pred_len(hub.addr, 2))

        async with websockets.connect(hub.ws) as browser:
            await browser.send(json.dumps({"subscribe": {"session": "s-a", "graphs": None}}))
            await asyncio.sleep(0.1)

            # An event from the *other* session must not reach this browser.
            await sess_b.send(PublishEvent(payload=_node_event()).model_dump_json())
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(browser.recv(), timeout=0.5)

            # ...but an event from the subscribed session does.
            await sess_a.send(PublishEvent(payload=_node_event()).model_dump_json())
            msg = json.loads(await asyncio.wait_for(browser.recv(), timeout=3))
            assert msg["session_id"] == "s-a"


# --- the log ring (EVENT_LOG.md §4.2) ---


def _action(action_id: str, *, graph: str = "memory", verb: str = "stored") -> dict:
    return {
        "category": "graph",
        "event_type": "graph_action_recorded",
        "graph": graph,
        "action_id": action_id,
        "verb": verb,
        "subjects": ["n1"],
        "counts": {"nodes": 1},
        "summary": f"stored ({action_id})",
    }


def _advisory(action_id: str, *, graph: str = "memory", tool: str = "record_variant") -> dict:
    return {
        "category": "graph",
        "event_type": "advisory_raised",
        "graph": graph,
        "action_id": action_id,
        "tool": tool,
        "kind": "same_metacontext_variant",
        "message": "these facts share a metacontext",
        "subjects": ["n1", "n2"],
        "detail": {},
        "action": "proceed",
        "surfaced": True,
        "notify_user": False,
        "judged_by": None,
    }


async def _subscribe(browser, session: str, graphs=None) -> None:
    await browser.send(json.dumps({"subscribe": {"session": session, "graphs": graphs}}))


async def _drain(browser, n: int, timeout: float = 3.0) -> list[dict]:
    return [json.loads(await asyncio.wait_for(browser.recv(), timeout=timeout)) for _ in range(n)]


async def test_ring_evicts_oldest_and_backfills_on_subscribe(hub, monkeypatch):
    """§4.2: bounded and replayable.

    A browser opened *after* the agent did something is the normal case — you
    open the dashboard because you noticed. A live-only stream is empty exactly
    then.
    """
    monkeypatch.setattr(hubmod, "LOG_RING_CAPACITY", 3)
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        for i in range(5):
            await sess.send(PublishEvent(payload=_action(f"{i:03d}")).model_dump_json())
        await asyncio.sleep(0.1)

        async with websockets.connect(hub.ws) as browser:
            await _subscribe(browser, "s-a")
            replayed = await _drain(browser, 3)

    assert [m["action_id"] for m in replayed] == ["002", "003", "004"]
    assert all(m["session_id"] == "s-a" for m in replayed)


async def test_the_ring_keeps_only_the_coarse_stream(hub):
    """It selects on `event_type`, not on category — every graph event carries
    `category: graph`, and remembering all of them is the firehose §3 refused."""
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        await sess.send(PublishEvent(payload=_node_event()).model_dump_json())
        await sess.send(PublishEvent(payload=_action("001")).model_dump_json())
        await asyncio.sleep(0.1)

        async with websockets.connect(hub.ws) as browser:
            await _subscribe(browser, "s-a")
            replayed = await _drain(browser, 1)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(browser.recv(), timeout=0.3)

    assert [m["event_type"] for m in replayed] == ["graph_action_recorded"]


async def test_warnings_and_acts_replay_as_one_sequence(hub):
    """`EVENT_LOG.md` §12.3: the ring keeps both, because replay has to
    reproduce arrival order and a warning reads as a line after what it was
    about."""
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        await sess.send(PublishEvent(payload=_action("001")).model_dump_json())
        await sess.send(PublishEvent(payload=_advisory("002")).model_dump_json())
        await sess.send(PublishEvent(payload=_action("003")).model_dump_json())
        await asyncio.sleep(0.1)

        async with websockets.connect(hub.ws) as browser:
            await _subscribe(browser, "s-a")
            replayed = await _drain(browser, 3)

    assert [m["action_id"] for m in replayed] == ["001", "002", "003"]
    assert [m["event_type"] for m in replayed] == [
        "graph_action_recorded",
        "advisory_raised",
        "graph_action_recorded",
    ]


async def test_a_warning_relays_live_to_a_subscribed_browser(hub):
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        async with websockets.connect(hub.ws) as browser:
            await _subscribe(browser, "s-a")
            await sess.send(PublishEvent(payload=_advisory("001")).model_dump_json())
            (relayed,) = await _drain(browser, 1)

    assert relayed["event_type"] == "advisory_raised"
    assert relayed["session_id"] == "s-a"


async def test_a_warning_stays_inside_the_viewed_graph(hub):
    """The same rule acts follow: a warning about graph A must not reach a
    browser watching graph B, live or replayed."""
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        await sess.send(PublishEvent(payload=_advisory("001", graph="alpha")).model_dump_json())
        await sess.send(PublishEvent(payload=_advisory("002", graph="beta")).model_dump_json())
        await asyncio.sleep(0.1)

        async with websockets.connect(hub.ws) as browser:
            await _subscribe(browser, "s-a", graphs=["beta"])
            replayed = await _drain(browser, 1)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(browser.recv(), timeout=0.3)

    assert [m["action_id"] for m in replayed] == ["002"]


async def test_document_segment_and_embedding_events_stay_inside_their_graph(hub):
    """A viewer of one graph must not receive another graph's document and
    segment previews. Pipeline events carry no graph and reach every viewer of
    the session, as the contract promises."""
    raw = InMemoryStorage()
    await raw.switch_database("beta")
    await raw.store_document(RawDocument(id="d1", content="A beta passage."))
    bus = InProcessEventBus()
    storage = instrument_storage(raw, bus)
    stop = await start_hub_client(bus, raw, _session("s-a", graph="beta"), hub.ingest)
    try:
        await _wait(lambda: _pred_len(hub.addr, 1))
        async with websockets.connect(hub.ws) as alpha, websockets.connect(hub.ws) as beta:
            await _subscribe(alpha, "s-a", graphs=["alpha"])
            await _subscribe(beta, "s-a", graphs=["beta"])
            await asyncio.sleep(0.1)

            await storage.store_document(RawDocument(id="d2", content="Another beta passage."))
            await storage.store_segment(
                Segment(id="s1", source_id="d1", text="A beta passage.", span_start=0, span_end=15)
            )
            await storage.store_embedding(
                EmbeddingRecord(item_id="n1", model_id="m", vector=[0.1, 0.2])
            )
            await bus.publish(
                PipelineStarted(pipeline_name="store", place_names=[], transition_names=[])
            )

            seen_by_beta = await _drain(beta, 4)
            seen_by_alpha = await _drain(alpha, 1)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(alpha.recv(), timeout=0.3)
    finally:
        await stop()

    assert [(m["event_type"], m["graph"]) for m in seen_by_beta] == [
        ("document_stored", "beta"),
        ("segment_stored", "beta"),
        ("embedding_stored", "beta"),
        ("pipeline_started", ""),
    ]
    assert [m["event_type"] for m in seen_by_alpha] == ["pipeline_started"]


async def test_the_warning_settings_rpc_reaches_the_session(hub):
    """Read-only, and answered where the graph's overrides live (`EVENT_LOG.md` §12.4)."""
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        pending = asyncio.create_task(_http_get(hub.addr, "/api/warnings?session=s-a"))
        req = json.loads(await asyncio.wait_for(sess.recv(), timeout=3))
        assert req["method"] == "warnings"
        canned = {
            "graph": "memory",
            "surface": True,
            "actions": {"cross_metacontext": "proceed"},
            "overridden": {},
        }
        await sess.send(RpcResponse(request_id=req["request_id"], result=canned).model_dump_json())

        status, body = await asyncio.wait_for(pending, timeout=3)

    assert status == 200
    assert json.loads(body) == canned


async def test_the_warning_settings_route_needs_a_session(hub):
    status, body = await _http_get(hub.addr, "/api/warnings")

    assert status == 400
    assert "session" in json.loads(body)["error"]


async def test_backfill_stays_inside_the_viewed_graph(hub):
    """`VISUALISATION.md` A.2: an entry from graph A
    must never highlight into graph B."""
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        await sess.send(PublishEvent(payload=_action("001", graph="alpha")).model_dump_json())
        await sess.send(PublishEvent(payload=_action("002", graph="beta")).model_dump_json())
        await asyncio.sleep(0.1)

        async with websockets.connect(hub.ws) as browser:
            await _subscribe(browser, "s-a", graphs=["beta"])
            replayed = await _drain(browser, 1)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(browser.recv(), timeout=0.3)

    assert [m["action_id"] for m in replayed] == ["002"]


async def test_action_ids_are_monotonic_across_browser_reconnects(hub):
    """§4.1: `seq` cannot carry this.

    It is assigned per browser connection at send time and restarts at 0 on
    reconnect, so two views of the same act disagree about its number. The
    `action_id` is assigned by the session that emitted the act, so it does not
    — which is what lets a log dedup a replay against what it already holds.
    A `seq`-based implementation passes every other test in this file.
    """
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        async with websockets.connect(hub.ws) as first:
            await _subscribe(first, "s-a")
            await asyncio.sleep(0.1)
            for i in range(2):
                await sess.send(PublishEvent(payload=_action(f"{i:03d}")).model_dump_json())
            live = await _drain(first, 2)

        await sess.send(PublishEvent(payload=_action("002")).model_dump_json())
        await asyncio.sleep(0.1)

        async with websockets.connect(hub.ws) as second:
            await _subscribe(second, "s-a")
            replayed = await _drain(second, 3)

    assert [m["seq"] for m in live] == [1, 2]
    assert [m["seq"] for m in replayed] == [1, 2, 3]  # seq restarted
    ids = [m["action_id"] for m in replayed]
    assert ids == sorted(ids) == ["000", "001", "002"]  # the ids did not
    assert [m["action_id"] for m in live] == ids[:2]


# --- the retrieval-record mirror (RETRIEVAL_PROVENANCE.md §3.2) ---


def _record(record_id: str, *, graph: str = "memory", payload: str = "{}") -> dict:
    return {
        "category": "graph",
        "event_type": "retrieval_recorded",
        "graph": graph,
        "record": {
            "record_id": record_id,
            "tool": "epimemer.search",
            "query": "deployment",
            "graph": graph,
            "retrieved": [{"node_id": "n1", "provenance": "vector", "score": 0.82}],
            "response_text": payload,
            "truncated": False,
        },
    }


async def test_records_survive_session_death_in_the_hub_ring(hub):
    """§3.2 revised. Session-side-only placement made records unreachable the
    moment the MCP process exited — the hub keeps disconnected sessions but
    raises on RPC to them, which is exactly the "open the dashboard after
    noticing" case this feature calls normal.
    """
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))
        await sess.send(PublishEvent(payload=_record("001")).model_dump_json())
        await asyncio.sleep(0.1)
    # The session is gone. The hub still lists it, and the RPC to it would now
    # raise — but the ring is here.

    async def _disconnected() -> bool:
        return (await _sessions(hub.addr))[0]["connected"] is False

    await _wait(_disconnected)

    async with websockets.connect(hub.ws) as browser:
        await _subscribe(browser, "s-a")
        replayed = await _drain(browser, 1)

    assert [m["record"]["record_id"] for m in replayed] == ["001"]


async def _mirrored(hub_ns, payload: dict) -> tuple[dict, dict]:
    """What a viewer gets of one record live, and what a later viewer gets replayed."""
    async with websockets.connect(hub_ns.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub_ns.addr, 1))
        async with websockets.connect(hub_ns.ws) as watching:
            await _subscribe(watching, "s-a")
            await asyncio.sleep(0.1)
            await sess.send(PublishEvent(payload=payload).model_dump_json())
            [live] = await _drain(watching, 1)
        async with websockets.connect(hub_ns.ws) as later:
            await _subscribe(later, "s-a")
            [replayed] = await _drain(later, 1)
    return live, replayed


async def test_a_loopback_hub_mirrors_the_record_whole(hub):
    """A session that names a loopback hub sends the whole record, and it stays whole."""
    sent = _record("001", payload='{"result": "the private answer"}')

    live, replayed = await _mirrored(hub, sent)

    assert live["record"] == sent["record"]
    assert replayed["record"] == sent["record"]


async def test_a_hub_on_another_bind_mirrors_structural_metadata_whatever_the_session_sent(
    exposed_hub,
):
    """The session decides what it sends by the host it names, and that can be a
    loopback one while the hub listens everywhere. The hub's own bind decides
    what it keeps and hands on, live and replayed."""
    sent = _record("001", payload='{"result": "the private answer"}')

    live, replayed = await _mirrored(exposed_hub, sent)

    stripped = {**sent["record"], "query": "", "response_text": ""}
    assert live["record"] == stripped
    assert replayed["record"] == stripped
    assert live["graph"] == "memory" and live["session_id"] == "s-a"
    assert "private" not in json.dumps([live, replayed])
    assert "deployment" not in json.dumps([live, replayed])


async def test_records_never_mix_across_sessions(hub):
    """Per-session keying is a contract, not an accident of placement.

    The identity unit is the MCP process, one per conversation; a browser that
    saw another session's records would be reading another conversation's.
    """
    async with websockets.connect(hub.ingest) as a, websockets.connect(hub.ingest) as b:
        await _register(a, _session("s-a"))
        await _register(b, _session("s-b"))
        await _wait(lambda: _pred_len(hub.addr, 2))

        await a.send(PublishEvent(payload=_record("a-1")).model_dump_json())
        await b.send(PublishEvent(payload=_record("b-1")).model_dump_json())
        await a.send(PublishEvent(payload=_record("a-2")).model_dump_json())
        await asyncio.sleep(0.1)

        async with websockets.connect(hub.ws) as browser:
            await _subscribe(browser, "s-a")
            replayed = await _drain(browser, 2)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(browser.recv(), timeout=0.3)

    assert [m["record"]["record_id"] for m in replayed] == ["a-1", "a-2"]


async def test_the_two_rings_are_bounded_separately(hub, monkeypatch):
    """Records carry payloads and acts do not, so they are sized by different
    things — one capacity for both would be wrong twice."""
    monkeypatch.setattr(hubmod, "RETRIEVAL_RING_CAPACITY", 2)
    monkeypatch.setattr(hubmod, "LOG_RING_CAPACITY", 4)
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        for i in range(4):
            await sess.send(PublishEvent(payload=_record(f"r{i}")).model_dump_json())
            await sess.send(PublishEvent(payload=_action(f"a{i}")).model_dump_json())
        await asyncio.sleep(0.1)

        async with websockets.connect(hub.ws) as browser:
            await _subscribe(browser, "s-a")
            replayed = await _drain(browser, 6)

    kinds = [m["event_type"] for m in replayed]
    assert kinds.count("graph_action_recorded") == 4
    assert kinds.count("retrieval_recorded") == 2


async def test_the_retrievals_rpc_reaches_the_session(hub):
    """The payload route: served by the process that produced it."""
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        pending = asyncio.create_task(_http_get(hub.addr, "/api/retrievals?session=s-a"))
        req = json.loads(await asyncio.wait_for(sess.recv(), timeout=3))
        assert req["method"] == "retrievals"
        await sess.send(
            RpcResponse(
                request_id=req["request_id"],
                result={"records": [{"record_id": "001", "response_text": "{}"}]},
            ).model_dump_json()
        )

        status, body = await asyncio.wait_for(pending, timeout=3)

    assert status == 200
    assert json.loads(body)["records"][0]["record_id"] == "001"


# A record as the session serialises it, query and payload included.
FULL_RECORD = {
    "record_id": "000000000001",
    "at": "2026-11-11T09:00:00Z",
    "tool": "epimemer.search",
    "query": "the private question",
    "graph": "default",
    "retrieved": [{"node_id": "n1", "provenance": "vector", "score": 0.9}],
    "response_text": '{"result": "the private answer"}',
    "truncated": False,
}


async def _retrievals_served(hub_ns, records: list) -> tuple[int, dict]:
    """What `/api/retrievals` hands a browser when the session answers `records`."""
    async with websockets.connect(hub_ns.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub_ns.addr, 1))

        pending = asyncio.create_task(_http_get(hub_ns.addr, "/api/retrievals?session=s-a"))
        req = json.loads(await asyncio.wait_for(sess.recv(), timeout=3))
        assert req["method"] == "retrievals"
        await sess.send(
            RpcResponse(request_id=req["request_id"], result={"records": records}).model_dump_json()
        )
        status, body = await asyncio.wait_for(pending, timeout=3)
    return status, json.loads(body)


async def test_a_loopback_hub_serves_the_records_whole(hub):
    status, body = await _retrievals_served(hub, [FULL_RECORD])

    assert status == 200
    assert body["records"] == [FULL_RECORD]


async def test_a_hub_on_another_bind_serves_structural_metadata_only(exposed_hub):
    """Whoever can reach the hub reads this route, so the text stays in the session."""
    status, body = await _retrievals_served(exposed_hub, [FULL_RECORD])

    assert status == 200
    assert body["records"] == [{**FULL_RECORD, "query": "", "response_text": ""}]
    assert "private" not in json.dumps(body)


async def test_a_field_the_guard_does_not_know_is_left_out(exposed_hub):
    """The structural fields are listed, so a field added later stays out until
    somebody decides it is safe to hand out."""
    record = {
        **FULL_RECORD,
        "arguments": {"query": "the private question"},
        "retrieved": [{**FULL_RECORD["retrieved"][0], "content": "the private node"}],
    }

    _, body = await _retrievals_served(exposed_hub, [record])

    assert body["records"] == [{**FULL_RECORD, "query": "", "response_text": ""}]


# --- RPC round-trip ---


async def test_snapshot_rpc_round_trip(hub):
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        get_task = asyncio.create_task(
            _http_get(hub.addr, "/api/snapshot?session=s-a&graph=memory")
        )
        req = json.loads(await asyncio.wait_for(sess.recv(), timeout=3))
        assert req["type"] == "rpc_request"
        assert req["method"] == "snapshot"
        assert req["params"]["graph"] == "memory"

        canned = {"graph": "memory", "nodes": [], "edges": []}
        await sess.send(RpcResponse(request_id=req["request_id"], result=canned).model_dump_json())

        status, body = await get_task
        assert status == 200
        assert json.loads(body) == canned


async def test_embeddings_rpc_round_trip(hub):
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        get_task = asyncio.create_task(
            _http_get(hub.addr, "/api/embeddings?session=s-a&graph=memory&node_type=topic")
        )
        req = json.loads(await asyncio.wait_for(sess.recv(), timeout=3))
        assert req["method"] == "embeddings"
        assert req["params"] == {"graph": "memory", "node_type": "topic"}

        canned = {
            "graph": "memory",
            "schema_version": VIZ_SCHEMA_VERSION,
            "node_type": "topic",
            "models": {"m": 2},
            "embeddings": [
                {"node_id": "t1", "node_type": "topic", "model_id": "m", "vector": [0.5, 0.25]}
            ],
        }
        await sess.send(RpcResponse(request_id=req["request_id"], result=canned).model_dump_json())

        status, body = await get_task
        assert status == 200
        assert json.loads(body) == canned


async def test_embeddings_without_a_type_asks_for_every_type(hub):
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        get_task = asyncio.create_task(
            _http_get(hub.addr, "/api/embeddings?session=s-a&graph=memory")
        )
        req = json.loads(await asyncio.wait_for(sess.recv(), timeout=3))
        assert req["params"] == {"graph": "memory", "node_type": None}
        await sess.send(RpcResponse(request_id=req["request_id"], result={}).model_dump_json())

        status, _ = await get_task
        assert status == 200


@pytest.mark.parametrize("query", ["", "?session=s-a", "?graph=memory", "?session=&graph=memory"])
async def test_embeddings_needs_a_session_and_a_graph(hub, query):
    status, body = await _http_get(hub.addr, f"/api/embeddings{query}")

    assert status == 400
    assert json.loads(body)["error"] == "Missing 'session' or 'graph' query parameter"


@pytest.mark.parametrize("node_type", ["topics", "Topic", "edge", ""])
async def test_embeddings_refuses_a_type_it_does_not_know(hub, node_type):
    """Refused at the hub, before any session is asked, with the values that
    would have worked."""
    status, body = await _http_get(
        hub.addr, f"/api/embeddings?session=s-a&graph=memory&node_type={node_type}"
    )

    assert status == 400
    error = json.loads(body)["error"]
    assert "node_type" in error
    assert all(allowed in error for allowed in ("topic", "fact", "inference"))


async def test_an_answer_over_the_ceiling_is_an_error_and_the_session_stays(hub):
    """An answer the socket cannot carry would close it with 1009 and drop the
    session. The session sends an error in its place, which reaches the caller
    as any session error does, and the next request on the same socket works.

    One topic node's vector is given a dimension no model has, so a single
    real answer crosses the real ceiling against the in-memory backend.
    """
    storage = InMemoryStorage()
    topic = Topic(content="a topic", source_id="s1")
    fact = Fact(content="a fact", source_id="s1")
    for node in (topic, fact):
        await storage.store_node(node)
    # 19 bytes a float on the wire, so 900,000 of them is about 17 MB.
    await storage.store_embedding(
        EmbeddingRecord(item_id=topic.id, model_id="m", vector=[0.1234567890123456] * 900_000)
    )
    await storage.store_embedding(EmbeddingRecord(item_id=fact.id, model_id="m", vector=[0.5]))
    info = SessionInfo(session_id="s-big", pid=1, backend="memory", active_graph="default")
    stop = await start_hub_client(InProcessEventBus(), storage, info, hub.ingest)
    try:
        await _wait(lambda: _pred_len(hub.addr, 1))

        status, body = await _http_get(hub.addr, "/api/embeddings?session=s-big&graph=default")

        assert status == 502
        error = json.loads(body)["error"]
        assert error.startswith("the embeddings answer would be ")
        assert f"{INGEST_MAX_MESSAGE_BYTES:,}-byte message ceiling" in error
        assert error.endswith("ask for one node_type: topic, fact or inference")

        [listed] = await _sessions(hub.addr)
        assert listed["connected"] is True
        status, body = await _http_get(
            hub.addr, "/api/embeddings?session=s-big&graph=default&node_type=fact"
        )
        assert status == 200
        assert [e["node_id"] for e in json.loads(body)["embeddings"]] == [fact.id]
    finally:
        await stop()


async def test_rpc_timeout_returns_504(hub, monkeypatch):
    monkeypatch.setattr(hubmod, "RPC_TIMEOUT_SECONDS", 0.3)
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        # Never answer the RpcRequest → the endpoint must give up with 504.
        status, _ = await _http_get(hub.addr, "/api/graphs?session=s-a")
        assert status == 504


async def test_rpc_unknown_session_returns_404(hub):
    status, _ = await _http_get(hub.addr, "/api/graphs?session=nope")
    assert status == 404


# --- bind-race (run() port handling) ---


async def test_run_exits_0_when_a_healthy_hub_holds_the_port(hub, monkeypatch):
    host, port = hub.addr.split(":")
    monkeypatch.setenv("EPIMEMER_VIZ_HOST", host)
    monkeypatch.setenv("EPIMEMER_VIZ_PORT", port)
    # Port is held by the fixture's healthy hub → lost the spawn race → clean exit.
    # run() is blocking (bind attempt + health probe); off-load it so the event
    # loop keeps driving the fixture's hub to answer the probe.
    assert await asyncio.to_thread(hubmod.run) == 0


async def test_run_exits_1_when_a_stranger_holds_the_port(monkeypatch):
    stranger = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    stranger.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    stranger.bind(("127.0.0.1", 0))
    stranger.listen()
    port = stranger.getsockname()[1]
    try:
        monkeypatch.setenv("EPIMEMER_VIZ_HOST", "127.0.0.1")
        monkeypatch.setenv("EPIMEMER_VIZ_PORT", str(port))
        assert await asyncio.to_thread(hubmod.run) == 1
    finally:
        stranger.close()


def test_run_gives_uvicorn_the_protocols_ceiling(monkeypatch, tmp_path):
    """The limit is the protocol's constant, passed explicitly, rather than a
    default nobody chose that a uvicorn upgrade could move."""
    configs = []

    class _Server:
        def __init__(self, config):
            configs.append(config)

        async def serve(self, sockets):
            return None

    bound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bound.bind(("127.0.0.1", 0))
    monkeypatch.setattr(hubmod, "_try_bind", lambda host, port: bound)
    monkeypatch.setattr(hubmod, "_pidfile_path", lambda: tmp_path / "viz-hub.pid")
    monkeypatch.setattr(hubmod.uvicorn, "Server", _Server)
    try:
        assert hubmod.run() == 0
    finally:
        bound.close()

    [config] = configs
    assert config.ws_max_size == INGEST_MAX_MESSAGE_BYTES


def test_run_hands_the_app_the_bundle_candidates(monkeypatch, tmp_path):
    """Worked out once, from the environment and the home directory, and passed
    in as values: the app itself reads neither."""
    built = []

    class _Server:
        def __init__(self, config):
            pass

        async def serve(self, sockets):
            return None

    def _capture(**kwargs):
        built.append(kwargs)
        return object()

    own = tmp_path / "my-build"
    bound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bound.bind(("127.0.0.1", 0))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(BUNDLE_DIR_ENV, str(own))
    monkeypatch.setattr(hubmod, "_try_bind", lambda host, port: bound)
    monkeypatch.setattr(hubmod, "_pidfile_path", lambda: tmp_path / "viz-hub.pid")
    monkeypatch.setattr(hubmod, "create_hub_app", _capture)
    monkeypatch.setattr(hubmod.uvicorn, "Server", _Server)
    try:
        assert hubmod.run() == 0
        monkeypatch.delenv(BUNDLE_DIR_ENV)
        assert hubmod.run() == 0
    finally:
        bound.close()

    overridden, default = built
    assert overridden["bundle_dirs"] == [own]
    assert overridden["bundle_override"] == own
    assert default["bundle_dirs"] == [bundle_dir(tmp_path)]
    assert default["bundle_override"] is None


# --- the page ---

PAGE = {
    "index.html": b"<!doctype html><title>visualiser</title>",
    "epimemer-bevy-abc123.js": b"export default function init() {}",
    "epimemer-bevy-abc123_bg.wasm": b"\x00asm\x01\x00\x00\x00",
    "assets/fonts/FiraSans-Bold.ttf": b"font bytes",
}


async def test_a_missing_bundle_says_how_to_fetch_it(tmp_path):
    """With no page anywhere the API keeps serving, and `/` names the command
    that downloads one rather than failing with a missing file."""
    async with _serving("127.0.0.1", bundle_dirs=(tmp_path / "not-fetched",)) as hub:
        status, body = await _http_get(hub.addr, "/")
        assert status == 503
        assert "`epimemer viz fetch`" in body
        assert BUNDLE_DIR_ENV not in body
        assert not [word for word in ("npm", "frontend", "build") if word in body.lower()]

        assert (await _http_get(hub.addr, "/index.html"))[0] == 404
        assert (await _http_get(hub.addr, "/epimemer-bevy-abc123.js"))[0] == 404

        health_status, health = await _http_get(hub.addr, "/api/health")
        assert health_status == 200
        assert json.loads(health)["service"] == hubmod.HUB_SERVICE


async def test_an_override_with_no_page_is_named_and_nothing_else_is_served(tmp_path):
    """Someone pointing the hub at their own build is told that build has no
    page, rather than being shown the fetched one in its place."""
    own = tmp_path / "my-build"
    own.mkdir()
    _write_bundle(bundle_dir(tmp_path), PAGE)
    environ = {BUNDLE_DIR_ENV: str(own)}

    async with _serving(
        "127.0.0.1",
        bundle_dirs=tuple(bundle_candidates(environ, tmp_path)),
        bundle_override=bundle_dir_override(environ, tmp_path),
    ) as hub:
        status, body = await _http_get(hub.addr, "/")

    assert status == 503
    assert "`epimemer viz fetch`" in body
    assert f"{BUNDLE_DIR_ENV} is set to {own}, which holds no index.html." in body


async def test_the_first_bundle_holding_a_page_is_served(tmp_path):
    empty = tmp_path / "fetched"
    empty.mkdir()
    first = _write_bundle(tmp_path / "first", {**PAGE, "index.html": b"first page"})
    second = _write_bundle(tmp_path / "second", {**PAGE, "index.html": b"second page"})

    async with _serving("127.0.0.1", bundle_dirs=(empty, first, second)) as hub:
        status, _, body = await _http_raw(hub.addr, "/")
        assert (status, body) == (200, b"first page")
        status, _, body = await _http_raw(hub.addr, "/assets/fonts/FiraSans-Bold.ttf")
        assert (status, body) == (200, b"font bytes")


async def test_a_bundle_fetched_while_the_hub_runs_is_served_without_a_restart(tmp_path):
    """The page is looked for on every request, not when the app is built, so
    `epimemer viz fetch` takes effect on the next reload."""
    fetched = tmp_path / "fetched"

    async with _serving("127.0.0.1", bundle_dirs=(fetched,)) as hub:
        assert (await _http_get(hub.addr, "/"))[0] == 503

        _write_bundle(fetched, PAGE)

        status, _, body = await _http_raw(hub.addr, "/")
        assert (status, body) == (200, PAGE["index.html"])
        status, _, body = await _http_raw(hub.addr, "/epimemer-bevy-abc123_bg.wasm")
        assert (status, body) == (200, PAGE["epimemer-bevy-abc123_bg.wasm"])


async def test_wasm_and_js_arrive_with_the_types_a_browser_insists_on(tmp_path, monkeypatch):
    """A browser will not compile WebAssembly served as anything but
    `application/wasm`, nor run a module script that is not JavaScript. The
    platform's MIME tables are made to answer wrongly here to show they are
    not what decides."""
    monkeypatch.setattr("starlette.responses.guess_type", lambda path: ("text/plain", None))
    bundle = _write_bundle(tmp_path / "bundle", PAGE)

    async with _serving("127.0.0.1", bundle_dirs=(bundle,)) as hub:
        _, wasm, _ = await _http_raw(hub.addr, "/epimemer-bevy-abc123_bg.wasm")
        _, js, _ = await _http_raw(hub.addr, "/epimemer-bevy-abc123.js")

    assert wasm["content-type"] == "application/wasm"
    assert js["content-type"].split(";")[0] == "text/javascript"


async def test_the_page_is_never_cached_without_asking_again(tmp_path):
    """A reload after a fetch must show the new bundle, so the page carries
    `no-cache`; the files it names are left to ordinary caching."""
    bundle = _write_bundle(tmp_path / "bundle", PAGE)

    async with _serving("127.0.0.1", bundle_dirs=(bundle,)) as hub:
        _, root, _ = await _http_raw(hub.addr, "/")
        _, index, _ = await _http_raw(hub.addr, "/index.html")
        _, js, _ = await _http_raw(hub.addr, "/epimemer-bevy-abc123.js")
        status, revalidated, _ = await _http_raw(
            hub.addr, "/", headers={"If-None-Match": index["etag"]}
        )

    assert root["cache-control"] == "no-cache"
    assert index["cache-control"] == "no-cache"
    assert "cache-control" not in js
    assert status == 304
    assert revalidated["cache-control"] == "no-cache"


@pytest.mark.parametrize(
    "path",
    [
        "/../secret.txt",
        "/assets/../../secret.txt",
        "/%2e%2e/secret.txt",
        "/%2E%2E%2Fsecret.txt",
        "/assets/%2e%2e/%2e%2e/secret.txt",
        "/..%5csecret.txt",
        "//secret.txt",
    ],
)
async def test_a_path_out_of_the_bundle_is_refused(tmp_path, path):
    (tmp_path / "secret.txt").write_text("the secret")
    bundle = _write_bundle(tmp_path / "bundle", PAGE)

    async with _serving("127.0.0.1", bundle_dirs=(bundle,)) as hub:
        status, _, body = await _http_raw(hub.addr, path)

    assert status == 404
    assert b"the secret" not in body


async def test_a_symlink_out_of_the_bundle_is_refused(tmp_path):
    (tmp_path / "secret.txt").write_text("the secret")
    bundle = _write_bundle(tmp_path / "bundle", PAGE)
    (bundle / "leak.txt").symlink_to(tmp_path / "secret.txt")

    async with _serving("127.0.0.1", bundle_dirs=(bundle,)) as hub:
        status, _, body = await _http_raw(hub.addr, "/leak.txt")

    assert status == 404
    assert b"the secret" not in body


async def test_the_api_is_not_shadowed_by_the_page(tmp_path):
    """The page's catch-all comes after every API route, so a bundle that
    happens to hold an `api/health` file cannot answer in the API's place."""
    bundle = _write_bundle(tmp_path / "bundle", {**PAGE, "api/health": b"not the api"})

    async with _serving("127.0.0.1", bundle_dirs=(bundle,)) as hub:
        status, body = await _http_get(hub.addr, "/api/health")

    assert status == 200
    assert json.loads(body)["service"] == hubmod.HUB_SERVICE


# --- WebSocket hardening, CSWSH, reconnects, and IPv6 ---


async def test_ingest_rejects_non_dict_first_message(hub):
    async with websockets.connect(hub.ingest) as ws:
        await ws.send(json.dumps(["not", "a", "dict"]))
        with pytest.raises(websockets.ConnectionClosed) as closed:
            await asyncio.wait_for(ws.recv(), timeout=3)

    assert closed.value.rcvd.code == 1002
    assert await _sessions(hub.addr) == []


async def test_ingest_tolerates_malformed_frames_and_keeps_serving(hub):
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        # Non-dict JSON, non-dict payload, unhashable event_type/graph, invalid re-register,
        # and mismatched session_id re-register must all be ignored cleanly.
        await sess.send(json.dumps([1, 2, 3]))
        await sess.send(json.dumps({"type": "event", "payload": "not-a-dict"}))
        await sess.send(json.dumps({"type": "event", "payload": {"event_type": ["unhashable"]}}))
        await sess.send(json.dumps({"type": "register", "info": "bad"}))
        await _register(sess, _session("s-other", graph="hijack"))
        await sess.send(json.dumps({"type": "rpc_response", "request_id": ["bad"]}))

        async with websockets.connect(hub.ws) as browser:
            await _subscribe(browser, "s-a")
            await asyncio.sleep(0.1)
            await sess.send(PublishEvent(payload=_node_event()).model_dump_json())
            msg = json.loads(await asyncio.wait_for(browser.recv(), timeout=3))

        assert msg["event_type"] == "node_stored"
        [listed] = await _sessions(hub.addr)
        assert listed["session_id"] == "s-a"
        assert listed["active_graph"] == "memory"


async def test_browser_tolerates_malformed_subscribe_frames(hub):
    async with websockets.connect(hub.ingest) as sess:
        await _register(sess, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        async with websockets.connect(hub.ws) as browser:
            await browser.send(json.dumps("not-a-dict"))
            await browser.send(json.dumps({"subscribe": {"session": ["unhashable"]}}))
            await browser.send(
                json.dumps({"subscribe": {"session": "s-a", "graphs": [["unhashable"]]}})
            )
            await _subscribe(browser, "s-a")
            await asyncio.sleep(0.1)
            await sess.send(PublishEvent(payload=_node_event()).model_dump_json())
            msg = json.loads(await asyncio.wait_for(browser.recv(), timeout=3))

        assert msg["session_id"] == "s-a"


@pytest.mark.parametrize("endpoint", ["ws", "ingest"])
@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost.evil.com", "null"])
async def test_loopback_hub_rejects_cross_site_websocket_origins(hub, endpoint, origin):
    url = getattr(hub, endpoint)
    with pytest.raises(websockets.InvalidStatus) as exc:
        async with websockets.connect(url, origin=origin):
            pass
    assert exc.value.response.status_code == 403


@pytest.mark.parametrize(
    "origin",
    ["http://localhost:8765", "https://127.0.0.1:8765", "http://[::1]:8765"],
)
async def test_loopback_hub_allows_loopback_browser_origins(hub, origin):
    async with websockets.connect(hub.ws, origin=origin) as browser:
        await browser.send(json.dumps({"subscribe": {"session": None, "graphs": None}}))


async def test_exposed_hub_allows_remote_browser_origin(exposed_hub):
    async with websockets.connect(exposed_hub.ws, origin="https://remote.example") as browser:
        await browser.send(json.dumps({"subscribe": {"session": None, "graphs": None}}))


async def test_reconnect_fails_pending_rpcs_from_superseded_socket(hub):
    async with websockets.connect(hub.ingest) as first:
        await _register(first, _session("s-a"))
        await _wait(lambda: _pred_len(hub.addr, 1))

        pending = asyncio.create_task(_http_get(hub.addr, "/api/graphs?session=s-a"))
        await asyncio.wait_for(first.recv(), timeout=3)

        # A second socket reconnects with the same session id before the first closes.
        async with websockets.connect(hub.ingest) as second:
            await _register(second, _session("s-a"))
            status, body = await asyncio.wait_for(pending, timeout=3)

        assert status == 502
        assert "reconnected" in json.loads(body)["error"]


def test_format_host_brackets_ipv6_literals():
    assert hubmod._format_host("::1") == "[::1]"
    assert hubmod._format_host("[::1]") == "[::1]"
    assert hubmod._format_host("127.0.0.1") == "127.0.0.1"
    assert hubmod._format_host("localhost") == "localhost"


def test_spawn_detached_hub_creates_log_parent_dir(tmp_path, monkeypatch):
    import subprocess

    log_path = tmp_path / "nested" / "dir" / "hub.log"
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: None)

    hubmod._spawn_detached_hub("127.0.0.1", 8765, str(log_path), "INFO")
    assert log_path.parent.is_dir()
    assert log_path.exists()
