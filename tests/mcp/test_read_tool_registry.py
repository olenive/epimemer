"""Every registered tool must have an explicit read-budget policy."""

import ast
import inspect

from epimemer.mcp.read_budget import METERED_TOOLS, UNMETERED_TOOLS
from epimemer.mcp.server import mcp


async def test_every_registered_tool_is_classified_exactly_once():
    registered = {f"epimemer.{tool.name}" for tool in await mcp.list_tools()}
    assert METERED_TOOLS.isdisjoint(UNMETERED_TOOLS)
    assert METERED_TOOLS | UNMETERED_TOOLS == registered


def test_graph_content_reads_consume_the_budget():
    assert METERED_TOOLS == {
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


async def test_every_tool_gives_the_budget_its_registered_name():
    """A read passing a different tool's name could escape the budget."""
    for tool in await mcp.list_tools():
        names = [
            ast.literal_eval(call.args[0])
            for call in ast.walk(ast.parse(inspect.getsource(tool.fn)))
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "_run_with_timeout"
        ]
        assert names == [f"epimemer.{tool.name}"]
