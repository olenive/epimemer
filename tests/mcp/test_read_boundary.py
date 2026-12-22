import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from epimemer.core.types import EmbeddingRecord, Topic
from epimemer.embeddings.mock import MockEmbeddingProvider
from epimemer.mcp import server
from epimemer.mcp.config import ConfigFileError, ServerConfig, load_config
from epimemer.mcp.retrieval_records import new_record_log, records_of
from epimemer.mcp.types import ResponseMeta
from epimemer.storage.memory import InMemoryStorage


def test_only_the_user_can_set_limits(tmp_path, monkeypatch):
    user = tmp_path / "user.toml"
    project = tmp_path / "project.toml"
    project.write_text("")
    monkeypatch.setenv("EPIMEMER_CONFIG", str(project))
    monkeypatch.setenv("EPIMEMER_USER_CONFIG", str(user))
    monkeypatch.delenv("EPIMEMER_READ_BUDGET_CHARS", raising=False)
    monkeypatch.delenv("EPIMEMER_READ_BUDGET_WINDOW_SECONDS", raising=False)
    user.write_text("read_budget_chars = 2200\nread_budget_window_seconds = 34\n")
    assert load_config().read_budget_chars == 2200
    assert load_config().read_budget_window_seconds == 34
    monkeypatch.setenv("EPIMEMER_READ_BUDGET_CHARS", "5600")
    monkeypatch.setenv("EPIMEMER_READ_BUDGET_WINDOW_SECONDS", "12")
    assert load_config().read_budget_chars == 5600
    assert load_config().read_budget_window_seconds == 12
    monkeypatch.setenv("EPIMEMER_READ_BUDGET_WINDOW_SECONDS", "0")
    with pytest.raises(ValidationError):
        load_config()
    monkeypatch.setenv("EPIMEMER_READ_BUDGET_WINDOW_SECONDS", "12")
    monkeypatch.setenv("EPIMEMER_READ_BUDGET_CHARS", "-1")
    with pytest.raises(ValidationError):
        load_config()
    monkeypatch.setenv("EPIMEMER_READ_BUDGET_CHARS", "5600")
    project.write_text(user.read_text())
    with pytest.raises(ConfigFileError, match="project"):
        load_config()


def connection():
    config = ServerConfig(
        storage_backend="memory",
        embedding_provider="mock",
        read_budget_chars=4000,
        read_budget_window_seconds=60,
    )
    return SimpleNamespace(
        lifespan_context={
            "config": config,
            "storage": InMemoryStorage(),
            "retrievals": new_record_log(),
            "connection_state": server.new_connection_state(),
            "read_installed_version": lambda: None,
            "version": "test",
            "event_bus": None,
        }
    )


async def test_two_judges_share_reads_and_refusal_runs_nothing():
    ctx = connection()
    state = ctx.lifespan_context["connection_state"]
    state["judge_tokens"].update({"first": None, "second": None})

    async def read(context, token, work, tool="search"):
        def summary(result, meta):
            return str(len(result["nodes"]))

        response = await server._run_with_timeout(
            f"epimemer.{tool}", work, context, f"judge={token}", summary, expected_graph="default"
        )
        return json.loads(response)["result"]

    work = AsyncMock(return_value=({"nodes": ["x" * 2100]}, ResponseMeta()))
    assert (await read(ctx, "first", work))["notify_user"] is True
    assert state["reads"]
    state["reads"].append((time.monotonic(), 4000 - state["reads"][0][1]))
    denied = await read(ctx, "second", work, tool="review")
    assert denied["retry_after_seconds"] > 0
    assert "tell the user" in denied["refused"]
    assert "error" not in denied
    assert records_of(ctx.lifespan_context["retrievals"])[-1].retrieved == []
    work.assert_awaited_once()
    assert "nodes" in await read(ctx, "second", work, tool="reflect")
    assert "nodes" in await read(connection(), "second", work)
    assert work.await_count == 3


async def test_real_envelope_and_retry(monkeypatch):
    ctx = connection()
    state = ctx.lifespan_context["connection_state"]
    ctx.lifespan_context["read_installed_version"] = lambda: "2"
    calls = []
    monkeypatch.setattr(server, "log_tool_call", calls.append)

    async def work():
        return {"text": "é" * 2100}, ResponseMeta()

    def summary(r, m):
        return r["text"][:2]

    async def read(graph):
        return await server._run_with_timeout(
            "epimemer.search", work, ctx, "", summary, expected_graph=graph
        )

    first = await read("default")
    assert len(first) == state["reads"][0][1] == calls[0].response_chars
    assert 2000 < len(first) <= 4000
    assert json.loads(first)["result"]["warnings"][0]["detail"]["used"] == len(first)
    assert [w["kind"] for w in json.loads(first)["result"]["warnings"]] == [
        "read_budget",
        "stale_server",
    ]
    assert "refused" in json.loads(await read("other"))["result"]
    assert "remaining_chars" in json.loads(await read("default"))["result"]
    assert len(state["reads"]) == 1
    state["reads"] = [(state["reads"][0][0] - 60, len(first))]
    assert "text" in json.loads(await read("default"))["result"]
    assert len(state["reads"]) == 1


@pytest.mark.parametrize(("size", "accepted"), [(1, 2), (2100, 1)])
async def test_overlapping_reads_share_the_remaining_allowance(size, accepted):
    ctx = connection()
    state = ctx.lifespan_context["connection_state"]
    entered = asyncio.Event()
    release = asyncio.Event()

    async def work():
        entered.set()
        await release.wait()
        return {"text": "a" * size}, ResponseMeta()

    async def read():
        return await server._run_with_timeout(
            "epimemer.search", work, ctx, "", lambda r, m: "ok", expected_graph="default"
        )

    task = asyncio.create_task(read())
    await asyncio.wait_for(entered.wait(), timeout=3)
    entered.clear()
    second = asyncio.create_task(read())
    await asyncio.wait_for(entered.wait(), timeout=3)
    release.set()
    replies = await asyncio.gather(task, second)
    delivered = [reply for reply in replies if "text" in json.loads(reply)["result"]]
    assert len(delivered) == accepted
    assert sorted(length for _, length in state["reads"]) == sorted(map(len, delivered))


@pytest.mark.parametrize("timeout", [False, True])
async def test_failed_reads_count_the_final_error_response(monkeypatch, timeout):
    ctx = connection()
    deps = ctx.lifespan_context
    deps["config"] = deps["config"].model_copy(update={"tool_timeout_seconds": 0.02})
    deps["read_installed_version"] = lambda: "new"
    state = deps["connection_state"]
    state["reads"] = [(time.monotonic(), 1999)]
    calls = []
    monkeypatch.setattr(server, "log_tool_call", calls.append)

    async def work():
        if timeout:
            await asyncio.sleep(10)
        raise ValueError("unavailable")

    reply = await server._run_with_timeout(
        "epimemer.search", work, ctx, "", lambda r, m: "", expected_graph="default"
    )
    body = json.loads(reply)
    assert ("timed out" if timeout else "unavailable") in body["error"]
    assert calls[-1].response_chars == len(reply)
    assert [size for _, size in state["reads"]] == [1999, len(reply)]
    assert [w["kind"] for w in body["warnings"]] == ["read_budget", "stale_server"]
    assert body["warnings"][0]["detail"]["used"] == 1999 + len(reply)
    assert body["notify_user"] is True


def test_default_read_budget_warns_at_50000_characters(monkeypatch):
    from epimemer.mcp import read_budget

    monkeypatch.delenv("EPIMEMER_READ_BUDGET_CHARS", raising=False)
    monkeypatch.delenv("EPIMEMER_READ_BUDGET_WINDOW_SECONDS", raising=False)
    config = load_config()
    assert config.read_budget_chars == 500_000
    assert config.read_budget_window_seconds == 3600
    limits = read_budget.ReadLimits(
        chars=config.read_budget_chars, window_seconds=config.read_budget_window_seconds
    )
    for size in (49_999, 50_000):
        result = {"text": "x" * (size - len(json.dumps({"text": ""})))}
        text, reads = read_budget.read_response(
            "epimemer.search", [], result, json.dumps, limits, now=1
        )
        assert reads == [(1, len(text))]
        body = json.loads(text)
        if size == 49_999:
            assert body == result
        else:
            assert body["notify_user"] is True
            assert "unexpectedly large amount" in body["warning"]
            assert "Tell the user" in body["warning"]
            assert "ask" in body["warning"]
            assert "before reading more" in body["warning"]


async def test_an_oversized_first_reply_never_reaches_the_client_or_history(monkeypatch):
    ctx = connection()
    deps = ctx.lifespan_context
    deps["config"] = ServerConfig(embedding_provider="mock")
    calls = []
    monkeypatch.setattr(server, "log_tool_call", calls.append)
    oversized = "private text" + "x" * deps["config"].read_budget_chars
    huge = AsyncMock(return_value=({"body": oversized}, ResponseMeta(nodes_returned=90)))
    text = await server._run_with_timeout(
        "epimemer.query_graph", huge, ctx, "", lambda r, m: "90 nodes", expected_graph="default"
    )
    body = json.loads(text)["result"]
    assert "refused" in body
    assert "narrow" in body["refused"]
    assert body["notify_user"] is True
    assert len(text) < 1000 and "private text" not in text
    assert deps["connection_state"]["reads"] == []
    (record,) = records_of(deps["retrievals"])
    assert record.retrieved == [] and record.response_text == text
    assert calls[-1].nodes_touched == 0
    assert calls[-1].response_chars == len(text)
    small = AsyncMock(return_value=({"body": "small"}, ResponseMeta()))
    reply = await server._run_with_timeout(
        "epimemer.query_graph", small, ctx, "", lambda r, m: "ok", expected_graph="default"
    )
    assert json.loads(reply)["result"]["body"] == "small"


async def test_a_failed_summary_only_charges_the_error_reply():
    ctx = connection()
    work = AsyncMock(return_value=({"body": "unused"}, ResponseMeta()))

    def broken_summary(result, meta):
        raise ValueError("could not summarise")

    reply = await server._run_with_timeout(
        "epimemer.search", work, ctx, "", broken_summary, expected_graph="default"
    )
    assert json.loads(reply)["error"] == "could not summarise"
    assert [n for _, n in ctx.lifespan_context["connection_state"]["reads"]] == [len(reply)]


@pytest.mark.parametrize(
    ("record_retrieval", "oversized"), [(True, True), (True, False), (False, False)]
)
async def test_search_only_stamps_nodes_actually_delivered(record_retrieval, oversized):
    ctx = connection()
    deps = ctx.lifespan_context
    deps["config"] = deps["config"].model_copy(update={"record_retrieval": record_retrieval})
    provider = deps["embedding_provider"] = MockEmbeddingProvider()
    storage = deps["storage"]
    topic = Topic(content="Railways", description="x" * 5000 if oversized else "")
    await storage.store_node(topic)
    [vector] = await provider.embed([topic.content])
    await storage.store_embedding(
        EmbeddingRecord(item_id=topic.id, model_id=provider.model_id, vector=vector)
    )

    text = await server.memory_search(
        topic.content, ctx, k=1, graph_hops=0, expected_graph="default"
    )
    result = json.loads(text)["result"]
    stored = await storage.get_node(topic.id)
    if oversized:
        assert "refused" in result
        assert stored.value.retrieved_at is None
    else:
        [returned] = result["nodes"]
        assert returned["id"] == topic.id
        assert (stored.value.retrieved_at is not None) == record_retrieval
        assert (
            returned["value"]["retrieved_at"]
            == stored.value.model_dump(mode="json")["retrieved_at"]
        )


async def test_failed_retrieval_stamp_releases_only_this_reads_charge(monkeypatch):
    ctx = connection()
    deps = ctx.lifespan_context
    state = deps["connection_state"]
    prior = (time.monotonic(), 110)
    concurrent = (time.monotonic(), 120)
    state["reads"] = [prior]

    async def fail(node):
        state["reads"].append(concurrent)
        raise RuntimeError("could not save retrieval")

    monkeypatch.setattr(deps["storage"], "store_node", fail)
    reply = await server._run_with_timeout(
        "epimemer.search",
        AsyncMock(return_value=({"body": "unused"}, ResponseMeta())),
        ctx,
        "",
        lambda r, m: "ok",
        expected_graph="default",
        pending_retrievals=[Topic(content="Railways")],
    )
    assert json.loads(reply)["error"] == "could not save retrieval"
    assert state["reads"][:2] == [prior, concurrent]
    assert [length for _, length in state["reads"][2:]] == [len(reply)]


async def test_read_window_starts_after_slow_stamps_and_pending_reads_keep_their_space(
    monkeypatch,
):
    ctx = connection()
    deps = ctx.lifespan_context
    clock = 0.0
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: clock))
    calls = []
    monkeypatch.setattr(server, "log_tool_call", calls.append)
    writing = asyncio.Event()
    finish = asyncio.Event()

    async def stamp(node):
        writing.set()
        await finish.wait()

    monkeypatch.setattr(deps["storage"], "store_node", stamp)

    async def read(write=False):
        return await server._run_with_timeout(
            "epimemer.search",
            AsyncMock(return_value=({"body": "x" * 2100}, ResponseMeta())),
            ctx,
            "",
            lambda r, m: "",
            expected_graph="default",
            pending_retrievals=[Topic(content="Railways")] if write else [],
        )

    slow = asyncio.create_task(read(write=True))
    await asyncio.wait_for(writing.wait(), timeout=3)
    clock = 65.0
    try:
        overlapping = await asyncio.wait_for(read(), timeout=3)
    finally:
        finish.set()
        delivered = await slow
    assert "refused" in json.loads(overlapping)["result"]
    assert calls[-1].latency_ms == 65_000
    assert deps["connection_state"]["reads"] == [(65.0, len(delivered))]
    assert "refused" in json.loads(await read())["result"]
    clock = 125.0
    assert "body" in json.loads(await read())["result"]


@pytest.mark.parametrize("failure", ["cancel", "timeout"])
async def test_interrupted_stamps_release_the_reservation(monkeypatch, failure):
    ctx = connection()
    deps = ctx.lifespan_context
    started = asyncio.Event()

    async def stall(node):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(deps["storage"], "store_node", stall)
    if failure == "timeout":
        deps["config"] = deps["config"].model_copy(update={"tool_timeout_seconds": 0.05})
    task = asyncio.create_task(
        server._run_with_timeout(
            "epimemer.search",
            AsyncMock(return_value=({"body": "x" * 3000}, ResponseMeta())),
            ctx,
            "",
            lambda r, m: "",
            expected_graph="default",
            pending_retrievals=[Topic(content="Railways")],
        )
    )
    await asyncio.wait_for(started.wait(), timeout=3)
    if failure == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert deps["connection_state"]["reads"] == []
    else:
        text = await asyncio.wait_for(task, timeout=3)
        assert "timed out" in json.loads(text)["error"]
        assert [n for _, n in deps["connection_state"]["reads"]] == [len(text)]
    assert deps["connection_state"]["reserved_chars"] == 0


async def test_no_room_for_even_an_empty_warned_response_refuses_before_work(monkeypatch):
    ctx = connection()
    state = ctx.lifespan_context["connection_state"]
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: 50.0))
    state["reads"] = [(1, 50), (10, 3450)]
    work = AsyncMock(return_value=({}, ResponseMeta()))
    text = await server._run_with_timeout(
        "epimemer.search", work, ctx, "", lambda r, m: "", expected_graph="default"
    )
    work.assert_not_awaited()
    result = json.loads(text)["result"]
    assert result["retry_after_seconds"] == 20
    assert "refused" in result


@pytest.mark.parametrize("tool", ["list_sources", "list_relations", "query_graph"])
async def test_oversize_guidance_names_available_options(monkeypatch, tool):
    ctx = connection()
    state = ctx.lifespan_context["connection_state"]
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: 50.0))
    state["reads"] = [(5, 1200)]
    work = AsyncMock(return_value=({"body": "x" * 2500}, ResponseMeta()))
    text = await server._run_with_timeout(
        f"epimemer.{tool}", work, ctx, "", lambda r, m: "", expected_graph="default"
    )
    result = json.loads(text)["result"]
    assert result["retry_after_seconds"] == 15
    assert ("max_results" in result["refused"]) == tool.startswith("list_")


@pytest.mark.parametrize("timeout", [False, True])
async def test_oversized_metered_error_stays_an_error_with_no_retrieval_record(
    monkeypatch, timeout
):
    ctx = connection()
    deps = ctx.lifespan_context
    deps["config"] = deps["config"].model_copy(
        update={"read_budget_chars": 700, "tool_timeout_seconds": 0.02}
    )
    state = deps["connection_state"]
    state["reads"] = [(time.monotonic(), 50)]
    calls = []
    monkeypatch.setattr(server, "log_tool_call", calls.append)

    async def work():
        if timeout:
            await asyncio.sleep(10)
        raise ValueError("secret-detail " * 200)

    reply = await server._run_with_timeout(
        "epimemer.search", work, ctx, "q=x", lambda r, m: "", expected_graph="default"
    )
    body = json.loads(reply)
    assert "error" in body
    assert "refused" in body
    assert "secret-detail" not in reply
    assert body["notify_user"] is True
    assert records_of(deps["retrievals"]) == []
    assert calls[-1].output_summary == ("TIMEOUT" if timeout else "ERROR")
    assert calls[-1].error is not None
    assert state["reserved_chars"] == 0
    assert len(state["reads"]) == 1
