"""Seeded runs own their scratch graphs, even when a measurement fails."""

import json
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from scripts import bench


@pytest.fixture(autouse=True)
def isolate_servers(monkeypatch):
    monkeypatch.delenv("EPIMEMER_BENCH_URL", raising=False)
    monkeypatch.delenv("EPIMEMER_BENCH_POSTGRES_DSN", raising=False)


def test_sqlite_runs_every_stage_in_a_fresh_directory_per_size(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr(
        sys, "argv", ["bench.py", "--sqlite", "--n", "20,40", "--searches", "1", "--reflect-phases"]
    )
    bench.main()
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    for size in (20, 40):
        memory = [r for r in rows if r["backend"] == "memory" and r["nodes_target"] == size]
        sqlite = [r for r in rows if r["backend"] == "sqlite" and r["nodes_target"] == size]
        assert [r["operation"] for r in sqlite] == [r["operation"] for r in memory]
        assert sqlite[0]["nodes_actual"] == size
        assert sqlite[-1]["operation"] == "reflect_phases"
    assert not list(tmp_path.iterdir())


def test_postgres_is_opt_in_and_the_dsn_stays_out_of_results(monkeypatch, capsys):
    monkeypatch.setenv("EPIMEMER_BENCH_POSTGRES_DSN", "secret")
    monkeypatch.setattr(sys, "argv", ["bench.py", "--quick", "--n", "20"])
    run = AsyncMock(return_value=None)
    monkeypatch.setattr(bench, "_run_one", run)
    bench.main()
    assert [call.kwargs["backend"] for call in run.await_args_list] == ["memory", "postgres"]
    assert "secret" not in repr(run.await_args_list[-1].kwargs["common"])
    assert "secret" not in str(capsys.readouterr())


@pytest.fixture
def postgres(monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    from epimemer.storage import postgres_adapter

    monkeypatch.setenv("EPIMEMER_BENCH_POSTGRES_DSN", "secret")
    connection = AsyncMock()
    connection.__aenter__.return_value = connection
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", AsyncMock(return_value=connection))
    store = Mock(return_value=AsyncMock())
    monkeypatch.setattr(postgres_adapter, "PostgresStorage", store)
    return connection, store


async def test_postgres_drops_only_the_schema_it_reserved_on_failure(postgres, capsys):
    connection, store = postgres
    with pytest.raises(RuntimeError, match="interrupted"):
        async with bench._open_storage("postgres", None, "bench_tests", keep=False):
            raise RuntimeError("interrupted")
    graph = store.call_args.kwargs["database"]
    assert graph.startswith("bench_")
    assert [call.args[0].as_string() for call in connection.execute.await_args_list] == [
        f'CREATE SCHEMA "{graph}"',
        f'DROP SCHEMA "{graph}" CASCADE',
    ]
    store.return_value.close.assert_awaited_once()
    assert "secret" not in str(capsys.readouterr())


async def test_existing_schema_is_never_opened_or_dropped(postgres):
    connection, store = postgres
    connection.execute.side_effect = RuntimeError("already exists")
    with pytest.raises(RuntimeError, match="already exists"):
        async with bench._open_storage("postgres", None, "bench_tests", keep=False):
            pytest.fail("an existing schema was opened")
    connection.execute.assert_awaited_once()
    store.assert_not_called()


async def test_keep_reports_a_unique_name_for_each_postgres_graph(postgres, capsys):
    connection, store = postgres
    names = set()
    for _ in range(2):
        async with bench._open_storage("postgres", None, "bench_tests", keep=True):
            names.add(store.call_args.kwargs["database"])
    assert len(names) == 2
    assert connection.execute.await_count == 2
    result = capsys.readouterr()
    assert all(name in result.err for name in names)
    assert "secret" not in str(result)


async def test_surrealdb_drops_only_the_failed_run(monkeypatch):
    store = Mock(return_value=AsyncMock())
    monkeypatch.setattr(bench, "SurrealDBStorage", store)
    with pytest.raises(RuntimeError, match="interrupted"):
        async with bench._open_storage("surrealdb", "mock", "bench_tests", keep=False):
            raise RuntimeError("interrupted")
    store.return_value.delete_database.assert_awaited_once_with(store.call_args.kwargs["database"])
    store.return_value.close.assert_awaited_once()
