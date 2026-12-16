"""Property tests for retrieval, lineage folding, BM25, RRF fusion, and pair scoring."""

import asyncio
import math

import numpy as np
from hypothesis import assume, given
from hypothesis import strategies as st

from epimemer.core.types import Fact, NodeEdge, NodeStatus
from epimemer.pipelines.query.fusion import fuse, rrf_scores
from epimemer.pipelines.query.lineage import LINEAGE_FOLD_EDGE_TYPES, fold_lineage
from epimemer.pipelines.reflection.pair_scoring import similar_pairs, stack_uniform_width
from epimemer.storage.bm25 import _fold, analyze, bm25_scores, containment_first, contains_term
from epimemer.storage.memory import InMemoryStorage
from tests.strategies import small_directed_graphs, unicode_texts

# --- Helpers and local strategies ---

_SAFE_TEXT = st.text(
    alphabet=st.characters(blacklist_characters="\x00", blacklist_categories=("Cs",)),
    max_size=80,
)

_ASCII_WORD = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
    min_size=1,
    max_size=10,
)


@st.composite
def _lineage_scenarios(
    draw: st.DrawFn,
) -> tuple[list[Fact], list[NodeEdge], list[str]]:
    """Build a small directed lineage graph with random statuses and unfoldable subset."""
    node_ids, raw_edges = draw(
        small_directed_graphs(min_nodes=0, max_nodes=7, allow_self_loops=True)
    )
    order = draw(st.permutations(node_ids))
    nodes = [
        Fact(
            id=node_id,
            content=f"claim {node_id}",
            source_id="seg-0",
            status=draw(st.sampled_from(list(NodeStatus))),
        )
        for node_id in order
    ]
    edges = [
        NodeEdge(
            id=f"edge-{idx}",
            src_id=src,
            dst_id=dst,
            type=draw(st.sampled_from(LINEAGE_FOLD_EDGE_TYPES)),
        )
        for idx, (src, dst) in enumerate(raw_edges)
    ]
    unfoldable = (
        draw(
            st.one_of(
                st.just([]),
                st.lists(st.sampled_from(node_ids), max_size=len(node_ids), unique=True),
            )
        )
        if node_ids
        else []
    )
    return nodes, edges, unfoldable


async def _run_fold_lineage(
    nodes: list[Fact],
    edges: list[NodeEdge],
    unfoldable: list[str],
) -> tuple[list[Fact], dict[str, list[Fact]]]:
    storage = InMemoryStorage()
    for node in nodes:
        await storage.store_node(node)
    for edge in edges:
        await storage.store_edge(edge)
    kept, lineage = await fold_lineage(nodes, storage, unfoldable=unfoldable)
    return kept, lineage


@st.composite
def _bm25_corpora(draw: st.DrawFn) -> tuple[dict[str, str], list[str]]:
    """Small corpora with shared vocabulary so terms hit both matching and missing docs."""
    vocab = draw(
        st.lists(
            st.one_of(
                _ASCII_WORD,
                st.sampled_from(("JIRA-4417", "café", "naïve", "Москва", "alpha-beta", "v2.1")),
            ),
            min_size=1,
            max_size=10,
            unique=True,
        )
    )
    n_docs = draw(st.integers(min_value=1, max_value=8))
    documents: dict[str, str] = {}
    for i in range(n_docs):
        words = draw(st.lists(st.sampled_from(vocab), min_size=0, max_size=8))
        extra = draw(st.one_of(st.just(""), unicode_texts(min_tokens=0, max_tokens=3)))
        parts = [*words, extra] if extra else words
        documents[f"doc-{i}"] = " ".join(parts)
    terms = draw(
        st.lists(
            st.one_of(
                st.sampled_from(vocab),
                unicode_texts(min_tokens=0, max_tokens=3),
            ),
            min_size=0,
            max_size=5,
        )
    )
    return documents, terms


@st.composite
def _rankings_lists(draw: st.DrawFn) -> list[list[str]]:
    """Lists of ranked item-id lists (each ranking has unique IDs)."""
    universe = [f"item-{i}" for i in range(draw(st.integers(min_value=0, max_value=10)))]
    if not universe:
        return draw(st.lists(st.just([]), min_size=0, max_size=4))
    ranking = st.lists(
        st.sampled_from(universe),
        min_size=0,
        max_size=len(universe),
        unique=True,
    )
    return draw(st.lists(ranking, min_size=0, max_size=5))


@st.composite
def _vector_matrices(draw: st.DrawFn, *, include_zero_row: bool = False) -> np.ndarray:
    """Float64 matrices with optional zero rows, moderate magnitudes for numerical stability."""
    n_rows = draw(st.integers(min_value=0, max_value=12))
    dim = draw(st.integers(min_value=1, max_value=8))
    finite = st.floats(
        min_value=-10.0,
        max_value=10.0,
        allow_nan=False,
        allow_infinity=False,
        allow_subnormal=False,
    )
    rows: list[list[float]] = []
    for _ in range(n_rows):
        if draw(st.booleans()) and include_zero_row:
            rows.append([0.0] * dim)
        else:
            rows.append(draw(st.lists(finite, min_size=dim, max_size=dim)))
    if include_zero_row and n_rows > 0:
        zero_pos = draw(st.integers(min_value=0, max_value=n_rows - 1))
        rows[zero_pos] = [0.0] * dim
    if not rows:
        return np.zeros((0, dim), dtype=np.float64)
    return np.array(rows, dtype=np.float64)


# --- Lineage folding properties ---


@given(_lineage_scenarios())
def test_fold_lineage_host_closure(
    scenario: tuple[list[Fact], list[NodeEdge], list[str]],
) -> None:
    """Every host key in `lineage` must survive in `kept`."""
    nodes, edges, unfoldable = scenario
    kept, lineage = asyncio.run(_run_fold_lineage(nodes, edges, unfoldable))
    kept_ids = {node.id for node in kept}
    assert set(lineage.keys()) <= kept_ids


@given(_lineage_scenarios())
def test_fold_lineage_node_conservation_and_no_duplicates(
    scenario: tuple[list[Fact], list[NodeEdge], list[str]],
) -> None:
    """Every input node appears exactly once across `kept` and all `lineage` lists."""
    nodes, edges, unfoldable = scenario
    kept, lineage = asyncio.run(_run_fold_lineage(nodes, edges, unfoldable))

    all_output_ids = [node.id for node in kept] + [
        node.id for folded in lineage.values() for node in folded
    ]
    input_ids = {node.id for node in nodes}
    assert len(all_output_ids) == len(nodes)
    assert set(all_output_ids) == input_ids


@given(_lineage_scenarios())
def test_fold_lineage_preserves_active_and_unfoldable_nodes(
    scenario: tuple[list[Fact], list[NodeEdge], list[str]],
) -> None:
    """Active nodes and explicitly `unfoldable` nodes always remain in `kept`."""
    nodes, edges, unfoldable = scenario
    kept, _ = asyncio.run(_run_fold_lineage(nodes, edges, unfoldable))
    kept_ids = {node.id for node in kept}
    protected = set(unfoldable)

    for node in nodes:
        if node.status is NodeStatus.ACTIVE or node.id in protected:
            assert node.id in kept_ids


@given(_lineage_scenarios())
def test_fold_lineage_preserves_relative_rank_order(
    scenario: tuple[list[Fact], list[NodeEdge], list[str]],
) -> None:
    """Both `kept` and each `lineage[host]` list preserve input rank order."""
    nodes, edges, unfoldable = scenario
    kept, lineage = asyncio.run(_run_fold_lineage(nodes, edges, unfoldable))
    rank = {node.id: idx for idx, node in enumerate(nodes)}

    kept_ranks = [rank[node.id] for node in kept]
    assert kept_ranks == sorted(kept_ranks)

    for folded in lineage.values():
        assert len(folded) > 0
        folded_ranks = [rank[node.id] for node in folded]
        assert folded_ranks == sorted(folded_ranks)


# --- BM25 analyzer and scoring properties ---


@given(st.one_of(_SAFE_TEXT, unicode_texts()))
def test_bm25_analyze_no_empty_tokens_and_fold_idempotent(text: str) -> None:
    """`analyze` never emits empty tokens, and `_fold` is idempotent."""
    tokens = analyze(text)
    assert all(token != "" for token in tokens)
    assert _fold(_fold(text)) == _fold(text)


@given(
    st.lists(
        st.one_of(
            _ASCII_WORD,
            st.sampled_from(("café", "naïve", "résumé", "über", "Москва", "東京", "JIRA-4417")),
        ),
        min_size=0,
        max_size=12,
    )
)
def test_bm25_analyze_idempotent_on_joined_tokens(parts: list[str]) -> None:
    """Re-analyzing the space-joined output of `analyze` yields the same tokens."""
    text = " ".join(parts)
    tokens = analyze(text)
    assert analyze(" ".join(tokens)) == tokens


@given(st.one_of(_SAFE_TEXT, unicode_texts()), st.one_of(_SAFE_TEXT, unicode_texts()))
def test_bm25_contains_term_agrees_with_fold(text: str, term: str) -> None:
    """`contains_term` is consistent with `_fold` across case and diacritic variations."""
    assert contains_term(text, term) == (_fold(term) in _fold(text))
    assert contains_term(text, text)
    assert contains_term(text, _fold(text))


@given(_bm25_corpora())
def test_bm25_scores_finite_non_negative_and_subset_of_corpus(
    corpus_and_terms: tuple[dict[str, str], list[str]],
) -> None:
    """All BM25 scores are finite, >= 0.0, and keyed only by existing corpus IDs."""
    documents, terms = corpus_and_terms
    scores = bm25_scores(documents, terms)
    assert set(scores) <= set(documents)
    for score in scores.values():
        assert math.isfinite(score)
        assert score >= 0.0


@given(
    _bm25_corpora(),
    st.lists(_ASCII_WORD, min_size=2, max_size=4, unique=True),
)
def test_bm25_single_term_is_conjunctive(
    corpus_and_terms: tuple[dict[str, str], list[str]],
    term_parts: list[str],
) -> None:
    """A multi-token term matches a document iff every analyzed token is present."""
    documents, _ = corpus_and_terms
    multi_term = "-".join(term_parts)
    required = set(analyze(multi_term))
    assume(len(required) >= 2)

    scores = bm25_scores(documents, [multi_term])
    expected = {
        doc_id for doc_id, text in documents.items() if required.issubset(set(analyze(text)))
    }
    assert set(scores) == expected


@given(_bm25_corpora())
def test_bm25_multiple_terms_are_disjunctive_and_absent_term_preserves_hits(
    corpus_and_terms: tuple[dict[str, str], list[str]],
) -> None:
    """Multiple terms are ORed, and adding a guaranteed-absent term drops no hits."""
    documents, terms = corpus_and_terms
    combined = bm25_scores(documents, terms)

    per_term_union: set[str] = set()
    for term in terms:
        per_term_union |= set(bm25_scores(documents, [term]))
    assert set(combined) == per_term_union

    absent_token = "zzzxqabsenttoken999999"
    assume(all(absent_token not in _fold(text) for text in documents.values()))
    with_absent = bm25_scores(documents, [*terms, absent_token])
    assert set(combined) <= set(with_absent)
    assert set(with_absent) == set(combined)


@given(_bm25_corpora(), st.data())
def test_bm25_containment_first_partition_ordering_and_uniqueness(
    corpus_and_terms: tuple[dict[str, str], list[str]],
    data: st.DataObject,
) -> None:
    """`containment_first` puts literal hits first, filters zero hits, and breaks ties."""
    documents, terms = corpus_and_terms
    score_values = st.floats(
        min_value=0.0,
        max_value=50.0,
        allow_nan=False,
        allow_infinity=False,
        allow_subnormal=False,
    )
    candidates = [(doc_id, data.draw(score_values)) for doc_id in documents]
    result = containment_first(candidates, documents, terms)

    result_ids = [doc_id for doc_id, _ in result]
    assert len(result_ids) == len(set(result_ids))

    def is_literal(doc_id: str) -> bool:
        return any(contains_term(documents.get(doc_id, ""), term) for term in terms)

    flags = [is_literal(doc_id) for doc_id, _ in result]
    # Once a token-only (False) hit appears, no literal (True) hit may follow it.
    if False in flags:
        first_token_only = flags.index(False)
        assert not any(flags[first_token_only:])

    containing = [hit for hit in result if is_literal(hit[0])]
    token_only = [hit for hit in result if not is_literal(hit[0])]

    assert all(score > 0.0 for _, score in token_only)
    assert containing == sorted(containing, key=lambda hit: (-hit[1], hit[0]))
    assert token_only == sorted(token_only, key=lambda hit: (-hit[1], hit[0]))


# --- Reciprocal Rank Fusion properties ---


@given(_rankings_lists(), st.integers(min_value=1, max_value=200), st.data())
def test_rrf_scores_invariant_under_ranking_permutation(
    rankings: list[list[str]],
    k: int,
    data: st.DataObject,
) -> None:
    """Permuting the list of rankings leaves `rrf_scores` unchanged within float tolerance."""
    permuted = data.draw(st.permutations(rankings))
    original = rrf_scores(rankings, k=k)
    reordered = rrf_scores(permuted, k=k)

    assert set(original) == set(reordered)
    for item_id, score in original.items():
        assert math.isclose(score, reordered[item_id], rel_tol=1e-12, abs_tol=1e-15)


@given(
    _rankings_lists(),
    st.integers(min_value=0, max_value=15),
    st.lists(
        st.one_of(st.sampled_from([f"item-{i}" for i in range(12)]), st.just("ghost-id")),
        max_size=6,
    ),
    st.integers(min_value=1, max_value=200),
)
def test_fuse_bounds_protection_and_deterministic_ordering(
    rankings: list[list[str]],
    limit: int,
    protected: list[str],
    k: int,
) -> None:
    """`fuse` respects limit + protected bound, never invents IDs, and sorts by `(-score, id)`."""
    scores = rrf_scores(rankings, k=k)
    result = fuse(rankings, limit=limit, protected=protected, k=k)

    assert len(result) == len(set(result))
    assert len(result) <= limit + len(set(protected))
    assert set(result) <= set(scores)

    for item_id in protected:
        if item_id in scores:
            assert item_id in result

    assert result == sorted(result, key=lambda item_id: (-scores[item_id], item_id))


@given(
    st.lists(
        st.lists(st.sampled_from([f"item-{i}" for i in range(8)]), max_size=8, unique=True),
        min_size=2,
        max_size=2,
    ),
    st.integers(min_value=0, max_value=10),
    st.lists(st.sampled_from([f"item-{i}" for i in range(10)]), max_size=4),
    st.integers(min_value=1, max_value=200),
)
def test_fuse_invariant_under_two_ranking_swap(
    rankings: list[list[str]],
    limit: int,
    protected: list[str],
    k: int,
) -> None:
    """Swapping two rankings produces the exact same fused output."""
    a, b = rankings
    assert fuse([a, b], limit=limit, protected=protected, k=k) == fuse(
        [b, a], limit=limit, protected=protected, k=k
    )


# --- Pair scoring properties ---


@given(
    _vector_matrices(include_zero_row=False),
    st.floats(min_value=-1.0, max_value=1.0, allow_nan=False, allow_infinity=False),
)
def test_similar_pairs_block_invariance_and_upper_triangle(
    vectors: np.ndarray,
    threshold: float,
) -> None:
    """`similar_pairs` is invariant across block sizes and returns strict upper-triangle hits."""
    n = len(vectors)
    res_1 = similar_pairs(vectors, threshold, block=1)
    res_2 = similar_pairs(vectors, threshold, block=2)
    res_512 = similar_pairs(vectors, threshold, block=512)

    for result in (res_1, res_2, res_512):
        prev_pair: tuple[int, int] | None = None
        for i, j, score in result:
            assert 0 <= i < j < n
            assert math.isfinite(score)
            assert score >= threshold
            if prev_pair is not None:
                assert prev_pair < (i, j)
            prev_pair = (i, j)

    # Guard against exact threshold equality where BLAS gemv/gemm may differ by 1 ULP.
    if n >= 2:
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        unit = vectors / np.where(norms == 0.0, 1.0, norms)
        full = unit @ unit.T
        upper_scores = full[np.triu_indices(n, k=1)]
        assume(not np.any(np.abs(upper_scores - threshold) < 1e-11))

    assert [(i, j) for i, j, _ in res_1] == [(i, j) for i, j, _ in res_2]
    assert [(i, j) for i, j, _ in res_1] == [(i, j) for i, j, _ in res_512]
    for (_, _, s1), (_, _, s2), (_, _, s512) in zip(res_1, res_2, res_512, strict=True):
        assert math.isclose(s1, s2, rel_tol=1e-12, abs_tol=1e-12)
        assert math.isclose(s1, s512, rel_tol=1e-12, abs_tol=1e-12)


@given(
    _vector_matrices(include_zero_row=True),
    st.floats(min_value=-1.0, max_value=1.0, allow_nan=False, allow_infinity=False),
)
def test_similar_pairs_zero_vectors_never_nan_or_poison_block(
    vectors: np.ndarray,
    threshold: float,
) -> None:
    """Zero vectors never produce NaN or alter scoring of non-zero pairs in the same block."""
    results = similar_pairs(vectors, threshold, block=4)
    for _, _, score in results:
        assert not math.isnan(score)
        assert math.isfinite(score)
        assert score >= threshold

    zero_indices = {idx for idx in range(len(vectors)) if np.all(vectors[idx] == 0.0)}
    nonzero_indices = [idx for idx in range(len(vectors)) if idx not in zero_indices]

    if threshold > 0.0:
        for i, j, _ in results:
            assert i not in zero_indices
            assert j not in zero_indices

    # Non-zero pairs should match scoring the non-zero subset alone.
    sub_vectors = vectors[nonzero_indices]
    sub_results = similar_pairs(sub_vectors, threshold, block=4)
    remapped = [(nonzero_indices[i], nonzero_indices[j], score) for i, j, score in sub_results]
    filtered = [
        (i, j, score) for i, j, score in results if i not in zero_indices and j not in zero_indices
    ]

    assert [(i, j) for i, j, _ in filtered] == [(i, j) for i, j, _ in remapped]
    for (_, _, s_full), (_, _, s_sub) in zip(filtered, remapped, strict=True):
        assert math.isclose(s_full, s_sub, rel_tol=1e-12, abs_tol=1e-12)


@given(
    st.lists(st.sampled_from([f"k{i}" for i in range(8)]), max_size=10, unique=True),
    st.dictionaries(
        st.sampled_from([f"k{i}" for i in range(10)]),
        st.lists(
            st.floats(min_value=-10.0, max_value=10.0, allow_nan=False, allow_infinity=False),
            min_size=1,
            max_size=5,
        ),
        max_size=10,
    ),
)
def test_stack_uniform_width_invariants(
    keys: list[str],
    vector_by_key: dict[str, list[float]],
) -> None:
    """`stack_uniform_width` matches first present key's width and returns empty if < 2 match."""
    kept, matrix = stack_uniform_width(keys, vector_by_key)
    present = [k for k in keys if k in vector_by_key]

    if len(present) < 2:
        assert kept == []
        assert matrix.shape == (0, 0)
        return

    expected_width = len(vector_by_key[present[0]])
    expected_kept = [k for k in present if len(vector_by_key[k]) == expected_width]

    if len(expected_kept) < 2:
        assert kept == []
        assert matrix.shape == (0, 0)
    else:
        assert kept == expected_kept
        assert matrix.shape == (len(expected_kept), expected_width)
        assert matrix.dtype == np.float64
        for row_idx, key in enumerate(kept):
            assert np.allclose(matrix[row_idx], vector_by_key[key])
