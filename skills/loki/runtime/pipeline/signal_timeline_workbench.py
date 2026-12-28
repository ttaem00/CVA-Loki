"""Admin-only Signal Timeline Workbench helpers.

The workbench is a local inspection payload. It reads existing report metadata
and optional work sidecars, then builds compact candidate lanes for the report
admin UI. It does not mutate report HTML, prompt inputs, or public metadata.
"""

from __future__ import annotations

import re

from pathlib import Path

from typing import Any

from .context_structure.adaptive_context_ranges import build_adaptive_context_ranges

from .live_context_signal import SCHEMA_VERSION as LIVE_CONTEXT_SCHEMA_VERSION

from .visual_scene_signal import SCHEMA_VERSION as VISUAL_SCENE_SCHEMA_VERSION

from .signal_timeline_workbench_core import DRAFT_SCHEMA_VERSION, SCHEMA_VERSION, _DRAFT_ACTION_LABELS, _LANE_LABELS, _MANAGER_COMMENT_HINT_LANE_KEYS, _MANAGER_CONTEXT_SHADOW_LANE_KEYS, _MAX_MANAGER_COMMENT_HINT_EVENTS, _MAX_MANAGER_CONTEXT_SHADOW_EVENTS, _MAX_VISUAL_SCENE_EVENTS, _ROLE_LABELS, _chat_message_sec, _chat_message_text, _load_chat_messages, _load_json, _metadata_events, _spread_sample

from .signal_timeline_workbench_manager_signals import _adaptive_chat_buckets, _adaptive_multisignal_events, _adaptive_subtitle_buckets, _load_manager_chat_density_buckets, _load_manager_comment_hint_events, _load_manager_context_shadow_events, _merge_chat_buckets

from .signal_timeline_workbench_lanes import _annotate_live_context_default_influence, _chat_bucket_reaction_events, _chat_context_index, _chat_coverage_summary, _chat_events, _emoticon_reaction_events, _estimate_duration_sec, _explicit_duration_sec, _lane_summary, _live_context_diagnostic, _live_context_events, _load_asr_segments, _load_live_context_rows, _load_visual_scene_rows, _prepare_live_context_rows, _sort_events, _subtitle_context_index, _subtitle_events_from_segments, _visual_scene_events, validate_signal_timeline_lane_contract

def draft_sidecar_path(draft_dir: str | Path, base: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(base or "").strip()) or "unknown"
    return Path(draft_dir) / f"{safe}_selected_ranges_draft.json"

def default_selected_ranges_draft(base: str = "") -> dict[str, Any]:
    return {
        "schema_version": DRAFT_SCHEMA_VERSION,
        "base": str(base or ""),
        "selected_ranges": [],
    }

def load_selected_ranges_draft(draft_dir: str | Path, base: str) -> dict[str, Any]:
    path = draft_sidecar_path(draft_dir, base)
    data = _load_json(path)
    if not isinstance(data, dict) or data.get("schema_version") != DRAFT_SCHEMA_VERSION:
        return default_selected_ranges_draft(base)
    ranges = data.get("selected_ranges")
    if not isinstance(ranges, list):
        data["selected_ranges"] = []
    return data

def build_signal_timeline_workbench(
    meta: dict[str, Any],
    *,
    base: str = "",
    work_dir: str | Path | None = None,
    draft_dir: str | Path | None = None,
    max_events: int = 180,
    include_manager_comment_hints: bool = False,
    include_manager_context_shadow: bool = False,
    chats: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    video_no = str(meta.get("video_no") or "").strip() if isinstance(meta, dict) else ""
    work_path = Path(work_dir) if work_dir is not None else None
    resolved_chats = chats if chats is not None else _load_chat_messages(video_no, work_path)
    chats = resolved_chats if resolved_chats is not None else []
    live_context_rows = _load_live_context_rows(meta if isinstance(meta, dict) else {}, video_no, work_path)
    asr_segments = _load_asr_segments(video_no, work_path)
    subtitles = _subtitle_context_index(asr_segments)

    raw_chat_buckets = _chat_context_index(chats, max_buckets=None)
    density_buckets, density_summary = (
        _load_manager_chat_density_buckets(video_no, work_path)
        if include_manager_comment_hints or include_manager_context_shadow
        else (
            [],
            {
                "status": "disabled",
                "manager_only": True,
                "public_payload": False,
                "raw_chat_text_included": False,
                "raw_author_included": False,
                "bucket_count": 0,
            },
        )
    )
    chat_buckets = _merge_chat_buckets(raw_chat_buckets, density_buckets)
    metadata_events = _metadata_events(meta if isinstance(meta, dict) else {})
    private_timetable_events = [
        row
        for row in metadata_events
        if "private_rewritten_timetable_anchor" in {
            str(value) for value in (row.get("risk_flags") or [])
        }
    ]
    private_timetable_row_ids = {id(row) for row in private_timetable_events}
    base_events = [
        *[
            row
            for row in metadata_events
            if id(row) not in private_timetable_row_ids
        ],
        *_chat_events(meta if isinstance(meta, dict) else {}, chats),
        *_chat_bucket_reaction_events(chat_buckets, source_video_id=video_no),
        *_emoticon_reaction_events(chats),
        *_subtitle_events_from_segments(asr_segments, video_no=video_no),
    ]
    duration_meta = meta if isinstance(meta, dict) else {}
    explicit_duration_sec = _explicit_duration_sec(duration_meta)
    duration_before_live_sec = explicit_duration_sec
    if duration_before_live_sec is None:
        duration_before_live_sec = _estimate_duration_sec(duration_meta, base_events, subtitles, chat_buckets)
    visual_scene_rows = _load_visual_scene_rows(
        duration_meta,
        video_no,
        work_path,
        duration_sec=explicit_duration_sec,
    )
    live_context_rows, live_context_scoring_rows, live_context_limits = _prepare_live_context_rows(
        live_context_rows,
        duration_sec=duration_before_live_sec,
    )
    scored_live_context_rows, live_context_influence = _annotate_live_context_default_influence(
        live_context_scoring_rows or live_context_rows,
        base_events=base_events,
        subtitles=subtitles,
        chat_buckets=chat_buckets,
    )
    scored_live_context_by_id = {
        str(row.get("event_id") or ""): row
        for row in scored_live_context_rows
        if row.get("event_id")
    }
    live_context_rows = [
        scored_live_context_by_id.get(str(row.get("event_id") or ""), row)
        for row in live_context_rows
    ]
    displayed_live_context_ids = {
        str(row.get("event_id") or "")
        for row in live_context_rows
        if row.get("event_id")
    }
    ranked_hidden_rows = [
        row for row in scored_live_context_rows
        if row.get("default_influence_candidate")
        and row.get("event_id")
        and str(row.get("event_id") or "") not in displayed_live_context_ids
    ]
    live_context_rows = [*live_context_rows, *ranked_hidden_rows]
    live_context_diagnostics = list(live_context_limits["diagnostics"])
    if live_context_influence["time_mapping_uncertain_count"]:
        live_context_diagnostics.append(
            _live_context_diagnostic(
                "time_mapping_uncertain",
                "시간 연결 불확실: 라이브 시각을 VOD 경과 시간으로 바꾸지 못한 행은 요약 후보에서 제외했습니다.",
                count=live_context_influence["time_mapping_uncertain_count"],
            )
        )
    live_context_events = _live_context_events(live_context_rows)
    adaptive_comment_hint_events: list[dict[str, Any]] = []
    comment_hint_events: list[dict[str, Any]] = []
    comment_hint_summary: dict[str, Any] = {}
    if include_manager_comment_hints:
        adaptive_comment_max_events = _MAX_MANAGER_COMMENT_HINT_EVENTS * 2
        (
            adaptive_comment_hint_events,
            adaptive_comment_hint_summary,
        ) = _load_manager_comment_hint_events(
            video_no,
            work_path,
            max_events=adaptive_comment_max_events,
        )
        if max_events == adaptive_comment_max_events:
            comment_hint_events = adaptive_comment_hint_events
            comment_hint_summary = adaptive_comment_hint_summary
        else:
            (
                comment_hint_events,
                comment_hint_summary,
            ) = _load_manager_comment_hint_events(
                video_no,
                work_path,
                max_events=max_events,
            )
    adaptive_context_shadow_events: list[dict[str, Any]] = []
    context_shadow_events: list[dict[str, Any]] = []
    context_shadow_summary: dict[str, Any] = {}
    if include_manager_context_shadow:
        adaptive_context_max_events = _MAX_MANAGER_CONTEXT_SHADOW_EVENTS * 5
        (
            adaptive_context_shadow_events,
            adaptive_context_shadow_summary,
        ) = _load_manager_context_shadow_events(
            video_no,
            work_path,
            max_events=adaptive_context_max_events,
        )
        if max_events == adaptive_context_max_events:
            context_shadow_events = adaptive_context_shadow_events
            context_shadow_summary = adaptive_context_shadow_summary
        else:
            (
                context_shadow_events,
                context_shadow_summary,
            ) = _load_manager_context_shadow_events(
                video_no,
                work_path,
                max_events=max_events,
            )
    adaptive_subtitles = _adaptive_subtitle_buckets(subtitles)
    adaptive_chat = _adaptive_chat_buckets(chat_buckets)
    adaptive_workbench_events = _adaptive_multisignal_events(
        duration_meta,
        visual_scene_rows=visual_scene_rows,
        live_context_events=live_context_events,
        context_shadow_events=adaptive_context_shadow_events,
    )
    duration_sec = (
        explicit_duration_sec
        if explicit_duration_sec is not None
        else _estimate_duration_sec(
            duration_meta,
            [
                *adaptive_workbench_events,
                *adaptive_comment_hint_events,
            ],
            adaptive_subtitles,
            adaptive_chat,
        )
    )
    visual_scene_max_events = min(
        _MAX_VISUAL_SCENE_EVENTS,
        max(1, max_events // 5),
    )
    visual_scene_events = _visual_scene_events(
        visual_scene_rows,
        max_rows=visual_scene_max_events,
    )
    events = _sort_events([*base_events, *live_context_events, *visual_scene_events], max_events=max_events)
    manager_only_events = [*comment_hint_events, *context_shadow_events]
    if manager_only_events:
        retained = _spread_sample(
            events,
            max(0, max_events - len(manager_only_events)),
            "start_sec",
        )
        events = _sort_events(
            [*retained, *manager_only_events],
            max_events=max_events,
        )
    if private_timetable_events:



        events = _sort_events(
            [*events, *private_timetable_events],
            max_events=len(events) + len(private_timetable_events),
        )
    adaptive_context_ranges: dict[str, Any] = {}
    if include_manager_comment_hints or include_manager_context_shadow:
        try:
            adaptive_context_ranges = build_adaptive_context_ranges(
                source_asset_id=f"chzzk-{video_no}" if video_no else "chzzk-unknown",
                source_clock_ref=f"chzzk-vod-{video_no}" if video_no else "chzzk-vod-unknown",
                source_duration_sec=duration_sec,
                workbench_events=adaptive_workbench_events,
                subtitle_buckets=adaptive_subtitles,
                chat_buckets=adaptive_chat,
                comment_context_events=[
                    row
                    for row in adaptive_comment_hint_events
                    if str(row.get("lane") or "") == "comment_context_range"
                ],
                provider_enabled=bool(
                    (meta if isinstance(meta, dict) else {}).get(
                        "adaptive_context_ruptures_enabled"
                    )
                ),
            )
        except ValueError as exc:
            adaptive_context_ranges = {
                "schema_version": "adaptive_context_ranges.v1",
                "rule_version": "adaptive_context_ranges_rules.v2",
                "source_asset_id": f"chzzk-{video_no}" if video_no else "chzzk-unknown",
                "source_clock_ref": f"chzzk-vod-{video_no}" if video_no else "chzzk-vod-unknown",
                "source_duration_sec": duration_sec,
                "bucket_sec": 30,
                "analysis_state": (
                    "analysis_failed"
                    if str(exc) != "invalid_zero_duration"
                    else "invalid_zero_duration_moment"
                ),
                "policy": {
                    "manager_only": True,
                    "public_payload": False,
                    "ranking_or_default_changed": False,
                    "manager_manual_intervals_required": False,
                },
                "provider_receipt": {
                    "schema_version": "ruptures_boundary_receipt.v1",
                    "provider": "ruptures",
                    "provider_version": "lazy",
                    "status": "unavailable",
                    "reason": "builder_failure",
                    "boundary_bucket_indexes": [],
                    "provenance": "deterministic_fallback",
                },
                "ranges": [],
                "unknown_gaps": [],
                "summary": {
                    "range_count": 0,
                    "parent_range_count": 0,
                    "child_range_count": 0,
                    "unknown_gap_count": 0,
                },
            }
    chat_coverage = _chat_coverage_summary(chats, duration_sec)
    if resolved_chats is not None and not chats:
        chat_coverage = {"status": "present", "message_count": 0}
    audio_waveform = duration_meta.get("audio_waveform")
    draft = (
        load_selected_ranges_draft(draft_dir, base)
        if draft_dir is not None and base
        else default_selected_ranges_draft(base)
    )
    lanes = _lane_summary(
        events,
        has_audio_waveform=isinstance(audio_waveform, dict) and bool(audio_waveform.get("samples")),
        has_chat_buckets=bool(chat_buckets),
        include_manager_comment_hints=include_manager_comment_hints,
        include_manager_context_shadow=include_manager_context_shadow,
    )
    active_lane_labels = {
        key: label
        for key, label in _LANE_LABELS.items()
        if (
            (include_manager_comment_hints or key not in _MANAGER_COMMENT_HINT_LANE_KEYS)
            and (
                include_manager_context_shadow
                or key not in _MANAGER_CONTEXT_SHADOW_LANE_KEYS
            )
        )
    }
    workbench = {
        "schema_version": SCHEMA_VERSION,
        "video_no": video_no,
        "base": str(base or ""),
        "duration_sec": duration_sec,
        **({"audio_waveform": audio_waveform} if isinstance(audio_waveform, dict) else {}),
        "lanes": lanes,
        "events": events,
        "context_index": {
            "subtitles": subtitles,
            "chat_buckets": _spread_sample(chat_buckets, 2400, "start_sec"),
            **(
                {"chat_density_signal": density_summary}
                if include_manager_comment_hints or include_manager_context_shadow
                else {}
            ),
            "limits": {
                "subtitle_count": len(subtitles),
                "chat_bucket_count": len(chat_buckets),
                "live_context_count": len(live_context_rows),
                "live_context_event_count": len(live_context_events),
                "visual_scene_count": len(visual_scene_rows),
                "visual_scene_event_count": len([event for event in events if event.get("lane") == "visual_scene"]),
                **live_context_limits,
            },
        },
        "selected_ranges_draft": draft,
        **(
            {"adaptive_context_ranges": adaptive_context_ranges}
            if adaptive_context_ranges
            else {}
        ),
        "summary": {
            "lane_count": len(lanes),
            "event_count": len(events),
            "duration_sec": duration_sec,
            "subtitle_context_count": len(subtitles),
            "chat_bucket_count": len(chat_buckets),
            "chat_coverage": chat_coverage,
            **(
                {"chat_density_signal": density_summary}
                if include_manager_comment_hints or include_manager_context_shadow
                else {}
            ),
            "live_context": {
                "status": (
                    "present"
                    if live_context_events
                    else "unavailable"
                    if live_context_rows
                    else "missing"
                ),
                "count": len(live_context_rows),
                "event_count": len(live_context_events),
                "schema_version": LIVE_CONTEXT_SCHEMA_VERSION,
                "missing_is_fail_open": True,
                "unavailable_count": live_context_limits["unavailable_count"],
                "quarantined_count": live_context_limits["quarantined_count"],
                "sample_input_count": live_context_limits["sample_input_count"],
                "sample_used_count": live_context_limits["sample_used_count"],
                "sample_deduped_count": live_context_limits["sample_deduped_count"],
                "sample_capped_count": live_context_limits["sample_capped_count"],
                **live_context_influence,
                "diagnostics": live_context_diagnostics,
            },
            "visual_scene": {
                "status": (
                    "present"
                    if any(event.get("lane") == "visual_scene" for event in events)
                    else "unavailable"
                    if visual_scene_rows
                    else "missing"
                ),
                "count": len(visual_scene_rows),
                "event_count": len([event for event in events if event.get("lane") == "visual_scene"]),
                "schema_version": VISUAL_SCENE_SCHEMA_VERSION,
                "missing_is_fail_open": True,
                "candidate_only": True,
                "raw_frame_included": False,
                "raw_ocr_text_included": False,
                "quarantined_count": len([
                    row for row in visual_scene_rows
                    if str(row.get("status") or "") in {"outside_vod_duration", "time_unmapped"}
                ]),
                "unavailable_count": len([
                    row for row in visual_scene_rows
                    if str(row.get("status") or "") == "sidecar_unreadable"
                ]),
            },
            **({"manager_comment_hints": comment_hint_summary} if include_manager_comment_hints else {}),
            **(
                {"manager_context_shadow": context_shadow_summary}
                if include_manager_context_shadow
                else {}
            ),
            **(
                {
                    "adaptive_context_ranges": {
                        "analysis_state": str(adaptive_context_ranges.get("analysis_state") or "not_analyzed"),
                        "range_count": int(adaptive_context_ranges.get("summary", {}).get("range_count") or 0),
                        "parent_range_count": int(adaptive_context_ranges.get("summary", {}).get("parent_range_count") or 0),
                        "child_range_count": int(adaptive_context_ranges.get("summary", {}).get("child_range_count") or 0),
                        "unknown_gap_count": int(adaptive_context_ranges.get("summary", {}).get("unknown_gap_count") or 0),
                    }
                }
                if adaptive_context_ranges
                else {}
            ),
            "selected_range_count": len(draft.get("selected_ranges") or []),
            "available_lane_keys": [lane["key"] for lane in lanes],
            "role_note": "검토 후보/보조 신호/요약에 반영됨은 관리자 검토용 표시이며 방송 사실 확정이 아닙니다.",
        },
        "labels": {
            "lanes": active_lane_labels,
            "roles": _ROLE_LABELS,
            "actions": _DRAFT_ACTION_LABELS,
        },
    }
    workbench["summary"]["lane_contract"] = validate_signal_timeline_lane_contract(workbench)
    return workbench
