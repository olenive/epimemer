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

import numpy as np

# Bound the temporary matrix of squared distances for seed selection.
SEED_BLOCK = 512

# --- Vector math helpers ---


def _centroid(vectors: list[list[float]]) -> list[float]:
    """Compute the centroid of a list of vectors."""
    n = len(vectors)
    dim = len(vectors[0])
    return [sum(v[d] for v in vectors) / n for d in range(dim)]


def _euclidean_distance(a: list[float], b: list[float]) -> float:
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b, strict=True)))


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


def _farthest_pair(matrix: np.ndarray, *, block: int = SEED_BLOCK) -> tuple[int, int]:
    """Find the first farthest pair using at most block × count scores."""
    # Repeated embeddings would turn the scalar tie check back into a
    # quadratic loop. Only the first occurrence of each can win.
    _, indices = np.unique(matrix, axis=0, return_index=True)
    if len(indices) < 2:
        return 0, 1
    indices.sort()

    # Translate away any large common offset before subtracting dot products.
    points = matrix[indices] - matrix[0]
    squared = np.einsum("ij,ij->i", points, points)
    slack = _roundoff(matrix.shape[1]) * max(squared.max(), np.finfo(float).tiny)
    best = -1.0
    seeds = (0, 1)
    for start in range(0, len(points) - 1, block):
        rows = points[start : start + block]
        # ||x - y||² = -2 x·y + ||y||² + ||x||²
        distances_sq = rows @ points[start:].T
        distances_sq *= -2
        distances_sq += squared[start:]
        distances_sq += squared[start : start + block, None]

        # A rounded dot product can break a tie, and even distinct squared
        # distances can have the same square root. Recheck contenders in
        # row-major order so a tie always keeps the first pair.
        for row, col in np.argwhere(distances_sq >= distances_sq.max() - slack):
            if row >= col:
                continue
            i, j = int(indices[start + row]), int(indices[start + col])
            distance = _euclidean_distance(matrix[i].tolist(), matrix[j].tolist())
            if distance > best:
                best = distance
                seeds = i, j
    return seeds


def _bisect(vectors: list[list[float]], max_iterations: int = 20) -> tuple[list[int], list[int]]:
    """Partition vectors into two clusters using k-means with k=2.

    Returns two lists of indices. Uses the two most distant vectors
    as initial centroids for stability.
    """
    n = len(vectors)
    if n < 2:
        return list(range(n)), []

    matrix = np.asarray(vectors, dtype=np.float64)
    seed_a, seed_b = _farthest_pair(matrix)
    centroid_a, centroid_b = vectors[seed_a], vectors[seed_b]
    slack = _roundoff(matrix.shape[1])

    for _ in range(max_iterations):
        distances_a = np.linalg.norm(matrix - centroid_a, axis=1)
        distances_b = np.linalg.norm(matrix - centroid_b, axis=1)
        in_a = distances_a <= distances_b
        close = np.isclose(distances_a, distances_b, rtol=slack, atol=0.0)
        for i in np.flatnonzero(close):
            in_a[i] = _euclidean_distance(vectors[i], centroid_a) <= _euclidean_distance(
                vectors[i], centroid_b
            )
        cluster_a = np.flatnonzero(in_a).tolist()
        cluster_b = np.flatnonzero(~in_a).tolist()

        # Handle empty clusters
        if not cluster_a or not cluster_b:
            return list(range(n)), []

        # Keep Python's compensated sum for the centroids. A different
        # summation order here can move a point across the next bisector.
        new_centroid_a = _centroid([vectors[i] for i in cluster_a])
        new_centroid_b = _centroid([vectors[i] for i in cluster_b])

        # Convergence check
        if new_centroid_a == centroid_a and new_centroid_b == centroid_b:
            break
        centroid_a = new_centroid_a
        centroid_b = new_centroid_b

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

    cluster_a_idx, cluster_b_idx = _bisect(vectors)
    if not cluster_a_idx or not cluster_b_idx:
        return False

    vecs_a = [vectors[i] for i in cluster_a_idx]
    vecs_b = [vectors[i] for i in cluster_b_idx]

    centroid_a = _centroid(vecs_a)
    centroid_b = _centroid(vecs_b)

    inter_distance = _euclidean_distance(centroid_a, centroid_b)
    intra_a = _mean_distance_to_centroid(vecs_a, centroid_a)
    intra_b = _mean_distance_to_centroid(vecs_b, centroid_b)
    mean_intra = (intra_a + intra_b) / 2.0

    if mean_intra == 0.0:
        # All vectors in each cluster are identical — no internal spread
        # but clusters differ, so split is warranted if they're apart
        return inter_distance > 0.0

    return inter_distance / mean_intra >= split_ratio
