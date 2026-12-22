"""Check the published text independently of any client's search or ranking."""

import re

import pytest

from epimemer.mcp.server import mcp
from epimemer.pipelines.reflection.batch_validation import REQUIRED_KEYS
from scripts.measure_catalog import DESCRIPTION_LIMIT


@pytest.fixture
async def descriptions():
    return {tool.name: tool.description or "" for tool in await mcp.list_tools()}


def test_descriptions_and_rules_fit_search_window(descriptions):
    assert 0 < len(mcp.instructions) <= DESCRIPTION_LIMIT
    assert {
        name: len(text) for name, text in descriptions.items() if len(text) > DESCRIPTION_LIMIT
    } == {}


@pytest.mark.parametrize(
    "name, phrases",
    [
        ("reflect", ("similar topic pairs", "potential contradictions", "archival_candidates")),
        ("search", ("keyword matching", "exact phrases", "independent sources")),
        ("apply_reflection", ("reflection decisions", "merge topics", "archive nodes")),
        ("store_decomposition", ("store facts", "topics, facts, and inferences", "after segment")),
        ("segment", ("segment text", "store the document", "split text")),
        ("find_nodes", ("source node", "topic node", "graph traversal")),
        ("supersede_by", ("supersede a node", "correction", "world changed")),
    ],
)
def test_search_phrases_in_description(descriptions, name, phrases):
    text = descriptions[name][:DESCRIPTION_LIMIT].casefold()
    assert [phrase for phrase in phrases if phrase not in text] == []


def test_reflection_entries_without_parameter_comments(descriptions):
    """Some clients show only a list of generic objects for these arguments."""
    text = descriptions["apply_reflection"]
    for field, keys in REQUIRED_KEYS.items():
        entry = next(line for line in text.split("\n- ") if f"`{field}`" in line)
        assert set(keys) <= set(re.findall(r"\w+", entry)), field
    assert "malformed" in text
    assert "approval" in text


def test_ingest_entries_without_parameter_comments(descriptions):
    words = set(re.findall(r"\w+", descriptions["store_decomposition"]))
    assert {
        "document_id",
        "metacontext_id",
        "segments",
        "segment_id",
        "topics",
        "facts",
        "inferences",
        "content",
        "claim_kind",
        "tags",
        "tag_descriptions",
    } <= words
