"""Live context, visual scene, chat/subtitle lanes, and nearby evidence builders."""

from __future__ import annotations

import math

import sys

from bisect import bisect_left, bisect_right

from pathlib import Path

from typing import Any

from .asr_segments import AsrSegmentsError, parse_srt_segments

from .chat_emoticons import (
    CHAT_MODE_REACTION_HEAVY,
    aggregate_emoticon_windows,
    classify_emoticon_windows,
)

from .live_context_signal import (
    SCHEMA_VERSION as LIVE_CONTEXT_SCHEMA_VERSION,
    load_live_context_signals,
    normalize_live_context_signals,
)

from .scene_signal_contract import lane_empty_reasons, validate_lane_payload

from .signal_timeline_workbench_core import _LANE_LABELS, _MAX_LIVE_CONTEXT_SAMPLE_EVENTS, _MAX_VISUAL_SCENE_EVENTS, _MANAGER_COMMENT_HINT_LANE_KEYS, _MANAGER_CONTEXT_SHADOW_LANE_KEYS, _OVERVIEW_LANE_KEYS, _REACTION_SIGNAL_ALIASES, _canonical_event_lane, _clip_text, _event, _event_id, _load_json, _parse_srt_segments_lenient, _safe_float, _safe_int, _spread_sample, _stable_source_identity_key

from .visual_scene_signal import SCHEMA_VERSION as VISUAL_SCENE_SCHEMA_VERSION, load_visual_scene_signals, normalize_visual_scene_signals

def _facade():
    return sys.modules.get("pipeline.signal_timeline_workbench") or sys.modules[__name__]

def _load_live_context_rows(meta: dict[str, Any], video_no: str, work_dir: Path | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    meta_rows = meta.get("live_context_signals") if isinstance(meta, dict) else None
    if isinstance(meta_rows, list):
        rows.extend(row for row in meta_rows if isinstance(row, dict))
    elif isinstance(meta_rows, dict):
        items = meta_rows.get("items")
        if isinstance(items, list):
            rows.extend(row for row in items if isinstance(row, dict))
    if video_no and work_dir is not None:
        for name in ("live_context_signal.jsonl", "live_context_signal.json"):
            path = work_dir / str(video_no) / name
            if path.is_file():
                rows.extend(load_live_context_signals(path))
    return normalize_live_context_signals(rows)

def _load_visual_scene_rows(
    meta: dict[str, Any],
    video_no: str,
    work_dir: Path | None,
    *,
    duration_sec: float | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    meta_rows = meta.get("visual_scene_signals") if isinstance(meta, dict) else None
    if isinstance(meta_rows, list):
        rows.extend(row for row in meta_rows if isinstance(row, dict))
    elif isinstance(meta_rows, dict):
        found_items = False
        for key in ("signals", "items", "rows", "events"):
            items = meta_rows.get(key)
            if isinstance(items, list):
                rows.extend(row for row in items if isinstance(row, dict))
                found_items = True
                break
        if not found_items:
            rows.append(meta_rows)
    if video_no and work_dir is not None:
        for name in ("visual_scene_signal.jsonl", "visual_scene_signal.json"):
            path = work_dir / str(video_no) / name
            if path.is_file():
                rows.extend(load_visual_scene_signals(path))
    return normalize_visual_scene_signals(rows, video_no=video_no, duration_sec=duration_sec)

def _live_context_diagnostic(code: str, message: str, *, count: int = 1) -> dict[str, Any]:
    return {"code": code, "message": message, "count": count}

def _near_live_context_content(
    elapsed: float,
    *,
    base_events: list[dict[str, Any]],
    subtitles: list[dict[str, Any]],
    chat_buckets: list[dict[str, Any]],
    radius_sec: int = 300,
) -> list[str]:
    nearby: set[str] = set()

    def near(row: dict[str, Any]) -> bool:
        start = _safe_float(row.get("start_sec"), row.get("sec"))
        end = _safe_float(row.get("end_sec"), start)
        if start is None:
            return False
        if end is None:
            end = start
        return (start - radius_sec) <= elapsed <= (end + radius_sec)

    for event in base_events:
        lane = str(event.get("lane") or "")
        if lane in {"existing_segments", "highlight", "audio_peak", "viewer_clip", "comment_replay"} and near(event):
            nearby.add(lane)
    if any(near(row) for row in subtitles):
        nearby.add("subtitle_density")
    if any(near(row) and (_safe_int(row.get("count"), 0) or 0) > 0 for row in chat_buckets):
        nearby.add("chat_density")
    return sorted(nearby)

def _viewer_peak_reason_sets(rows: list[dict[str, Any]]) -> dict[str, set[str]]:
    samples = [
        row for row in rows
        if str(row.get("event_type") or "") in {"viewer_count_sample", "viewer_count_spike"}
        and str(row.get("fetch_status") or "") not in {
            "outside_vod_duration",
            "malformed_sidecar",
            "sidecar_unreadable",
        }
        and _safe_float(row.get("elapsed_sec")) is not None
        and _safe_int(row.get("viewer_count")) is not None
    ]
    if not samples:
        return {}
    samples.sort(key=lambda row: (_safe_float(row.get("elapsed_sec"), 0.0) or 0.0, str(row.get("event_id") or "")))
    max_count = max(_safe_int(row.get("viewer_count"), 0) or 0 for row in samples)
    reasons_by_id: dict[str, set[str]] = {}

    def add(row: dict[str, Any], reason: str) -> None:
        event_id = str(row.get("event_id") or "")
        if event_id:
            reasons_by_id.setdefault(event_id, set()).add(reason)

    sample_points = [
        (
            _safe_float(row.get("elapsed_sec"), 0.0) or 0.0,
            _safe_int(row.get("viewer_count"), 0) or 0,
            row,
        )
        for row in samples
    ]
    for index, (elapsed, count, row) in enumerate(sample_points):
        if count == max_count:
            add(row, "stream_max")
        previous: list[int] = []
        for previous_elapsed, previous_count, _previous_row in reversed(sample_points[:index]):
            delta = elapsed - previous_elapsed
            if delta > 600:
                break
            if delta >= 300:
                previous.append(previous_count)
        if previous:
            baseline = max(previous)
            if count - baseline >= max(100, int(baseline * 0.2)):
                add(row, "rolling_jump")
        nearby_counts: list[int] = []
        for nearby_elapsed, nearby_count, _nearby_row in sample_points[max(0, index - 8):index]:
            if elapsed - nearby_elapsed <= 300:
                nearby_counts.append(nearby_count)
        for nearby_elapsed, nearby_count, _nearby_row in sample_points[index + 1:index + 9]:
            if nearby_elapsed - elapsed > 300:
                break
            nearby_counts.append(nearby_count)
        if count >= int(max_count * 0.9) and any(value >= int(count * 0.85) for value in nearby_counts):
            add(row, "sustained_peak")

    selected: dict[str, set[str]] = {}
    for row in sorted(samples, key=lambda item: -(_safe_int(item.get("viewer_count"), 0) or 0)):
        event_id = str(row.get("event_id") or "")
        if event_id not in reasons_by_id:
            continue
        reasons = reasons_by_id[event_id]
        if "rolling_jump" not in reasons or not ({"stream_max", "sustained_peak"} & reasons):
            continue
        elapsed = _safe_float(row.get("elapsed_sec"), 0.0) or 0.0
        if any(
            abs(elapsed - (_safe_float(chosen.get("elapsed_sec"), 0.0) or 0.0)) <= 300
            for chosen in samples
            if str(chosen.get("event_id") or "") in selected
        ):
            reasons_by_id[event_id].add("cooldown_deduped_peak")
            continue
        selected[event_id] = reasons_by_id[event_id]
    return selected

def _annotate_live_context_default_influence(
    rows: list[dict[str, Any]],
    *,
    base_events: list[dict[str, Any]],
    subtitles: list[dict[str, Any]],
    chat_buckets: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    peak_reasons = _viewer_peak_reason_sets(rows)
    annotated: list[dict[str, Any]] = []
    influence_count = 0
    viewer_peak_candidate_count = 0
    title_candidate_count = 0
    uncertain_count = 0
    for raw_row in rows:
        row = dict(raw_row)
        elapsed = _safe_float(row.get("elapsed_sec"))
        event_type = str(row.get("event_type") or "")
        fetch_status = str(row.get("fetch_status") or "")
        if event_type == "metadata_unavailable" or fetch_status in {
            "outside_vod_duration",
            "malformed_sidecar",
            "sidecar_unreadable",
        }:
            row["default_influence_candidate"] = False
            row["default_influence_reasons"] = [fetch_status or "metadata_unavailable"]
            annotated.append(row)
            continue
        if elapsed is None:
            row["default_influence_candidate"] = False
            row["default_influence_reason"] = "time_mapping_uncertain"
            uncertain_count += 1
            annotated.append(row)
            continue
        if event_type == "live_title_change":
            row["default_influence_candidate"] = True
            row["default_influence_weight"] = "strong_split_candidate"
            row["default_influence_reasons"] = ["title_change", "elapsed_time_mapped"]
            title_candidate_count += 1
            influence_count += 1
        elif event_type in {"viewer_count_sample", "viewer_count_spike"}:
            reasons = sorted(peak_reasons.get(str(row.get("event_id") or ""), set()))
            nearby = _near_live_context_content(
                elapsed,
                base_events=base_events,
                subtitles=subtitles,
                chat_buckets=chat_buckets,
            )
            if reasons and nearby:
                row["event_type"] = "viewer_count_spike"
                row["label"] = f"시청자 급증: {_safe_int(row.get('viewer_count'), 0) or 0:,}명"
                row["default_influence_candidate"] = True
                row["default_influence_weight"] = "attention_candidate_needs_content_evidence"
                row["default_influence_reasons"] = [*reasons, "nearby_content_evidence"]
                row["nearby_content_evidence"] = nearby
                viewer_peak_candidate_count += 1
                influence_count += 1
            else:
                row["default_influence_candidate"] = False
                row["default_influence_reasons"] = reasons or ["not_ranked_peak"]
                if not nearby:
                    row["default_influence_reasons"] = [*row["default_influence_reasons"], "nearby_content_evidence_missing"]
        annotated.append(row)
    return annotated, {
        "default_influence_candidate_count": influence_count,
        "title_split_candidate_count": title_candidate_count,
        "viewer_peak_candidate_count": viewer_peak_candidate_count,
        "time_mapping_uncertain_count": uncertain_count,
    }

def _prepare_live_context_rows(
    rows: list[dict[str, Any]],
    *,
    duration_sec: float = 0.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    prepared_all: list[dict[str, Any]] = []
    prepared_display: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    sample_seen: set[int] = set()
    sample_input_count = 0
    sample_used_count = 0
    sample_deduped_count = 0
    sample_capped_count = 0
    quarantined_count = 0
    unavailable_count = 0

    for raw_row in rows:
        row = dict(raw_row)
        event_type = str(row.get("event_type") or "")
        fetch_status = str(row.get("fetch_status") or "")
        risk_flags = [str(flag) for flag in (row.get("risk_flags") or []) if flag]
        elapsed = _safe_float(row.get("elapsed_sec"))

        if event_type == "metadata_unavailable" or fetch_status in {"malformed_sidecar", "sidecar_unreadable"}:
            unavailable_count += 1
            row["risk_flags"] = sorted(set([*risk_flags, "live_context_unavailable_visible"]))
            prepared_all.append(row)
            prepared_display.append(row)
            continue

        if elapsed is not None and (elapsed < 0 or (duration_sec > 0 and elapsed > duration_sec)):
            quarantined_count += 1
            row["fetch_status"] = "outside_vod_duration"
            row["risk_flags"] = sorted(set([*risk_flags, "live_context_outside_vod_duration"]))
            prepared_all.append(row)
            prepared_display.append(row)
            continue

        if event_type == "viewer_count_sample":
            sample_input_count += 1
            bucket = int((elapsed or 0) // 60) if elapsed is not None else -1
            if bucket in sample_seen:
                sample_deduped_count += 1
                prepared_all.append(row)
                continue
            if sample_used_count >= _MAX_LIVE_CONTEXT_SAMPLE_EVENTS:
                sample_capped_count += 1
                prepared_all.append(row)
                continue
            sample_seen.add(bucket)
            sample_used_count += 1

        prepared_all.append(row)
        prepared_display.append(row)

    if unavailable_count:
        diagnostics.append(
            _live_context_diagnostic(
                "unavailable_sidecar",
                "라이브 맥락 파일을 읽을 수 없어 수집 안 됨으로 표시했습니다.",
                count=unavailable_count,
            )
        )
    if quarantined_count:
        diagnostics.append(
            _live_context_diagnostic(
                "outside_vod_duration",
                "라이브 맥락 시간이 VOD 길이 밖이라 요약 후보에서 제외했습니다.",
                count=quarantined_count,
            )
        )
    if sample_deduped_count:
        diagnostics.append(
            _live_context_diagnostic(
                "sample_deduped",
                "같은 1분 구간의 시청자 수 샘플은 하나만 남겼습니다.",
                count=sample_deduped_count,
            )
        )
    if sample_capped_count:
        diagnostics.append(
            _live_context_diagnostic(
                "sample_capped",
                "시청자 수 샘플이 많아 다른 근거를 밀어내지 않도록 일부만 표시했습니다.",
                count=sample_capped_count,
            )
        )

    return prepared_display, prepared_all, {
        "input_count": len(rows),
        "prepared_count": len(prepared_display),
        "sample_input_count": sample_input_count,
        "sample_used_count": sample_used_count,
        "sample_deduped_count": sample_deduped_count,
        "sample_capped_count": sample_capped_count,
        "quarantined_count": quarantined_count,
        "unavailable_count": unavailable_count,
        "diagnostics": diagnostics,
    }

def _live_context_events(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for row in rows:
        elapsed = _safe_float(row.get("elapsed_sec"))
        event_type = str(row.get("event_type") or "")
        fetch_status = str(row.get("fetch_status") or "")
        if event_type == "metadata_unavailable" or fetch_status in {
            "malformed_sidecar",
            "sidecar_unreadable",
            "outside_vod_duration",
        }:
            continue
        if elapsed is None:
            continue
        label = str(row.get("label") or "라이브 맥락")
        evidence_bits: list[str] = []
        if row.get("viewer_count_bucket") and row.get("viewer_count_bucket") != "unavailable":
            evidence_bits.append(f"시청자 구간 {row.get('viewer_count_bucket')}")
        if row.get("title_current_sanitized"):
            evidence_bits.append(f"제목 {row.get('title_current_sanitized')}")
        if row.get("default_influence_candidate"):
            evidence_bits.append("요약 반영 후보")
        nearby = row.get("nearby_content_evidence") if isinstance(row.get("nearby_content_evidence"), list) else []
        if nearby:
            evidence_bits.append("근처 근거 " + ", ".join(str(item) for item in nearby[:4]))
        if row.get("fetch_status") and row.get("fetch_status") != "ok":
            evidence_bits.append(f"수집 상태 {row.get('fetch_status')}")
        events.append(
            _event(
                "live_context",
                start_sec=elapsed,
                label=label,
                role="candidate" if row.get("default_influence_candidate") else "supporting",
                confidence=row.get("confidence") or "medium",
                evidence=[
                    {
                        "type": "live_context_signal",
                        "label": "방송 제목/시청자 변화",
                        "text": _clip_text(" · ".join(evidence_bits) or "라이브 공개 메타데이터 변화", 220),
                    }
                ],
                risk_flags=[
                    *(row.get("risk_flags") or []),
                    "live_context_supporting_signal_not_truth",
                    *([] if row.get("default_influence_candidate") else ["live_context_not_default_influence_candidate"]),
                ],
                source_refs=[
                    {
                        "type": "live_context_signal.v1",
                        "schema_version": LIVE_CONTEXT_SCHEMA_VERSION,
                        "event_type": event_type,
                        "source": row.get("source") or "",
                        "privacy_class": row.get("privacy_class") or "public_metadata",
                        "default_influence_candidate": bool(row.get("default_influence_candidate")),
                        "default_influence_weight": row.get("default_influence_weight") or "",
                        "default_influence_reasons": row.get("default_influence_reasons") or [],
                        "nearby_content_evidence": nearby,
                    }
                ],
            )
        )
    return events

def _visual_scene_event_rows(rows: list[dict[str, Any]], *, max_rows: int = _MAX_VISUAL_SCENE_EVENTS) -> list[dict[str, Any]]:
    if max_rows <= 0:
        return []
    priority = {
        "game_state_marker": 0,
        "menu_loading_marker": 1,
        "scene_boundary": 2,
        "ocr_text_class": 3,
        "visual_similarity_change": 4,
    }
    eligible = [
        row for row in rows
        if str(row.get("status") or "ok") == "ok"
        and _safe_float(row.get("start_sec")) is not None
    ]
    eligible.sort(
        key=lambda row: (
            priority.get(str(row.get("signal_type") or ""), 9),
            _sort_time_or_missing(row.get("start_sec")),
            str(row.get("event_id") or ""),
        )
    )
    selected: list[dict[str, Any]] = []
    seen_buckets: set[tuple[str, int]] = set()
    for row in eligible:
        start = _safe_float(row.get("start_sec"), 0.0) or 0.0
        bucket = (str(row.get("signal_type") or ""), int(start // 2))
        if bucket in seen_buckets:
            continue
        seen_buckets.add(bucket)
        selected.append(row)
    return _spread_sample(selected, max_rows, "start_sec")

def _sort_time_or_missing(value: Any, missing: float = 999999999.0) -> float:
    number = _safe_float(value)
    return missing if number is None else number

def _visual_scene_events(rows: list[dict[str, Any]], *, max_rows: int = _MAX_VISUAL_SCENE_EVENTS) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for row in _visual_scene_event_rows(rows, max_rows=max_rows):
        start = _safe_float(row.get("start_sec"))
        if start is None:
            continue
        signal_type = str(row.get("signal_type") or "visual_similarity_change")
        evidence_bits = [str(row.get("label") or "화면 신호 후보")]
        if row.get("sanitized_text_class"):
            evidence_bits.append(f"OCR 유형 {row.get('sanitized_text_class')}")
        if row.get("marker"):
            evidence_bits.append(f"화면 상태 {row.get('marker')}")
        if row.get("text_hash"):
            evidence_bits.append("OCR 해시 있음")
        events.append(
            _event(
                "visual_scene",
                start_sec=start,
                end_sec=row.get("end_sec"),
                label=row.get("label") or "화면 전환/게임 시작 후보",
                role="supporting",
                confidence=row.get("confidence") or "medium",
                segment_id=str(row.get("event_id") or ""),
                evidence=[
                    {
                        "type": "visual_scene_signal",
                        "label": "화면 전환/게임 시작 후보",
                        "text": _clip_text(" · ".join(evidence_bits), 220),
                    }
                ],
                risk_flags=[
                    *(row.get("risk_flags") or []),
                    "visual_scene_supporting_signal_not_truth",
                ],
                source_refs=[
                    {
                        "type": "visual_scene_signal.v1",
                        "schema_version": VISUAL_SCENE_SCHEMA_VERSION,
                        "signal_type": signal_type,
                        "source": row.get("source") or "",
                        "privacy_class": row.get("privacy_class") or "public_safe",
                        "public_safe": bool(row.get("public_safe", True)),
                        "raw_frame_included": False,
                        "raw_ocr_text_included": False,
                        "sanitized_text_class": row.get("sanitized_text_class") or "",
                        "text_hash": row.get("text_hash") or "",
                        "evidence_refs": row.get("evidence_refs") or [],
                    }
                ],
            )
        )
    return events

def _chat_sample_index(chats: list[dict[str, Any]]) -> tuple[list[float], list[tuple[float, str]]]:
    """Normalize once per build without mutating or caching source messages."""
    rows: list[tuple[float, str]] = []
    for item in chats:
        sec = _facade()._chat_message_sec(item)
        if sec is None or math.isnan(sec):
            continue
        text = _facade()._chat_message_text(item)
        if text:
            rows.append((sec, text))
    rows.sort(key=lambda row: row[0])
    return [row[0] for row in rows], rows

def _chat_samples(
    chats: list[dict[str, Any]], center_sec: Any, radius_sec: int = 20, *,
    sample_index: tuple[list[float], list[tuple[float, str]]] | None = None,
) -> list[str]:
    center = _safe_float(center_sec)
    if center is None:
        return []
    times, rows = sample_index if sample_index is not None else _chat_sample_index(chats)
    if math.isfinite(center) and math.isfinite(radius_sec):


        left = bisect_left(times, math.nextafter(center - radius_sec, -math.inf))
        right = bisect_right(times, math.nextafter(center + radius_sec, math.inf))
        rows = rows[left:right]
    samples: list[tuple[float, str]] = []
    for sec, text in rows:
        delta = abs(sec - center)
        if delta <= radius_sec:
            samples.append((delta, text))
    samples.sort(key=lambda row: (row[0], row[1]))
    return [text for _, text in samples[:3]]

def _chat_events(meta: dict[str, Any], chats: list[dict[str, Any]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    sample_index = None
    observations = []
    family_names = {"chat_density": "density", "laughter_burst": "laughter",
                    "reaction_surprise": "surprise", "reaction_question": "question",
                    "keyword_score": "keyword"}
    for peak in meta.get("highlights") or []:
        if not isinstance(peak, dict):
            continue
        if not peak.get("family_peaks"):
            observations.append(peak)
            continue
        for signal, member in peak["family_peaks"].items():
            if signal not in family_names:
                continue
            observations.append({**member, "source_signals": ["chat", signal],
                "laughter_burst": signal == "laughter_burst",
                "reaction_families": [family_names[signal]] if signal.startswith("reaction_") else [],
                "_signal_family": family_names[signal],
                "_peak_seconds": list(peak.get("peak_seconds") or []),
                "_producer_run_ref": peak.get("producer_run_ref", "")})
    for row in observations:
        if not isinstance(row, dict):
            continue
        sec = row.get("sec")
        source_signals = {str(v).lower() for v in (row.get("source_signals") or [])}
        labels = source_signals or {str(v).lower() for v in (row.get("labels") or [])}



        if source_signals and not (
            "chat" in source_signals
            or source_signals & _REACTION_SIGNAL_ALIASES
            or any(label.startswith(("chat_", "reaction_")) or "laugh" in label for label in source_signals)
        ):
            continue
        if sample_index is None and _safe_float(sec) is not None:
            sample_index = _chat_sample_index(chats)
        sample_texts = _chat_samples(chats, sec, sample_index=sample_index)
        sample_blob = " / ".join(sample_texts)
        reaction_families = {str(v).lower() for v in (row.get("reaction_families") or [])}
        has_reaction_signal = bool(
            labels & _REACTION_SIGNAL_ALIASES
            or reaction_families & {"surprise", "question"}
            or any(label.startswith("reaction_") for label in labels)
        )
        if (
            row.get("laughter_burst")
            or any("laugh" in label or "laughter" in label for label in labels)
            or has_reaction_signal
        ):
            lane = "chat_laughter"
        else:
            lane = "chat_surprise"


        lanes = [lane]
        if lane == "chat_laughter" and "chat_density" in source_signals:
            lanes.append("chat_surprise")
        for lane in lanes:
            event = _event(
                    lane,
                    start_sec=sec,
                    label=sample_blob or f"chat peak count={row.get('count', '')}",
                    role="supporting",
                    confidence="medium",
                    evidence=[
                        {
                            "type": "chat",
                            "label": "채팅 반응 묶음",
                            "text": sample_blob,
                        }
                    ],
                    risk_flags=["chat_peak_supporting_signal"],
                    source_refs=[{"type": "metadata.highlights", **(
                        {"peak_seconds": row["_peak_seconds"], "producer_run_ref": row["_producer_run_ref"]}
                        if "_peak_seconds" in row else {})}],
                )
            if family := row.get("_signal_family"):
                event["event_id"] = _event_id(lane, event["start_sec"], event["end_sec"], sample_blob or f"chat peak count={row.get('count', '')}", family)
                metric = {"density": "count", "laughter": "laughter_count", "surprise": "surprise_count",
                          "question": "question_count", "keyword": "raw_score"}[family]
                event["signal_family"] = family
                event["signal_measurement"] = dict(kind=metric, value=row.get(metric),
                    unit="weighted_keyword_score" if family == "keyword" else "messages",
                    window_sec=10, scope="detector_family_peak", increase_proven=False)
                if meta.get("video_no"):
                    event["source_identity_key"] = _stable_source_identity_key(
                        "chat_peak", meta["video_no"], row["_producer_run_ref"], sec, float(sec) + 10)
                    event["source_identity_kind"] = "chat_peak_bucket"
                    event["source_identity_confidence"] = "high"
                    event["source_clock_ref"] = f"chzzk-vod-{meta['video_no']}"
                    event["source_interval_sec"] = [float(sec), float(sec) + 10]
            events.append(event)
    return events

def _chat_context_index(chats: list[dict[str, Any]], *, bucket_sec: int = 30, max_buckets: int | None = 2400) -> list[dict[str, Any]]:
    from .chat_analyzer import _is_command_message, is_laughter_message, is_surprise_message, is_question_message
    buckets: dict[int, dict[str, Any]] = {}
    for item in chats:
        sec = _facade()._chat_message_sec(item)
        text = _facade()._chat_message_text(item)
        if sec is None or _is_command_message(text):
            continue
        bucket_start = int(sec // bucket_sec) * bucket_sec
        bucket = buckets.setdefault(
            bucket_start,
            {
                "start_sec": bucket_start,
                "end_sec": bucket_start + bucket_sec,
                "count": 0,
                "laughter_count": 0,
                "surprise_count": 0,
                "question_count": 0,
                "samples": [],
            },
        )
        bucket["count"] += 1
        if is_laughter_message(text):
            bucket["laughter_count"] += 1
        if is_surprise_message(text):
            bucket["surprise_count"] += 1
        if is_question_message(text):
            bucket["question_count"] += 1
        if text and len(bucket["samples"]) < 4:
            bucket["samples"].append({"sec": round(sec, 3), "text": text})
    rows = sorted(buckets.values(), key=lambda row: row["start_sec"])
    return rows if max_buckets is None else _spread_sample(rows, max_buckets, "start_sec")

def _chat_bucket_reaction_events(
    chat_buckets: list[dict[str, Any]],
    *,
    window_sec: int = 1800,
    max_windows: int = 24,
    source_video_id: str = "",
) -> list[dict[str, Any]]:
    """Select eligible family observations before choosing representatives."""
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in chat_buckets:
        start = _safe_float(row.get("start_sec"))
        if start is not None:
            grouped.setdefault(int(start // window_sec), []).append(row)
    events = []
    families = (("laughter", 3, "chat_laughter", "웃음"),
                ("surprise", 2, "chat_laughter", "놀람"),
                ("question", 2, "chat_laughter", "의문 표현"),
                ("density", 20, "chat_surprise", "고채팅량"))
    for family, minimum, lane, title in families:
        family_events = []
        for _, rows in sorted(grouped.items()):
            metric = "count" if family == "density" else f"{family}_count"
            eligible = [row for row in rows if int(row.get(metric) or 0) >= minimum]
            if not eligible:
                continue
            best = max(eligible, key=lambda row: (int(row[metric]), int(row.get("count") or 0),
                                                  -float(row["start_sec"])))
            value = int(best[metric])
            samples = [str(sample.get("text") or "") for sample in best.get("samples") or []
                       if isinstance(sample, dict) and sample.get("text")]
            label = " / ".join(samples[:3]) or f"{title} {value}개"
            event = _event(lane, start_sec=best["start_sec"], end_sec=best.get("end_sec"),
                label=label, role="supporting", confidence="medium",
                evidence=[dict(type="chat_bucket", label=f"시간대 대표 {title}",
                               text=f"{value}개", start_sec=best["start_sec"], end_sec=best.get("end_sec"))],
                risk_flags=["chat_bucket_supporting_signal"],
                source_refs=[dict(type="work.chat_bucket_context", selection=f"balanced_{family}")])
            event["signal_family"] = family
            event["event_id"] = _event_id(lane, event["start_sec"], event["end_sec"], label, family)
            event["signal_measurement"] = dict(kind=metric, value=value, unit="messages",
                window_sec=float(best.get("end_sec", best["start_sec"] + 30)) - float(best["start_sec"]),
                scope="time_window_representative", increase_proven=False)
            if source_video_id:
                event["source_identity_key"] = _stable_source_identity_key(
                    "chat_bucket", source_video_id, best["start_sec"], best.get("end_sec"))
                event["source_identity_kind"] = "chat_context_bucket"
                event["source_identity_confidence"] = "high"
                event["source_clock_ref"] = f"chzzk-vod-{source_video_id}"
                event["source_interval_sec"] = [float(best["start_sec"]), float(best.get("end_sec", best["start_sec"] + 30))]
            family_events.append(event)
        events.extend(_spread_sample(family_events, max_windows, "start_sec"))
    events.sort(key=lambda row: (row["start_sec"], row["signal_family"]))
    return events

def _emoticon_reaction_events(
    chats: list[dict[str, Any]],
    *,
    window_sec: int = 30,
    balance_window_sec: int = 1800,
    max_windows: int = 24,
) -> list[dict[str, Any]]:
    """Expose aggregate emoticon spikes without copying raw chat text.

    Emoticon codes are opaque reaction tokens. This lane is only a default
    editor-finder signal, not a semantic label such as laugh/hype/surprise.
    """

    if not chats:
        return []
    windows = aggregate_emoticon_windows(chats, window_sec=window_sec, include_empty_windows=False)
    modes = classify_emoticon_windows(windows)
    grouped: dict[int, list[tuple[Any, Any]]] = {}
    for window, mode in zip(windows, modes):
        if window.emote_count <= 0:
            continue
        if mode.chat_mode != CHAT_MODE_REACTION_HEAVY and mode.reaction_strength < 0.35:
            continue
        grouped.setdefault(int(window.start_sec // balance_window_sec), []).append((window, mode))

    events: list[dict[str, Any]] = []
    for _, rows in sorted(grouped.items()):
        window, mode = max(
            rows,
            key=lambda item: (
                float(item[1].reaction_strength),
                int(item[0].emote_count),
                int(item[0].emote_message_count),
                -int(item[0].start_sec),
            ),
        )
        label = f"감정표현 반응 {window.emote_count}개 · 채팅 {window.message_count}개"
        events.append(
            _event(
                "emoticon_reaction",
                start_sec=window.start_sec,
                end_sec=window.end_sec,
                label=label,
                role="supporting",
                confidence="medium",
                evidence=[
                    {
                        "type": "emoticon_aggregate",
                        "label": "집계 감정표현 반응",
                        "text": _clip_text(
                            f"반응 강도 {mode.reaction_strength:.2f}, "
                            f"감정표현 메시지 {window.emote_message_count}개, "
                            f"서로 다른 감정표현 {window.unique_emote_count}종"
                        ),
                    }
                ],
                risk_flags=["emoticon_aggregate_supporting_signal"],
                source_refs=[
                    {
                        "type": "work.chat_emoticon_aggregate",
                        "privacy_class": window.privacy_class,
                    }
                ],
            )
        )
    return _spread_sample(events, max_windows, "start_sec")

def _chat_coverage_summary(chats: list[dict[str, Any]], duration_sec: float) -> dict[str, Any]:
    seconds = [
        sec
        for sec in (_facade()._chat_message_sec(item) for item in chats)
        if sec is not None
    ]
    if not seconds:
        return {"status": "missing", "message_count": 0}
    latest = max(seconds)
    first = min(seconds)
    gap = max(0.0, float(duration_sec or 0.0) - latest)
    ratio = min(1.0, latest / duration_sec) if duration_sec > 0 else 0.0
    status = "partial" if duration_sec > 0 and gap >= 600 and ratio < 0.85 else "present"
    return {
        "status": status,
        "message_count": len(seconds),
        "first_message_sec": round(first, 3),
        "latest_message_sec": round(latest, 3),
        "coverage_ratio": round(ratio, 4),
        "coverage_gap_sec": round(gap, 3),
    }

def _load_asr_segments(video_no: str, work_dir: Path | None) -> list[dict[str, Any]]:
    if not video_no or work_dir is None:
        return []
    per_vod = work_dir / str(video_no)
    json_candidates = [
        per_vod / "asr_segments.json",
        per_vod / f"{video_no}_asr_segments.json",
    ]
    for path in json_candidates:
        data = _load_json(path)
        if isinstance(data, dict) and data.get("schema_version") == "asr_segments.v1":
            segments = data.get("segments")
            if isinstance(segments, list):
                return [row for row in segments if isinstance(row, dict)]
    try:
        srts = sorted(
            per_vod.glob(f"{video_no}_*.srt"),
            key=lambda p: p.stat().st_size if p.exists() else 0,
            reverse=True,
        )
    except OSError:
        srts = []
    if not srts:
        return []
    srt_text = ""
    try:
        srt_text = srts[0].read_text(encoding="utf-8", errors="replace")
        return parse_srt_segments(srt_text)
    except OSError:
        return []
    except AsrSegmentsError:
        return _parse_srt_segments_lenient(srt_text)

def _subtitle_context_index(segments: list[dict[str, Any]], *, max_segments: int = 5000) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in segments:
        if not isinstance(row, dict):
            continue
        start = _safe_float(row.get("start_sec"))
        end = _safe_float(row.get("end_sec"))
        text = _clip_text(row.get("text"), 220)
        if start is None or not text:
            continue
        rows.append(
            {
                "start_sec": round(start, 3),
                "end_sec": round(end if end is not None else start, 3),
                "text": text,
                "index": _safe_int(row.get("index"), 0) or 0,
            }
        )
    return _spread_sample(rows, max_segments, "start_sec")

def _subtitle_events_from_segments(segments: list[dict[str, Any]], *, video_no: str = "") -> list[dict[str, Any]]:
    if not segments:
        return []
    ranked = sorted(
        segments,
        key=lambda row: (
            -len(str(row.get("text") or "")),
            _safe_float(row.get("start_sec"), 0.0) or 0.0,
        ),
    )[:16]
    ranked.sort(key=lambda row: _safe_float(row.get("start_sec"), 0.0) or 0.0)
    events = [
        _event(
            "subtitle_density",
            start_sec=row.get("start_sec"),
            end_sec=row.get("end_sec"),
            label=row.get("text") or f"subtitle {row.get('index', '')}",
            role="supporting",
            confidence="medium",
            evidence=[
                {
                    "type": "subtitle",
                    "label": f"asr segment {row.get('index', '')}",
                    "text": _clip_text(row.get("text")),
                }
            ],
            risk_flags=["subtitle_context_not_final_claim"],
            source_refs=[{"type": "work.asr_segments_or_srt", "video_no": video_no}],
        )
        for row in ranked
    ]
    events.extend(_subtitle_balanced_events_from_segments(segments, video_no=video_no))
    return events

def _subtitle_balanced_events_from_segments(
    segments: list[dict[str, Any]],
    *,
    video_no: str = "",
    window_sec: int = 1800,
    max_windows: int = 24,
) -> list[dict[str, Any]]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in segments:
        if not isinstance(row, dict):
            continue
        start = _safe_float(row.get("start_sec"))
        text = str(row.get("text") or "").strip()
        if start is None or len(text) < 24:
            continue
        grouped.setdefault(int(start // window_sec), []).append(row)

    events: list[dict[str, Any]] = []
    for _, rows in sorted(grouped.items()):
        best = max(
            rows,
            key=lambda row: (
                len(str(row.get("text") or "")),
                -(_safe_float(row.get("start_sec"), 0.0) or 0.0),
            ),
        )
        events.append(
            _event(
                "subtitle_density",
                start_sec=best.get("start_sec"),
                end_sec=best.get("end_sec"),
                label=best.get("text") or f"subtitle {best.get('index', '')}",
                role="supporting",
                confidence="medium",
                evidence=[
                    {
                        "type": "subtitle",
                        "label": f"시간대 대표 자막 {best.get('index', '')}",
                        "text": _clip_text(best.get("text")),
                    }
                ],
                risk_flags=["subtitle_context_not_final_claim"],
                source_refs=[{"type": "work.asr_segments_or_srt", "video_no": video_no, "selection": "balanced_window"}],
            )
        )
    return _spread_sample(events, max_windows, "start_sec")

def _estimate_duration_sec(meta: dict[str, Any], events: list[dict[str, Any]], subtitles: list[dict[str, Any]], chat_buckets: list[dict[str, Any]]) -> float:
    candidates: list[float] = []
    for key in ("duration_sec", "vod_duration_sec", "duration"):
        value = _safe_float(meta.get(key))
        if value is not None:
            candidates.append(value)
    for event in events:
        for key in ("end_sec", "start_sec"):
            value = _safe_float(event.get(key))
            if value is not None:
                candidates.append(value)
    for row in subtitles:
        value = _safe_float(row.get("end_sec"), row.get("start_sec"))
        if value is not None:
            candidates.append(value)
    for row in chat_buckets:
        value = _safe_float(row.get("end_sec"), row.get("start_sec"))
        if value is not None:
            candidates.append(value)
    return round(max(candidates) if candidates else 0.0, 3)

def _explicit_duration_sec(meta: dict[str, Any]) -> float | None:
    for key in ("duration_sec", "vod_duration_sec", "duration"):
        value = _safe_float(meta.get(key))
        if value is not None and math.isfinite(value) and value > 0:
            return round(value, 3)
    return None

_LANE_EMPTY_REASONS = lane_empty_reasons()

def _lane_summary(
    events: list[dict[str, Any]],
    *,
    has_audio_waveform: bool = False,
    has_chat_buckets: bool = False,
    include_manager_comment_hints: bool = False,
    include_manager_context_shadow: bool = False,
) -> list[dict[str, Any]]:
    lanes: list[dict[str, Any]] = []
    for key, label in _LANE_LABELS.items():
        if key in _MANAGER_COMMENT_HINT_LANE_KEYS and not include_manager_comment_hints:
            continue
        if (
            key in _MANAGER_CONTEXT_SHADOW_LANE_KEYS
            and not include_manager_context_shadow
        ):
            continue
        lane_events = [event for event in events if event.get("lane") == key]
        count = len(lane_events)
        if key == "audio_waveform" and has_audio_waveform:
            count = max(count, 1)
        if key == "chat_volume" and has_chat_buckets:
            count = max(count, 1)
        display_role = "overview" if key in _OVERVIEW_LANE_KEYS else "scene"
        if count:
            lane = {"key": key, "label": label, "status": "present", "event_count": count, "display_role": display_role}
            if key == "viewer_clip":
                identity_keys = {
                    str(event.get("source_identity_key") or "")
                    for event in lane_events
                    if event.get("source_identity_key")
                }
                engagement_keys = {
                    str(event.get("source_identity_key") or "")
                    for event in lane_events
                    if event.get("source_identity_key") and event.get("engagement_weighted") is not False
                }
                lane["distinct_source_count"] = len(identity_keys)
                lane["distinct_engagement_source_count"] = len(engagement_keys)
            lanes.append(lane)
        else:
            lanes.append({
                "key": key,
                "label": label,
                "status": "empty",
                "event_count": 0,
                "display_role": display_role,
                "empty_reason": _LANE_EMPTY_REASONS.get(key, "No signal data is available for this lane."),
            })
    return lanes

def _sort_events(events: list[dict[str, Any]], max_events: int) -> list[dict[str, Any]]:
    deduped: dict[str, dict[str, Any]] = {}
    for raw_event in events:
        event = dict(raw_event)
        lane = _canonical_event_lane(event.get("lane"))
        if lane != event.get("lane"):
            event["lane"] = lane
            event["lane_label"] = _LANE_LABELS.get(lane, lane)
        event_id = str(event.get("event_id") or "")
        if event_id and event_id not in deduped:
            deduped[event_id] = event
    rows = sorted(
        deduped.values(),
        key=lambda event: (
            _sort_time_or_missing(event.get("start_sec")),
            str(event.get("lane") or ""),
            str(event.get("label") or ""),
        ),
    )
    return _spread_sample(rows, max_events, "start_sec")

def validate_signal_timeline_lane_contract(workbench: dict[str, Any]) -> dict[str, Any]:
    """Return compact diagnostics for the scene-finder lane contract."""
    lanes = [row for row in (workbench.get("lanes") or []) if isinstance(row, dict)]
    events = [row for row in (workbench.get("events") or []) if isinstance(row, dict)]
    return validate_lane_payload(lanes, events)
