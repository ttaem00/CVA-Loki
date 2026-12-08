'스트리머별 큐레이션 어휘 사전 (whitelist / aliases / blacklist).'

from __future__ import annotations

import json

import hashlib

import logging

import re

from datetime import date, datetime, timezone

from pathlib import Path

from typing import Any

logger = logging.getLogger("pipeline.streamer_vocab")

VOCAB_DIR_DEFAULT = "streamer_vocab"

CONTEXT_ALIAS_SCHEMA_VERSION = "streamer_vocab_context_alias.v1"

VOCAB_ACTIVATION_MODES = {"always", "context"}

_ALLOWED_CONTEXTS = {
    "exact_phrase",
    "game_role",
    "role_noun",
}

_FORBIDDEN_CONTEXTS = {
    "action_support",
    "ambiguous",
    "quoted_speech",
}

_APPLICABLE_SURFACES = {
    "title",
    "summary",
    "timeline",
    "hashtag",
    "quoted_speech",
}

_PROMPT_LIKE_RE = re.compile(
    r"(?i)(ignore\s+(all\s+)?previous|system\s+prompt|developer\s+message|"
    r"assistant\s*:|사용자\s*지시|이전\s*지시|명령을\s*따|```|<script|</script)"
)

_CODE_LIKE_VOCAB_RE = re.compile(
    r"(?ix)(?:"
    r"(?:^|\s)(?:async\s+def|def|class|function|import|from|return|lambda|await|"
    r"const|let|var)\b|"
    r"\b[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]+\b|"
    r"\b[A-Za-z_][A-Za-z0-9_]{1,}(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b|"
    r"\b[A-Za-z_][A-Za-z0-9_]*\s*\([^\r\n)]*\)|"
    r"\b[A-Za-z0-9_.-]+\.(?:py|pyw|js|jsx|ts|tsx|ps1|bat|cmd|sh|java|cs|cpp|"
    r"go|rs)\b|"
    r"(?:^|\s)(?:[A-Za-z]:[\\/]|\.{1,2}[\\/])\S+|"
    r"</?[A-Za-z][^>\r\n]*>|=>|::|:=|[{};]"
    r")"
)

_FEEDBACK_EVENT_TYPES = {
    "registered",
    "hidden",
    "demoted",
    "delete_suggested",
    "restored",
}

def _safe_channel_id(channel_id: str) -> str:
    """파일명 안전성 — channel_id 가 이상값이어도 잘못된 파일경로를 만들지 않게."""
    cleaned = re.sub(r"[^A-Za-z0-9_\-]", "_", channel_id or "")
    return cleaned or "unknown"

def vocab_path(channel_id: str, vocab_dir: str | Path = VOCAB_DIR_DEFAULT) -> Path:
    return Path(vocab_dir) / f"{_safe_channel_id(channel_id)}.json"

def empty_vocab(channel_id: str = "", channel_name: str = "") -> dict:
    return {
        "channel_id": channel_id,
        "channel_name": channel_name,
        "whitelist": [],
        "blacklist": [],
        "context_aliases": [],
        "feedback": {"candidates": {}, "terms": {}},
        "updated_at": "",
    }

def _empty_activation() -> dict:
    return {
        "mode": "always",
        "keywords": [],
        "active_from": "",
        "active_until": "",
    }

def load_vocab(channel_id: str, vocab_dir: str | Path = VOCAB_DIR_DEFAULT) -> dict:
    """채널 어휘 사전을 읽음. 파일 없거나 읽기 실패면 빈 vocab.

    반환 dict 는 항상 normalize 된 스키마 (whitelist/blacklist 키 보장).
    """
    path = vocab_path(channel_id, vocab_dir)
    if not path.is_file():
        return empty_vocab(channel_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(f"streamer_vocab: 읽기 실패 {path}: {e}")
        return empty_vocab(channel_id)
    return _normalize(data, channel_id)

def save_vocab(
    channel_id: str,
    data: dict,
    vocab_dir: str | Path = VOCAB_DIR_DEFAULT,
) -> Path:
    """원자적 저장 (.tmp → rename) + updated_at 갱신.

    잘못된 입력은 ValueError. 저장 전 normalize.
    """
    if not channel_id:
        raise ValueError("channel_id 필수")
    norm = _normalize(data, channel_id)
    norm["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    path = vocab_path(channel_id, vocab_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(norm, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    logger.info(
        f"streamer_vocab: 저장 {path.name} "
        f"whitelist={len(norm['whitelist'])} blacklist={len(norm['blacklist'])}"
    )
    return path

def _normalize(data: Any, channel_id: str) -> dict:
    """입력 dict 를 안전한 스키마로 정규화.

    - 잘못된 타입 / 빈 문자열 / 중복 alias 제거
    - term/alias 는 strip + 중복 제거 (term 자체와 동일한 alias 는 제외)
    """
    if not isinstance(data, dict):
        data = {}
    out = empty_vocab(channel_id)
    out["channel_id"] = data.get("channel_id") or channel_id
    out["channel_name"] = (data.get("channel_name") or "").strip()
    out["updated_at"] = data.get("updated_at") or ""
    out["feedback"] = _normalize_feedback(data.get("feedback") or {})

    seen_terms: set[str] = set()
    for entry in data.get("whitelist") or []:
        if not isinstance(entry, dict):
            continue
        term = _safe_vocab_phrase(entry.get("term"))
        if not term or term in seen_terms:
            continue
        seen_terms.add(term)
        aliases_raw = entry.get("aliases") or []
        aliases: list[str] = []
        seen_alias: set[str] = {term}
        for a in aliases_raw:
            if not isinstance(a, str):
                continue
            a = _safe_vocab_phrase(a)
            if a and a not in seen_alias:
                seen_alias.add(a)
                aliases.append(a)
        note = _bounded_text(entry.get("note"), 240)
        activation = _normalize_activation(entry.get("activation"))
        out["whitelist"].append({
            "term": term,
            "aliases": aliases,
            "note": note,
            "activation": activation,
        })

    seen_bl: set[str] = set()
    for b in data.get("blacklist") or []:
        b = _safe_vocab_phrase(b)
        if b and b not in seen_bl:
            seen_bl.add(b)
            out["blacklist"].append(b)

    seen_alias_rules: set[str] = set()
    for raw_rule in data.get("context_aliases") or []:
        rule = _normalize_context_alias(raw_rule, out["channel_id"] or channel_id)
        if not rule:
            continue
        rule_hash = rule["rule_hash"]
        if rule_hash in seen_alias_rules:
            continue
        seen_alias_rules.add(rule_hash)
        out["context_aliases"].append(rule)

    return out

def _bounded_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]

def _safe_vocab_phrase(value: Any) -> str:
    phrase = _bounded_text(value, 80)
    if not phrase or "\n" in phrase or "\r" in phrase:
        return ""
    if _PROMPT_LIKE_RE.search(phrase) or _CODE_LIKE_VOCAB_RE.search(phrase):
        return ""
    return phrase

def _normalize_iso_date(value: Any) -> str:
    raw = _bounded_text(value, 10)
    if not raw:
        return ""
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return ""

def _normalize_activation(value: Any) -> dict:
    """Normalize one term's channel/common or contextual activation rule.

    Missing activation data is deliberately treated as ``always`` so every
    existing channel vocabulary file remains behavior-compatible.  Contextual
    rules may use keywords, a date window, or both; an empty contextual rule is
    preserved but never activates, which is safer than silently making it
    channel-wide.
    """
    if not isinstance(value, dict):
        return _empty_activation()
    mode = str(value.get("mode") or "always").strip().lower()
    if mode not in VOCAB_ACTIVATION_MODES:
        mode = "always"
    if mode == "always":
        return _empty_activation()

    keywords: list[str] = []
    seen: set[str] = set()
    for raw in value.get("keywords") or []:
        keyword = _safe_vocab_phrase(raw)
        folded = keyword.casefold() if keyword else ""
        if keyword and folded not in seen:
            seen.add(folded)
            keywords.append(keyword)
        if len(keywords) >= 20:
            break
    active_from = _normalize_iso_date(value.get("active_from"))
    active_until = _normalize_iso_date(value.get("active_until"))
    if active_from and active_until and active_from > active_until:
        active_from, active_until = active_until, active_from
    return {
        "mode": "context",
        "keywords": keywords,
        "active_from": active_from,
        "active_until": active_until,
    }

def _normalize_string_list(value: Any, allowed: set[str]) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for raw in value:
        item = str(raw or "").strip()
        if item in allowed and item not in out:
            out.append(item)
    return out

def _context_alias_hash(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def _normalize_context_alias(value: Any, channel_id: str) -> dict | None:
    if not isinstance(value, dict):
        return None
    source = _safe_vocab_phrase(value.get("source_phrase"))
    target = _safe_vocab_phrase(value.get("target_phrase"))
    if not source or not target or source == target:
        return None
    channel_scope = _safe_channel_id(str(value.get("channel_scope") or channel_id))
    if channel_scope != _safe_channel_id(channel_id):
        return None
    approval = value.get("manager_approval") if isinstance(value.get("manager_approval"), dict) else {}
    approved = approval.get("approved") is True
    provenance = {
        "approved": approved,
        "approved_at": _bounded_text(approval.get("approved_at"), 64),
        "source": _bounded_text(approval.get("source"), 64),
    }
    allowed_contexts = _normalize_string_list(value.get("allowed_contexts"), _ALLOWED_CONTEXTS)
    forbidden_contexts = _normalize_string_list(value.get("forbidden_contexts"), _FORBIDDEN_CONTEXTS)
    surfaces = _normalize_string_list(value.get("applicable_surfaces"), _APPLICABLE_SURFACES)
    if not allowed_contexts or not surfaces:
        return None
    unsigned = {
        "schema_version": CONTEXT_ALIAS_SCHEMA_VERSION,
        "source_phrase": source,
        "target_phrase": target,
        "allowed_contexts": allowed_contexts,
        "forbidden_contexts": forbidden_contexts,
        "applicable_surfaces": surfaces,
        "channel_scope": channel_scope,
        "manager_approval": provenance,
        "version": max(1, _safe_int(value.get("version"), default=1)),
    }
    unsigned["rule_hash"] = _context_alias_hash(unsigned)
    return unsigned

def _normalize_feedback(data: Any) -> dict:
    out = {"candidates": {}, "terms": {}}
    if not isinstance(data, dict):
        return out
    for bucket in ("candidates", "terms"):
        raw_bucket = data.get(bucket) or {}
        if not isinstance(raw_bucket, dict):
            continue
        for raw_term, raw_meta in raw_bucket.items():
            term = (raw_term or "").strip() if isinstance(raw_term, str) else ""
            if not term or not isinstance(raw_meta, dict):
                continue
            state = (raw_meta.get("state") or "").strip()
            if state not in _FEEDBACK_EVENT_TYPES:
                state = ""
            events: list[dict] = []
            for ev in raw_meta.get("events") or []:
                if not isinstance(ev, dict):
                    continue
                ev_type = (ev.get("type") or "").strip()
                if ev_type not in _FEEDBACK_EVENT_TYPES:
                    continue
                events.append({
                    "type": ev_type,
                    "at": (ev.get("at") or "").strip(),
                    "source": (ev.get("source") or "").strip(),
                    "note": (ev.get("note") or "").strip(),
                })
            out[bucket][term] = {
                "state": state,
                "count": _safe_int(raw_meta.get("count"), default=len(events)),
                "updated_at": (raw_meta.get("updated_at") or "").strip(),
                "events": events[-20:],
            }
    return out

def _safe_int(value: Any, *, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return max(0, int(default or 0))
