"""Semantic similarity segmentation strategy (TextTiling-style).

Splits a document into segments by detecting drops in embedding similarity
between adjacent sentences. No LLM calls — pure embedding + computation.

Petri net flow:
    [RawDocument] -> split_sentences -> [SentenceList]
    [SentenceList] -> compute_similarities -> [SimilarityScores]
    [SimilarityScores] -> detect_boundaries_and_form_segments -> [Segment]
"""

import math
import re

import numpy as np
from petritype import Arcs, Net, NetOperations, Place, Transition, petri_net
from pydantic import BaseModel, Field

from epimemer.core.types import RawDocument, Segment
from epimemer.embeddings.protocol import EmbeddingProvider

# --- Intermediate token types ---


class SentenceSpan(BaseModel):
    """A single sentence with its character offsets in the source document."""

    text: str
    start: int
    end: int


class SentenceList(BaseModel):
    """List of sentences extracted from a document, preserving span information."""

    source_id: str
    source_content: str
    sentences: list[SentenceSpan] = Field(default_factory=list)


class SimilarityScores(BaseModel):
    """Cosine similarity scores between adjacent sentences."""

    source_id: str
    source_content: str
    scores: list[float] = Field(default_factory=list)
    sentences: list[SentenceSpan] = Field(default_factory=list)


# --- Transition functions ---


def _split_into_sentences(text: str) -> list[tuple[str, int, int]]:
    """Split text into sentences, returning (text, start, end) tuples.

    Uses a regex-based sentence boundary detector. Splits on sentence-ending
    punctuation followed by whitespace, preserving character offsets.
    """
    # Match sentence-ending punctuation followed by whitespace
    pattern = r"(?<=[.!?])\s+"
    parts = re.split(pattern, text)

    sentences = []
    offset = 0
    for part in parts:
        part_stripped = part.strip()
        if not part_stripped:
            offset += len(part) + 1
            continue
        start = text.find(part_stripped, offset)
        if start == -1:
            start = offset
        end = start + len(part_stripped)
        sentences.append((part_stripped, start, end))
        offset = end

    return sentences


async def split_sentences(doc: RawDocument) -> SentenceList:
    """Split a RawDocument into sentences with character offsets."""
    raw_sentences = _split_into_sentences(doc.content)
    spans = [SentenceSpan(text=text, start=start, end=end) for text, start, end in raw_sentences]
    return SentenceList(
        source_id=doc.id,
        source_content=doc.content,
        sentences=spans,
    )


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two vectors, safe against overflow and underflow."""
    if len(a) != len(b):
        raise ValueError("Vectors must have equal length")
    if not a:
        return 0.0

    max_a = max(abs(x) for x in a)
    max_b = max(abs(y) for y in b)
    if max_a == 0.0 or max_b == 0.0 or not (math.isfinite(max_a) and math.isfinite(max_b)):
        return 0.0

    dot = 0.0
    sum_a = 0.0
    sum_b = 0.0
    for x, y in zip(a, b, strict=True):
        sx = x / max_a
        sy = y / max_b
        dot += sx * sy
        sum_a += sx * sx
        sum_b += sy * sy

    denom = math.sqrt(sum_a) * math.sqrt(sum_b)
    if denom == 0.0 or not math.isfinite(denom):
        return 0.0
    sim = dot / denom
    if not math.isfinite(sim):
        return 0.0
    return max(-1.0, min(1.0, sim))


async def compute_similarities(
    sentence_list: SentenceList,
    embedding_provider: EmbeddingProvider,
) -> SimilarityScores:
    """Compute cosine similarity between adjacent sentence embeddings."""
    sentences = sentence_list.sentences
    if len(sentences) <= 1:
        return SimilarityScores(
            source_id=sentence_list.source_id,
            source_content=sentence_list.source_content,
            scores=[],
            sentences=sentences,
        )

    texts = [s.text for s in sentences]
    vectors = await embedding_provider.embed(texts)

    if len(vectors) <= 1:
        scores: list[float] = []
    else:
        arr = np.asarray(vectors, dtype=np.float64)
        if arr.ndim != 2 or arr.shape[1] == 0:
            scores = [0.0] * (len(vectors) - 1)
        else:
            valid = np.all(np.isfinite(arr), axis=1)
            clean = np.where(valid[:, None], arr, 0.0)
            scales = np.max(np.abs(clean), axis=1, keepdims=True)
            nonzero = scales > 0.0
            scaled = np.divide(clean, scales, out=np.zeros_like(clean), where=nonzero)
            norms = np.linalg.norm(scaled, axis=1, keepdims=True)
            unit = np.divide(scaled, norms, out=np.zeros_like(scaled), where=norms > 0.0)
            dots = np.einsum("ij,ij->i", unit[:-1], unit[1:])
            scores = np.clip(dots, -1.0, 1.0).tolist()

    return SimilarityScores(
        source_id=sentence_list.source_id,
        source_content=sentence_list.source_content,
        scores=scores,
        sentences=sentences,
    )


def _detect_boundaries(scores: list[float], threshold_factor: float = 1.0) -> list[int]:
    """Detect boundary indices where similarity drops below mean - threshold_factor * std.

    Returns indices into the scores list. A boundary at index i means
    there is a topic shift between sentence i and sentence i+1.
    """
    if not scores or not math.isfinite(threshold_factor):
        return []

    finite_scores = [s for s in scores if math.isfinite(s)]
    if not finite_scores:
        return []

    low = min(finite_scores)
    high = max(finite_scores)
    if low == high:
        return []

    n = len(finite_scores)
    mean = sum(finite_scores) / n
    max_dev = max(abs(high - mean), abs(low - mean))
    if not math.isfinite(max_dev) or max_dev == 0.0:
        return []

    scaled_var = sum(((s - mean) / max_dev) ** 2 for s in finite_scores) / n
    std = max_dev * math.sqrt(scaled_var)
    if std == 0.0:
        return []

    threshold = mean - threshold_factor * std
    return [i for i, s in enumerate(scores) if math.isfinite(s) and s < threshold]


async def detect_boundaries_and_form_segments(
    similarity_scores: SimilarityScores,
    threshold_factor: float = 1.0,
) -> list[Segment]:
    """Detect topic boundaries and form segments from similarity scores.

    Each segment spans from one boundary to the next, covering the full
    text of the source document without overlap.
    """
    sentences = similarity_scores.sentences
    source_content = similarity_scores.source_content
    source_id = similarity_scores.source_id

    if not sentences:
        return []

    if len(sentences) == 1:
        return [
            Segment(
                source_id=source_id,
                text=sentences[0].text,
                span_start=sentences[0].start,
                span_end=sentences[0].end,
            )
        ]

    # Only scores corresponding to actual gaps between adjacent sentences can
    # introduce boundaries; extra trailing scores are ignored.
    valid_scores = similarity_scores.scores[: len(sentences) - 1]
    boundaries = _detect_boundaries(valid_scores, threshold_factor)

    # Build segments from boundary indices
    segments = []
    segment_starts = [0] + [b + 1 for b in boundaries]
    segment_ends = [b + 1 for b in boundaries] + [len(sentences)]

    for start_idx, end_idx in zip(segment_starts, segment_ends, strict=True):
        if start_idx >= end_idx:
            continue
        span_sentences = sentences[start_idx:end_idx]
        span_start = span_sentences[0].start
        span_end = span_sentences[-1].end
        text = source_content[span_start:span_end]
        segments.append(
            Segment(
                source_id=source_id,
                text=text,
                span_start=span_start,
                span_end=span_end,
            )
        )

    return segments


# --- Petri net factory ---


@petri_net(
    name="semantic-similarity-segmentation",
    mode="batch",
    description=(
        "TextTiling-style segmentation using embedding similarity between adjacent sentences."
    ),
)
def semantic_similarity_segmentation_net(
    document: RawDocument,
    embedding_provider: EmbeddingProvider,
    threshold_factor: float = 1.0,
) -> Net:
    """Build a Petri net for semantic similarity segmentation.

    Args:
        document: The document to segment.
        embedding_provider: Provider for computing sentence embeddings.
        threshold_factor: Controls boundary sensitivity. Higher = fewer boundaries.

    Returns:
        A net ready to execute.
    """

    async def similarities(sentence_list: SentenceList) -> SimilarityScores:
        return await compute_similarities(sentence_list, embedding_provider)

    return NetOperations.build(
        [
            Place("RawDocument", RawDocument, [document]),
            Place("SentenceList", SentenceList),
            Place("SimilarityScores", SimilarityScores),
            Place("Segments", Segment),
            Transition(
                "split_sentences",
                split_sentences,
                inputs=[Arcs.take("doc", "RawDocument")],
                outputs=[Arcs.output("sentence_list", "SentenceList")],
            ),
            Transition(
                "compute_similarities",
                similarities,
                inputs=[Arcs.take("sentence_list", "SentenceList")],
                outputs=[Arcs.output("similarity_scores", "SimilarityScores")],
            ),
            Transition(
                "detect_boundaries_and_form_segments",
                detect_boundaries_and_form_segments,
                kwargs={"threshold_factor": threshold_factor},
                inputs=[Arcs.take("similarity_scores", "SimilarityScores")],
                outputs=[Arcs.output("segments", "Segments", at_most="any")],
            ),
        ],
        expect_acyclic=True,
    )
