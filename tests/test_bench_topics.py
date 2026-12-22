"""The generated graph must exercise the same split check as a real graph."""

import json
import sys

import pytest

from epimemer.mcp import tools
from scripts import bench


def test_large_topics_give_split_detection_the_reported_material(monkeypatch, capsys):
    monkeypatch.delenv("EPIMEMER_BENCH_URL", raising=False)
    monkeypatch.delenv("EPIMEMER_BENCH_POSTGRES_DSN", raising=False)
    split = tools.should_split
    visits = []

    def observe(vectors):
        visits.append(sorted(vectors))
        return split(vectors)

    monkeypatch.setattr(tools, "should_split", observe)

    def run(*extra):
        visits.clear()
        monkeypatch.setattr(sys, "argv", ["bench.py", "--n", "20", "--searches", "1", *extra])
        bench.main()
        records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        return {r["operation"]: r for r in records}

    plain = run()
    assert not visits  # Five topics, each with two facts and an inference.

    grouped = run("--large-topics", "2")
    assert grouped["store_decomposition"]["nodes_actual"] == 20
    assert plain["store_decomposition"]["nodes_actual"] == 20
    ingested = plain["store_decomposition"]["edges"]
    assert grouped["store_decomposition"]["edges"] == ingested
    assert plain["corpus"]["edges"] == ingested
    # Three other topics each supply two facts and an inference after ingest.
    assert grouped["corpus"]["edges"] == ingested + 9
    assert all(r["large_topics"] == 2 for r in grouped.values())
    assert sorted(grouped["corpus"]["large_topic_sizes"]) == [7, 8]
    assert sorted(map(len, visits)) == [7, 8]
    first = sorted(visits)
    run("--large-topics", "2", "--sqlite")
    assert sorted(visits[:2]) == sorted(visits[2:]) == first


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (["-1"], "negative"),
        (["4", "--n", "20"], "four"),
        (["2", "--reflect-bundle", "unused"], "--reflect-bundle"),
    ],
)
def test_invalid_large_topic_options(monkeypatch, capsys, extra, reason):
    monkeypatch.setattr(bench, "_main", lambda args: pytest.fail("tried to open a graph"))
    monkeypatch.setattr(sys, "argv", ["bench.py", "--large-topics", *extra])
    with pytest.raises(SystemExit) as exc:
        bench.main()
    assert exc.value.code == 2
    error = capsys.readouterr().err.split("error:")[-1]
    assert "--large-topics" in error and reason in error
