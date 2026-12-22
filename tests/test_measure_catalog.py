"""Verify the offline MCP measurements without pinning a dependency's output size."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from epimemer.mcp import server
from scripts import measure_catalog


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


async def test_every_registered_tool_once_without_starting_server(monkeypatch):
    def forbid_config():
        pytest.fail("Catalog measurement entered server startup")

    monkeypatch.setattr(server, "load_config", forbid_config)
    tools = await server.mcp.list_tools()
    rows = [
        tool.to_mcp_tool().model_dump(mode="json", by_alias=True, exclude_none=True)
        for tool in tools
    ]
    report = await measure_catalog.measure()
    assert sorted(report["tools"]) == sorted(tool.name for tool in tools)
    assert report["tool_count"] == len(tools) > 0
    assert report["catalog_chars"] == _size(rows)
    assert report["instructions_chars"] == len(server.mcp.instructions)
    for row in rows:
        detail = report["tools"][row["name"]]
        assert detail["definition_chars"] == _size(row)
        assert detail["field_chars"] == {key: _size(value) for key, value in row.items()}
    assert report["totals"]["description_chars"] == sum(len(r["description"]) for r in rows)
    assert report["totals"]["input_schema_chars"] == sum(_size(r["inputSchema"]) for r in rows)


def test_nested_descriptions_and_repeated_parameters():
    parameter = {"description": 'a"b', "anyOf": [{"description": "λ\n"}, {"type": "null"}]}
    schema = {
        "properties": {"shared": parameter, "description": {"type": "string"}},
        "$defs": {"nested": {"description": "猫"}},
    }
    rows = [
        {"name": name, "inputSchema": schema, "outputSchema": {"description": "outside"}}
        for name in ("one", "two")
    ]
    report = measure_catalog.summarize(rows, "rules")
    assert report["catalog_chars"] == _size(rows)
    assert report["tools"]["one"]["input_description_chars"] == 6
    assert report["tools"]["one"]["input_other_chars"] == _size(schema) - 6
    assert report["totals"]["input_description_chars"] == 12
    assert report["totals"]["input_other_chars"] == 2 * (_size(schema) - 6)
    assert report["parameters"]["shared"] == {
        "count": 2,
        "definition_chars": 2 * _size(parameter),
        "description_chars": 10,
        "other_chars": 2 * _size(parameter) - 10,
    }
    assert report["tools"]["two"]["parameters"]["shared"]["description_chars"] == 5


@pytest.mark.parametrize("length,over", [(4096, False), (4097, True)])
def test_long_descriptions_are_reported_without_truncating(length, over):
    rows = [
        {"name": name, "description": "λ" * size, "inputSchema": {}}
        for name, size in (("exact", 4096), ("long", 4097), ("longer", 4098))
    ]
    report = measure_catalog.summarize(rows, "x" * length)
    assert report["instructions_over_limit"] is over
    assert report["description_limit"] == 4096
    assert report["descriptions_over_limit"] == {"long": 4097, "longer": 4098}
    assert report["catalog_chars"] == _size(rows)


def test_cli_measures_only_requested_tools_and_refuses_unknown_names():
    script = Path(__file__).resolve().parents[1] / "scripts" / "measure_catalog.py"
    command = [sys.executable, str(script), "reflect", "search"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=True)
    report = json.loads(result.stdout)
    assert set(report["tools"]) == {"reflect", "search"}
    assert report["tool_count"] == 2
    assert report["catalog_chars"] == 3 + sum(
        tool["definition_chars"] for tool in report["tools"].values()
    )
    error = subprocess.run([*command, "typo"], capture_output=True, text=True, timeout=30)
    assert error.returncode != 0
    assert "typo" in error.stderr
