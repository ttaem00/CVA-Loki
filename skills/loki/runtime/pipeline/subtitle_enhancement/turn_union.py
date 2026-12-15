"""Compose independently approved anonymous speaker-turn splits.

Detector candidates are never unioned directly.  Each route first passes the
existing word-boundary, pause, overlap, and cue-boundary policy.  Only the
snapped boundaries that were actually approved by that policy are combined.
"""

from __future__ import annotations

from collections import defaultdict

import math

from typing import Mapping, Sequence

from pipeline.speaker_turns import (
    FRAME_SEC,
    MIN_APPLIED_SEPARATION_SEC,
    split_entries_at_anonymous_turns,
)

INDEPENDENT_SAFE_TURN_UNION_POLICY = "independent-safe-turn-union-v1"

_ROUTE_ORDER = ("nemotron_only", "sherpa_nemotron")

def _baseline(entries: Sequence[Mapping[str, object]]) -> list[dict]:
    return [
        {
            "start": float(row["start"]),
            "end": float(row["end"]),
            "text": str(row["text"]),
        }
        for row in entries
    ]

def _approved_boundaries(metadata: Mapping[str, object], route: str) -> list[dict]:
    approved = []
    for decision in metadata.get("decisions", []):
        if not isinstance(decision, Mapping) or decision.get("applied") is not True:
            continue
        try:
            at = float(decision["at"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(at):
            approved.append({"at": round(at, 3), "route": route})
    return approved

def _dedupe_approved_boundaries(rows: Sequence[Mapping[str, object]]) -> list[dict]:
    """Pick one already-approved boundary per existing separation window.

    A boundary independently approved by both routes wins a near-time cluster.
    Ties use the documented route order, then the earlier boundary.  This is a
    deterministic dedupe only; it cannot promote a rejected raw candidate.
    """

    ordered = sorted(
        ({"at": float(row["at"]), "route": str(row["route"])} for row in rows),
        key=lambda row: row["at"],
    )
    clusters: list[list[dict]] = []
    for row in ordered:
        if clusters and row["at"] - clusters[-1][0]["at"] < MIN_APPLIED_SEPARATION_SEC:
            clusters[-1].append(row)
        else:
            clusters.append([row])

    selected = []
    route_rank = {name: index for index, name in enumerate(_ROUTE_ORDER)}
    for cluster in clusters:
        support: dict[float, set[str]] = defaultdict(set)
        for row in cluster:

            matching = next(
                (known for known in support if abs(known - row["at"]) <= FRAME_SEC + 1e-6),
                None,
            )
            support[row["at"] if matching is None else matching].add(row["route"])
        chosen_at = min(
            support,
            key=lambda value: (
                -len(support[value]),
                min(route_rank.get(route, len(route_rank)) for route in support[value]),
                value,
            ),
        )
        selected.append(
            {
                "at": round(chosen_at, 3),
                "routes": sorted(
                    support[chosen_at], key=lambda route: route_rank.get(route, len(route_rank))
                ),
            }
        )
    return selected

class IndependentSafeTurnUnion:
    """Union final safe split decisions from independent Nemotron routes."""

    policy_version = INDEPENDENT_SAFE_TURN_UNION_POLICY

    def compose(
        self,
        entries: Sequence[Mapping[str, object]],
        words: Sequence[Mapping[str, object]],
        routes: Mapping[str, Mapping[str, object]],
    ) -> tuple[list[dict], dict]:
        baseline = _baseline(entries)
        route_compositions: dict[str, dict] = {}
        approved: list[dict] = []

        for route in _ROUTE_ORDER:
            evidence = routes.get(route)
            if not isinstance(evidence, Mapping):
                continue
            _rows, metadata = split_entries_at_anonymous_turns(
                baseline,
                evidence.get("transitions", ()),
                words,
                evidence.get("overlaps", ()),
                evidence.get("strict_transitions", ()),
            )
            route_compositions[route] = metadata
            approved.extend(_approved_boundaries(metadata, route))

        selected = _dedupe_approved_boundaries(approved)
        if not selected:
            return baseline, {
                "schema_version": "chzz.independent-safe-turn-union.v1",
                "policy_version": self.policy_version,
                "status": "unchanged",
                "route_compositions": route_compositions,
                "approved_boundary_count": 0,
                "applied_splits": 0,
                "speaker_labels_exposed": 0,
            }




        output, union_composition = split_entries_at_anonymous_turns(
            baseline,
            [row["at"] for row in selected],
            words,
        )
        applied = [
            float(row["at"])
            for row in union_composition.get("decisions", [])
            if isinstance(row, Mapping) and row.get("applied") is True
        ]
        expected = [float(row["at"]) for row in selected]
        complete = (
            union_composition.get("status") in {"applied", "unchanged"}
            and len(applied) == len(expected)
            and all(
                any(abs(actual - wanted) <= FRAME_SEC + 1e-6 for actual in applied)
                for wanted in expected
            )
        )
        if not complete:
            return baseline, {
                "schema_version": "chzz.independent-safe-turn-union.v1",
                "policy_version": self.policy_version,
                "status": "fallback",
                "reason": "approved_boundary_reprojection_failed",
                "route_compositions": route_compositions,
                "approved_boundaries": selected,
                "applied_splits": 0,
                "speaker_labels_exposed": 0,
            }
        return output, {
            "schema_version": "chzz.independent-safe-turn-union.v1",
            "policy_version": self.policy_version,
            "status": "applied",
            "route_compositions": route_compositions,
            "approved_boundaries": selected,
            "approved_boundary_count": len(selected),
            "applied_splits": len(applied),
            "text_preserved": union_composition.get("text_preserved") is True,
            "intervals_valid": union_composition.get("intervals_valid") is True,
            "speaker_labels_exposed": 0,
        }
