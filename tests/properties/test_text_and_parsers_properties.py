"""Property tests for segmentation, anchor parsing, temporal detection, and name resolution."""

import asyncio
from datetime import UTC

from hypothesis import assume, given
from hypothesis import strategies as st

from epimemer.core.types import RawDocument, Segment, Topic
from epimemer.pipelines.metacontexts import TAG_EXTRACTION_METHOD
from epimemer.pipelines.name_resolution import one_name, tag_key, tag_shaped, topic_by_name
from epimemer.pipelines.segmentation.anchors import (
    ANCHOR_MIN_CHARS,
    AnchorsRefused,
    segments_from_anchors,
)
from epimemer.pipelines.segmentation.paragraph_split import split_paragraphs
from epimemer.pipelines.timeline.temporal import TemporalExpression, detect_temporal_expressions
from tests.strategies import raw_documents, topics, unicode_texts

# --- Local strategies ---

_SAFE_TEXT = st.text(
    alphabet=st.characters(blacklist_characters="\x00", blacklist_categories=("Cs",)),
    max_size=120,
)

_PARAGRAPH_TEXT = st.lists(
    st.one_of(
        _SAFE_TEXT,
        unicode_texts(min_tokens=0, max_tokens=6),
        st.text(alphabet=" \t\n\r\u00a0", max_size=6),
    ),
    min_size=0,
    max_size=6,
).map(lambda parts: "\n\n".join(parts))

_SEPARATOR_CHARS = ("-", "_", " ", "\t", "\n", " - ", "__", "--")
_TAG_SEPARATORS = ("-", "_", "--", "__", "-_")
_ASCII_LABEL_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


@st.composite
def _document_with_valid_anchors(draw: st.DrawFn) -> tuple[RawDocument, list[str]]:
    """Construct a document and valid anchor slices whose first occurrences match each cut."""
    n_passages = draw(st.integers(min_value=1, max_value=5))
    leading_ws = draw(st.text(alphabet=" \t\n", max_size=4))
    trailing_ws = draw(st.text(alphabet=" \t\n", max_size=4))

    passages: list[str] = []
    anchors: list[str] = []
    for idx in range(n_passages):
        # Embed a unique marker so the anchor is at least ANCHOR_MIN_CHARS long and
        # guaranteed not to match inside an earlier passage's body.
        prefix = f"passage{idx:02d}anchor"
        extra_anchor = draw(
            st.text(alphabet=_ASCII_LABEL_CHARS + " ", min_size=0, max_size=12)
        ).strip()
        anchor = f"{prefix} {extra_anchor}" if extra_anchor else prefix
        assert len(anchor.strip()) >= ANCHOR_MIN_CHARS
        body = draw(unicode_texts(min_tokens=0, max_tokens=6))
        passage = f"{anchor} {body}".strip()
        passages.append(passage)
        anchors.append(anchor)

    separators = [
        draw(st.sampled_from((" ", "\n", "\n\n", "  \t  "))) for _ in range(n_passages - 1)
    ]
    pieces = [leading_ws, passages[0]]
    for sep, passage in zip(separators, passages[1:], strict=True):
        pieces.append(sep)
        pieces.append(passage)
    pieces.append(trailing_ws)
    content = "".join(pieces)
    return RawDocument(id="doc-valid", content=content), anchors


@st.composite
def _arbitrary_document_and_anchors(draw: st.DrawFn) -> tuple[RawDocument, list[str]]:
    """Mix arbitrary text, sliced substrings, and random anchors to exercise all branches."""
    doc = draw(
        st.one_of(
            raw_documents(),
            _SAFE_TEXT.map(lambda text: RawDocument(id="doc-arb", content=text)),
        )
    )
    content = doc.content
    anchor_choices: list[st.SearchStrategy[str]] = [_SAFE_TEXT, unicode_texts(max_tokens=4)]
    if content:

        @st.composite
        def _slice_from_doc(inner: st.DrawFn) -> str:
            start = inner(st.integers(min_value=0, max_value=len(content)))
            end = inner(st.integers(min_value=start, max_value=len(content)))
            return content[start:end]

        anchor_choices.append(_slice_from_doc())
    anchors = draw(st.lists(st.one_of(*anchor_choices), min_size=0, max_size=5))
    return doc, anchors


@st.composite
def _temporal_rich_texts(draw: st.DrawFn) -> str:
    """Text combining arbitrary Unicode with realistic temporal fragments."""
    months = (
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    )
    preps = ("in", "on", "by", "since", "from", "until", "during", "around", "circa", "after")
    year = st.integers(min_value=900, max_value=3100)
    month_num = st.integers(min_value=0, max_value=14)
    day_num = st.integers(min_value=0, max_value=35)

    fragment = st.one_of(
        _SAFE_TEXT,
        unicode_texts(min_tokens=0, max_tokens=4),
        st.builds(lambda y, m, d: f"{y:04d}-{m:02d}-{d:02d}", year, month_num, day_num),
        st.builds(lambda y, m: f"{y:04d}-{m:02d}", year, month_num),
        st.builds(
            lambda d, m, y: f"{d} {m} {y}",
            day_num,
            st.sampled_from(months),
            year,
        ),
        st.builds(
            lambda m, d, y: f"{m} {d}, {y}",
            st.sampled_from(months),
            day_num,
            year,
        ),
        st.builds(lambda m, y: f"{m} {y}", st.sampled_from(months), year),
        st.builds(lambda a, b: f"from {a} to {b}", year, year),
        st.builds(lambda a, b: f"{a}-{b}", year, year),
        st.builds(lambda d: f"{d}0s", st.integers(min_value=100, max_value=299)),
        st.builds(lambda c: f"{c}th century", st.integers(min_value=0, max_value=35)),
        st.builds(lambda p, y: f"{p} {y}", st.sampled_from(preps), year),
        st.sampled_from(
            (
                "during the Renaissance",
                "in the Middle Ages",
                "in the Age of Enlightenment",
                "recently",
                "long ago",
                "in the past",
                "the following year",
                "in the README",
            )
        ),
    )
    parts = draw(st.lists(fragment, min_size=0, max_size=6))
    return draw(st.sampled_from((" ", ", ", ". ", "\n", "  "))).join(parts)


@st.composite
def _tag_shaped_strings(draw: st.DrawFn) -> str:
    """Strings satisfying `tag_shaped` (non-empty once stripped, no internal whitespace)."""
    parts = draw(
        st.lists(
            st.text(alphabet=_ASCII_LABEL_CHARS, min_size=1, max_size=6),
            min_size=1,
            max_size=4,
        )
    )
    seps = [draw(st.sampled_from(_TAG_SEPARATORS)) for _ in range(len(parts) - 1)]
    core = parts[0]
    for sep, part in zip(seps, parts[1:], strict=True):
        core += sep + part
    pad_l = draw(st.sampled_from(("", " ", "\t")))
    pad_r = draw(st.sampled_from(("", " ", "\t")))
    return pad_l + core + pad_r


def _assert_segment_span_invariants(doc: RawDocument, segments: list[Segment]) -> None:
    """Every segment matches its slice, is stripped and non-empty, and spans stay ordered."""
    for seg in segments:
        assert seg.source_id == doc.id
        assert 0 <= seg.span_start < seg.span_end <= len(doc.content)
        assert doc.content[seg.span_start : seg.span_end] == seg.text
        assert seg.text == seg.text.strip()
        assert seg.text != ""


def _assert_anchor_coverage(doc: RawDocument, segments: list[Segment]) -> None:
    """Anchor-produced segments cover every non-whitespace character without overlap."""
    assert len(segments) >= 1
    assert doc.content[: segments[0].span_start].strip() == ""
    assert doc.content[segments[-1].span_end :].strip() == ""
    for prev, curr in zip(segments, segments[1:], strict=False):
        assert prev.span_end <= curr.span_start
        assert doc.content[prev.span_end : curr.span_start].strip() == ""


# --- Paragraph segmentation properties ---


@given(st.one_of(_SAFE_TEXT, _PARAGRAPH_TEXT, unicode_texts()))
def test_split_paragraphs_span_ordering_and_non_empty_invariants(content: str) -> None:
    """`split_paragraphs` yields exact, stripped, strictly ordered non-overlapping spans."""
    doc = RawDocument(id="doc-para", content=content)
    result = asyncio.run(split_paragraphs(doc))

    _assert_segment_span_invariants(doc, result)
    for prev, curr in zip(result, result[1:], strict=False):
        assert prev.span_end < curr.span_start

    if content.strip():
        assert len(result) >= 1
    else:
        assert result == []


# --- Anchor segmentation properties ---


@given(_document_with_valid_anchors())
def test_segments_from_anchors_valid_slices_succeed_and_cover_document(
    doc_and_anchors: tuple[RawDocument, list[str]],
) -> None:
    """Valid anchors sliced from a document always succeed and cover all non-whitespace text."""
    doc, anchors = doc_and_anchors
    result = segments_from_anchors(doc, anchors)

    assert isinstance(result, list)
    assert len(result) == len(anchors)
    _assert_segment_span_invariants(doc, result)
    _assert_anchor_coverage(doc, result)


@given(_arbitrary_document_and_anchors())
def test_segments_from_anchors_never_raises_and_returns_valid_or_refused(
    doc_and_anchors: tuple[RawDocument, list[str]],
) -> None:
    """Arbitrary `(document, anchors)` pairs return valid segments or a non-empty refusal."""
    doc, anchors = doc_and_anchors
    result = segments_from_anchors(doc, anchors)

    if isinstance(result, AnchorsRefused):
        assert len(result.problems) >= 1
        assert all(isinstance(p, str) and p.strip() for p in result.problems)
    else:
        _assert_segment_span_invariants(doc, result)
        _assert_anchor_coverage(doc, result)


# --- Temporal expression detection properties ---


def _assert_temporal_expression_invariants(expressions: list[TemporalExpression]) -> None:
    seen: set[tuple[object, object, object]] = set()
    for expr in expressions:
        resolved = (
            expr.start is not None
            and expr.end is not None
            and expr.start < expr.end
            and expr.start.tzinfo == UTC
            and expr.end.tzinfo == UTC
            and expr.label is None
        )
        vague = expr.start is None and expr.end is None and expr.label is not None
        assert resolved != vague
        key = (expr.start, expr.end, expr.label)
        assert key not in seen
        seen.add(key)


@given(st.one_of(_SAFE_TEXT, unicode_texts(), _temporal_rich_texts()))
def test_detect_temporal_expressions_total_exclusive_and_unique(text: str) -> None:
    """`detect_temporal_expressions` never raises and yields exclusive, unique results."""
    expressions = detect_temporal_expressions(text)
    _assert_temporal_expression_invariants(expressions)


_MONTH_LIST = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

_ASCII_WORD_FRAG = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    min_size=1,
    max_size=6,
)


@given(
    _ASCII_WORD_FRAG,
    st.sampled_from(_MONTH_LIST),
    st.integers(min_value=1, max_value=28),
    st.integers(min_value=1000, max_value=2999),
)
def test_temporal_embedded_month_names_do_not_match(
    prefix: str,
    month: str,
    day: int,
    year: int,
) -> None:
    """Month names glued to a preceding word (e.g. 'dismay 2024') never invent dates."""
    assert detect_temporal_expressions(f"note {prefix}{month.lower()} {year}") == []
    assert detect_temporal_expressions(f"note {prefix}{month.lower()} {day}, {year}") == []


@given(
    st.integers(min_value=100, max_value=299),
    _ASCII_WORD_FRAG,
    st.integers(min_value=1, max_value=9),
    st.integers(min_value=10, max_value=29),
    st.integers(min_value=1, max_value=28),
    st.sampled_from(_MONTH_LIST),
    st.integers(min_value=1000, max_value=2999),
)
def test_temporal_glued_decades_centuries_days_and_ranges_do_not_invent_dates(
    decade_hundreds: int,
    suffix: str,
    extra_digit: int,
    century: int,
    day: int,
    month: str,
    year: int,
) -> None:
    """Glued decades, centuries, day digits, and range words refuse partial matches."""
    assert detect_temporal_expressions(f"timeout {decade_hundreds}0s{suffix}") == []
    assert detect_temporal_expressions(f"{extra_digit}{century}th century") == []
    assert detect_temporal_expressions(f"{century}th century{suffix}") == []
    assert detect_temporal_expressions(f"{suffix}between {year} and {min(year + 5, 2999)}") == []

    # A longer number before a month-year must not invent a day from its trailing digits.
    prefixed_day = f"id {extra_digit}00{day:02d} {month} {year}"
    found = detect_temporal_expressions(prefixed_day)
    assert len(found) == 1
    assert found[0].text == f"{month} {year}"


@given(
    st.lists(
        st.one_of(
            st.builds(
                lambda y, m, d: f"on {y:04d}-{m:02d}-{d:02d}",
                st.integers(min_value=1900, max_value=2099),
                st.integers(min_value=1, max_value=12),
                st.integers(min_value=1, max_value=28),
            ),
            st.builds(
                lambda m, y: f"in {m} {y}",
                st.sampled_from(_MONTH_LIST),
                st.integers(min_value=1900, max_value=2099),
            ),
            st.builds(
                lambda y: f"in {y}",
                st.integers(min_value=1900, max_value=2099),
            ),
        ),
        min_size=2,
        max_size=6,
        unique=True,
    )
)
def test_temporal_expressions_are_ordered_by_document_position(fragments: list[str]) -> None:
    """Expressions are returned in text appearance order regardless of pattern priority."""
    text = " ; ".join(fragments)
    found = detect_temporal_expressions(text)
    _assert_temporal_expression_invariants(found)

    positions: list[int] = []
    cursor = 0
    for expr in found:
        pos = text.find(expr.text, cursor)
        assert pos != -1
        positions.append(pos)
        cursor = pos + len(expr.text)
    assert positions == sorted(positions)


@given(
    st.sampled_from(("\u00a0", "\u202f")),
    st.integers(min_value=1, max_value=28),
    st.sampled_from(_MONTH_LIST),
    st.integers(min_value=1000, max_value=2980),
    st.integers(min_value=1, max_value=30),
)
def test_temporal_unicode_nbsp_matches_ascii_spaces(
    nbsp: str,
    day: int,
    month: str,
    year: int,
    century: int,
) -> None:
    """No-break and narrow no-break spaces resolve identically to ASCII spaces."""
    ord_suffix = (
        "th" if 11 <= century % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(century % 10, "th")
    )
    samples = (
        f"{day} {month} {year}",
        f"{month} {day}, {year}",
        f"{month} {year}",
        f"from {year} to {year + 5}",
        f"{century}{ord_suffix} century",
    )
    for ascii_sample in samples:
        unicode_sample = ascii_sample.replace(" ", nbsp)
        ascii_found = detect_temporal_expressions(ascii_sample)
        unicode_found = detect_temporal_expressions(unicode_sample)
        assert [(e.start, e.end, e.label) for e in unicode_found] == [
            (e.start, e.end, e.label) for e in ascii_found
        ]
        assert len(unicode_found) == 1


# --- Name resolution properties ---


@given(st.one_of(_SAFE_TEXT, unicode_texts()))
def test_tag_key_idempotent(name: str) -> None:
    """Applying `tag_key` twice yields the same key as applying it once."""
    once = tag_key(name)
    assert tag_key(once) == once


@given(
    st.lists(st.text(alphabet=_ASCII_LABEL_CHARS, min_size=1, max_size=6), min_size=1, max_size=4),
    st.data(),
)
def test_tag_key_case_and_separator_invariant(parts: list[str], data: st.DataObject) -> None:
    """`tag_key` ignores ASCII case and any mix of hyphen, underscore, and whitespace."""
    seps_a = [data.draw(st.sampled_from(_SEPARATOR_CHARS)) for _ in range(len(parts) - 1)]
    seps_b = [data.draw(st.sampled_from(_SEPARATOR_CHARS)) for _ in range(len(parts) - 1)]

    def build(seps: list[str], case_mode: str) -> str:
        transformed = [p.upper() if case_mode == "upper" else p.lower() for p in parts]
        out = transformed[0]
        for sep, part in zip(seps, transformed[1:], strict=True):
            out += sep + part
        pad_l = data.draw(st.sampled_from(("", " ", "\t", "-", "_")))
        pad_r = data.draw(st.sampled_from(("", " ", "\t", "-", "_")))
        return pad_l + out + pad_r

    a = build(seps_a, data.draw(st.sampled_from(("lower", "upper"))))
    b = build(seps_b, data.draw(st.sampled_from(("lower", "upper"))))
    assert tag_key(a) == tag_key(b)


@given(_tag_shaped_strings(), _tag_shaped_strings(), _tag_shaped_strings())
def test_one_name_equivalence_relation_on_tag_shaped_strings(a: str, b: str, c: str) -> None:
    """`one_name` is reflexive, symmetric, and transitive on tag-shaped strings."""
    assert tag_shaped(a) and tag_shaped(b) and tag_shaped(c)
    assert one_name(a, a)
    assert one_name(a, b) == one_name(b, a)
    if one_name(a, b) and one_name(b, c):
        assert one_name(a, c)


@given(
    st.lists(st.text(alphabet=_ASCII_LABEL_CHARS, min_size=1, max_size=5), min_size=1, max_size=3),
    st.data(),
)
def test_one_name_transitive_on_variants_of_same_name(
    parts: list[str], data: st.DataObject
) -> None:
    """Transitivity holds actively on three separator/case variants of the same tag."""

    def variant() -> str:
        seps = [data.draw(st.sampled_from(_TAG_SEPARATORS)) for _ in range(len(parts) - 1)]
        cased = [p.upper() if data.draw(st.booleans()) else p.lower() for p in parts]
        out = cased[0]
        for sep, part in zip(seps, cased[1:], strict=True):
            out += sep + part
        return out

    a, b, c = variant(), variant(), variant()
    assert one_name(a, b)
    assert one_name(b, c)
    assert one_name(a, c)


@given(
    st.lists(st.text(alphabet=_ASCII_LABEL_CHARS, min_size=1, max_size=5), min_size=1, max_size=3),
    st.lists(topics(), min_size=0, max_size=4),
    st.data(),
)
def test_topic_by_name_prefers_tags_and_respects_list_order(
    parts: list[str],
    distractors: list[Topic],
    data: st.DataObject,
) -> None:
    """`topic_by_name` prefers tags over statement topics and breaks ties by list order."""
    name = "-".join(parts)
    alt_spelling = "_".join(p.upper() for p in parts)
    # Keep distractors from colliding on the same tag_key so our assertions stay sharp.
    target_key = tag_key(name)
    clean_distractors = [t for t in distractors if tag_key(t.content) != target_key]

    stmt_1 = Topic(id="stmt-1", content=name, extraction_method="llm")
    stmt_2 = Topic(id="stmt-2", content=alt_spelling, extraction_method="reflect")
    tag_1 = Topic(id="tag-1", content=alt_spelling, extraction_method=TAG_EXTRACTION_METHOD)
    tag_2 = Topic(id="tag-2", content=name, extraction_method=TAG_EXTRACTION_METHOD)

    # Statement topics appear before tags, yet the first tag must win.
    mixed = [*clean_distractors, stmt_1, stmt_2, tag_1, tag_2]
    assert topic_by_name(name, mixed) == tag_1

    # With no matching tags, the first matching tag-shaped statement topic wins.
    statements_only = [*clean_distractors, stmt_1, stmt_2]
    assert topic_by_name(name, statements_only) == stmt_1

    # A statement topic with internal whitespace is prose and never matches.
    assume(len(parts) >= 2)
    prose_stmt = Topic(id="prose-1", content=" ".join(parts), extraction_method="llm")
    assert topic_by_name(name, [*clean_distractors, prose_stmt]) is None
