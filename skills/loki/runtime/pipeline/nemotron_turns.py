"""Detachable local adapter for Nemotron 3 anonymous turn evidence.

The product process never imports the external Transformers snapshot.  A
contained worker validates pinned local assets, keeps speaker IDs in child
memory only, and returns anonymous timestamps.  Missing or invalid assets make
the optional module unavailable without changing the existing F2 subtitle.
"""

from __future__ import annotations

import math

from typing import Mapping, Sequence

class NemotronTurnUnavailable(RuntimeError):
    """The optional local adapter is not ready or could not finish safely."""

def _validated_evidence(value: object) -> dict:
    if not isinstance(value, Mapping):
        raise NemotronTurnUnavailable("anonymous_evidence_not_object")
    allowed = {"transitions", "strict_transitions", "overlaps", "backends"}
    if set(value) - allowed:
        raise NemotronTurnUnavailable("anonymous_evidence_unexpected_field")
    transitions = []
    strict = []
    for target, raw_values in ((transitions, value.get("transitions", [])), (strict, value.get("strict_transitions", []))):
        if not isinstance(raw_values, list):
            raise NemotronTurnUnavailable("anonymous_transition_list_invalid")
        for raw in raw_values:
            number = float(raw)
            if not math.isfinite(number) or number < 0:
                raise NemotronTurnUnavailable("anonymous_transition_invalid")
            target.append(round(number, 3))
    overlaps = []
    if not isinstance(value.get("overlaps", []), list):
        raise NemotronTurnUnavailable("anonymous_overlap_list_invalid")
    for raw in value.get("overlaps", []):
        if not isinstance(raw, Mapping) or set(raw) != {"start", "end"}:
            raise NemotronTurnUnavailable("anonymous_overlap_invalid")
        start, end = float(raw["start"]), float(raw["end"])
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
            raise NemotronTurnUnavailable("anonymous_overlap_invalid")
        overlaps.append({"start": round(start, 3), "end": round(end, 3)})
    if value.get("backends") not in (["nemotron3"], ("nemotron3",)):
        raise NemotronTurnUnavailable("anonymous_backend_invalid")
    return {
        "transitions": transitions,
        "strict_transitions": strict,
        "overlaps": overlaps,
        "backends": ["nemotron3"],
    }

def _merge_route_parts(parts: Sequence[Mapping[str, object]], backends: Sequence[str]) -> dict:
    return {
        "transitions": sorted(
            round(float(value), 3)
            for part in parts
            for value in part.get("transitions", [])
        ),
        "strict_transitions": sorted(
            round(float(value), 3)
            for part in parts
            for value in part.get("strict_transitions", [])
        ),
        "overlaps": sorted(
            (
                {"start": round(float(row["start"]), 3), "end": round(float(row["end"]), 3)}
                for part in parts
                for row in part.get("overlaps", [])
            ),
            key=lambda row: (row["start"], row["end"]),
        ),
        "backends": list(backends),
    }

def build_independent_turn_routes(
    nemotron_parts: Sequence[Mapping[str, object]],
    sherpa_parts: Sequence[Mapping[str, object] | None],
) -> dict:
    """Build B and C candidate routes while keeping their safety gates separate."""

    from pipeline.speaker_turns import fuse_anonymous_evidence

    nemotron_base = [_validated_evidence(part) for part in nemotron_parts]
    nemotron_only = [
        {
            key: value
            for key, value in fuse_anonymous_evidence(
                {"nemotron3": part}
            ).items()
            if key in {"transitions", "strict_transitions", "overlaps"}
        }
        for part in nemotron_base
    ]
    fusion_parts = []
    for nemotron, sherpa in zip(nemotron_base, sherpa_parts):
        if not isinstance(sherpa, Mapping):
            continue
        fusion = fuse_anonymous_evidence(
            {"nemotron3": nemotron, "sherpa_cpu": sherpa}
        )
        fusion_parts.append(
            {
                key: fusion.get(key, [])
                for key in ("transitions", "strict_transitions", "overlaps")
            }
        )
    routes = {
        "nemotron_only": _merge_route_parts(nemotron_only, ["nemotron3"]),
    }
    if fusion_parts:
        routes["sherpa_nemotron"] = _merge_route_parts(
            fusion_parts, ["sherpa_cpu", "nemotron3"]
        )
    return routes
