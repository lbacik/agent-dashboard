"""Contract chart vocabulary: outcome shapes and the legend row.

The telemetry-shaped chart builders lived here and are retired with the
legacy data path (ADR 0018). What remains is the shared vocabulary the
contract views render from: one stable timeline shape per outcome key plus
the legend row. Contract outcome groups (``contract_history.counts_by_label``)
cycle these shapes in label order, so the fleet overview and the contract
history legend never drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Timeline mark shapes, one per outcome: the non-colour cue.
OUTCOME_SHAPES = {
    "complete": "circle",
    "incomplete": "square",
    "handoff": "triangle",
    "infrastructure_error": "diamond",
    "no_changes": "ring",
    "other": "cross",
}

#: Legend glyph per timeline shape: the non-colour cue in text form.
SHAPE_GLYPHS = {
    "circle": "●",
    "square": "■",
    "triangle": "▲",
    "diamond": "◆",
    "ring": "○",
    "cross": "✕",
}


@dataclass(frozen=True)
class LegendEntry:
    """One legend row: stable key, human label and timeline shape."""

    key: str
    label: str
    shape: str
