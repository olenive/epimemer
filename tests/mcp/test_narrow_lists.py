"""A discovery call that exceeds a fresh budget must have a narrower form."""

import json
from types import SimpleNamespace

import pytest

from epimemer.core.types import EdgeType, NodeEdge, RawDocument, Topic
from epimemer.mcp import server
from epimemer.mcp.retrieval_records import records_of


@pytest.mark.parametrize(
    ("tool", "key", "field"),
    [
        (server.memory_list_sources, "sources", "name"),
        (server.memory_list_relations, "relations", "label"),
    ],
)
async def test_narrow_an_oversized_list(started_deps, tool, key, field):
    storage = started_deps["storage"]
    ctx = SimpleNamespace(lifespan_context=started_deps)
    origin = Topic(content="Computing")
    await storage.store_node(origin)
    for i in range(120):
        name = f"Computing history volume {i:03}"
        if key == "sources":
            target = RawDocument(content="A chapter", source=name)
            await storage.store_document(target)
            edge = NodeEdge(src_id=origin.id, dst_id=target.id, type=EdgeType.SOURCED_FROM)
        else:
            target = Topic(content=name)
            await storage.store_node(target)
            edge = NodeEdge(src_id=origin.id, dst_id=target.id, type=EdgeType.RELATED, label=name)
        await storage.store_edge(edge)

    async def call(**kwargs):
        return json.loads(await tool(ctx, expected_graph="default", **kwargs))

    assert "refused" in (await call())["result"]
    page = await call(max_results=3, name_contains="VOLUME 11")
    assert page["result"]["truncated"] is True
    rows = page["result"][key]
    assert len(rows) == page["_meta"]["nodes_returned"] == 3
    assert all("volume 11" in row[field] for row in rows)
    if key == "sources":
        record = records_of(started_deps["retrievals"])[-1]
        assert [node.node_id for node in record.retrieved] == [row["id"] for row in rows]

    exact = (await call(max_results=1, name_contains="volume 119"))["result"]
    assert [row[field] for row in exact[key]] == ["Computing history volume 119"]
    assert not exact.get("truncated")
    assert (await call(name_contains="absent"))["result"] == {key: []}


@pytest.mark.parametrize("tool", [server.memory_list_sources, server.memory_list_relations])
@pytest.mark.parametrize("limit", [0, -1])
async def test_list_limit_must_be_positive(started_deps, tool, limit):
    ctx = SimpleNamespace(lifespan_context=started_deps)
    reply = await tool(ctx, expected_graph="default", max_results=limit)
    assert "max_results must be at least 1" in json.loads(reply)["error"]
