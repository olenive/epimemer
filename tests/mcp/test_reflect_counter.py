"""The auto-reflect signal counts stores *per graph*, not per process.

The counter lives in storage beside the data it describes. That is what makes
the signal usable: a client that reconnects between ingests (a new process every
time) still accumulates towards the threshold, and the count follows a graph
switch instead of leaking across graphs.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastmcp import FastMCP

from epimemer.embeddings.mock import MockEmbeddingProvider
from epimemer.mcp.config import ServerConfig
from epimemer.mcp.retrieval_records import new_record_log
from epimemer.mcp.server import mcp as epimemer_mcp
from epimemer.mcp.server import new_connection_state
from epimemer.storage.memory import InMemoryStorage


@asynccontextmanager
async def _session(storage, config: ServerConfig) -> AsyncIterator[FastMCP]:
    """One MCP server session over the given storage — a stand-in for a client
    connection. Leaving and re-entering the context models a reconnect: a fresh
    lifespan context over storage that is already there."""
    original = epimemer_mcp._lifespan
    deps = {
        "storage": storage,
        "embedding_provider": MockEmbeddingProvider(model_id="mock-embed", dimension=8),
        "config": config,
        "event_bus": None,
        "viz_session": None,
        "viz_hub_url": None,
        "retrievals": new_record_log(),
        "connection_state": new_connection_state(),
        "version": "test",
        "read_installed_version": lambda: None,
    }

    @asynccontextmanager
    async def _lifespan(_server):
        yield deps

    epimemer_mcp._lifespan = _lifespan
    async with _lifespan(epimemer_mcp) as ctx:
        epimemer_mcp._lifespan_result = ctx
        try:
            yield epimemer_mcp
        finally:
            epimemer_mcp._lifespan_result = None
    epimemer_mcp._lifespan = original


def _result(tool_result) -> dict:
    return json.loads(tool_result.content[0].text)["result"]


async def _ingest(server: FastMCP, content: str, graph: str = "default") -> dict:
    """Run the two-step ingest flow and return the store_decomposition result.

    `graph` is threaded because a test that switches graphs has to say which one
    it means on every call — the parameter is not a formality that can be
    defaulted once at the top.
    """
    # Metacontexts are per graph, so a graph this test switches into names its own.
    # `create_metacontext` under a chosen id is how any graph gets `the-real`.
    await server.call_tool(
        "create_metacontext",
        {
            "expected_graph": graph,
            "content": "The Real",
            "metacontext_id": "the-real",
        },
    )
    seg = _result(await server.call_tool("segment", {"expected_graph": graph, "content": content}))
    return _result(
        await server.call_tool(
            "store_decomposition",
            {
                "expected_graph": graph,
                "metacontext_id": "the-real",
                "document_id": seg["document_id"],
                "segments": [
                    {"segment_id": s["segment_id"], "topics": [f"Topic {s['segment_id']}"]}
                    for s in seg["segments"]
                ],
            },
        )
    )


@pytest.fixture
def config() -> ServerConfig:
    return ServerConfig(storage_backend="memory", embedding_provider="mock")


async def test_reflect_counter_survives_reconnect(config):
    """Two documents stored either side of a reconnect count as two, not one."""
    storage = InMemoryStorage()

    async with _session(storage, config) as server:
        first = await _ingest(server, "Cats are mammals.")
    assert first["stores_since_reflect"] == 1

    async with _session(storage, config) as server:
        second = await _ingest(server, "Dogs are mammals.")
    assert second["stores_since_reflect"] == 2


async def test_reflect_resets_the_counter_and_reports_what_it_cleared(config):
    storage = InMemoryStorage()

    async with _session(storage, config) as server:
        await _ingest(server, "Cats are mammals.")
        await _ingest(server, "Dogs are mammals.")

        reflected = _result(await server.call_tool("reflect", {"expected_graph": "default"}))
        assert reflected["stores_since_last_reflect"] == 2

        after = await _ingest(server, "Birds are not mammals.")
        assert after["stores_since_reflect"] == 1


async def test_reflect_suggested_once_the_threshold_is_reached(config):
    storage = InMemoryStorage()
    config = config.model_copy(update={"reflect_threshold": 2})

    async with _session(storage, config) as server:
        first = await _ingest(server, "Cats are mammals.")
        assert "reflect_suggested" not in first
        assert first["reflect_threshold"] == 2

    # The suggestion must survive a reconnect too — that is the whole point.
    async with _session(storage, config) as server:
        second = await _ingest(server, "Dogs are mammals.")
        assert second["reflect_suggested"] is True


async def test_counter_follows_a_graph_switch(config):
    """Each graph counts its own stores; switching does not carry them over."""
    storage = InMemoryStorage()

    async with _session(storage, config) as server:
        await _ingest(server, "Cats are mammals.")
        await _ingest(server, "Dogs are mammals.")

        await server.call_tool("use_graph", {"name": "other", "confirm": True})
        on_other = await _ingest(server, "Sparrows are birds.", graph="other")
        assert on_other["stores_since_reflect"] == 1

        await server.call_tool("use_graph", {"name": "default", "confirm": True})
        back_home = await _ingest(server, "Foxes are mammals.")
        assert back_home["stores_since_reflect"] == 3


# --- The reflect round: the clock a deferral is measured on -----------------
#
# A round is a reflect that completes with at least one store since the
# reflect before it. These run in a graph of their own rather than the default.

ROUNDS_GRAPH = "rounds-scratch"


async def _reflect(server: FastMCP, graph: str = ROUNDS_GRAPH) -> str:
    return (await server.call_tool("reflect", {"expected_graph": graph})).content[0].text


async def test_a_reflect_after_a_store_advances_the_round(config):
    storage = InMemoryStorage(database=ROUNDS_GRAPH)

    async with _session(storage, config) as server:
        await _ingest(server, "Cats are mammals.", graph=ROUNDS_GRAPH)
        await _reflect(server)
        assert await storage.get_reflect_round() == 1

        await _ingest(server, "Dogs are mammals.", graph=ROUNDS_GRAPH)
        await _ingest(server, "Foxes are mammals.", graph=ROUNDS_GRAPH)
        await _reflect(server)
        assert await storage.get_reflect_round() == 2


async def test_a_reflect_with_nothing_stored_since_leaves_the_round(config):
    """Reflecting twice in a row must not age a deferral by two."""
    storage = InMemoryStorage(database=ROUNDS_GRAPH)

    async with _session(storage, config) as server:
        await _reflect(server)
        assert await storage.get_reflect_round() == 0

        await _ingest(server, "Cats are mammals.", graph=ROUNDS_GRAPH)
        await _reflect(server)
        await _reflect(server)
        assert await storage.get_reflect_round() == 1


async def test_a_failed_reflect_moves_neither_number(config, monkeypatch):
    from epimemer.mcp import tools

    storage = InMemoryStorage(database=ROUNDS_GRAPH)

    async def _broken(**_kwargs):
        raise RuntimeError("the embedder is unreachable")

    async with _session(storage, config) as server:
        await _ingest(server, "Cats are mammals.", graph=ROUNDS_GRAPH)
        monkeypatch.setattr(tools, "reflect", _broken)

        text = await _reflect(server)

    assert "unreachable" in text
    assert await storage.get_reflect_round() == 0
    assert await storage.get_reflect_counter() == 1


async def test_a_timed_out_reflect_moves_neither_number(config, monkeypatch):
    import asyncio

    from epimemer.mcp import tools

    storage = InMemoryStorage(database=ROUNDS_GRAPH)
    config = config.model_copy(update={"tool_timeout_seconds": 0.05})

    async def _slow(**_kwargs):
        await asyncio.sleep(5)

    async with _session(storage, config) as server:
        await _ingest(server, "Cats are mammals.", graph=ROUNDS_GRAPH)
        monkeypatch.setattr(tools, "reflect", _slow)

        text = await _reflect(server)

    assert "timed out" in text
    assert "No phase was running" in text
    assert await storage.get_reflect_round() == 0
    assert await storage.get_reflect_counter() == 1


async def test_reflect_timeout_reports_the_interrupted_phase(config, monkeypatch):
    import asyncio

    from epimemer.mcp import tools

    storage = InMemoryStorage(database=ROUNDS_GRAPH)
    config = config.model_copy(update={"tool_timeout_seconds": 0.1})

    async def stalled_review(storage):
        await asyncio.sleep(5)

    # Force the outer timeout to win, so we exercise its phase report.
    monkeypatch.setattr("epimemer.mcp.server.REFLECT_BUDGET_SHARE", 2)
    monkeypatch.setattr(tools, "gather_pending_review", stalled_review)
    async with _session(storage, config) as server:
        error = json.loads(await _reflect(server))["error"]

    finished = tools.REFLECT_PHASES.index("pending_review")
    assert "pending_review" in error
    assert f"{finished} of {len(tools.REFLECT_PHASES)} phases finished" in error
    assert "find_nodes" in error and "topic_tree" in error and "repeated searches" in error


async def test_a_failed_completion_moves_neither_number(config, monkeypatch):
    """The completion is one atomic step, so an error inside it leaves the
    counter that would justify the round still standing for the next reflect."""
    storage = InMemoryStorage(database=ROUNDS_GRAPH)

    async def _refuse():
        raise RuntimeError("the graph state could not be written")

    async with _session(storage, config) as server:
        await _ingest(server, "Cats are mammals.", graph=ROUNDS_GRAPH)
        monkeypatch.setattr(storage, "complete_reflect_round", _refuse)
        text = await _reflect(server)
        monkeypatch.undo()

        assert "could not be written" in text
        assert await storage.get_reflect_counter() == 1
        assert await storage.get_reflect_round() == 0

        await _reflect(server)
        assert await storage.get_reflect_round() == 1


async def test_the_round_follows_a_graph_switch(config):
    storage = InMemoryStorage(database=ROUNDS_GRAPH)

    async with _session(storage, config) as server:
        await _ingest(server, "Cats are mammals.", graph=ROUNDS_GRAPH)
        await _reflect(server)

        await server.call_tool("use_graph", {"name": "rounds-other", "confirm": True})
        assert await storage.get_reflect_round() == 0

        await server.call_tool("use_graph", {"name": ROUNDS_GRAPH, "confirm": True})
        assert await storage.get_reflect_round() == 1


async def test_partial_and_selected_reflect_preserve_the_counter(config, monkeypatch):
    import asyncio

    from epimemer.mcp import tools

    storage = InMemoryStorage(database=ROUNDS_GRAPH)
    config = config.model_copy(update={"tool_timeout_seconds": 0.5})

    async def stalled(*args, **kwargs):
        await asyncio.sleep(10)

    async with _session(storage, config) as server:
        await _ingest(server, "Cats are mammals.", graph=ROUNDS_GRAPH)
        monkeypatch.setattr(tools, "nominate_archival_candidates", stalled)
        result = json.loads(await _reflect(server))["result"]
        assert result["partial"] and result["cut_short"] == "archival_candidates"
        assert result["stores_since_last_reflect"] == 1
        assert await storage.get_reflect_counter() == 1
        assert await storage.get_reflect_round() == 0

        selected = _result(
            await server.call_tool(
                "reflect", {"expected_graph": ROUNDS_GRAPH, "only": ["pending_review"]}
            )
        )
        assert selected["partial"] is False
        assert "archival_candidates" not in selected
        assert await storage.get_reflect_counter() == 1
        assert await storage.get_reflect_round() == 0


async def test_selected_timeout_counts_only_the_planned_checks(config, monkeypatch):
    import asyncio

    async def stalled(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr("epimemer.mcp.server.REFLECT_BUDGET_SHARE", 2)
    monkeypatch.setattr("epimemer.mcp.tools.nominate_archival_candidates", stalled)
    config = config.model_copy(update={"tool_timeout_seconds": 0.1})
    async with _session(InMemoryStorage(database=ROUNDS_GRAPH), config) as server:
        call = await server.call_tool(
            "reflect",
            {"expected_graph": ROUNDS_GRAPH, "only": ["pending_review", "archival_candidates"]},
        )
        assert "1 of 2 phases finished" in json.loads(call.content[0].text)["error"]
