"""Manager-only chat density, adaptive multisignal inputs, comment hints, and context shadow."""

from __future__ import annotations

import hashlib

import json

import math

import re

from pathlib import Path

from typing import Any

from .comment_adaptive_presentation import build_comment_adaptive_presentation

from .comment_temporal_hints import (
    CONTEXT_RANGE_SCHEMA_VERSION as COMMENT_CONTEXT_RANGE_SCHEMA_VERSION,
    EXACT_MOMENT_SEED_SCHEMA_VERSION as COMMENT_MOMENT_SEED_SCHEMA_VERSION,
    SCHEMA_VERSION as COMMENT_TEMPORAL_HINTS_SCHEMA_VERSION,
    SIDECAR_FILENAME as COMMENT_TEMPORAL_HINTS_FILENAME,
    STORY_WINDOW_SCHEMA_VERSION as COMMENT_STORY_WINDOW_SCHEMA_VERSION,
)

from .context_structure.contracts import (
    ContextStructureContractError,
    ContextStructureV1,
)

from .visual_scene_signal import ALLOWED_TEXT_CLASSES as VISUAL_SCENE_ALLOWED_TEXT_CLASSES

from .signal_timeline_workbench_core import _ADAPTIVE_AUDIO_WAVEFORM_ACTIVE_MIN, _CHAT_DENSITY_SIGNAL_FILENAME, _CHAT_DENSITY_SIGNAL_SCHEMA_VERSION, _CONTEXT_TRANSITION_SHADOW_FILENAME, _CONTEXT_TRANSITION_SHADOW_SCHEMA_VERSION, _MANAGER_COMMENT_HINT_LANE_KEYS, _MANAGER_CONTEXT_SHADOW_LANE_KEYS, _MAX_MANAGER_COMMENT_HINT_EVENTS, _MAX_MANAGER_COMMENT_POINT_EVENTS, _MAX_MANAGER_COMMENT_STORY_EVENTS, _MAX_MANAGER_CONTEXT_SHADOW_EVENTS, _event, _load_json, _safe_float, _safe_int, _spread_sample

def _load_manager_chat_density_buckets(
    video_no: str,
    work_dir: Path | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    summary = {
        "status": "missing",
        "manager_only": True,
        "public_payload": False,
        "raw_chat_text_included": False,
        "raw_author_included": False,
        "bucket_count": 0,
    }
    if not video_no or work_dir is None:
        return [], summary
    payload = _load_json(
        work_dir / str(video_no) / _CHAT_DENSITY_SIGNAL_FILENAME
    )
    if payload is None:
        return [], summary
    policy = payload.get("policy") if isinstance(payload, dict) else None
    duration = _safe_float(
        payload.get("source_duration_sec") if isinstance(payload, dict) else None
    )
    rows = payload.get("buckets") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != _CHAT_DENSITY_SIGNAL_SCHEMA_VERSION
        or payload.get("source_asset_id") != f"chzzk-{video_no}"
        or payload.get("source_clock_ref") != f"chzzk-vod-{video_no}"
        or duration is None
        or not math.isfinite(duration)
        or duration <= 0
        or not isinstance(policy, dict)
        or policy.get("raw_chat_text_included") is not False
        or policy.get("raw_author_included") is not False
        or policy.get("public_payload") is not False
        or policy.get("ranking_or_default_changed") is not False
        or not isinstance(rows, list)
        or len(rows) > 2400
    ):
        return [], {**summary, "status": "unavailable"}
    allowed_keys = {
        "start_sec",
        "end_sec",
        "count",
        "laughter_count",
        "surprise_count",
    }
    buckets: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) - allowed_keys:
            return [], {**summary, "status": "unavailable"}
        start = _safe_float(row.get("start_sec"))
        end = _safe_float(row.get("end_sec"))
        count = _safe_int(row.get("count"))
        laughter = _safe_int(row.get("laughter_count"), 0)
        surprise = _safe_int(row.get("surprise_count"), 0)
        if (
            start is None
            or end is None
            or count is None
            or laughter is None
            or surprise is None
            or not all(math.isfinite(value) for value in (start, end))
            or start < 0
            or end <= start
            or end > duration
            or count < 0
            or laughter < 0
            or surprise < 0
        ):
            return [], {**summary, "status": "unavailable"}
        buckets.append(
            {
                "start_sec": round(start, 3),
                "end_sec": round(end, 3),
                "count": count,
                "laughter_count": laughter,
                "surprise_count": surprise,
                "samples": [],
            }
        )
    return buckets, {
        **summary,
        "status": "partial_signal_coverage" if buckets else "no_useful_range",
        "bucket_count": len(buckets),
    }

def _merge_chat_buckets(
    raw_buckets: list[dict[str, Any]],
    density_buckets: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged = {
        (float(row["start_sec"]), float(row["end_sec"])): row
        for row in density_buckets
    }
    for row in raw_buckets:
        merged[(float(row["start_sec"]), float(row["end_sec"]))] = row
    return [merged[key] for key in sorted(merged)]

def _adaptive_input_clock(
    row: dict[str, Any],
    *,
    start_fields: tuple[str, ...] = ("start_sec",),
    end_fields: tuple[str, ...] = ("end_sec",),
) -> tuple[float, float | None] | None:
    start: float | None = None
    for field in start_fields:
        start = _safe_float(row.get(field))
        if start is not None:
            break
    if start is None or not math.isfinite(start) or start < 0:
        return None
    end: float | None = None
    for field in end_fields:
        end = _safe_float(row.get(field))
        if end is not None:
            break
    if end is not None and (
        not math.isfinite(end)
        or end < start
    ):
        return None
    return round(start, 3), round(end, 3) if end is not None else None

def _adaptive_input_event_id(family: str, *identity: Any) -> str:
    digest = hashlib.sha1(
        json.dumps(
            [family, *(str(value) for value in identity)],
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:16]
    return f"adaptive-input-{family}-{digest}"

def _adaptive_subtitle_buckets(
    subtitles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    buckets: list[dict[str, Any]] = []
    for index, row in enumerate(subtitles):
        clock = _adaptive_input_clock(row)
        if clock is None:
            continue
        start, end = clock
        buckets.append(
            {
                "event_id": _adaptive_input_event_id(
                    "subtitle",
                    row.get("index", index),
                    start,
                    end,
                ),
                "start_sec": start,
                "end_sec": end,
            }
        )
    return buckets

def _adaptive_chat_buckets(
    chat_buckets: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    buckets: list[dict[str, Any]] = []
    for row in chat_buckets:
        clock = _adaptive_input_clock(row)
        count = _safe_int(row.get("count"))
        if clock is None or count is None or count <= 0:
            continue
        start, end = clock
        buckets.append(
            {
                "start_sec": start,
                "end_sec": end,
                "count": count,
            }
        )
    return buckets

def _adaptive_audio_events(meta: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    waveform = meta.get("audio_waveform")
    samples = (
        waveform.get("samples")
        if isinstance(waveform, dict)
        and waveform.get("schema_version") == "audio_waveform.v1"
        and isinstance(waveform.get("samples"), list)
        else []
    )
    for index, row in enumerate(samples):
        if not isinstance(row, dict):
            continue
        clock = _adaptive_input_clock(row)
        value = _safe_float(row.get("value"))
        if (
            clock is None
            or value is None
            or not math.isfinite(value)
            or value < _ADAPTIVE_AUDIO_WAVEFORM_ACTIVE_MIN
        ):
            continue
        start, end = clock
        events.append(
            {
                "event_id": _adaptive_input_event_id(
                    "audio-waveform",
                    index,
                    start,
                    end,
                ),
                "lane": "audio_peak",
                "kind": "audio_waveform",
                "start_sec": start,
                "end_sec": end,
            }
        )
    peaks = meta.get("audio_reaction_peaks")
    for index, row in enumerate(peaks if isinstance(peaks, list) else []):
        if not isinstance(row, dict):
            continue
        clock = _adaptive_input_clock(
            row,
            start_fields=("start_sec", "center_sec", "sec"),
        )
        if clock is None:
            continue
        start, end = clock
        events.append(
            {
                "event_id": _adaptive_input_event_id(
                    "audio-peak",
                    index,
                    start,
                    end,
                ),
                "lane": "audio_peak",
                "kind": "audio_peak",
                "start_sec": start,
                "end_sec": end,
            }
        )
    return events

def _adaptive_visual_events(
    visual_scene_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for index, row in enumerate(visual_scene_rows):
        if (
            str(row.get("status") or "ok") != "ok"
            or row.get("public_safe") is not True
            or row.get("raw_frame_included") is not False
            or row.get("raw_ocr_text_included") is not False
        ):
            continue
        clock = _adaptive_input_clock(row)
        if clock is None:
            continue
        start, end = clock
        signal_type = str(row.get("signal_type") or "")
        event_id = _adaptive_input_event_id(
            "visual",
            row.get("event_id", index),
            signal_type,
            start,
            end,
        )
        if signal_type == "ocr_text_class":
            text_class = str(row.get("sanitized_text_class") or "")
            events.append(
                {
                    "event_id": event_id,
                    "lane": "ocr_signal",
                    "kind": "ocr_signal",
                    "start_sec": start,
                    "end_sec": end,
                    **(
                        {"sanitized_text_class": text_class}
                        if text_class in VISUAL_SCENE_ALLOWED_TEXT_CLASSES
                        and text_class
                        else {}
                    ),
                }
            )
            continue
        events.append(
            {
                "event_id": event_id,
                "lane": "visual_scene",
                "kind": "visual_scene",
                "signal_type": signal_type,
                "start_sec": start,
                "end_sec": end,
            }
        )
    return events

def _adaptive_summary_events(meta: dict[str, Any]) -> list[dict[str, Any]]:
    ledger = meta.get("segment_ledger")
    events: list[dict[str, Any]] = []
    for index, row in enumerate(ledger if isinstance(ledger, list) else []):
        if not isinstance(row, dict):
            continue
        clock = _adaptive_input_clock(row)
        if clock is None:
            continue
        start, end = clock
        kind = str(row.get("kind") or "")


        if kind not in {"summary", "timeline", "highlight"}:
            continue
        events.append(
            {
                "event_id": _adaptive_input_event_id(
                    "summary",
                    row.get("segment_id", index),
                    kind,
                    start,
                    end,
                ),
                "lane": "highlight" if kind == "highlight" else "existing_segments",
                "kind": "timed_summary",
                "start_sec": start,
                "end_sec": end,
            }
        )
    return events

def _adaptive_multisignal_events(
    meta: dict[str, Any],
    *,
    visual_scene_rows: list[dict[str, Any]],
    live_context_events: list[dict[str, Any]],
    context_shadow_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [
        *_adaptive_audio_events(meta),
        *_adaptive_visual_events(visual_scene_rows),
        *_adaptive_summary_events(meta),
        *live_context_events,
        *context_shadow_events,
    ]

def _comment_hint_id(value: Any, prefix: str) -> str:
    text = str(value or "").strip()
    return text if re.fullmatch(rf"{re.escape(prefix)}[0-9a-f]{{64}}", text) else ""

def _comment_hint_clock(row: dict[str, Any], duration_sec: float) -> tuple[float, float] | None:
    clock = row.get("clock") if isinstance(row.get("clock"), dict) else {}
    start = _safe_float(clock.get("start_sec"))
    end = _safe_float(clock.get("end_sec"))
    if (
        start is None
        or end is None
        or not math.isfinite(start)
        or not math.isfinite(end)
        or start < 0
        or end <= start
        or end > duration_sec
    ):
        return None
    return start, end

def _comment_hint_source_ref(value: Any) -> str:
    text = str(value or "").strip()
    return text if re.fullmatch(r"comment-anchor:\d+", text) else ""

def _load_manager_comment_hint_events(
    video_no: str,
    work_dir: Path | None,
    *,
    max_events: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    summary = {
        "status": "missing",
        "manager_only": True,
        "public_payload": False,
        "raw_comment_text_included": False,
        "raw_author_included": False,
        "engagement_counts_included": False,
        "event_count": 0,
    }
    if not video_no or work_dir is None:
        return [], summary
    sidecar_path = work_dir / str(video_no) / COMMENT_TEMPORAL_HINTS_FILENAME
    if not sidecar_path.exists():
        return [], summary
    payload = _load_json(sidecar_path)
    if payload is None:
        return [], {**summary, "status": "unavailable"}
    if not isinstance(payload, dict) or payload.get("schema_version") != COMMENT_TEMPORAL_HINTS_SCHEMA_VERSION:
        return [], {**summary, "status": "unavailable"}
    digest = str(payload.get("content_sha256") or "")
    digest_body = {key: value for key, value in payload.items() if key != "content_sha256"}
    try:
        actual_digest = hashlib.sha256(
            json.dumps(
                digest_body,
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
    except (TypeError, ValueError):
        return [], {**summary, "status": "unavailable"}
    policy = payload.get("policy") if isinstance(payload.get("policy"), dict) else {}
    duration = _safe_float(payload.get("source_duration_sec"))
    analysis_state = str(payload.get("analysis_state") or "")
    if (
        digest != actual_digest
        or payload.get("source_asset_id") != f"chzzk-{video_no}"
        or payload.get("source_clock_ref") != f"chzzk-vod-{video_no}"
        or duration is None
        or not math.isfinite(duration)
        or duration <= 0
        or analysis_state not in {
            "no_useful_range",
            "not_analyzed",
            "partial_signals",
            "failed",
            "disabled",
        }
        or policy.get("raw_comment_text_included") is not False
        or policy.get("public_payload") is not False
        or policy.get("comment_is_source_time_truth") is not False
        or policy.get("comment_is_highlight_truth") is not False
        or policy.get("comment_is_learning_label") is not False
        or policy.get("manager_manual_intervals_required") is not False
        or policy.get("ranking_or_default_changed") is not False
    ):
        return [], {**summary, "status": "unavailable"}
    try:
        adaptive_presentation = build_comment_adaptive_presentation(
            payload,
            mode="editor",
        )
    except (TypeError, ValueError):
        return [], {**summary, "status": "unavailable"}
    adaptive_rows = {
        str(row.get("context_range_candidate_id") or ""): row
        for row in adaptive_presentation.get("context_range_hints") or []
        if isinstance(row, dict)
        and row.get("context_range_candidate_id")
    }
    adaptive_summary = {
        key: adaptive_presentation[key]
        for key in (
            "schema_version",
            "mode",
            "broadcast_profile",
            "confidence_band",
            "presentation_profile",
            "policy",
        )
    }
    if analysis_state != "partial_signals":
        return [], {
            **summary,
            "status": analysis_state,
            "analysis_state": analysis_state,
            "adaptive_presentation": adaptive_summary,
        }

    total_budget = min(_MAX_MANAGER_COMMENT_HINT_EVENTS, max(0, max_events // 2))
    if max_events >= len(_MANAGER_COMMENT_HINT_LANE_KEYS):
        total_budget = max(len(_MANAGER_COMMENT_HINT_LANE_KEYS), total_budget)
    if total_budget >= 3:
        point_limit = min(
            _MAX_MANAGER_COMMENT_POINT_EVENTS,
            max(1, total_budget // 6),
        )
        story_limit = min(
            _MAX_MANAGER_COMMENT_STORY_EVENTS,
            max(1, total_budget // 6),
        )
        lane_limits = {
            "comment_context_range": total_budget - point_limit - story_limit,
            "comment_moment_seed": point_limit,
            "comment_story_window": story_limit,
        }
    else:
        lane_limits = {
            "comment_context_range": min(1, total_budget),
            "comment_moment_seed": 1 if total_budget >= 2 else 0,
            "comment_story_window": 0,
        }
    common_risks = [
        "comment_hint_supporting_signal_only",
        "comment_hint_not_source_time_truth",
        "comment_hint_not_highlight_truth",
    ]
    events_by_lane: dict[str, list[dict[str, Any]]] = {
        lane: [] for lane in _MANAGER_COMMENT_HINT_LANE_KEYS
    }
    valid_context_ids: set[str] = set()
    valid_moment_ids: set[str] = set()

    for row in payload.get("context_range_candidates") or []:
        if not isinstance(row, dict) or row.get("schema_version") != COMMENT_CONTEXT_RANGE_SCHEMA_VERSION:
            continue
        candidate_id = _comment_hint_id(row.get("context_range_candidate_id"), "comment-context-")
        clock = _comment_hint_clock(row, duration)
        source_ref = _comment_hint_source_ref(row.get("source_anchor_ref"))
        if (
            not candidate_id
            or clock is None
            or not source_ref
            or row.get("confidence") != "weak"
            or row.get("axis_states") != {"activity": "unknown", "topic": "unknown"}
        ):
            continue
        adaptive = adaptive_rows.get(candidate_id)
        if not isinstance(adaptive, dict):
            continue
        event = _event(
            "comment_context_range",
            start_sec=clock[0],
            end_sec=clock[1],
            label=str(adaptive.get("label") or ""),
            role="supporting",
            confidence="low",
            evidence=[{"type": "comment_hint", "label": "약한 맥락 범위", "text": "다른 방송 신호로 확인해야 합니다."}],
            risk_flags=common_risks,
            source_refs=[{"type": "comment_temporal_hint", "candidate_id": candidate_id, "source_anchor_ref": source_ref}],
        )
        event.update(
            {
                "event_id": candidate_id,
                "context_range_candidate_id": candidate_id,
                "analysis_state": str(payload.get("analysis_state") or ""),
                "axis_states": {"activity": "unknown", "topic": "unknown"},
                "activity_hint": str(adaptive.get("activity_hint") or "unknown"),
                "topic_hint": str(adaptive.get("label") or ""),
                "content_form_hint": str(
                    adaptive.get("content_form_hint") or "unknown"
                ),
                "broadcast_profile_hint": str(
                    adaptive.get("broadcast_profile_hint") or "mixed_unknown"
                ),
                "confidence_band": str(
                    adaptive.get("confidence_band") or "unknown"
                ),
            }
        )
        events_by_lane["comment_context_range"].append(event)
        valid_context_ids.add(candidate_id)

    for row in payload.get("exact_moment_seeds") or []:
        if not isinstance(row, dict) or row.get("schema_version") != COMMENT_MOMENT_SEED_SCHEMA_VERSION:
            continue
        candidate_id = _comment_hint_id(row.get("exact_moment_seed_id"), "comment-moment-seed-")
        at_sec = _safe_float(row.get("at_sec"))
        source_ref = _comment_hint_source_ref(row.get("source_anchor_ref"))
        state = str(row.get("state") or "")
        if (
            not candidate_id
            or at_sec is None
            or not math.isfinite(at_sec)
            or at_sec < 0
            or at_sec >= duration
            or not source_ref
            or state != "point_hint_needs_positive_duration_refinement"
            or row.get("confidence") != "weak"
        ):
            continue
        event = _event(
            "comment_moment_seed",
            start_sec=at_sec,
            label="댓글이 가리킨 시각 씨앗",
            role="supporting",
            confidence="low",
            evidence=[{"type": "comment_hint", "label": "시각 점", "text": "아직 정확한 사건 구간이 아니며 양의 길이 보정이 필요합니다."}],
            risk_flags=[*common_risks, "point_hint_is_not_exact_moment"],
            source_refs=[{"type": "comment_temporal_hint", "candidate_id": candidate_id, "source_anchor_ref": source_ref}],
        )
        event.update(
            {
                "event_id": candidate_id,
                "exact_moment_seed_id": candidate_id,
                "state": state,
            }
        )
        events_by_lane["comment_moment_seed"].append(event)
        valid_moment_ids.add(candidate_id)

    for row in payload.get("highlight_story_window_candidates") or []:
        if not isinstance(row, dict) or row.get("schema_version") != COMMENT_STORY_WINDOW_SCHEMA_VERSION:
            continue
        candidate_id = _comment_hint_id(
            row.get("highlight_story_window_candidate_id"),
            "comment-story-seed-",
        )
        clock = _comment_hint_clock(row, duration)
        state = str(row.get("state") or "")
        moment_ref = _comment_hint_id(row.get("exact_moment_seed_ref"), "comment-moment-seed-")
        raw_context_refs = row.get("context_range_candidate_refs")
        context_refs = [
            ref
            for ref in (
                _comment_hint_id(value, "comment-context-")
                for value in (raw_context_refs or [])
            )
            if ref
        ]
        if (
            not candidate_id
            or clock is None
            or state != "candidate_bounds_from_neighbor_anchors"
            or row.get("confidence") != "weak"
            or moment_ref not in valid_moment_ids
            or not isinstance(raw_context_refs, list)
            or len(context_refs) != len(raw_context_refs)
            or any(ref not in valid_context_ids for ref in context_refs)
            or row.get("role_hints")
            != {
                "setup": "unknown",
                "event": "point_hint",
                "reaction": "unknown",
                "payoff": "unknown",
            }
        ):
            continue
        event = _event(
            "comment_story_window",
            start_sec=clock[0],
            end_sec=clock[1],
            label="댓글 주변 Story Window 후보",
            role="supporting",
            confidence="low",
            evidence=[{"type": "comment_hint", "label": "약한 Story Window", "text": "앞상황·사건·반응·마무리는 아직 확인 전입니다."}],
            risk_flags=common_risks,
            source_refs=[
                {
                    "type": "comment_temporal_hint",
                    "candidate_id": candidate_id,
                    "exact_moment_seed_ref": moment_ref,
                    "context_range_candidate_refs": context_refs,
                }
            ],
        )
        event.update(
            {
                "event_id": candidate_id,
                "highlight_story_window_candidate_id": candidate_id,
                "state": state,
                "exact_moment_seed_ref": moment_ref,
                "context_range_candidate_refs": context_refs,
                "role_hints": {
                    "setup": "unknown",
                    "event": "point_hint",
                    "reaction": "unknown",
                    "payoff": "unknown",
                },
            }
        )
        adaptive = adaptive_rows.get(context_refs[0]) if context_refs else None
        if isinstance(adaptive, dict):
            event.update(
                {
                    "activity_hint": str(
                        adaptive.get("activity_hint") or "unknown"
                    ),
                    "content_form_hint": str(
                        adaptive.get("content_form_hint") or "unknown"
                    ),
                    "broadcast_profile_hint": str(
                        adaptive.get("broadcast_profile_hint") or "mixed_unknown"
                    ),
                    "confidence_band": str(
                        adaptive.get("confidence_band") or "unknown"
                    ),
                }
            )
        events_by_lane["comment_story_window"].append(event)

    source_lane_event_counts = {
        lane: len(events_by_lane[lane])
        for lane in _MANAGER_COMMENT_HINT_LANE_KEYS
    }
    selected: list[dict[str, Any]] = []
    for lane in _MANAGER_COMMENT_HINT_LANE_KEYS:
        selected.extend(
            _spread_sample(events_by_lane[lane], lane_limits[lane], "start_sec")
        )
    lane_event_counts = {
        lane: len([event for event in selected if event.get("lane") == lane])
        for lane in _MANAGER_COMMENT_HINT_LANE_KEYS
    }
    hidden_lane_event_counts = {
        lane: max(0, source_lane_event_counts[lane] - lane_event_counts[lane])
        for lane in _MANAGER_COMMENT_HINT_LANE_KEYS
    }
    return selected, {
        **summary,
        "status": "present" if selected else analysis_state,
        "analysis_state": analysis_state,
        "event_count": len(selected),
        "max_event_count": total_budget,
        "source_event_count": sum(source_lane_event_counts.values()),
        "hidden_event_count": sum(hidden_lane_event_counts.values()),
        "source_lane_event_counts": source_lane_event_counts,
        "lane_event_counts": lane_event_counts,
        "hidden_lane_event_counts": hidden_lane_event_counts,
        "adaptive_presentation": adaptive_summary,
    }

def _context_shadow_ref(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return (
        text
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", text)
        else ""
    )

def _context_shadow_label(value: str | None) -> str | None:
    if value is None:
        return None
    if (
        re.match(r"^[A-Za-z]:[\\/]", value)
        or value.startswith(("/", "\\\\"))
        or re.search(r"(?:https?|file|ftp)://", value, re.IGNORECASE)
    ):
        raise ValueError("unsafe_context_shadow_label")
    return value

def _context_shadow_clock_within_duration(
    structure: ContextStructureV1,
    duration_sec: float,
) -> bool:
    clocks = [
        *(row.clock for row in structure.context_ranges),
        *(row.clock for row in structure.exact_moments),
        *(row.clock for row in structure.highlight_story_windows),
        *(row.clock for row in structure.legacy_selected_draft_ranges),
        *(row.clock for row in structure.unknown_gaps),
    ]
    return all(clock.end_sec <= duration_sec for clock in clocks)

def _context_shadow_range_links(
    payload: dict[str, Any],
) -> dict[tuple[str, str], dict[str, Any]]:
    links: dict[tuple[str, str], dict[str, Any]] = {}
    rows = payload.get("range_evidence_links")
    if not isinstance(rows, list):
        return links
    for row in rows:
        if not isinstance(row, dict):
            continue
        context_range_id = _context_shadow_ref(row.get("context_range_id"))
        axis = str(row.get("axis") or "")
        raw_refs = row.get("evidence_refs")
        if (
            not context_range_id
            or axis not in {"activity", "topic"}
            or not isinstance(raw_refs, list)
        ):
            continue
        evidence_refs = [
            ref
            for ref in (_context_shadow_ref(value) for value in raw_refs)
            if ref
        ]
        links[(context_range_id, axis)] = {
            "fusion_family_ref": _context_shadow_ref(row.get("fusion_family_ref")),
            "evidence_refs": evidence_refs,
        }
    return links

def _context_shadow_gap_links(
    payload: dict[str, Any],
) -> dict[tuple[str, float, float], dict[str, Any]]:
    links: dict[tuple[str, float, float], dict[str, Any]] = {}
    rows = payload.get("gap_evidence")
    if not isinstance(rows, list):
        return links
    for row in rows:
        if not isinstance(row, dict):
            continue
        axis = str(row.get("axis") or "")
        clock = row.get("clock") if isinstance(row.get("clock"), dict) else {}
        start = _safe_float(clock.get("start_sec"))
        end = _safe_float(clock.get("end_sec"))
        gap_ref = _context_shadow_ref(row.get("gap_ref"))
        claims = row.get("claims")
        if (
            axis not in {"activity", "topic"}
            or start is None
            or end is None
            or not gap_ref
            or not isinstance(claims, list)
        ):
            continue
        evidence_refs = sorted(
            {
                ref
                for claim in claims
                if isinstance(claim, dict)
                for ref in (
                    _context_shadow_ref(value)
                    for value in (
                        claim.get("evidence_refs")
                        if isinstance(claim.get("evidence_refs"), list)
                        else []
                    )
                )
                if ref
            }
        )
        links[(axis, start, end)] = {
            "gap_ref": gap_ref,
            "evidence_refs": evidence_refs,
        }
    return links

def _load_manager_context_shadow_events(
    video_no: str,
    work_dir: Path | None,
    *,
    max_events: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    summary = {
        "status": "not_analyzed",
        "manager_only": True,
        "public_payload": False,
        "event_count": 0,
        "activity_range_count": 0,
        "topic_range_count": 0,
        "unknown_gap_count": 0,
    }
    if not video_no or work_dir is None:
        return [], summary
    sidecar_path = work_dir / str(video_no) / _CONTEXT_TRANSITION_SHADOW_FILENAME
    if not sidecar_path.exists():
        return [], summary
    payload = _load_json(sidecar_path)
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version")
        != _CONTEXT_TRANSITION_SHADOW_SCHEMA_VERSION
        or payload.get("source_asset_id") != f"chzzk-{video_no}"
        or payload.get("source_clock_ref") != f"chzzk-vod-{video_no}"
    ):
        return [], {**summary, "status": "unavailable"}
    raw_duration = payload.get("source_duration_sec")
    duration = (
        float(raw_duration)
        if not isinstance(raw_duration, bool)
        and isinstance(raw_duration, (int, float))
        else None
    )
    if (
        duration is None
        or not math.isfinite(duration)
        or duration <= 0
        or not isinstance(payload.get("context_structure"), dict)
    ):
        return [], {**summary, "status": "unavailable"}
    try:
        structure = ContextStructureV1.from_dict(payload["context_structure"])
    except ContextStructureContractError:
        return [], {**summary, "status": "unavailable"}
    if not _context_shadow_clock_within_duration(structure, duration):
        return [], {**summary, "status": "unavailable"}
    try:
        range_labels = {
            str(row.context_range_id): (
                _context_shadow_label(row.activity),
                _context_shadow_label(row.topic),
            )
            for row in structure.context_ranges
        }
    except ValueError:
        return [], {**summary, "status": "unavailable"}

    range_links = _context_shadow_range_links(payload)
    gap_links = _context_shadow_gap_links(payload)
    state = structure.state.value
    common_risks = [
        "context_shadow_manager_only",
        "context_shadow_not_confirmed",
        "context_shadow_not_highlight_truth",
    ]
    events_by_lane: dict[str, list[dict[str, Any]]] = {
        lane: [] for lane in _MANAGER_CONTEXT_SHADOW_LANE_KEYS
    }
    for row in structure.context_ranges:
        context_range_id = str(row.context_range_id)
        activity, topic = range_labels[context_range_id]
        for axis, label, lane in (
            ("activity", activity, "context_activity_shadow"),
            ("topic", topic, "context_topic_shadow"),
        ):
            if label is None:
                continue
            link = range_links.get((context_range_id, axis), {})
            evidence_link_refs = list(link.get("evidence_refs") or [])
            source_ref = {
                "type": "context_transition_shadow",
                "context_range_id": context_range_id,
                "axis": axis,
                "evidence_refs": evidence_link_refs,
            }
            fusion_family_ref = str(link.get("fusion_family_ref") or "")
            if fusion_family_ref:
                source_ref["fusion_family_ref"] = fusion_family_ref
            event = _event(
                lane,
                start_sec=row.clock.start_sec,
                end_sec=row.clock.end_sec,
                label=label,
                role="supporting",
                confidence="low",
                evidence=[
                    {
                        "type": "context_shadow",
                        "label": "활동 축" if axis == "activity" else "주제 축",
                        "text": "자동 shadow 분석 후보이며 관리자 확정 전입니다.",
                    }
                ],
                risk_flags=common_risks,
                source_refs=[source_ref],
            )
            event.update(
                {
                    "context_range_id": context_range_id,
                    "axis": axis,
                    "state": state,
                    "evidence_link_refs": evidence_link_refs,
                }
            )
            events_by_lane[lane].append(event)

    for row in structure.unknown_gaps:
        for axis_value in row.axes:
            axis = axis_value.value
            link = gap_links.get(
                (axis, row.clock.start_sec, row.clock.end_sec),
                {},
            )
            evidence_link_refs = list(link.get("evidence_refs") or [])
            gap_ref = str(link.get("gap_ref") or "")
            source_ref = {
                "type": "context_transition_shadow",
                "axis": axis,
                "evidence_refs": evidence_link_refs,
            }
            if gap_ref:
                source_ref["gap_ref"] = gap_ref
            event = _event(
                "context_unknown_gap_shadow",
                start_sec=row.clock.start_sec,
                end_sec=row.clock.end_sec,
                label=(
                    "활동 맥락 미확인"
                    if axis == "activity"
                    else "주제 맥락 미확인"
                ),
                role="supporting",
                confidence="low",
                evidence=[
                    {
                        "type": "context_shadow",
                        "label": "미확인 구간",
                        "text": "신호가 부족해 이 축의 맥락을 정하지 않았습니다.",
                    }
                ],
                risk_flags=[*common_risks, "context_unknown_gap"],
                source_refs=[source_ref],
            )
            event.update(
                {
                    "axis": axis,
                    "state": state,
                    "gap_ref": gap_ref,
                    "evidence_link_refs": evidence_link_refs,
                }
            )
            events_by_lane["context_unknown_gap_shadow"].append(event)

    total_budget = min(
        _MAX_MANAGER_CONTEXT_SHADOW_EVENTS,
        max(0, max_events // 5),
    )
    if max_events >= len(_MANAGER_CONTEXT_SHADOW_LANE_KEYS):
        total_budget = max(
            len(_MANAGER_CONTEXT_SHADOW_LANE_KEYS),
            total_budget,
        )
    base_limit, extra = divmod(
        total_budget,
        len(_MANAGER_CONTEXT_SHADOW_LANE_KEYS),
    )
    selected: list[dict[str, Any]] = []
    for index, lane in enumerate(_MANAGER_CONTEXT_SHADOW_LANE_KEYS):
        limit = base_limit + (1 if index < extra else 0)
        selected.extend(_spread_sample(events_by_lane[lane], limit, "start_sec"))
    lane_counts = {
        lane: len([event for event in selected if event.get("lane") == lane])
        for lane in _MANAGER_CONTEXT_SHADOW_LANE_KEYS
    }
    return selected, {
        **summary,
        "status": "present" if selected else state,
        "analysis_state": state,
        "event_count": len(selected),
        "max_event_count": total_budget,
        "activity_range_count": lane_counts["context_activity_shadow"],
        "topic_range_count": lane_counts["context_topic_shadow"],
        "unknown_gap_count": lane_counts["context_unknown_gap_shadow"],
    }
