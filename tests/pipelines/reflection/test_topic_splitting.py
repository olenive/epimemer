"""Check split decisions against the original scalar k-means calculation."""

import math
from itertools import combinations

import numpy as np
import pytest

from epimemer.pipelines.reflection import topic_splitting as splitting


def _distance(a, b):
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b, strict=True)))


def _scalar_bisect(vectors):
    indices = range(len(vectors))
    i, j = max(combinations(indices, 2), key=lambda ij: _distance(vectors[ij[0]], vectors[ij[1]]))
    a, b = vectors[i], vectors[j]
    for _ in range(20):
        left, right = [], []
        for i, vector in enumerate(vectors):
            cluster = left if _distance(vector, a) <= _distance(vector, b) else right
            cluster.append(i)
        if not left or not right:
            return list(indices), []
        a = splitting._centroid([vectors[i] for i in left])
        b = splitting._centroid([vectors[i] for i in right])
    return left, right


@pytest.mark.parametrize("seed", range(5))
def test_clusters_and_split_ratio_match_the_scalar_loop(seed):
    vectors = np.random.default_rng(seed).normal(size=(37, 16)).tolist()
    left, right = _scalar_bisect(vectors)
    assert splitting._bisect(vectors) == (left, right)

    def summary(indices):
        centre = splitting._centroid([vectors[i] for i in indices])
        return centre, sum(_distance(vectors[i], centre) for i in indices) / len(indices)

    a, spread_a = summary(left)
    b, spread_b = summary(right)
    ratio = _distance(a, b) / ((spread_a + spread_b) / 2)
    assert splitting.should_split(vectors, split_ratio=ratio)
    assert not splitting.should_split(vectors, split_ratio=math.nextafter(ratio, math.inf))


def test_seed_and_assignment_ties_are_decided_after_the_square_root():
    # 1 + 2**-52 rounds back to 1 after sqrt. The first pair still wins,
    # and a point equally far from the two seeds still goes to the first.
    delta = 2.0**-26
    vectors = [[0.0, 0.0], [1.0, 0.0], [1.0, delta], [0.5, delta]]
    assert splitting._bisect(vectors, max_iterations=1) == ([0, 3], [1, 2])
    vectors = [[1.0, delta], [-1.0, 0.0], [0.0, 0.0]]
    assert splitting._bisect(vectors, max_iterations=1) == ([0, 2], [1])
    # A close but genuinely greater distance must still lose the assignment.
    vectors[0][1] *= 2
    assert splitting._bisect(vectors, max_iterations=1) == ([0], [1, 2])


def test_assignment_tie_survives_accumulation_roundoff():
    # Each small square is a quarter ulp at 1. Adding them after 1 can
    # lose all six, making the second seed appear nearer the origin.
    small = [2.0**-27] * 6
    vectors = [small + [1.0], [-1.0] + small, [0.0] * 7]
    assert splitting._bisect(vectors, max_iterations=1) == ([0, 2], [1])


@pytest.mark.parametrize("block", [1, 2, 3, 5, 512])
def test_farthest_pair_keeps_input_order_across_blocks(block):
    # Two equal diameters, a duplicate, and an offset large enough to
    # obliterate the differences when subtracting squared norms.
    points = np.array([[1, 0], [1, 0], [0, -1], [0, 1], [-1, 0]]) + 1e10
    assert splitting._farthest_pair(points, block=block) == (0, 4)
    points[2, 1] -= 0.125
    assert splitting._farthest_pair(points, block=block) == (2, 3)


def test_identical_vectors_and_repeated_seeds():
    vectors = [[1.0, 1.0]] * 4
    assert not splitting.should_split(vectors)
    vectors += [[-1.0, 1.0]] * 4
    assert splitting._bisect(vectors) == ([0, 1, 2, 3], [4, 5, 6, 7])
    assert splitting.should_split(vectors)


def test_large_topic_batches_seed_search_and_assignment(monkeypatch):
    """Keep scalar distances for resolving ties, far below even one per point."""
    vectors = np.random.default_rng(42).normal(size=(1276, 384))
    vectors[::2, 0] += 100
    calls = 0

    def counted(a, b):
        nonlocal calls
        calls += 1
        assert calls < len(vectors), "scalar distance loop in k-means"
        return _distance(a, b)

    monkeypatch.setattr(splitting, "_euclidean_distance", counted)
    left, right = splitting._bisect(vectors.tolist())
    assert sorted([left, right]) == [list(range(0, 1276, 2)), list(range(1, 1276, 2))]


def test_bisect_zero_iterations_returns_single_cluster():
    vectors = [[0.0, 0.0], [10.0, 0.0], [0.0, 10.0]]
    assert splitting._bisect(vectors, max_iterations=0) == ([0, 1, 2], [])


def test_farthest_pair_outlier_skips_dominated_blocks(monkeypatch):
    """An outlier must not trigger an O(n^2) scalar fallback over clustered blocks."""
    rng = np.random.default_rng(7)
    cluster = rng.normal(scale=0.01, size=(1200, 16))
    outlier = np.zeros((1, 16))
    outlier[0, 0] = 1e6
    matrix = np.vstack([outlier, cluster])
    vectors = matrix.tolist()

    calls = 0

    def counted(a, b):
        nonlocal calls
        calls += 1
        return _distance(a, b)

    monkeypatch.setattr(splitting, "_euclidean_distance", counted)
    pair = splitting._farthest_pair(matrix, block=64, vectors=vectors)
    assert pair[0] == 0
    assert calls <= len(vectors), f"outlier caused {calls} scalar distance calls"


def test_non_finite_and_huge_vectors_are_handled_safely():
    non_finite = [[0.0, 0.0], [math.nan, 1.0], [1.0, 0.0], [math.inf, 0.0]]
    assert splitting._farthest_pair(np.asarray(non_finite)) == (0, 1)
    assert splitting._bisect(non_finite) == ([0, 1, 2, 3], [])
    assert not splitting.should_split(non_finite)

    huge = [[1e200, 0.0], [1e200, 1e198], [-1e200, 0.0], [-1e200, 1e198]]
    left, right = splitting._bisect(huge)
    assert sorted([left, right]) == [[0, 1], [2, 3]]
    assert splitting.should_split(huge)


def test_subnormal_vectors_can_be_scaled_without_overflow():
    tiny = math.ulp(0.0)
    vectors = [[tiny], [tiny], [-tiny], [-tiny]]
    assert splitting._farthest_pair(np.asarray(vectors)) == (0, 2)
    assert splitting._bisect(vectors) == ([0, 1], [2, 3])
    assert splitting.should_split(vectors)
