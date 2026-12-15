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

CANONICAL_VOCAB_RELATIVE = Path("data") / "streamer_vocab"

CONTEXT_ALIAS_SCHEMA_VERSION = "streamer_vocab_context_alias.v1"

VOCAB_SOURCE_STATUS_SCHEMA_VERSION = "streamer_vocab_source_status.v1"

VOCAB_MIGRATION_SCHEMA_VERSION = "streamer_vocab_migration_preview.v1"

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

_ROLE_FOLLOW_RE = re.compile(
    r"^\s*(?:1\s*티어|티어|유저|포지션|챔피언|캐릭터|픽|장인|메인|역할)(?:\b|$)"
)

_ACTION_FOLLOW_RE = re.compile(
    r"^\s*(?:하(?:다|는|고|면|자|세요)|한(?:다|다고|다면)|했|해(?:\s*준|\s*주|요|라|서|도|야)?|"
    r"받|해준|해주)"
)

_ACTION_PREFIX_RE = re.compile(r"(?:팀|방송|선수|친구|동료|시청자)(?:을|를)\s*$")

_QUOTED_SPAN_RE = re.compile(r'"[^"\n]*"|“[^”\n]*”|‘[^’\n]*’')

_FEEDBACK_EVENT_TYPES = {
    "registered",
    "hidden",
    "demoted",
    "delete_suggested",
    "restored",
}

_GENERIC_CONTEXT_TERMS = {
    "게임",
    "요약",
    "시간",
    "실제",
    "시스템",
    "아이템",
    "내용",
    "방송",
    "후보",
    "상황",
    "설명",
    "참여자",
    "채널",
    "리포트",
    "문서",
    "맥락",
    "장면",
    "이야기",
    "진행",
    "부분",
    "정도",
    "화면",
    "사용",
    "등록",
    "단어",
    "사전",
    "관리자",
}

_GENERIC_SUFFIX_RE = re.compile(
    r"(정보|목록|요약|설명|후보|내용|상황|시간|시스템|아이템|방송|리포트|문서)$"
)

_DOMAIN_HINT_RE = re.compile(
    r"(모라|시티|서버|마크|마인크래프트|악행|지수|자경단|전직|전직권|직업|"
    r"권$|길드|월드|레이드|보스|스킬|퀘스트|던전|파티|랭크|시즌|캐릭|캐릭터)"
)

_USEFUL_PHRASE_TAILS = {
    "서버",
    "월드",
    "시즌",
    "지수",
    "전직권",
    "직업",
    "길드",
    "레이드",
    "던전",
    "권",
}

_JAMO_RE = re.compile(r"[ㄱ-ㅎㅏ-ㅣ]")

_TOKEN_RE = re.compile(r"[A-Za-z가-힣][A-Za-z0-9가-힣]{1,}")

_SUGGESTION_SCORE_MIN = 10.0

def _safe_channel_id(channel_id: str) -> str:
    """파일명 안전성 — channel_id 가 이상값이어도 잘못된 파일경로를 만들지 않게."""
    cleaned = re.sub(r"[^A-Za-z0-9_\-]", "_", channel_id or "")
    return cleaned or "unknown"

def vocab_path(channel_id: str, vocab_dir: str | Path = VOCAB_DIR_DEFAULT) -> Path:
    return Path(vocab_dir) / f"{_safe_channel_id(channel_id)}.json"

def resolve_vocab_roots(
    *,
    runtime_root: str | Path | None = None,
    code_root: str | Path | None = None,
    canonical_override: str | Path | None = None,
) -> tuple[Path, Path]:
    """Return canonical shared and checkout-local compatibility roots.

    The canonical root follows the same runtime-data-root resolver as work,
    output, site, and manager-owned data.  The checkout-local directory remains
    read-only compatibility input until a manager explicitly saves/migrates.
    """
    if canonical_override:
        canonical = Path(canonical_override).expanduser().resolve()
    else:
        if runtime_root is None:
            from pipeline.config import runtime_data_root

            runtime_root = runtime_data_root()
        canonical = Path(runtime_root).expanduser().resolve() / CANONICAL_VOCAB_RELATIVE
    if code_root is None:
        code_root = Path(__file__).resolve().parent.parent
    legacy = Path(code_root).expanduser().resolve() / VOCAB_DIR_DEFAULT
    return canonical, legacy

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

def _load_vocab_state(channel_id: str, vocab_dir: str | Path) -> tuple[dict, str]:
    path = vocab_path(channel_id, vocab_dir)
    if not path.is_file():
        return empty_vocab(channel_id), "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty_vocab(channel_id), "corrupted"
    if not isinstance(data, dict):
        return empty_vocab(channel_id), "corrupted"
    return _normalize(data, channel_id), "present"

def _semantic_vocab_payload(vocab: dict) -> dict:
    norm = _normalize(vocab, str((vocab or {}).get("channel_id") or ""))
    return {
        "channel_id": norm["channel_id"],
        "channel_name": norm["channel_name"],
        "whitelist": norm["whitelist"],
        "blacklist": norm["blacklist"],
        "context_aliases": norm["context_aliases"],
        "feedback": norm["feedback"],
    }

def vocab_content_hash(vocab: dict) -> str:
    raw = json.dumps(
        _semantic_vocab_payload(vocab),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def load_effective_vocab(
    channel_id: str,
    *,
    canonical_dir: str | Path,
    legacy_dir: str | Path,
) -> tuple[dict, dict]:
    """Load manager-approved vocab with canonical-first compatibility fallback."""
    canonical, canonical_state = _load_vocab_state(channel_id, canonical_dir)
    legacy, legacy_state = _load_vocab_state(channel_id, legacy_dir)
    if canonical_state == "present":
        selected = canonical
        selected_source = "canonical"
    elif legacy_state == "present":
        selected = legacy
        selected_source = "compatibility"
    else:
        selected = empty_vocab(channel_id)
        selected_source = "empty"

    conflict = (
        canonical_state == "present"
        and legacy_state == "present"
        and vocab_content_hash(canonical) != vocab_content_hash(legacy)
    )
    status = {
        "schema_version": VOCAB_SOURCE_STATUS_SCHEMA_VERSION,
        "selected_source": selected_source,
        "selected_source_label": {
            "canonical": "공용 승인 단어장",
            "compatibility": "기존 checkout 단어장",
            "empty": "저장된 승인 단어장 없음",
        }[selected_source],
        "canonical_state": canonical_state,
        "canonical_state_label": {
            "present": "공용 단어장 사용 가능",
            "missing": "공용 단어장 없음",
            "corrupted": "공용 단어장 확인 필요",
        }[canonical_state],
        "compatibility_state": legacy_state,
        "compatibility_state_label": {
            "present": "기존 단어장 읽기 가능",
            "missing": "기존 단어장 없음",
            "corrupted": "기존 단어장 확인 필요",
        }[legacy_state],
        "conflict": conflict,
        "conflict_label": "두 단어장 내용이 달라 검토 필요" if conflict else "",
        "approved_term_count": len(selected.get("whitelist") or []),
        "scoped_term_count": sum(
            1
            for entry in selected.get("whitelist") or []
            if _normalize_activation(entry.get("activation"))["mode"] == "context"
        ),
        "context_alias_count": len(selected.get("context_aliases") or []),
        "last_changed_at": str(selected.get("updated_at") or ""),
        "channel_scope": str(selected.get("channel_id") or channel_id),
        "absolute_paths_exposed": False,
    }
    return selected, status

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

def list_vocabs(vocab_dir: str | Path = VOCAB_DIR_DEFAULT) -> list[dict]:
    """존재하는 모든 채널 vocab 파일 메타데이터.

    반환: [{channel_id, channel_name, whitelist_count, blacklist_count, updated_at}]
    """
    root = Path(vocab_dir)
    if not root.is_dir():
        return []
    out = []
    for p in sorted(root.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        norm = _normalize(data, p.stem)
        out.append({
            "channel_id": norm["channel_id"] or p.stem,
            "channel_name": norm["channel_name"],
            "whitelist_count": len(norm["whitelist"]),
            "blacklist_count": len(norm["blacklist"]),
            "updated_at": norm["updated_at"],
        })
    return out

def list_effective_vocabs(
    *,
    canonical_dir: str | Path,
    legacy_dir: str | Path,
) -> list[dict]:
    channel_ids = {
        path.stem
        for root in (Path(canonical_dir), Path(legacy_dir))
        if root.is_dir()
        for path in root.glob("*.json")
    }
    out: list[dict] = []
    for channel_id in sorted(channel_ids):
        vocab, status = load_effective_vocab(
            channel_id,
            canonical_dir=canonical_dir,
            legacy_dir=legacy_dir,
        )
        out.append(
            {
                "channel_id": vocab.get("channel_id") or channel_id,
                "channel_name": vocab.get("channel_name") or "",
                "whitelist_count": len(vocab.get("whitelist") or []),
                "blacklist_count": len(vocab.get("blacklist") or []),
                "context_alias_count": len(vocab.get("context_aliases") or []),
                "scoped_term_count": sum(
                    1
                    for entry in vocab.get("whitelist") or []
                    if _normalize_activation(entry.get("activation"))["mode"] == "context"
                ),
                "updated_at": vocab.get("updated_at") or "",
                "selected_source": status["selected_source"],
                "conflict": status["conflict"],
            }
        )
    return out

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

def normalize_vocab(data: Any, channel_id: str) -> dict:
    """Public safe normalizer for admin previews and shadow-only evaluation."""
    return _normalize(data, channel_id)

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

def record_feedback(
    vocab: dict,
    *,
    target: str,
    term: str,
    event_type: str,
    source: str = "admin",
    note: str = "",
) -> dict:
    """Return vocab with lightweight manager feedback metadata appended.

    Feedback stores only term labels and admin action metadata. It does not
    store report text, snippets, cookies, or private generated artifacts.
    """
    target = "terms" if target == "term" or target == "terms" else "candidates"
    term = (term or "").strip()
    event_type = (event_type or "").strip()
    if not term:
        raise ValueError("term 필수")
    if event_type not in _FEEDBACK_EVENT_TYPES:
        raise ValueError(f"unsupported feedback event: {event_type}")

    norm = _normalize(vocab or {}, (vocab or {}).get("channel_id") or "")
    feedback = norm.setdefault("feedback", {"candidates": {}, "terms": {}})
    bucket = feedback.setdefault(target, {})
    meta = bucket.setdefault(term, {"state": "", "count": 0, "updated_at": "", "events": []})
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    meta["state"] = event_type
    meta["count"] = int(meta.get("count") or 0) + 1
    meta["updated_at"] = now
    events = list(meta.get("events") or [])
    events.append({
        "type": event_type,
        "at": now,
        "source": (source or "admin").strip(),
        "note": (note or "").strip(),
    })
    meta["events"] = events[-20:]
    return norm

def update_vocab_feedback(
    channel_id: str,
    *,
    term: str,
    event_type: str,
    target: str = "candidate",
    source: str = "admin",
    note: str = "",
    vocab_dir: str | Path = VOCAB_DIR_DEFAULT,
) -> Path:
    if not channel_id:
        raise ValueError("channel_id 필수")
    vocab = load_vocab(channel_id, vocab_dir)
    updated = record_feedback(
        vocab,
        target=target,
        term=term,
        event_type=event_type,
        source=source,
        note=note,
    )
    return save_vocab(channel_id, updated, vocab_dir)

def _observed_date(value: str) -> date | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.date()

def _entry_activation_matches(entry: dict, evidence_text: str, observed_at: str) -> bool:
    activation = _normalize_activation(entry.get("activation"))
    if activation["mode"] == "always":
        return True

    keywords = activation["keywords"]
    if not keywords and not activation["active_from"] and not activation["active_until"]:
        return False
    folded_evidence = str(evidence_text or "").casefold()
    if keywords and not any(keyword.casefold() in folded_evidence for keyword in keywords):
        return False

    if activation["active_from"] or activation["active_until"]:
        observed = _observed_date(observed_at)
        if observed is None:
            return False
        if activation["active_from"] and observed < date.fromisoformat(activation["active_from"]):
            return False
        if activation["active_until"] and observed > date.fromisoformat(activation["active_until"]):
            return False
    return True

def partition_whitelist_terms(
    vocab: dict,
    *,
    evidence_text: str = "",
    observed_at: str = "",
) -> tuple[list[str], list[str]]:
    """Return active terms as ``(current-context, channel-background)``.

    The full dictionary can grow without becoming the Whisper prompt.  Terms
    whose spelling/alias is visible in current pre-STT evidence, plus active
    game/event/date terms, form the priority group.  Unmatched channel-wide
    terms remain available as a small fallback pool.
    """
    feedback_terms = ((vocab.get("feedback") or {}).get("terms") or {})
    lowered_states = {
        term
        for term, meta in feedback_terms.items()
        if isinstance(meta, dict) and meta.get("state") in {"demoted", "delete_suggested"}
    }
    folded_evidence = str(evidence_text or "").casefold()
    priority: list[tuple[int, int, str]] = []
    background: list[tuple[int, str]] = []
    for index, entry in enumerate(vocab.get("whitelist") or []):
        term = str(entry.get("term") or "").strip()
        if not term or term in lowered_states:
            continue
        if not _entry_activation_matches(entry, evidence_text, observed_at):
            continue
        activation = _normalize_activation(entry.get("activation"))
        term_hits = folded_evidence.count(term.casefold())
        alias_hits = sum(
            folded_evidence.count(str(alias).casefold())
            for alias in entry.get("aliases") or []
            if str(alias).strip()
        )
        is_contextual = activation["mode"] == "context"
        if term_hits or alias_hits or is_contextual:
            score = (term_hits * 100) + (alias_hits * 50) + (25 if is_contextual else 0)
            priority.append((-score, index, term))
        else:
            background.append((index, term))
    priority.sort()
    background.sort()
    return [term for _score, _index, term in priority], [term for _index, term in background]

def whitelist_terms(
    vocab: dict,
    *,
    evidence_text: str = "",
    observed_at: str = "",
) -> list[str]:
    """Return all active terms, current-context terms first."""
    priority, background = partition_whitelist_terms(
        vocab,
        evidence_text=evidence_text,
        observed_at=observed_at,
    )
    return [*priority, *background]

def alias_replacements(
    vocab: dict,
    *,
    evidence_text: str = "",
    observed_at: str = "",
) -> list[tuple[str, str]]:
    """recorrect_srt 가 LLM 없이 즉시 적용할 (old, new) 매핑.

    각 whitelist 엔트리의 alias → term. blacklist 와 충돌하는 것은 제외.
    체인 충돌 (한 term 이 다른 alias) 도 제외.
    """
    bl = set(vocab.get("blacklist") or [])
    pairs: list[tuple[str, str]] = []
    active_terms = set(whitelist_terms(
        vocab,
        evidence_text=evidence_text,
        observed_at=observed_at,
    ))
    all_terms = {w["term"] for w in vocab.get("whitelist", []) if w.get("term")}
    for w in vocab.get("whitelist", []):
        term = (w.get("term") or "").strip()
        if not term or term not in active_terms:
            continue
        for alias in w.get("aliases") or []:
            alias = (alias or "").strip()
            if not alias or alias == term:
                continue
            if alias in bl:
                continue

            if alias in all_terms:
                continue
            pairs.append((alias, term))

    pairs.sort(key=lambda p: (-len(p[0]), p[0]))
    return pairs

def _context_match_kind(
    text: str,
    start: int,
    end: int,
    rule: dict,
    known_terms: set[str],
) -> str:
    source = str(rule.get("source_phrase") or "")
    allowed = set(rule.get("allowed_contexts") or [])
    before = text[max(0, start - 24):start]
    after = text[end:end + 24]
    if _ACTION_FOLLOW_RE.match(after) or _ACTION_PREFIX_RE.search(before):
        return "action_support"
    if source.strip() != "서포트" and "exact_phrase" in allowed:
        return "exact_phrase"
    if _ROLE_FOLLOW_RE.match(after):
        return "role_noun"
    previous_token = re.search(r"([A-Za-z가-힣][A-Za-z0-9가-힣]{1,20})\s*$", before)
    if previous_token and previous_token.group(1) in known_terms:
        return "game_role"
    return "ambiguous"

def apply_context_aliases(
    text: str,
    vocab: dict,
    *,
    surface: str,
    channel_id: str,
    quoted: bool = False,
) -> tuple[str, dict]:
    """Apply only manager-approved, context-supported phrase aliases.

    This adapter is deterministic and side-effect free.  It intentionally
    treats quoted speech as immutable and never turns a plain vocabulary term
    into a global replacement rule.
    """
    source_text = str(text or "")
    diagnostics = {
        "schema_version": "streamer_vocab_context_alias_result.v1",
        "surface": surface,
        "applied_count": 0,
        "rejected_count": 0,
        "applied_rule_hashes": [],
        "rejection_codes": [],
        "raw_content_included": False,
    }
    if quoted or surface == "quoted_speech":
        diagnostics["rejection_codes"].append("quoted_speech_immutable")
        return source_text, diagnostics
    if surface not in _APPLICABLE_SURFACES:
        diagnostics["rejection_codes"].append("unsupported_surface")
        return source_text, diagnostics

    normalized_vocab = _normalize(vocab, channel_id)
    current = source_text
    known_terms = {
        str(row.get("term") or "").strip()
        for row in normalized_vocab.get("whitelist") or []
        if isinstance(row, dict) and str(row.get("term") or "").strip()
    }
    for rule in normalized_vocab.get("context_aliases") or []:
        if not isinstance(rule, dict):
            continue
        if rule.get("manager_approval", {}).get("approved") is not True:
            diagnostics["rejected_count"] += 1
            diagnostics["rejection_codes"].append("manager_approval_absent")
            continue
        if _safe_channel_id(str(rule.get("channel_scope") or "")) != _safe_channel_id(channel_id):
            diagnostics["rejected_count"] += 1
            diagnostics["rejection_codes"].append("channel_mismatch")
            continue
        if surface not in set(rule.get("applicable_surfaces") or []):
            diagnostics["rejected_count"] += 1
            diagnostics["rejection_codes"].append("surface_not_allowed")
            continue
        source = str(rule.get("source_phrase") or "")
        target = str(rule.get("target_phrase") or "")
        if not source or source not in current:
            continue
        allowed = set(rule.get("allowed_contexts") or [])
        forbidden = set(rule.get("forbidden_contexts") or [])
        pieces: list[str] = []
        cursor = 0
        applied_for_rule = 0
        quoted_ranges = [
            (quoted_match.start(), quoted_match.end())
            for quoted_match in _QUOTED_SPAN_RE.finditer(current)
        ]
        for match in re.finditer(re.escape(source), current):
            pieces.append(current[cursor:match.start()])
            inside_quote = any(
                quote_start <= match.start() and match.end() <= quote_end
                for quote_start, quote_end in quoted_ranges
            )
            kind = (
                "quoted_speech"
                if inside_quote
                else _context_match_kind(
                    current,
                    match.start(),
                    match.end(),
                    rule,
                    known_terms,
                )
            )
            if kind in allowed and kind not in forbidden:
                pieces.append(target)
                applied_for_rule += 1
            else:
                pieces.append(match.group(0))
                diagnostics["rejected_count"] += 1
                diagnostics["rejection_codes"].append(
                    "forbidden_context" if kind in forbidden else f"context_not_allowed:{kind}"
                )
            cursor = match.end()
        pieces.append(current[cursor:])
        current = "".join(pieces)
        if applied_for_rule:
            diagnostics["applied_count"] += applied_for_rule
            diagnostics["applied_rule_hashes"].append(str(rule.get("rule_hash") or ""))
    diagnostics["rejection_codes"] = sorted(set(diagnostics["rejection_codes"]))
    diagnostics["applied_rule_hashes"] = sorted(
        {item for item in diagnostics["applied_rule_hashes"] if item}
    )
    return current, diagnostics

def preview_vocab_migration(
    channel_id: str,
    *,
    canonical_dir: str | Path,
    legacy_dir: str | Path,
) -> dict:
    canonical, canonical_state = _load_vocab_state(channel_id, canonical_dir)
    legacy, legacy_state = _load_vocab_state(channel_id, legacy_dir)
    if legacy_state != "present":
        action = "nothing_to_migrate"
    elif canonical_state == "missing":
        action = "copy_to_shared"
    elif canonical_state == "corrupted":
        action = "review_shared_file"
    elif vocab_content_hash(canonical) == vocab_content_hash(legacy):
        action = "already_same"
    else:
        action = "review_conflict"
    unsigned = {
        "schema_version": VOCAB_MIGRATION_SCHEMA_VERSION,
        "channel_id": _safe_channel_id(channel_id),
        "canonical_state": canonical_state,
        "compatibility_state": legacy_state,
        "canonical_content_hash": (
            vocab_content_hash(canonical) if canonical_state == "present" else ""
        ),
        "compatibility_content_hash": (
            vocab_content_hash(legacy) if legacy_state == "present" else ""
        ),
        "proposed_action": action,
        "legacy_preserved": True,
        "writes_performed": False,
        "approved_term_count": len(legacy.get("whitelist") or []),
        "context_alias_count": len(legacy.get("context_aliases") or []),
        "absolute_paths_exposed": False,
    }
    unsigned["manifest_hash"] = _context_alias_hash(unsigned)
    return unsigned

def apply_vocab_migration(
    channel_id: str,
    *,
    canonical_dir: str | Path,
    legacy_dir: str | Path,
    expected_manifest_hash: str,
    confirm: bool,
) -> dict:
    preview = preview_vocab_migration(
        channel_id,
        canonical_dir=canonical_dir,
        legacy_dir=legacy_dir,
    )
    if not confirm:
        raise ValueError("manager confirmation required")
    if not expected_manifest_hash or expected_manifest_hash != preview["manifest_hash"]:
        raise ValueError("migration preview changed; preview again")
    if preview["proposed_action"] != "copy_to_shared":
        raise ValueError(f"migration is not safe to apply: {preview['proposed_action']}")
    legacy, legacy_state = _load_vocab_state(channel_id, legacy_dir)
    if legacy_state != "present":
        raise ValueError("compatibility vocab unavailable")
    path = save_vocab(channel_id, legacy, canonical_dir)
    return {
        "schema_version": "streamer_vocab_migration_receipt.v1",
        "channel_id": _safe_channel_id(channel_id),
        "manifest_hash": expected_manifest_hash,
        "result": "copied_to_shared",
        "created_canonical_file": True,
        "legacy_preserved": True,
        "canonical_content_hash": vocab_content_hash(load_vocab(channel_id, canonical_dir)),
        "rollback": {
            "action": "remove_created_canonical_only",
            "requires_explicit_confirmation": True,
            "legacy_remains_available": True,
        },
        "file_name": path.name,
        "absolute_paths_exposed": False,
    }

def rollback_vocab_migration(
    receipt: dict,
    *,
    canonical_dir: str | Path,
    confirm: bool,
) -> dict:
    if not confirm:
        raise ValueError("manager confirmation required")
    if not isinstance(receipt, dict) or receipt.get("schema_version") != "streamer_vocab_migration_receipt.v1":
        raise ValueError("invalid migration receipt")
    if receipt.get("created_canonical_file") is not True:
        raise ValueError("rollback is allowed only for a file created by migration")
    channel_id = _safe_channel_id(str(receipt.get("channel_id") or ""))
    path = vocab_path(channel_id, canonical_dir)
    if path.is_file():
        current = load_vocab(channel_id, canonical_dir)
        if vocab_content_hash(current) != str(receipt.get("canonical_content_hash") or ""):
            raise ValueError("canonical vocab changed after migration; rollback refused")
        path.unlink()
    return {
        "schema_version": "streamer_vocab_migration_rollback.v1",
        "channel_id": channel_id,
        "result": "canonical_copy_removed",
        "legacy_preserved": True,
        "absolute_paths_exposed": False,
    }

def build_context_alias_markdown_shadow(
    markdown: str,
    vocab: dict,
    *,
    channel_id: str,
    include_candidate_text: bool = False,
) -> dict:
    """Evaluate context aliases by report surface without mutating artifacts."""
    source_text = str(markdown or "")
    current_section = "summary"
    output_lines: list[str] = []
    surface_metrics: dict[str, dict[str, int]] = {
        key: {"lines": 0, "applied": 0, "rejected": 0}
        for key in ("title", "summary", "timeline", "hashtag", "quoted_speech")
    }
    changed_lines = 0
    applied_hashes: set[str] = set()
    rejection_codes: set[str] = set()

    for line in source_text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("###") or stripped.startswith("##"):
            heading = re.sub(r"^#+\s*", "", stripped)
            if "타임라인" in heading:
                current_section = "timeline"
            elif "방송 분석 리포트" not in heading:
                current_section = "summary"

        if stripped.startswith(">") or re.match(r"^\s*-\s*근거\s*:", line):
            surface = "quoted_speech"
            quoted = True
        elif stripped.startswith("##") and "방송 분석 리포트" in stripped:
            surface = "title"
            quoted = False
        elif "#" in stripped and "핵심 요약" in stripped:
            surface = "hashtag"
            quoted = False
        else:
            surface = current_section
            quoted = False

        corrected, diagnostics = apply_context_aliases(
            line,
            vocab,
            surface=surface,
            channel_id=channel_id,
            quoted=quoted,
        )
        metric = surface_metrics[surface]
        metric["lines"] += 1
        metric["applied"] += int(diagnostics.get("applied_count") or 0)
        metric["rejected"] += int(diagnostics.get("rejected_count") or 0)
        applied_hashes.update(diagnostics.get("applied_rule_hashes") or [])
        rejection_codes.update(diagnostics.get("rejection_codes") or [])
        if corrected != line:
            changed_lines += 1
        output_lines.append(corrected)

    candidate = "".join(output_lines)
    result = {
        "schema_version": "streamer_vocab_context_alias_shadow.v1",
        "channel_id": _safe_channel_id(channel_id),
        "source_sha256": hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
        "candidate_sha256": hashlib.sha256(candidate.encode("utf-8")).hexdigest(),
        "changed_line_count": changed_lines,
        "applied_count": sum(row["applied"] for row in surface_metrics.values()),
        "rejected_count": sum(row["rejected"] for row in surface_metrics.values()),
        "surface_metrics": surface_metrics,
        "applied_rule_hashes": sorted(applied_hashes),
        "rejection_codes": sorted(rejection_codes),
        "public_output_changed": False,
        "prompt_defaults_changed": False,
        "persistent_write_performed": False,
        "raw_content_included": bool(include_candidate_text),
    }
    if include_candidate_text:
        result["candidate_markdown"] = candidate
    return result

def suggest_recurring_context_terms(
    channel_id: str,
    work_dir: str | Path,
    *,
    vocab_dir: str | Path = VOCAB_DIR_DEFAULT,
    legacy_vocab_dir: str | Path | None = None,
    video_nos: list[str] | set[str] | tuple[str, ...] | None = None,
    min_videos: int = 2,
    limit: int = 30,
    max_context_files: int = 80,
) -> list[dict]:
    """Return manager-review candidates from recurring per-VOD context docs.

    This is intentionally read-only. It never mutates ``streamer_vocab`` and it
    requires recurrence across multiple VOD context files by default, so one-off
    event terms remain per-VOD context instead of silently becoming channel
    vocabulary.
    """
    if not channel_id:
        return []

    min_videos = max(2, int(min_videos or 2))
    limit = max(1, int(limit or 1))
    max_context_files = max(1, int(max_context_files or 1))
    allowed_videos = {str(v) for v in video_nos or [] if str(v).strip()}

    if legacy_vocab_dir is None:
        vocab = load_vocab(channel_id, vocab_dir)
    else:
        vocab, _source_status = load_effective_vocab(
            channel_id,
            canonical_dir=vocab_dir,
            legacy_dir=legacy_vocab_dir,
        )

    existing_terms = {
        str(entry.get("term") or "").strip()
        for entry in vocab.get("whitelist") or []
        if str(entry.get("term") or "").strip()
    }
    existing_terms.update(
        (b or "").strip() for b in vocab.get("blacklist", []) if isinstance(b, str)
    )

    try:
        from pipeline.lexicon import _is_likely_proper, _tokenize
    except Exception as exc:
        logger.warning(f"streamer_vocab suggestions: tokenizer unavailable: {exc}")
        return []

    root = Path(work_dir)
    if not root.is_dir():
        return []

    feedback = vocab.get("feedback") or {}
    candidate_feedback = feedback.get("candidates") or {}

    per_term: dict[str, dict] = {}
    scanned = 0
    for ctx_path in sorted(root.glob("*/*_context.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        if scanned >= max_context_files:
            break
        video_no = ctx_path.parent.name
        if allowed_videos and video_no not in allowed_videos:
            continue
        try:
            text = ctx_path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.debug(f"streamer_vocab suggestions: context read skipped {ctx_path}: {exc}")
            continue
        if not text.strip():
            continue
        scanned += 1
        content = _context_content_text(text)
        terms = _context_candidate_terms(content, _tokenize, _is_likely_proper)
        if not terms:
            continue
        counts: dict[str, int] = {}
        for term in terms:
            if term in existing_terms:
                continue
            counts[term] = counts.get(term, 0) + 1
        for term, count in counts.items():
            snippet = _context_snippet(content, term)
            item = per_term.setdefault(
                term,
                {"term": term, "occurrences": 0, "source_videos": set(), "sources": []},
            )
            item["occurrences"] += count
            item["source_videos"].add(video_no)
            if len(item["sources"]) < 3:
                item["sources"].append({
                    "video_no": video_no,
                    "file": ctx_path.name,
                    "occurrences": count,
                    "snippet": snippet,
                })

    candidates: list[dict] = []
    for item in per_term.values():
        source_videos = sorted(item["source_videos"])
        if len(source_videos) < min_videos:
            continue
        scored = _score_candidate(item["term"], item, scanned, candidate_feedback)
        if scored["state"] in {"hidden", "delete_suggested"}:
            continue
        row = {
            "term": item["term"],
            "source_count": len(source_videos),
            "occurrences": item["occurrences"],
            "source_videos": source_videos[:8],
            "sources": item["sources"],
            "note": f"context.md recurring term ({len(source_videos)} VODs)",
            "quality_score": scored["score"],
            "quality_tier": scored["tier"],
            "quality_reasons": scored["reasons"],
            "feedback_state": scored["state"],
        }
        if scored["score"] >= _SUGGESTION_SCORE_MIN:
            candidates.append(row)

    candidates.sort(
        key=lambda item: (
            -float(item.get("quality_score") or 0),
            -int(item["source_count"]),
            -int(item["occurrences"]),
            -len(str(item["term"])),
            str(item["term"]),
        )
    )
    return candidates[:limit]

def _context_content_text(text: str) -> str:
    """Select content before tokenization, never rank a prompt's wrapper.

    Recent-context Markdown has a producer-defined envelope: only item titles
    and non-metadata excerpts are content. Matched search terms, diagnostics and
    prompt instructions are not independent evidence of a spoken name. Freeform
    manager notes retain prose outside explicitly labelled instruction sections.
    This projection is read-only and does not change STT or approved vocabulary.
    """
    from pipeline.lexicon import _strip_code_artifacts

    text = re.sub(r"(?ms)^\s*(`{3,}|~{3,})[^\n]*\n.*?(?:^\s*\1\s*$|\Z)", "", text)
    text = re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.DOTALL)
    generated = bool(re.search(r"(?m)^#{2,3}\s+(?:최근 .+ 공개 맥락|공개 맥락 후보)", text))
    in_items = False
    item_role = ""
    excluded_depth: int | None = None
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", stripped)
        if generated:
            if heading:
                in_items = heading.group(2) == "공개 맥락 후보"
                item_role = ""
                continue
            if not in_items:
                continue
            item = re.match(r"^-\s+\[[^\]]+\]\s+(.+)", stripped)
            if item:
                role = re.search(r"\brole=([A-Za-z_]+)", item.group(1))
                item_role = role.group(1) if role else ""
                line = item.group(1)
            elif item_role in {"public_context", "community_reaction", "context_hint"} and stripped.startswith("- snippet:"):
                line = stripped.removeprefix("- snippet:").strip()
            else:
                continue
        else:
            label = heading.group(2) if heading else stripped.rstrip(":：")
            if re.fullmatch(
                r"사용 규칙|사용 지침|시스템 지침|프롬프트|수집 상태|진단 정보|"
                r"(?:system |prompt )?instructions|diagnostics|metadata",
                label, re.IGNORECASE,
            ):
                excluded_depth = len(heading.group(1)) if heading else 6
                continue
            if excluded_depth is not None:
                if heading and len(heading.group(1)) <= excluded_depth:
                    excluded_depth = None
                else:
                    continue
            field = re.match(r"^\s*(?:[-*]\s+)?([a-z_][a-z0-9_.-]*)\s*[:=]\s*(.*)$", line)
            if field:
                if field.group(1) not in {"title", "text", "content", "snippet"}:
                    continue
                line = field.group(2)


        if re.search(r"\bURL Source\s*:", line, re.IGNORECASE):
            body = re.split(r"\bMarkdown Content\s*:", line, maxsplit=1, flags=re.IGNORECASE)
            if len(body) != 2 or re.search(r"\bWarning\s*:", body[0], re.IGNORECASE):
                continue
            line = body[1]

        line = re.sub(r"\([^()\n]*\b[A-Za-z_]\w*\s*=[^\n)]*(?:\)|$)", "", line)
        line = re.sub(r"!?\[([^\]]+)\]\(https?://[^\s)]+\)", r"\1", line)
        line = re.sub(r"(?:https?://|www\.)[^\s<>()]+", "", line, flags=re.IGNORECASE)
        if line.strip():
            lines.append(line.strip())
    return _strip_code_artifacts("\n".join(lines))

def _context_candidate_terms(text: str, tokenize, is_likely_proper) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for raw in tokenize(text):
        if is_likely_proper(raw) and raw not in seen:
            seen.add(raw)
            terms.append(raw)
    for line in text.splitlines():
        tokens = [t for t in tokenize(line) if len(t) >= 2]
        if len(tokens) < 2:
            continue
        for size in (2,):
            for idx in range(0, len(tokens) - size + 1):
                phrase_tokens = tokens[idx:idx + size]
                phrase = " ".join(phrase_tokens)
                if phrase in seen:
                    continue
                if _is_generic_candidate(phrase):
                    continue
                likely_count = sum(1 for t in phrase_tokens if is_likely_proper(t))
                if likely_count < size:
                    continue
                if not _looks_useful_phrase(phrase_tokens):
                    continue
                seen.add(phrase)
                terms.append(phrase)
    return terms

def _feedback_state(feedback: dict, term: str) -> str:
    meta = feedback.get(term) if isinstance(feedback, dict) else None
    if not isinstance(meta, dict):
        return ""
    state = (meta.get("state") or "").strip()
    return state if state in _FEEDBACK_EVENT_TYPES else ""

def _score_candidate(term: str, item: dict, scanned_docs: int, feedback: dict) -> dict:
    source_count = max(0, int(len(item.get("source_videos") or [])))
    occurrences = max(0, int(item.get("occurrences") or 0))
    state = _feedback_state(feedback, term)
    reasons: list[str] = []
    if _is_generic_candidate(term):
        return {"score": -100.0, "tier": "blocked", "reasons": ["generic/common term"], "state": state}

    score = float(source_count * 6) + min(float(occurrences), 14.0)
    reasons.append(f"{source_count} VOD")
    if occurrences >= source_count * 2:
        score += 2.0
        reasons.append("repeated occurrences")

    compact = re.sub(r"\s+", "", term)
    if len(compact) >= 4:
        score += 2.0
        reasons.append("specific length")
    if len(compact) >= 6:
        score += 2.0
    if " " in term:
        score += 4.0
        reasons.append("phrase")
    if _looks_domain_specific(term):
        score += 4.0
        reasons.append("domain pattern")
    if _JAMO_RE.search(term):
        score += 2.0
        reasons.append("streamer slang shape")

    share = source_count / max(1, scanned_docs)
    if share >= 0.75 and source_count >= 4 and len(compact) <= 4 and not _looks_domain_specific(term):
        score -= 8.0
        reasons.append("template-like across docs")
    if _GENERIC_SUFFIX_RE.search(term) and not _looks_domain_specific(term):
        score -= 6.0
        reasons.append("generic suffix")

    if state == "demoted":
        score -= 100.0
        reasons.append("manager demoted")
    elif state == "restored":
        score += 4.0
        reasons.append("manager restored")
    elif state == "registered":
        score += 2.0
        reasons.append("manager registered before")

    tier = "high" if score >= _SUGGESTION_SCORE_MIN else "low"
    return {"score": round(score, 2), "tier": tier, "reasons": reasons, "state": state}

def _is_generic_candidate(term: str) -> bool:
    compact = re.sub(r"\s+", "", (term or "").strip())
    if not compact:
        return True
    parts = _TOKEN_RE.findall(term)
    if compact in _GENERIC_CONTEXT_TERMS:
        return True
    if parts and any(p in _GENERIC_CONTEXT_TERMS for p in parts):
        return True
    if len(compact) <= 2 and compact in _GENERIC_CONTEXT_TERMS:
        return True
    return False

def _looks_domain_specific(term: str) -> bool:
    return bool(_DOMAIN_HINT_RE.search(term or ""))

def _looks_useful_phrase(tokens: list[str]) -> bool:
    if len(tokens) != 2:
        return False
    head, tail = tokens
    if head in _GENERIC_CONTEXT_TERMS or tail in _GENERIC_CONTEXT_TERMS:
        return False
    if tail in _USEFUL_PHRASE_TAILS or any(tail.endswith(suffix) for suffix in ("권", "지수")):
        return _looks_domain_specific(" ".join(tokens))
    return False

def _context_snippet(text: str, term: str, radius: int = 36) -> str:
    """Small local-admin evidence excerpt for a suggested term."""
    if not text or not term:
        return ""
    compact = re.sub(r"\s+", " ", text).strip()
    idx = compact.find(term)
    if idx < 0:
        return compact[: radius * 2].strip()
    start = max(0, idx - radius)
    end = min(len(compact), idx + len(term) + radius)
    snippet = compact[start:end].strip()
    if start > 0:
        snippet = "..." + snippet
    if end < len(compact):
        snippet += "..."
    return snippet
