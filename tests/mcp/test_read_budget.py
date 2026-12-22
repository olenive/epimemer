"""Character accounting and expiry on a rolling window."""

import json

import pytest
from pydantic import ValidationError

from epimemer.mcp import read_budget as budget


def render(result):
    return json.dumps({"result": result}, ensure_ascii=False)


@pytest.fixture
def limits():
    return budget.ReadLimits(chars=5000, window_seconds=60)


@pytest.mark.parametrize(("chars", "seconds"), [(0, 60), (1, 0), (-1, 60), (1, -1)])
def test_a_limit_is_always_positive(chars, seconds):
    with pytest.raises(ValidationError):
        budget.ReadLimits(chars=chars, window_seconds=seconds)


def test_under_half_returns_the_original_response(limits):
    result = {"text": "Résumé"}
    text = render(result)
    reads = [(1, 2500 - len(text) - 1)]
    response, updated = budget.read_response(
        "epimemer.search", reads, result, render, limits, now=2
    )
    assert response == text
    assert updated == [*reads, (2, len(text))]
    assert len(reads) == 1
    assert budget.read_refusal("epimemer.search", updated, limits, now=3) is None


@pytest.mark.parametrize(
    ("limit", "threshold"), [(9_999, 5_000), (100_000, 50_000), (500_000, 50_000)]
)
def test_warn_at_fifty_thousand_or_half_the_limit_if_sooner(limit, threshold):
    limits = budget.ReadLimits(chars=limit, window_seconds=3600)
    result = {"text": "a short answer"}
    for total in (threshold - 1, threshold):
        reads = [(1, total - len(render(result)))]
        text, updated = budget.read_response(
            "epimemer.search", reads, result, render, limits, now=2
        )
        body = json.loads(text)["result"]
        if total < threshold:
            assert body == result
        else:
            assert body["notify_user"] is True
            assert body["warnings"][0]["detail"]["used"] == sum(n for _, n in updated)


def test_half_million_limit_counts_the_warning_and_withholds_one_extra_character():
    limits = budget.ReadLimits(chars=500_000, window_seconds=3600)
    result = {"text": "x" * 200_000}
    sample, _ = budget.read_response("epimemer.search", [], result, render, limits, now=1)
    result["text"] += "x" * (limits.chars - len(sample))
    reply, _ = budget.read_response("epimemer.search", [], result, render, limits, now=1)
    assert reply is not None and len(reply) == limits.chars
    result["text"] += "x"
    assert budget.read_response("epimemer.search", [], result, render, limits, now=1) == (None, [])


def test_half_includes_this_read_and_the_warning_itself(limits):
    result = {"text": "Résumé"}
    reads = [(0, 5000), (1, 2500 - len(render(result)))]
    response, updated = budget.read_response(
        "epimemer.review", reads, result, render, limits, now=60
    )
    body = json.loads(response)["result"]
    (entry,) = body["warnings"]
    assert entry["kind"] == "read_budget"
    assert body["notify_user"] is True
    assert body["warning"] == entry["message"]
    assert updated == [reads[-1], (60, len(response))]
    assert entry["detail"]["used"] == sum(size for _, size in updated)
    assert str(entry["detail"]["used"]) in body["warning"]
    assert "reflect" in body["warning"] and "review" in body["warning"]
    assert "warnings" not in result


def test_warnings_accumulate_once_and_keep_the_first_message(limits):
    first = {"kind": "other", "message": "Earlier warning"}
    result = {"warnings": [first], "warning": first["message"], "notify_user": False}
    for t in (2, 3):
        response, _ = budget.read_response(
            "epimemer.query_graph", [(1, 2600)], result, render, limits, now=t
        )
        body = json.loads(response)["result"]
        assert body["warning"] == first["message"]
        assert body["notify_user"] is True
        assert body["warnings"][0] == first
        assert len(body["warnings"]) == 2


def test_resume_requires_enough_space_even_after_the_oldest_read_expires(limits):
    reads = [(0, 300), (5, 800), (12, 4200)]
    refusal = budget.read_refusal("epimemer.find_nodes", reads, limits, now=59.25)
    assert "error" not in refusal
    assert refusal["retry_after_seconds"] == 6
    assert refusal["notify_user"] is True
    for part in (
        "5300",
        "5000",
        "60",
        "reflect",
        "review",
        "search",
        "tell the user",
        "read_budget_chars",
    ):
        assert part in refusal["refused"]
    assert budget.read_refusal("epimemer.search", reads, limits, now=60) is not None
    assert budget.read_refusal("epimemer.search", reads, limits, now=65) is None


def test_exact_limit_blocks_the_next_read_across_tools(limits):
    # At four digits the length of the warning stays constant.
    result = {"body": "x" * 2500}
    sample, _ = budget.read_response("epimemer.query_graph", [], result, render, limits, now=5)
    result["body"] += "x" * (limits.chars - len(sample))
    text, reads = budget.read_response("epimemer.query_graph", [], result, render, limits, now=5)
    assert len(text) == limits.chars
    assert budget.read_refusal("epimemer.review", reads, limits, now=6)
    assert budget.read_refusal("epimemer.search", [], limits, now=6) is None
    assert budget.read_refusal("epimemer.search", reads, limits, now=65) is None


def test_a_reply_that_only_fits_without_the_warning_is_withheld(limits):
    active = [(1, 4800)]
    text, reads = budget.read_response(
        "epimemer.search", active, {"nodes": []}, render, limits, now=5
    )
    assert text is None
    assert reads == active
    assert budget.oversized_reply("epimemer.search", reads, limits, now=5)["remaining_chars"] == 200


def test_unmetered_tools_always_pass_and_add_nothing(limits):
    spent = [(1, 5000)]
    for name in budget.UNMETERED_TOOLS:
        assert budget.read_refusal(name, spent, limits, now=2) is None
        text, after = budget.read_response(name, spent, {"ok": True}, render, limits, now=2)
        assert text == render({"ok": True})
        assert after == spent


def test_oversized_reply_clamps_remaining_chars_at_zero(limits):
    reply = budget.oversized_reply("epimemer.search", [(1, 4500)], limits, now=5, reserved=1000)
    assert reply["remaining_chars"] == 0
    assert "in progress" in reply["refused"]


def test_refusal_mentions_reserved_read_even_when_wait_is_known(limits):
    refusal = budget.read_refusal("epimemer.search", [(1, 3000)], limits, now=5, reserved=2500)
    assert refusal is not None
    assert refusal["retry_after_seconds"] == 56
    assert "in progress" in refusal["refused"]
    assert "2500" in refusal["refused"]
    assert "56 seconds" in refusal["refused"]
    assert refusal["remaining_chars"] == 0
