"""Core constants, scalar/event builders, and chat/SRT loaders for Signal Timeline Workbench."""

from __future__ import annotations

import hashlib

import json

import re

from pathlib import Path

from typing import Any

from .chat_emoticons import EMOTICON_TOKEN_RE

from .scene_signal_contract import canonical_lane_key, lane_labels, overview_lane_keys

SCHEMA_VERSION = "signal_timeline_workbench.v1"

DRAFT_SCHEMA_VERSION = "signal_timeline_selected_ranges.v1"

_MAX_LIVE_CONTEXT_SAMPLE_EVENTS = 24

_MAX_VISUAL_SCENE_EVENTS = 36

_MAX_MANAGER_COMMENT_HINT_EVENTS = 6000

_MAX_MANAGER_COMMENT_POINT_EVENTS = 12

_MAX_MANAGER_COMMENT_STORY_EVENTS = 12

_MAX_MANAGER_CONTEXT_SHADOW_EVENTS = 2400

_MANAGER_COMMENT_HINT_LANE_KEYS = (
    "comment_context_range",
    "comment_moment_seed",
    "comment_story_window",
)

_MANAGER_CONTEXT_SHADOW_LANE_KEYS = (
    "context_activity_shadow",
    "context_topic_shadow",
    "context_unknown_gap_shadow",
)

_CONTEXT_TRANSITION_SHADOW_FILENAME = "context_transition_shadow.json"

_CONTEXT_TRANSITION_SHADOW_SCHEMA_VERSION = "context_transition_shadow.v1"

_CHAT_DENSITY_SIGNAL_FILENAME = "chat_density_signal.json"

_CHAT_DENSITY_SIGNAL_SCHEMA_VERSION = "chat_density_signal.v1"

_ADAPTIVE_AUDIO_WAVEFORM_ACTIVE_MIN = 0.65

_LANE_LABELS = lane_labels()

_OVERVIEW_LANE_KEYS = overview_lane_keys()

_REACTION_SIGNAL_ALIASES = {
    "reaction_surprise",
    "reaction_question",
    "question",
    "qna",
    "question_cluster",
}

_ROLE_LABELS = {
    "candidate": "검토 후보",
    "supporting": "보조 신호",
    "confirmed": "요약에 반영됨",
}

_DRAFT_ACTION_LABELS = {
    "pin": "중요 장면으로 표시",
    "ignore": "이번 편집에서 제외",
    "add": "요약에 추가 검토",
    "retime": "시각 조정 필요",
    "note": "메모만 남김",
}

def _safe_int(value: Any, default: int | None = None) -> int | None:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default

def _safe_float(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None or value == "":
            return default
        if isinstance(value, str) and ":" in value:
            parts = [float(part.strip()) for part in value.split(":")]
            if len(parts) == 2:
                return parts[0] * 60 + parts[1]
            if len(parts) == 3:
                return parts[0] * 3600 + parts[1] * 60 + parts[2]
        return float(value)
    except (TypeError, ValueError):
        return default

def _clip_text(value: Any, limit: int = 160) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "..."

def _audio_peak_editor_label(labels: list[Any]) -> str:
    normalized = {str(label).lower() for label in labels if label}
    if "chat_audio_overlap" in normalized:
        return "소리와 채팅이 함께 튄 구간"
    if "voice_reaction_candidate" in normalized:
        return "음량·자막 변화 후보"
    if "clipping_or_limiter_diagnostic" in normalized:
        return "음량이 갑자기 거칠어진 구간"
    if "audio_energy_peak" in normalized:
        return "소리가 크게 튄 구간"
    return "소리 변화가 큰 구간"

def _sec_to_tc(sec: Any) -> str:
    n = _safe_int(sec, 0) or 0
    h = n // 3600
    m = (n % 3600) // 60
    s = n % 60
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

def _event_id(lane: str, start_sec: Any, end_sec: Any, label: str, segment_id: str = "") -> str:
    payload = "|".join(
        [
            SCHEMA_VERSION,
            lane,
            "" if start_sec is None else str(start_sec),
            "" if end_sec is None else str(end_sec),
            segment_id,
            label,
        ]
    )
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]
    return f"stw_{lane}_{digest}"

def _canonical_event_lane(lane: Any) -> str:
    return canonical_lane_key(lane)

def _event(
    lane: str,
    *,
    start_sec: Any,
    end_sec: Any = None,
    label: str,
    role: str = "candidate",
    confidence: str = "medium",
    segment_id: str = "",
    evidence: list[dict[str, Any]] | None = None,
    risk_flags: list[str] | None = None,
    source_refs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    lane = _canonical_event_lane(lane)
    start = _safe_float(start_sec)
    end = _safe_float(end_sec)
    if start is not None and end is not None and end < start:
        start, end = end, start
    return {
        "event_id": _event_id(lane, start, end, label, segment_id),
        "lane": lane,
        "lane_label": _LANE_LABELS.get(lane, lane),
        "start_sec": start,
        "end_sec": end,
        "timecode": _sec_to_tc(start) if start is not None else "",
        "label": _clip_text(label, 120),
        "role": role,
        "role_label": _ROLE_LABELS.get(role, role),
        "confidence": confidence,
        "segment_id": segment_id,
        "source_refs": source_refs or [],
        "evidence": evidence or [],
        "risk_flags": risk_flags or [],
    }

def _stable_source_identity_key(prefix: str, *parts: Any) -> str:
    payload = "|".join(str(part or "").strip() for part in parts)
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}"

def _viewer_clip_source_identity(src: dict[str, Any], row: dict[str, Any], start: Any) -> dict[str, Any]:
    clip_uid = str(src.get("clip_uid") or src.get("uid") or "").strip()
    video_no = str(src.get("video_no") or src.get("source_video_no") or row.get("video_no") or "").strip()
    offset = src.get("offset_sec", start)
    title = src.get("title") or row.get("title") or ""
    if clip_uid:
        return {
            "source_identity_key": _stable_source_identity_key("viewer_clip", video_no, clip_uid),
            "source_identity_kind": "public_viewer_clip_uid",
            "source_identity_confidence": "high",
            "engagement_weighted": True,
        }
    return {
        "source_identity_key": _stable_source_identity_key("viewer_clip_anchor", video_no, offset, title),
        "source_identity_kind": "deterministic_viewer_clip_anchor",
        "source_identity_confidence": "low",
        "engagement_weighted": False,
    }

def _metadata_events(meta: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    ledger = meta.get("segment_ledger") if isinstance(meta, dict) else []
    if not isinstance(ledger, list):
        ledger = []
    has_legacy_comment_chapter = any(
        isinstance(row, dict) and str(row.get("kind") or "") == "chapter"
        for row in ledger
    )

    for row in ledger:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("kind") or "")
        if kind == "summary":
            continue
        start = row.get("start_sec")
        end = row.get("end_sec")
        title = row.get("title") or row.get("timecode") or kind or "segment"
        sources = row.get("sources") if isinstance(row.get("sources"), list) else []
        evidence = [
            {
                "type": "segment",
                "label": kind or "segment",
                "text": _clip_text(row.get("summary") or row.get("reason") or row.get("timecode")),
            }
        ]
        for src in sources[:5]:
            if isinstance(src, dict):
                evidence.append(
                    {
                        "type": str(src.get("source_type") or "source"),
                        "label": str(src.get("section") or src.get("role") or ""),
                        "text": _clip_text(src.get("text") or src.get("title") or src.get("timecode") or src),
                    }
                )






        segment_lane = {
            "timeline": "existing_segments",
            "highlight": "highlight",
        }.get(kind)
        if segment_lane:
            events.append(
                _event(
                    segment_lane,
                    start_sec=start,
                    end_sec=end,
                    label=title,
                    role="confirmed",
                    confidence="high",
                    segment_id=str(row.get("segment_id") or ""),
                    evidence=evidence,
                    risk_flags=[str(v) for v in (row.get("risk_flags") or [])],
                    source_refs=[{"type": "metadata.segment_ledger", "kind": kind}],
                )
            )
        if kind == "chapter":



            comment_evidence = [
                {
                    "type": "comment_replay",
                    "label": "치지직 댓글 타임라인",
                    "text": _clip_text(row.get("title") or row.get("timecode")),
                }
            ]
            comment_evidence.extend(
                {
                    "type": str(src.get("source_type") or "comment_replay"),
                    "label": str(src.get("section") or src.get("role") or "원문"),
                    "text": _clip_text(src.get("text") or src.get("title") or src.get("timecode") or src),
                }
                for src in sources
                if isinstance(src, dict)
            )
            events.append(
                _event(
                    "comment_replay",
                    start_sec=start,
                    end_sec=end,
                    label=title,
                    role="supporting",
                    confidence="medium",
                    segment_id=str(row.get("segment_id") or ""),
                    evidence=comment_evidence,
                    risk_flags=["comment_chapter_is_navigation_not_fact"],
                    source_refs=[{"type": "metadata.segment_ledger", "kind": "chapter"}],
                )
            )
        for src in sources:
            if not isinstance(src, dict) or src.get("source_type") != "viewer_clip_anchor":
                continue
            offset = src.get("offset_sec", start)
            identity = _viewer_clip_source_identity(src, row, start)
            event = _event(
                "viewer_clip",
                start_sec=offset,
                label=src.get("title") or title or "viewer clip",
                role="supporting",
                confidence="medium",
                segment_id=str(row.get("segment_id") or ""),
                evidence=[
                    {
                        "type": "viewer_clip",
                        "label": str(src.get("clip_uid") or "viewer_clip_anchor"),
                        "text": _clip_text(src.get("title") or src),
                    }
                ],
                risk_flags=[
                    "viewer_interest_signal_not_ground_truth",
                    *([] if identity["engagement_weighted"] else ["viewer_clip_anchor_not_engagement_weighted"]),
                ],
                source_refs=[
                    {
                        "type": "metadata.segment_ledger.sources",
                        "source_type": "viewer_clip_anchor",
                        "source_identity_key": identity["source_identity_key"],
                        "source_identity_kind": identity["source_identity_kind"],
                        "source_identity_confidence": identity["source_identity_confidence"],
                        "engagement_weighted": identity["engagement_weighted"],
                    }
                ],
            )
            event.update(identity)
            events.append(event)





    comment_context = meta.get("timeline_comment_context") if isinstance(meta, dict) else None
    if not has_legacy_comment_chapter and isinstance(comment_context, dict):
        context_hash = str(comment_context.get("anchor_sha256") or "")
        for index, row in enumerate(comment_context.get("anchors") or []):
            if not isinstance(row, dict):
                continue
            sec = _safe_float(row.get("time_sec"))
            label = str(row.get("label") or "").strip()
            lane = str(row.get("lane") or "chapter_timetable")
            if sec is None or not label:
                continue
            events.append(
                _event(
                    "comment_replay",
                    start_sec=sec,
                    label=label,
                    role="supporting",
                    confidence="medium" if lane == "chapter_timetable" else "low",
                    segment_id=f"comment-context-{index}",
                    evidence=[{
                        "type": "comment_replay",
                        "label": "정제된 댓글 시간표 후보",
                        "text": "자막·채팅과 함께 확인해야 하는 탐색 후보",
                    }],
                    risk_flags=[
                        "private_rewritten_timetable_anchor",
                        "comment_anchor_requires_stt_or_chat_corroboration",
                    ],
                    source_refs=[{
                        "type": "metadata.timeline_comment_context",
                        "schema_version": str(
                            comment_context.get("schema_version") or ""
                        ),
                        "anchor_sha256": context_hash,
                        "lane": lane,
                    }],
                )
            )

    for peak in meta.get("audio_reaction_peaks") or []:
        if not isinstance(peak, dict):
            continue
        center = peak.get("center_sec", peak.get("sec"))
        labels = peak.get("labels") if isinstance(peak.get("labels"), list) else []
        events.append(
            _event(
                "audio_peak",
                start_sec=center,
                label=_audio_peak_editor_label(labels),
                role="supporting",
                confidence="medium" if labels else "low",
                evidence=[
                    {
                        "type": "audio_peak",
                        "label": "보조 신호",
                        "text": _clip_text(peak.get("caution") or peak.get("decision_rule") or labels),
                    }
                ],
                risk_flags=["audio_peak_supporting_signal"],
                source_refs=[{"type": "metadata.audio_reaction_peaks"}],
            )
        )

    return events

def _chat_message_sec(item: Any) -> float | None:
    if not isinstance(item, dict):
        return None
    for key in ("sec", "time_sec", "offset_sec"):
        value = _safe_float(item.get(key))
        if value is not None:
            return value
    ms = _safe_float(item.get("ms"))
    if ms is not None:
        return ms / 1000.0
    return None

def _chat_message_text(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    for key in ("msg", "message", "text", "content"):
        if item.get(key):
            text = EMOTICON_TOKEN_RE.sub("", str(item.get(key) or ""))
            return _clip_text(text, 80)
    return ""

def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

_LENIENT_SRT_TIME_RE = re.compile(
    r"(?P<h1>\d{2,}):(?P<m1>\d{2}):(?P<s1>\d{2})[,\.](?P<ms1>\d{3})"
    r"\s*-->\s*"
    r"(?P<h2>\d{2,}):(?P<m2>\d{2}):(?P<s2>\d{2})[,\.](?P<ms2>\d{3})"
)

def _srt_match_to_seconds(match: re.Match[str], suffix: str) -> float:
    millis = (
        int(match.group(f"h{suffix}")) * 3_600_000
        + int(match.group(f"m{suffix}")) * 60_000
        + int(match.group(f"s{suffix}")) * 1_000
        + int(match.group(f"ms{suffix}"))
    )
    return round(millis / 1000.0, 3)

def _parse_srt_segments_lenient(srt_text: str) -> list[dict[str, Any]]:
    """Best-effort subtitle extraction for the admin editor cockpit.

    The strict ASR sidecar parser is intentionally fail-fast for benchmark and
    reproducibility checks. The admin cockpit has a different job: show the
    manager any usable nearby subtitle context while quietly skipping malformed
    SRT blocks.
    """

    normalized = srt_text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    blocks = [block.strip() for block in re.split(r"\n[ \t]*\n", normalized.strip()) if block.strip()]
    rows: list[dict[str, Any]] = []
    for block in blocks:
        lines = [line.strip() for line in block.split("\n")]
        timestamp_idx = next((idx for idx, line in enumerate(lines) if _LENIENT_SRT_TIME_RE.search(line)), -1)
        if timestamp_idx < 0:
            continue
        match = _LENIENT_SRT_TIME_RE.search(lines[timestamp_idx])
        if not match:
            continue
        start_sec = _srt_match_to_seconds(match, "1")
        end_sec = _srt_match_to_seconds(match, "2")
        if end_sec <= start_sec:
            continue
        text = " ".join(line for line in lines[timestamp_idx + 1 :] if line).strip()
        if not text:
            continue
        rows.append(
            {
                "index": len(rows) + 1,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "text": _clip_text(text, 260),
                "source": "srt_lenient_fallback",
            }
        )
    return rows

def _load_chat_messages(video_no: str, work_dir: Path | None) -> list[dict[str, Any]] | None:
    if not video_no or work_dir is None:
        return None
    path = work_dir / str(video_no) / f"{video_no}_chat.log.json"
    data = _load_json(path)
    if not isinstance(data, list):
        return None
    rows = [row for row in data if isinstance(row, dict)]
    return rows if rows or not data else None

def _spread_sample(rows: list[dict[str, Any]], limit: int, time_key: str) -> list[dict[str, Any]]:
    if limit <= 0 or not rows:
        return []
    ordered = sorted(
        rows,
        key=lambda row: (
            float(row.get(time_key) or 0),
            str(row.get("event_id") or row.get("candidate_id") or ""),
        ),
    )
    if len(ordered) <= limit:
        return ordered

    def spread_indices(indices: list[int], count: int) -> list[int]:
        if len(indices) <= count:
            return indices
        if count == 1:
            return [indices[len(indices) // 2]]
        return [indices[round(index * (len(indices) - 1) / (count - 1))]
                for index in range(count)]




    representatives: dict[tuple[str, str | int], int] = {}
    for index, row in enumerate(ordered):
        identity = row.get("source_identity_key")
        key = ("occurrence", str(identity)) if identity and row.get("source_identity_confidence") == "high" else ("row", index)
        representatives.setdefault(key, index)
    selected = set(spread_indices(list(representatives.values()), limit))
    remaining = limit - len(selected)
    if remaining:
        selected.update(spread_indices(
            [index for index in range(len(ordered)) if index not in selected], remaining,
        ))
    return [row for index, row in enumerate(ordered) if index in selected]
