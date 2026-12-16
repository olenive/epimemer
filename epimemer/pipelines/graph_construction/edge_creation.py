"""Edge creation Petri net for graph construction.

Given decomposed segments (each a segment with its extracted nodes), creates
typed edges among each segment's own nodes.

Edge rules:
- segment -> topic:     EdgeType.ABOUT
- segment -> fact:      EdgeType.CONTAINS
- segment -> inference: EdgeType.IMPLIES
- fact -> topic:        EdgeType.EXTRACTED_UNDER_TOPIC  (same source segment)
- inference -> topic:   EdgeType.ABSTRACTS              (same source segment)
- fact -> inference:    EdgeType.SUPPORTS               (same source segment)

Petri net flow:
    [DecomposedSegments] -> create_edges (once per segment) -> [Edges]
"""

from collections.abc import Sequence

from petritype import Arcs, Net, NetOperations, Place, Transition, petri_net
from pydantic import BaseModel, Field

from epimemer.core.types import (
    EdgeType,
    Fact,
    Inference,
    NodeEdge,
    Segment,
    Topic,
)


class DecomposedSegment(BaseModel):
    """A segment bundled with all nodes extracted from it."""

    segment: Segment
    topics: list[Topic] = Field(default_factory=list)
    facts: list[Fact] = Field(default_factory=list)
    inferences: list[Inference] = Field(default_factory=list)


def create_edges(decomposed: DecomposedSegment) -> list[NodeEdge]:
    """Create all typed edges for a decomposed segment.

    Produces edges between the segment and its extracted nodes,
    and cross-edges between the extracted nodes themselves.
    """
    edges: list[NodeEdge] = []
    segment = decomposed.segment

    # segment -> topic: ABOUT
    for topic in decomposed.topics:
        edges.append(
            NodeEdge(
                src_id=segment.id,
                dst_id=topic.id,
                type=EdgeType.ABOUT,
            )
        )

    # segment -> fact: CONTAINS
    for fact in decomposed.facts:
        edges.append(
            NodeEdge(
                src_id=segment.id,
                dst_id=fact.id,
                type=EdgeType.CONTAINS,
            )
        )

    # segment -> inference: IMPLIES
    for inference in decomposed.inferences:
        edges.append(
            NodeEdge(
                src_id=segment.id,
                dst_id=inference.id,
                type=EdgeType.IMPLIES,
            )
        )

    # fact -> topic: EXTRACTED_UNDER_TOPIC (same source segment)
    for fact in decomposed.facts:
        for topic in decomposed.topics:
            edges.append(
                NodeEdge(
                    src_id=fact.id,
                    dst_id=topic.id,
                    type=EdgeType.EXTRACTED_UNDER_TOPIC,
                )
            )

    # inference -> topic: ABSTRACTS (same source segment)
    for inference in decomposed.inferences:
        for topic in decomposed.topics:
            edges.append(
                NodeEdge(
                    src_id=inference.id,
                    dst_id=topic.id,
                    type=EdgeType.ABSTRACTS,
                )
            )

    # fact -> inference: SUPPORTS (same source segment)
    for fact in decomposed.facts:
        for inference in decomposed.inferences:
            edges.append(
                NodeEdge(
                    src_id=fact.id,
                    dst_id=inference.id,
                    type=EdgeType.SUPPORTS,
                )
            )

    return edges


@petri_net(
    name="edge-creation",
    mode="batch",
    description="Create typed edges between nodes extracted from each segment.",
)
def edge_creation_net(
    decomposed: Sequence[DecomposedSegment],
) -> Net:
    """Build a Petri net for edge creation over one or more segments.

    Every segment is a seed token in `DecomposedSegments`. The single
    transition consumes them in order, firing once per segment, and deposits
    each segment's edges into `Edges`, so a run to quiescence leaves the edges
    of all of them there.

    Args:
        decomposed: Segments, each bundled with its extracted nodes.

    Returns:
        A net ready to execute.
    """
    return NetOperations.build(
        [
            Place("DecomposedSegments", DecomposedSegment, list(decomposed)),
            Place("Edges", NodeEdge),
            Transition(
                "create_edges",
                create_edges,
                inputs=[Arcs.take("decomposed", "DecomposedSegments")],
                outputs=[Arcs.output("edges", "Edges", at_most="any")],
            ),
        ],
        expect_acyclic=True,
    )
