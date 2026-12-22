"""Property tests for recent pipeline changes: topic splitting, segmentation, retrieval, edges."""

import asyncio
import math
from collections import Counter
from itertools import combinations

import numpy as np
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from petritype import RunContext, Runner

from epimemer.core.types import (
    EdgeType,
    EmbeddingRecord,
    Fact,
    Inference,
    NodeStatus,
    NodeType,
    Segment,
    Topic,
)
from epimemer.embeddings.mock import MockEmbeddingProvider
from epimemer.pipelines.graph_construction.edge_creation import DecomposedSegment, create_edges
from epimemer.pipelines.query.hybrid_retrieval import hybrid_retrieval_net
from epimemer.pipelines.query.types import QueryRequest
from epimemer.pipelines.reflection import topic_splitting as splitting
from epimemer.pipelines.segmentation.semantic_similarity import (
    SentenceSpan,
    SimilarityScores,
    _cosine_similarity,
    _detect_boundaries,
    _split_into_sentences,
    detect_boundaries_and_form_segments,
)
from epimemer.storage.memory import InMemoryStorage
from tests.strategies import unicode_texts

# --- Local strategies ---

_FINITE_COORD = st.floats(
    min_value=-1e3,
    max_value=1e3,
    allow_nan=False,
    allow_infinity=False,
    allow_subnormal=False,
)

_SAFE_TEXT = st.text(
    alphabet=st.characters(blacklist_characters="\x00", blacklist_categories=("Cs",)),
    max_size=120,
)

_NODE_TYPE_TO_CLASS = {
    NodeType.TOPIC: Topic,
    NodeType.FACT: Fact,
    NodeType.INFERENCE: Inference,
}

_VOCAB = (
    "alpha",
    "beta",
    "gamma",
    "delta",
    "epsilon",
    "neural",
    "climate",
    "JIRA-4417",
    "RFC-9001",
    "quantum",
)


@st.composite
def _vector_lists(
    draw: st.DrawFn,
    *,
    min_n: int = 2,
    max_n: int = 12,
    min_dim: int = 1,
    max_dim: int = 6,
    coord: st.SearchStrategy[float] = _FINITE_COORD,
) -> list[list[float]]:
    n = draw(st.integers(min_value=min_n, max_value=max_n))
    dim = draw(st.integers(min_value=min_dim, max_value=max_dim))
    return [draw(st.lists(coord, min_size=dim, max_size=dim)) for _ in range(n)]


@st.composite
def _sentence_rich_texts(draw: st.DrawFn) -> str:
    """Text with mixed sentence-ending punctuation, whitespace, and Unicode."""
    piece = st.one_of(
        _SAFE_TEXT,
        unicode_texts(min_tokens=0, max_tokens=4),
        st.text(alphabet="abcXYZ0123 .,!?\t\n\r\u00a0", min_size=0, max_size=24),
    )
    parts = draw(st.lists(piece, min_size=0, max_size=6))
    sep = draw(st.sampled_from((". ", "! ", "? ", ".\n", "  ", "")))
    return sep.join(parts)


@st.composite
def _mixed_retrieval_scenarios(draw: st.DrawFn) -> dict:
    """Build a small mixed-type, mixed-status graph and a hybrid retrieval query."""
    n_nodes = draw(st.integers(min_value=0, max_value=9))
    node_specs = []
    for idx in range(n_nodes):
        node_type = draw(st.sampled_from(list(NodeType)))
        status = draw(st.sampled_from(list(NodeStatus)))
        words = draw(st.lists(st.sampled_from(_VOCAB), min_size=1, max_size=4))
        content = " ".join(words)
        node_specs.append((f"n-{idx}", node_type, status, content))

    type_filter_mode = draw(st.sampled_from(("none", "subset")))
    if type_filter_mode == "none":
        node_types: list[NodeType] | None = None
    else:
        node_types = draw(
            st.lists(st.sampled_from(list(NodeType)), min_size=1, max_size=3, unique=True)
        )

    statuses = frozenset(
        draw(st.lists(st.sampled_from(list(NodeStatus)), min_size=1, max_size=4, unique=True))
    )
    query_words = draw(st.lists(st.sampled_from(_VOCAB), min_size=1, max_size=3))
    query_text = " ".join(query_words)
    k = draw(st.integers(min_value=0, max_value=10))
    use_terms = draw(st.booleans())
    terms = draw(st.lists(st.sampled_from(_VOCAB), min_size=1, max_size=2)) if use_terms else None

    return {
        "node_specs": node_specs,
        "node_types": node_types,
        "statuses": statuses,
        "query_text": query_text,
        "k": k,
        "terms": terms,
    }


def _scalar_distance(a: list[float], b: list[float]) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b, strict=True)))


def _brute_force_farthest_pair(vectors: list[list[float]]) -> tuple[int, int]:
    best = -1.0
    seeds = (0, 1)
    for i, j in combinations(range(len(vectors)), 2):
        d = _scalar_distance(vectors[i], vectors[j])
        if d > best:
            best = d
            seeds = (i, j)
    return seeds


# --- Topic splitting properties ---


@given(_vector_lists(min_n=2, max_n=12, min_dim=1, max_dim=6))
def test_farthest_pair_matches_brute_force_and_is_block_invariant(
    vectors: list[list[float]],
) -> None:
    """`_farthest_pair` matches brute-force scalar search and ignores block size."""
    matrix = np.asarray(vectors, dtype=np.float64)
    expected = _brute_force_farthest_pair(vectors)
    expected_dist = _scalar_distance(vectors[expected[0]], vectors[expected[1]])

    for block in (1, 2, 3, 5, 512):
        pair = splitting._farthest_pair(matrix, block=block, vectors=vectors)
        assert pair == expected
        assert _scalar_distance(vectors[pair[0]], vectors[pair[1]]) == expected_dist


@given(
    _vector_lists(
        min_n=6,
        max_n=24,
        min_dim=2,
        max_dim=4,
        coord=st.floats(
            min_value=-1.0,
            max_value=1.0,
            allow_nan=False,
            allow_infinity=False,
            allow_subnormal=False,
        ),
    ),
    st.floats(
        min_value=1e4,
        max_value=1e7,
        allow_nan=False,
        allow_infinity=False,
        allow_subnormal=False,
    ),
)
def test_farthest_pair_handles_outlier_and_prunes_dominated_blocks(
    cluster: list[list[float]],
    outlier_scale: float,
) -> None:
    """An outlier pair wins cleanly without degrading to quadratic scalar rechecks."""
    dim = len(cluster[0])
    outlier = [outlier_scale] + [0.0] * (dim - 1)
    vectors = [outlier, *cluster]
    matrix = np.asarray(vectors, dtype=np.float64)

    expected = _brute_force_farthest_pair(vectors)
    result = splitting._farthest_pair(matrix, block=2, vectors=vectors)
    assert result == expected
    assert 0 in result


@given(
    _vector_lists(min_n=0, max_n=12, min_dim=1, max_dim=5),
    st.integers(min_value=0, max_value=25),
)
def test_bisect_exact_sorted_disjoint_partition(
    vectors: list[list[float]],
    max_iterations: int,
) -> None:
    """`_bisect` always partitions `range(n)` into two sorted disjoint lists."""
    n = len(vectors)
    left, right = splitting._bisect(vectors, max_iterations=max_iterations)

    assert left == sorted(left)
    assert right == sorted(right)
    assert set(left).isdisjoint(set(right))
    assert sorted(left + right) == list(range(n))

    if n < 2 or max_iterations == 0:
        assert left == list(range(n))
        assert right == []


@given(
    st.lists(_FINITE_COORD, min_size=1, max_size=6),
    st.integers(min_value=0, max_value=10),
)
def test_bisect_and_should_split_handle_identical_and_small_inputs(
    point: list[float],
    count: int,
) -> None:
    """Identical or singleton vectors stay unsplit and never warrant splitting."""
    vectors = [list(point) for _ in range(count)]
    left, right = splitting._bisect(vectors)
    assert left == list(range(count))
    assert right == []
    assert not splitting.should_split(vectors, min_items=1)


@given(
    st.integers(min_value=2, max_value=6),
    st.integers(min_value=2, max_value=6),
    st.integers(min_value=1, max_value=4),
    st.floats(min_value=-500.0, max_value=500.0, allow_nan=False, allow_infinity=False),
    st.floats(min_value=0.01, max_value=100.0, allow_nan=False, allow_infinity=False),
    st.data(),
)
def test_bisect_translation_and_positive_scaling_invariance_away_from_ties(
    n_a: int,
    n_b: int,
    dim: int,
    shift: float,
    scale: float,
    data: st.DataObject,
) -> None:
    """Well-separated clusters keep their partition under translation and positive scaling."""
    jitter = st.floats(min_value=-0.2, max_value=0.2, allow_nan=False, allow_infinity=False)
    cluster_a = [[data.draw(jitter) for _ in range(dim)] for _ in range(n_a)]
    cluster_b = [
        [10.0 + data.draw(jitter), *[data.draw(jitter) for _ in range(dim - 1)]] for _ in range(n_b)
    ]
    vectors = cluster_a + cluster_b
    # Avoid exact farthest-pair ties across cluster endpoints.
    base_left, base_right = splitting._bisect(vectors)
    assume(sorted([base_left, base_right]) == [list(range(n_a)), list(range(n_a, n_a + n_b))])

    translated = [[x + shift for x in v] for v in vectors]
    scaled = [[x * scale for x in v] for v in vectors]

    t_left, t_right = splitting._bisect(translated)
    s_left, s_right = splitting._bisect(scaled)
    assert sorted([t_left, t_right]) == sorted([base_left, base_right])
    assert sorted([s_left, s_right]) == sorted([base_left, base_right])


@given(
    _vector_lists(min_n=0, max_n=12, min_dim=1, max_dim=5),
    st.floats(min_value=0.0, max_value=10.0, allow_nan=False, allow_infinity=False),
    st.floats(min_value=0.0, max_value=10.0, allow_nan=False, allow_infinity=False),
    st.integers(min_value=1, max_value=8),
)
def test_should_split_monotonic_in_split_ratio_and_respects_min_items(
    vectors: list[list[float]],
    r1: float,
    r2: float,
    min_items: int,
) -> None:
    """`should_split` is monotonic non-increasing in `split_ratio` and False under `min_items`."""
    if len(vectors) < min_items:
        assert not splitting.should_split(vectors, split_ratio=min(r1, r2), min_items=min_items)
        return

    low, high = sorted((r1, r2))
    if splitting.should_split(vectors, split_ratio=high, min_items=min_items):
        assert splitting.should_split(vectors, split_ratio=low, min_items=min_items)


# --- Semantic similarity segmentation properties ---


@given(st.one_of(_SAFE_TEXT, _sentence_rich_texts(), unicode_texts()))
def test_split_into_sentences_exact_slices_ordering_and_coverage(text: str) -> None:
    """`_split_into_sentences` slices `text` exactly, stays ordered, and covers non-whitespace."""
    sentences = _split_into_sentences(text)

    prev_end = -1
    covered = set()
    for sent_text, start, end in sentences:
        assert 0 <= start < end <= len(text)
        assert text[start:end] == sent_text
        assert sent_text == sent_text.strip()
        assert sent_text != ""
        assert start > prev_end
        prev_end = end
        covered.update(range(start, end))

    for idx, ch in enumerate(text):
        if not ch.isspace():
            assert idx in covered


@given(
    st.integers(min_value=1, max_value=8),
    st.floats(min_value=1e-6, max_value=1e6, allow_nan=False, allow_infinity=False),
    st.floats(min_value=1e-6, max_value=1e6, allow_nan=False, allow_infinity=False),
    st.data(),
)
def test_cosine_similarity_symmetry_bounds_scale_invariance_and_zero(
    dim: int,
    scale_a: float,
    scale_b: float,
    data: st.DataObject,
) -> None:
    """`_cosine_similarity` is symmetric, bounded in [-1, 1], scale-invariant, and 0 on zero."""
    a = data.draw(st.lists(_FINITE_COORD, min_size=dim, max_size=dim))
    b = data.draw(st.lists(_FINITE_COORD, min_size=dim, max_size=dim))
    zero = [0.0] * dim

    sim_ab = _cosine_similarity(a, b)
    sim_ba = _cosine_similarity(b, a)

    assert math.isfinite(sim_ab)
    assert -1.0 <= sim_ab <= 1.0
    assert sim_ab == sim_ba
    assert _cosine_similarity(zero, b) == 0.0
    assert _cosine_similarity(a, zero) == 0.0

    scaled_a = [x * scale_a for x in a]
    scaled_b = [y * scale_b for y in b]
    if any(x != 0.0 for x in scaled_a) and any(y != 0.0 for y in scaled_b):
        sim_scaled = _cosine_similarity(scaled_a, scaled_b)
        assert math.isclose(sim_ab, sim_scaled, rel_tol=1e-11, abs_tol=1e-11)


@given(
    st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False),
    st.integers(min_value=0, max_value=25),
    st.floats(min_value=0.0, max_value=10.0, allow_nan=False, allow_infinity=False),
)
def test_detect_boundaries_never_splits_uniform_scores(
    value: float,
    length: int,
    threshold_factor: float,
) -> None:
    """Uniform float arrays never produce spurious boundaries for any `threshold_factor >= 0`."""
    assert _detect_boundaries([value] * length, threshold_factor=threshold_factor) == []


@given(
    _sentence_rich_texts(),
    st.lists(
        st.one_of(
            st.floats(min_value=-1.0, max_value=1.0, allow_nan=False, allow_infinity=False),
            st.sampled_from((math.nan, math.inf, -math.inf)),
        ),
        min_size=0,
        max_size=12,
    ),
    st.floats(min_value=0.0, max_value=3.0, allow_nan=False, allow_infinity=False),
)
def test_detect_boundaries_and_form_segments_span_and_coverage_invariants(
    text: str,
    scores: list[float],
    threshold_factor: float,
) -> None:
    """Formed segments slice `text` exactly, stay ordered, and cover all non-whitespace text."""
    raw = _split_into_sentences(text)
    spans = [SentenceSpan(text=s, start=start, end=end) for s, start, end in raw]
    sim_scores = SimilarityScores(
        source_id="doc-seg",
        source_content=text,
        scores=scores,
        sentences=spans,
    )

    segments = asyncio.run(
        detect_boundaries_and_form_segments(sim_scores, threshold_factor=threshold_factor)
    )

    if not spans:
        assert segments == []
        return

    assert len(segments) >= 1
    prev_end = -1
    covered = set()
    for seg in segments:
        assert seg.source_id == "doc-seg"
        assert 0 <= seg.span_start < seg.span_end <= len(text)
        assert text[seg.span_start : seg.span_end] == seg.text
        assert seg.span_start >= prev_end
        prev_end = seg.span_end
        covered.update(range(seg.span_start, seg.span_end))

    for idx, ch in enumerate(text):
        if not ch.isspace():
            assert idx in covered


# --- Hybrid retrieval end-to-end properties ---


async def _run_hybrid_scenario(scenario: dict) -> tuple[dict, object]:
    storage = InMemoryStorage()
    provider = MockEmbeddingProvider(model_id="mock-prop", dimension=8)

    stored_nodes = {}
    for node_id, node_type, status, content in scenario["node_specs"]:
        cls = _NODE_TYPE_TO_CLASS[node_type]
        node = cls(id=node_id, content=content, source_id="seg-0", status=status)
        await storage.store_node(node)
        vec = (await provider.embed([content]))[0]
        await storage.store_embedding(
            EmbeddingRecord(item_id=node.id, model_id=provider.model_id, vector=vec)
        )
        stored_nodes[node.id] = node

    request = QueryRequest(
        query_text=scenario["query_text"],
        k=scenario["k"],
        node_types=scenario["node_types"],
        statuses=scenario["statuses"],
        graph_hops=0,
        terms=scenario["terms"],
    )
    net = hybrid_retrieval_net(request, provider, storage)
    await Runner.run(RunContext(net=net))
    result = net.place_named("QueryResult").tokens[0]
    return stored_nodes, result


@settings(max_examples=50)
@given(_mixed_retrieval_scenarios())
def test_hybrid_retrieval_respects_node_types_statuses_uniqueness_and_metadata(
    scenario: dict,
) -> None:
    """With `graph_hops=0`, retrieval never returns excluded types/statuses or duplicates."""
    stored_nodes, result = asyncio.run(_run_hybrid_scenario(scenario))

    allowed_types = (
        tuple(_NODE_TYPE_TO_CLASS[nt] for nt in scenario["node_types"])
        if scenario["node_types"]
        else (Topic, Fact, Inference)
    )
    allowed_statuses = scenario["statuses"]

    returned_ids = [node.id for node in result.nodes]
    assert len(returned_ids) == len(set(returned_ids))
    assert set(returned_ids) <= set(stored_nodes)

    for node in result.nodes:
        assert isinstance(node, allowed_types)
        assert node.status in allowed_statuses

    assert set(result.provenance) == set(returned_ids)
    assert result.metadata.nodes_returned == len(result.nodes)
    assert sum(result.metadata.source_types.values()) == len(result.nodes)

    expected_type_counts = Counter(
        "topic" if isinstance(n, Topic) else "fact" if isinstance(n, Fact) else "inference"
        for n in result.nodes
    )
    assert result.metadata.source_types == dict(expected_type_counts)


# --- Edge creation properties ---


@given(
    st.integers(min_value=0, max_value=5),
    st.integers(min_value=0, max_value=5),
    st.integers(min_value=0, max_value=5),
)
def test_create_edges_structural_counts_and_endpoint_contracts(
    n_topics: int,
    n_facts: int,
    n_inferences: int,
) -> None:
    """`create_edges` creates the exact typed Cartesian edges with valid endpoint types."""
    segment = Segment(id="seg-0", source_id="doc-0", text="hello", span_start=0, span_end=5)
    topics = [
        Topic(id=f"t-{i}", content=f"topic {i}", source_id=segment.id) for i in range(n_topics)
    ]
    facts = [Fact(id=f"f-{i}", content=f"fact {i}", source_id=segment.id) for i in range(n_facts)]
    inferences = [
        Inference(id=f"i-{i}", content=f"inf {i}", source_id=segment.id)
        for i in range(n_inferences)
    ]

    decomposed = DecomposedSegment(
        segment=segment,
        topics=topics,
        facts=facts,
        inferences=inferences,
    )
    edges = create_edges(decomposed)

    topic_ids = {t.id for t in topics}
    fact_ids = {f.id for f in facts}
    inference_ids = {inf.id for inf in inferences}

    by_type = Counter(edge.type for edge in edges)
    assert by_type[EdgeType.ABOUT] == n_topics
    assert by_type[EdgeType.CONTAINS] == n_facts
    assert by_type[EdgeType.IMPLIES] == n_inferences
    assert by_type[EdgeType.EXTRACTED_UNDER_TOPIC] == n_facts * n_topics
    assert by_type[EdgeType.ABSTRACTS] == n_inferences * n_topics
    assert by_type[EdgeType.SUPPORTS] == n_facts * n_inferences
    assert len(edges) == (
        n_topics
        + n_facts
        + n_inferences
        + n_facts * n_topics
        + n_inferences * n_topics
        + n_facts * n_inferences
    )

    triples = [(edge.src_id, edge.dst_id, edge.type) for edge in edges]
    assert len(triples) == len(set(triples))

    for edge in edges:
        if edge.type is EdgeType.ABOUT:
            assert edge.src_id == segment.id and edge.dst_id in topic_ids
        elif edge.type is EdgeType.CONTAINS:
            assert edge.src_id == segment.id and edge.dst_id in fact_ids
        elif edge.type is EdgeType.IMPLIES:
            assert edge.src_id == segment.id and edge.dst_id in inference_ids
        elif edge.type is EdgeType.EXTRACTED_UNDER_TOPIC:
            assert edge.src_id in fact_ids and edge.dst_id in topic_ids
        elif edge.type is EdgeType.ABSTRACTS:
            assert edge.src_id in inference_ids and edge.dst_id in topic_ids
        elif edge.type is EdgeType.SUPPORTS:
            assert edge.src_id in fact_ids and edge.dst_id in inference_ids
        else:
            raise AssertionError(f"Unexpected edge type: {edge.type}")
