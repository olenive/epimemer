"""Topic splitting for the reflection layer.

Identifies topics whose associated material spans multiple distinct
sub-themes (high internal variance) and splits them into subtopics.
The original topic becomes the parent.

Split decision:
    1. Gather material (facts, inferences) linked to the topic
    2. Reuse stored vectors and embed items missing a vector
    3. Bisect: partition into two clusters (k-means with k=2)
    4. Compare inter-cluster distance to intra-cluster spread
    5. If ratio > threshold, the split is meaningful → propose it

Proposals only. The clusters say *that* a topic covers two things; naming the
subtopics is a judgement call, so the calling agent supplies the descriptions
and applies the split through `apply_reflection`.
"""

import math
from collections.abc import Sequence

import numpy as np

# Bound the temporary matrix of squared distances for seed selection.
SEED_BLOCK = 512

# Thresholds outside which squaring or subtracting coordinates risks float64
# overflow or underflow to zero. Power-of-two scaling keeps mantissas exact.
_SCALE_UPPER = 1e100
_SCALE_LOWER = 1e-100

# --- Vector math helpers ---


def _centroid(vectors: list[list[float]]) -> list[float]:
    """Compute the centroid of a list of vectors."""
    if not vectors:
        return []
    return np.asarray(vectors, dtype=np.float64).mean(axis=0).tolist()


def _euclidean_distance(a: Sequence[float], b: Sequence[float]) -> float:
    try:
        return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b, strict=True)))
    except OverflowError:
        return math.dist(a, b)


def _mean_distance_to_centroid(vectors: list[list[float]], centroid: list[float]) -> float:
    """Average Euclidean distance from each vector to the centroid."""
    if not vectors:
        return 0.0
    return sum(_euclidean_distance(v, centroid) for v in vectors) / len(vectors)


def _roundoff(width: int) -> float:
    """Conservative slack for dot products and the arithmetic combining them.

    A sum of d products can accumulate roughly d rounding errors. Slack
    selects comparisons to repeat using the original scalar calculation.
    """
    return 16 * (width + 1) * np.finfo(float).eps


def _power_of_two_scale(matrix: np.ndarray) -> tuple[np.ndarray, bool]:
    """Scale `matrix` by a power of two when magnitudes risk overflow or underflow.

    Returns `(scaled_matrix, was_scaled)`. Power-of-two scaling shifts only
    floating-point exponents so relative distances and tie order stay exact.
    """
    max_abs = float(np.max(np.abs(matrix)))
    if max_abs == 0.0 or (_SCALE_LOWER <= max_abs <= _SCALE_UPPER):
        return matrix, False
    _, exp = math.frexp(max_abs)
    # For subnormal vectors the multiplier itself would overflow.
    return np.ldexp(matrix, -exp), True


def _farthest_pair(
    matrix: np.ndarray,
    *,
    block: int = SEED_BLOCK,
    vectors: Sequence[Sequence[float]] | None = None,
) -> tuple[int, int]:
    """Find the first farthest pair using at most block × count scores."""
    if matrix.ndim != 2 or len(matrix) < 2 or matrix.shape[1] == 0:
        return 0, 1
    if not np.all(np.isfinite(matrix)):
        return 0, 1

    # Repeated embeddings would turn the scalar tie check back into a
    # quadratic loop. Only the first occurrence of each can win.
    _, indices = np.unique(matrix, axis=0, return_index=True)
    if len(indices) < 2:
        return 0, 1
    indices.sort()

    ref_matrix, was_scaled = _power_of_two_scale(matrix)
    raw_vectors = None if was_scaled else vectors

    # Translate away any large common offset before subtracting dot products.
    unique_points = ref_matrix[indices]
    points = unique_points - unique_points[0]
    squared = np.einsum("ij,ij->i", points, points)
    max_sq = float(squared.max())
    if not math.isfinite(max_sq):
        return 0, 1
    slack = _roundoff(matrix.shape[1]) * max(max_sq, float(np.finfo(float).tiny))

    best = -1.0
    best_sq = -1.0
    seeds = (0, 1)
    for start in range(0, len(points) - 1, block):
        rows = points[start : start + block]
        # ||x - y||² = -2 x·y + ||y||² + ||x||²
        distances_sq = rows @ points[start:].T
        distances_sq *= -2
        distances_sq += squared[start:]
        distances_sq += squared[start : start + block, None]

        block_max = float(distances_sq.max())
        if best_sq >= 0.0 and block_max + slack < best_sq:
            continue

        cutoff = max(best_sq, block_max) - slack
        # A rounded dot product can break a tie, and even distinct squared
        # distances can have the same square root. Recheck contenders in
        # row-major order so a tie always keeps the first pair.
        for row, col in np.argwhere(distances_sq >= cutoff):
            if row >= col:
                continue
            i, j = int(indices[start + row]), int(indices[start + col])
            vec_i = raw_vectors[i] if raw_vectors is not None else ref_matrix[i].tolist()
            vec_j = raw_vectors[j] if raw_vectors is not None else ref_matrix[j].tolist()
            distance = _euclidean_distance(vec_i, vec_j)
            if distance > best:
                best = distance
                best_sq = distance * distance
                seeds = i, j
    return seeds


def _bisect_detail(
    vectors: list[list[float]],
    max_iterations: int = 20,
) -> tuple[
    list[int],
    list[int],
    np.ndarray | None,
    np.ndarray | None,
    np.ndarray | None,
    np.ndarray | None,
]:
    """Partition vectors into two clusters and return converged centroids and distances."""
    n = len(vectors)
    if n < 2 or max_iterations <= 0:
        return list(range(n)), [], None, None, None, None

    matrix = np.asarray(vectors, dtype=np.float64)
    if matrix.ndim != 2 or matrix.shape[1] == 0 or not np.all(np.isfinite(matrix)):
        return list(range(n)), [], None, None, None, None

    work_matrix, was_scaled = _power_of_two_scale(matrix)
    work_vectors = None if was_scaled else vectors

    seed_a, seed_b = _farthest_pair(work_matrix, vectors=work_vectors)
    centroid_a = work_matrix[seed_a]
    centroid_b = work_matrix[seed_b]
    slack = _roundoff(work_matrix.shape[1])

    converged = False
    in_a = np.ones(n, dtype=bool)
    distances_a = np.empty(0, dtype=np.float64)
    distances_b = np.empty(0, dtype=np.float64)

    for _ in range(max_iterations):
        distances_a = np.linalg.norm(work_matrix - centroid_a, axis=1)
        distances_b = np.linalg.norm(work_matrix - centroid_b, axis=1)
        in_a = distances_a <= distances_b
        close = np.flatnonzero(np.isclose(distances_a, distances_b, rtol=slack, atol=0.0))
        if len(close):
            ca_list = centroid_a.tolist()
            cb_list = centroid_b.tolist()
            for i in close:
                vec = work_vectors[i] if work_vectors is not None else work_matrix[i].tolist()
                in_a[i] = _euclidean_distance(vec, ca_list) <= _euclidean_distance(vec, cb_list)

        count_a = int(np.count_nonzero(in_a))
        if count_a == 0 or count_a == n:
            return list(range(n)), [], None, None, None, None

        new_centroid_a = work_matrix[in_a].mean(axis=0)
        new_centroid_b = work_matrix[~in_a].mean(axis=0)

        if np.array_equal(new_centroid_a, centroid_a) and np.array_equal(
            new_centroid_b, centroid_b
        ):
            converged = True
            break
        centroid_a = new_centroid_a
        centroid_b = new_centroid_b

    cluster_a = np.flatnonzero(in_a).tolist()
    cluster_b = np.flatnonzero(~in_a).tolist()
    if converged:
        dist_a = distances_a[in_a]
        dist_b = distances_b[~in_a]
    else:
        dist_a = np.linalg.norm(work_matrix[in_a] - centroid_a, axis=1)
        dist_b = np.linalg.norm(work_matrix[~in_a] - centroid_b, axis=1)

    return cluster_a, cluster_b, centroid_a, centroid_b, dist_a, dist_b


def _bisect(vectors: list[list[float]], max_iterations: int = 20) -> tuple[list[int], list[int]]:
    """Partition vectors into two clusters using k-means with k=2.

    Returns two lists of indices. Uses the two most distant vectors
    as initial centroids for stability.
    """
    cluster_a, cluster_b, _, _, _, _ = _bisect_detail(vectors, max_iterations=max_iterations)
    return cluster_a, cluster_b


def should_split(
    vectors: list[list[float]],
    *,
    split_ratio: float = 1.5,
    min_items: int = 4,
) -> bool:
    """Determine if a set of material vectors warrants splitting.

    Bisects into two clusters, then checks whether the inter-cluster
    distance is sufficiently larger than the average intra-cluster spread.

    Args:
        vectors: Embedding vectors of the associated material.
        split_ratio: Minimum ratio of inter-cluster distance to mean
            intra-cluster spread. Higher = more conservative.
        min_items: Minimum number of material items before considering a split.

    Returns:
        True if a split is warranted.
    """
    if len(vectors) < min_items:
        return False

    cluster_a_idx, cluster_b_idx, centroid_a, centroid_b, dist_a, dist_b = _bisect_detail(vectors)
    if (
        not cluster_a_idx
        or not cluster_b_idx
        or centroid_a is None
        or centroid_b is None
        or dist_a is None
        or dist_b is None
    ):
        return False

    inter_distance = _euclidean_distance(centroid_a.tolist(), centroid_b.tolist())
    intra_a = sum(dist_a.tolist()) / len(cluster_a_idx)
    intra_b = sum(dist_b.tolist()) / len(cluster_b_idx)
    mean_intra = (intra_a + intra_b) / 2.0

    if mean_intra == 0.0:
        # All vectors in each cluster are identical: no internal spread,
        # so split is warranted if the two clusters sit apart.
        return inter_distance > 0.0

    return inter_distance / mean_intra >= split_ratio
