"""Measure the MCP catalog in characters without starting the server.

Run with uv run --no-sync python scripts/measure_catalog.py [tool ...].
Field sizes include JSON quoting. Description lengths count the text itself,
leaving any escaping in the rest of the serialized schema.
"""

import argparse
import asyncio
import json
from collections import Counter, defaultdict
from importlib.metadata import version

from epimemer.mcp.server import mcp

DESCRIPTION_LIMIT = 4096


def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _description_chars(value) -> int:
    if isinstance(value, dict):
        return sum(
            len(child)
            if key == "description" and isinstance(child, str)
            else _description_chars(child)
            for key, child in value.items()
        )
    if isinstance(value, list):
        return sum(map(_description_chars, value))
    return 0


def _parameter_sizes(parameter: dict) -> dict[str, int]:
    size = _size(parameter)
    text = _description_chars(parameter)
    return {"definition_chars": size, "description_chars": text, "other_chars": size - text}


def summarize(rows: list[dict], instructions: str) -> dict:
    tools = {}
    totals = Counter()
    fields = Counter()
    parameters = defaultdict(Counter)
    over_limit = {}
    for row in rows:
        name = row["name"]
        if name in tools:
            raise ValueError(f"Duplicate tool name: {name}")
        field_sizes = {key: _size(value) for key, value in row.items()}
        fields.update(field_sizes)
        schema = row["inputSchema"]
        text = _description_chars(schema)
        sizes = {
            "definition_chars": _size(row),
            "description_chars": len(row.get("description", "")),
            "input_schema_chars": field_sizes["inputSchema"],
            "input_description_chars": text,
            "input_other_chars": field_sizes["inputSchema"] - text,
        }
        totals.update(sizes)
        if sizes["description_chars"] > DESCRIPTION_LIMIT:
            over_limit[name] = sizes["description_chars"]
        params = {
            key: _parameter_sizes(value) for key, value in schema.get("properties", {}).items()
        }
        for key, counts in params.items():
            parameters[key].update(counts, count=1)
        tools[name] = {**sizes, "field_chars": field_sizes, "parameters": params}

    return {
        "fastmcp_version": version("fastmcp"),
        "tool_count": len(tools),
        "catalog_chars": _size(rows),
        "instructions_chars": len(instructions),
        "description_limit": DESCRIPTION_LIMIT,
        "instructions_over_limit": len(instructions) > DESCRIPTION_LIMIT,
        "descriptions_over_limit": over_limit,
        "totals": {**totals, "field_chars": fields},
        "parameters": dict(sorted(parameters.items())),
        "tools": dict(sorted(tools.items())),
    }


async def measure(names: tuple[str, ...] = ()) -> dict:
    tools = await mcp.list_tools()
    missing = set(names).difference(tool.name for tool in tools)
    if missing:
        raise ValueError(f"Unknown tools: {', '.join(sorted(missing))}")
    rows = [
        tool.to_mcp_tool().model_dump(mode="json", by_alias=True, exclude_none=True)
        for tool in tools
        if not names or tool.name in names
    ]
    return summarize(rows, mcp.instructions or "")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tools", nargs="*", help="Measure these tools only. Defaults to all.")
    args = parser.parse_args()
    try:
        report = asyncio.run(measure(tuple(args.tools)))
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
