"""Manager-approved content-name cards used as bounded outline hints.

The store never owns VOD boundaries or D1/D2/Point truth.  It only supplies
approved names, aliases, common terms, and possible repeating units when an
exact name or alias is present in raw broadcast evidence.
"""

from __future__ import annotations

import json

import os

import re

import sys

import time

import unicodedata

import uuid

from contextlib import contextmanager

from copy import deepcopy

from datetime import datetime, timedelta, timezone

from functools import wraps

from pathlib import Path

from typing import Any, Iterable, Iterator

from urllib.parse import unquote, urlsplit

SCHEMA_VERSION = "content_info_store.v1"

CARD_SCHEMA_VERSION = "content_info_card.v1"

STATUS_DRAFT = "draft"

STATUS_APPROVED = "approved"

STATUS_DISABLED = "disabled"

VALID_ACTIVITY_KINDS = {"server", "tournament", "collab", "general"}

STORE_FILENAME = "cards.json"

MAX_HISTORY = 50

LOCK_TIMEOUT_SEC = 10.0

FORBIDDEN_STRUCTURE_KEYS = {
    "video_no", "vod_id", "d1", "d2", "point", "timeline", "summary",
    "highlight", "winner", "result", "sequence", "order", "start", "end",
    "correction", "manager_correction", "manager_correction_outline",
    "broadcast_map", "outline", "truth", "private", "private_info", "secret",
    "password", "token", "credential", "api_key",
}

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")

def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]

def _terms(value: Any, *, limit: int, item_limit: int = 80) -> list[str]:
    rows = value if isinstance(value, list) else []
    out: list[str] = []
    seen: set[str] = set()
    for raw in rows:
        item = _text(raw, item_limit)
        key = normalize_name(item)
        if item and key and key not in seen:
            seen.add(key)
            out.append(item)
        if len(out) >= limit:
            break
    return out

def _participants(value: Any, *, limit: int = 80) -> list[dict[str, str]]:
    rows = value if isinstance(value, list) else []
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        streamer_name = _text(raw.get("streamer_name") or raw.get("streamer"), 80)
        character = _text(raw.get("character_or_nickname") or raw.get("character") or raw.get("nickname"), 80)
        affiliation = _text(raw.get("affiliation_or_role") or raw.get("role") or raw.get("team"), 80)
        note = _text(raw.get("note"), 160)
        if not streamer_name and not character:
            continue
        key = (normalize_name(streamer_name), normalize_name(character))
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "streamer_name": streamer_name,
            "character_or_nickname": character,
            "affiliation_or_role": affiliation,
            "note": note,
        })
        if len(out) >= limit:
            break
    return out

def normalize_name(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold().strip()
    return re.sub(r"\s+", " ", text)

_GENERIC_SUBPAGE_LEAVES = frozenset({
    "참가자", "참여자", "참여 인원", "참가 인원", "참여 멤버", "참가 멤버",
    "규칙", "일정", "역사", "개요", "둘러보기", "사건사고", "논란", "시스템",
})

def derive_display_name(canonical_name: str, aliases: Iterable[str] = ()) -> str:
    clean = str(canonical_name or "").strip()
    if "/" in clean:
        parent, leaf = clean.rsplit("/", 1)
        leaf = leaf.strip()
        if normalize_name(leaf) in _GENERIC_SUBPAGE_LEAVES:
            parent_leaf = parent.rsplit("/", 1)[-1].strip()
            if len(parent_leaf) >= 2:
                return parent_leaf[:80]
        elif len(leaf) >= 2:
            return leaf[:80]
    for alias in aliases or ():
        item = str(alias or "").strip()
        if len(item) >= 2 and "/" not in item and normalize_name(item) not in _GENERIC_SUBPAGE_LEAVES:
            return item[:80]
    return clean[:80]

def normalize_reference_url(url: Any) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        return ""
    port = f":{parsed.port}" if parsed.port and not ((scheme == "http" and parsed.port == 80) or (scheme == "https" and parsed.port == 443)) else ""
    path = unicodedata.normalize("NFKC", unquote(parsed.path or "/"))
    if len(path) > 1:
        path = path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{host}{port}{path}{query}"

def normalize_content_payload(value: Any) -> dict[str, Any]:
    data = value if isinstance(value, dict) else {}
    forbidden = sorted(_find_forbidden_keys(data))
    if forbidden:
        raise ValueError("특정 방송의 목차·결과는 콘텐츠 정보 카드에 저장할 수 없습니다.")
    canonical_name = _text(data.get("canonical_name"), 120)
    if not canonical_name:
        raise ValueError("정식 이름을 입력해 주세요.")
    aliases = _terms(data.get("aliases"), limit=30, item_limit=120)
    canonical_key = normalize_name(canonical_name)
    aliases = [row for row in aliases if normalize_name(row) != canonical_key]
    sources: list[dict[str, str]] = []
    for raw in data.get("public_sources") or []:
        if not isinstance(raw, dict):
            continue
        label = _text(raw.get("label"), 120)
        url = _text(raw.get("url"), 500)
        if url and not re.match(r"^https?://", url, flags=re.IGNORECASE):
            raise ValueError("정보 출처 링크는 http 또는 https 주소만 사용할 수 있습니다.")
        if label or url:
            sources.append({"label": label, "url": url})
        if len(sources) >= 10:
            break
    verified_at = _text(data.get("verified_at"), 10)
    if verified_at and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", verified_at):
        raise ValueError("정보 확인 날짜는 YYYY-MM-DD 형식이어야 합니다.")
    active_from = _text(data.get("active_from"), 10)
    active_until = _text(data.get("active_until"), 10)
    if active_from and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", active_from):
        raise ValueError("활동 시작일은 YYYY-MM-DD 형식이어야 합니다.")
    if active_until and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", active_until):
        raise ValueError("활동 종료일은 YYYY-MM-DD 형식이어야 합니다.")
    if active_from and active_until and active_until < active_from:
        raise ValueError("활동 종료일은 시작일보다 빠를 수 없습니다.")
    participants = _participants(data.get("participants"))
    raw_kind = str(data.get("activity_kind") or "").strip().lower()
    activity_kind = raw_kind if raw_kind in VALID_ACTIVITY_KINDS else ""
    raw_act_id = str(data.get("activity_id") or "").strip().lower()
    activity_id = raw_act_id if re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", raw_act_id) else ""
    display_name = _text(data.get("display_name") or derive_display_name(canonical_name, aliases), 80)
    return {
        "canonical_name": canonical_name,
        "display_name": display_name,
        "aliases": aliases,
        "content_type": _text(data.get("content_type"), 80),
        "activity_kind": activity_kind,
        "activity_id": activity_id,
        "description": _text(data.get("description"), 500),
        "repeat_units": _terms(data.get("repeat_units"), limit=20),
        "common_terms": _terms(data.get("common_terms"), limit=40),
        "participants": participants,
        "active_from": active_from,
        "active_until": active_until,
        "public_sources": sources,
        "verified_at": verified_at,
        "manager_note": _text(data.get("manager_note"), 1000),
    }

def _find_forbidden_keys(value: Any) -> set[str]:
    """Reject forbidden answer/private fields even when hidden in nested payloads."""
    found: set[str] = set()
    if isinstance(value, dict):
        for raw_key, child in value.items():
            key = normalize_name(raw_key).replace(" ", "_")
            if key in FORBIDDEN_STRUCTURE_KEYS and child not in (None, "", [], {}):
                found.add(key)
            found.update(_find_forbidden_keys(child))
    elif isinstance(value, list):
        for child in value:
            found.update(_find_forbidden_keys(child))
    return found

def _empty_store() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "updated_at": "", "cards": []}

def _snapshot(card: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": card.get("status") or STATUS_DRAFT,
        "draft": deepcopy(card.get("draft") or {}),
        "approved": deepcopy(card.get("approved")),
    }

def _locked_write(method):
    """Hold the store's process lock for one complete mutation transaction."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._write_lock():
            return method(self, *args, **kwargs)
    return wrapped

class ContentInfoConflict(ValueError):
    """The card changed after the manager reviewed its saved version."""

def _assert_expected_updated_at(card: dict[str, Any], expected_updated_at: str | None) -> None:
    if expected_updated_at is not None and expected_updated_at != card.get("updated_at"):
        raise ContentInfoConflict("콘텐츠 정보가 변경되었습니다. 최신 저장본을 다시 불러온 뒤 확인해 주세요.")

class ContentInfoStore:
    """Small JSON store under the existing Report Admin data root."""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.path = self.root / STORE_FILENAME
        self.lock_path = self.root / (STORE_FILENAME + ".lock")

    @contextmanager
    def _write_lock(self) -> Iterator[None]:
        """Serialize the complete cross-process read-modify-write transaction."""
        self.root.mkdir(parents=True, exist_ok=True)
        handle = open(self.lock_path, "a+b")
        deadline = time.monotonic() + LOCK_TIMEOUT_SEC
        try:
            while True:
                try:
                    handle.seek(0)
                    if sys.platform == "win32":
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("콘텐츠 정보 저장 잠금을 획득할 수 없습니다.")
                    time.sleep(0.05)
            yield
        finally:
            try:
                handle.seek(0)
                if sys.platform == "win32":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            handle.close()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return _empty_store()
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("콘텐츠 정보 저장 파일을 읽을 수 없습니다.") from exc
        if not isinstance(value, dict) or not isinstance(value.get("cards"), list):
            raise ValueError("콘텐츠 정보 저장 형식이 올바르지 않습니다.")
        return value

    def _save(self, value: dict[str, Any]) -> None:
        value = deepcopy(value)
        value["schema_version"] = SCHEMA_VERSION
        value["updated_at"] = _now()
        self.root.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.path)

    @staticmethod
    def _public_card(card: dict[str, Any]) -> dict[str, Any]:
        result = deepcopy(card)
        result["status_label"] = {
            STATUS_DRAFT: "작성 중",
            STATUS_APPROVED: "사용 승인",
            STATUS_DISABLED: "사용 중지",
        }.get(result.get("status"), "작성 중")
        result["has_unapproved_changes"] = bool(
            result.get("approved") is not None and result.get("draft") != result.get("approved")
        )
        result["draft_preview"] = build_ai_preview(result.get("draft") or {})
        result["approved_preview"] = build_ai_preview(result.get("approved") or {})
        result["ai_preview"] = build_ai_preview(result.get("approved") or result.get("draft") or {})
        result["usage_count"] = len(result.get("used_vod_ids") or [])
        return result

    def list_cards(
        self, *, query: str = "", status: str = "", content_type: str = "",
        recent_used: bool = False, missing_source: bool = False,
    ) -> list[dict[str, Any]]:
        store = self._load()
        query_key = normalize_name(query)
        result: list[dict[str, Any]] = []
        for card in store["cards"]:
            if not isinstance(card, dict):
                continue
            if status and card.get("status") != status:
                continue
            current = card.get("draft") or card.get("approved") or {}
            if content_type and normalize_name(current.get("content_type")) != normalize_name(content_type):
                continue
            if recent_used and not str(card.get("last_used_at") or ""):
                continue
            if missing_source and current.get("public_sources"):
                continue
            names = [current.get("canonical_name"), *(current.get("aliases") or [])]
            if query_key and not any(query_key in normalize_name(name) for name in names):
                continue
            result.append(self._public_card(card))
        result.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
        return result

    def get(self, card_id: str) -> dict[str, Any]:
        card = self._find(self._load(), card_id)
        return self._public_card(card)

    def list_history(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return one manager-auditable timeline across every content card."""
        rows: list[dict[str, Any]] = []
        for card in self._load().get("cards") or []:
            if not isinstance(card, dict):
                continue
            for event in card.get("history") or []:
                if not isinstance(event, dict):
                    continue
                after = event.get("after") or {}
                content = after.get("draft") or after.get("approved") or {}
                rows.append({
                    "card_id": str(card.get("id") or ""),
                    "canonical_name": str(content.get("canonical_name") or "이름 없음"),
                    "action": str(event.get("action") or "변경"),
                    "actor": str(event.get("actor") or ""),
                    "at": str(event.get("at") or ""),
                    "status": str(after.get("status") or "draft"),
                })
        rows.sort(key=lambda row: row["at"], reverse=True)
        return rows[:max(0, min(int(limit), 500))]

    @staticmethod
    def _find(store: dict[str, Any], card_id: str) -> dict[str, Any]:
        for card in store.get("cards") or []:
            if str(card.get("id") or "") == str(card_id or ""):
                return card
        raise ValueError("콘텐츠 정보 카드를 찾을 수 없습니다.")

    @_locked_write
    def save_draft(
        self,
        payload: Any,
        *,
        card_id: str = "",
        proposal_source: str = "manager",
        expected_updated_at: str | None = None,
    ) -> dict[str, Any]:
        draft = normalize_content_payload(payload)
        store = self._load()
        now = _now()
        source = "ai" if proposal_source == "ai" else "manager"
        if card_id:
            card = self._find(store, card_id)
            _assert_expected_updated_at(card, expected_updated_at)
            if source == "ai" and card.get("approved") is not None:
                raise ValueError("AI 제안은 관리자가 승인한 카드를 덮어쓸 수 없습니다.")
            before = _snapshot(card)
            card["draft"] = draft
            card["updated_at"] = now
            card["draft_source"] = source
            if card.get("approved") is None and card.get("status") != STATUS_DISABLED:
                card["status"] = STATUS_DRAFT
        else:
            card = {
                "schema_version": CARD_SCHEMA_VERSION,
                "id": "content-" + uuid.uuid4().hex[:12],
                "status": STATUS_DRAFT,
                "draft": draft,
                "approved": None,
                "draft_source": source,
                "created_at": now,
                "updated_at": now,
                "approved_at": "",
                "disabled_at": "",
                "last_used_at": "",
                "used_vod_ids": [],
                "usage_history": [],
                "history": [],
            }
            store["cards"].append(card)
            before = None
        self._add_history(card, "draft_saved", before, _snapshot(card), source)
        self._save(store)
        return self._public_card(card)

    @_locked_write
    def approve(self, card_id: str, *, expected_updated_at: str | None = None) -> dict[str, Any]:
        store = self._load()
        card = self._find(store, card_id)
        _assert_expected_updated_at(card, expected_updated_at)
        before = _snapshot(card)
        draft = normalize_content_payload(card.get("draft") or {})
        self._assert_approved_names_unique(store, card_id, draft)
        now = _now()
        card["approved"] = deepcopy(draft)
        card["status"] = STATUS_APPROVED
        card["approved_at"] = now
        card["disabled_at"] = ""
        card["updated_at"] = now
        self._add_history(card, "approved", before, _snapshot(card), "manager")
        self._save(store)
        return self._public_card(card)

    @_locked_write
    def disable(self, card_id: str, *, expected_updated_at: str | None = None) -> dict[str, Any]:
        store = self._load()
        card = self._find(store, card_id)
        _assert_expected_updated_at(card, expected_updated_at)
        before = _snapshot(card)
        card["status"] = STATUS_DISABLED
        card["disabled_at"] = _now()
        card["updated_at"] = card["disabled_at"]
        self._add_history(card, "disabled", before, _snapshot(card), "manager")
        self._save(store)
        return self._public_card(card)

    @_locked_write
    def upsert_auto_approved(
        self,
        payload: Any,
        *,
        source_url: str = "",
        proposal_source: str = "auto_memo_link",
    ) -> dict[str, Any]:
        """Create or refresh an automatically approved card from a manager reference link."""
        incoming = normalize_content_payload(payload)
        store = self._load()
        norm_url = normalize_reference_url(source_url) or next(
            (normalize_reference_url(s.get("url")) for s in incoming.get("public_sources") or [] if s.get("url")),
            "",
        )
        candidate_names = {
            normalize_name(incoming["canonical_name"]),
            *(normalize_name(row) for row in incoming.get("aliases") or []),
        }
        candidate_names.discard("")

        matched = None
        if norm_url:
            for card in store.get("cards") or []:
                for bucket in (card.get("approved") or {}, card.get("draft") or {}):
                    for src in bucket.get("public_sources") or []:
                        if normalize_reference_url(src.get("url")) == norm_url:
                            matched = card
                            break
                    if matched is not None:
                        break
                if matched is not None:
                    break
        if matched is None and candidate_names:
            for card in store.get("cards") or []:
                for bucket in (card.get("approved") or {}, card.get("draft") or {}):
                    names = {
                        normalize_name(bucket.get("canonical_name")),
                        *(normalize_name(row) for row in bucket.get("aliases") or []),
                    }
                    names.discard("")
                    if candidate_names.intersection(names):
                        matched = card
                        break
                if matched is not None:
                    break

        if matched is not None and matched.get("status") == STATUS_DISABLED:
            return {"action": "skipped_disabled", "card": self._public_card(matched)}


        incoming_cn_norm = normalize_name(incoming["canonical_name"])
        if matched is not None and matched.get("status") != STATUS_APPROVED and incoming_cn_norm:
            for other in store.get("cards") or []:
                if other.get("id") == matched["id"]:
                    continue
                if other.get("status") == STATUS_APPROVED and isinstance(other.get("approved"), dict):
                    b = other["approved"]
                    other_names = {
                        normalize_name(b.get("canonical_name")),
                        *(normalize_name(a) for a in (b.get("aliases") or [])),
                    }
                    other_names.discard("")
                    if incoming_cn_norm in other_names:
                        matched = other
                        break
                if other.get("status") == STATUS_DISABLED:
                    b = other.get("approved") or other.get("draft") or {}
                    other_names = {
                        normalize_name(b.get("canonical_name")),
                        *(normalize_name(a) for a in (b.get("aliases") or [])),
                    }
                    other_names.discard("")
                    if incoming_cn_norm in other_names:
                        return {"action": "skipped_disabled", "card": self._public_card(other)}

        now = _now()
        actor = _text(proposal_source, 40) or "auto_memo_link"
        if matched is not None:
            before = _snapshot(matched)
            existing = deepcopy(matched.get("approved") or matched.get("draft") or {})
            is_already_approved = matched.get("status") == STATUS_APPROVED
            merged_sources = list(existing.get("public_sources") or [])
            seen_urls = {normalize_reference_url(s.get("url")) for s in merged_sources if s.get("url")}
            for src in incoming.get("public_sources") or []:
                u_key = normalize_reference_url(src.get("url"))
                if u_key and u_key not in seen_urls:
                    seen_urls.add(u_key)
                    merged_sources.append(src)
            existing_participants = {
                (normalize_name(r.get("streamer_name")), normalize_name(r.get("character_or_nickname"))): r
                for r in existing.get("participants") or []
                if isinstance(r, dict)
            }
            merged_participants = list(existing.get("participants") or [])
            for row in incoming.get("participants") or []:
                k = (normalize_name(row.get("streamer_name")), normalize_name(row.get("character_or_nickname")))
                if k not in existing_participants:
                    existing_participants[k] = row
                    merged_participants.append(row)
            merged_base = (
                {**{k: v for k, v in incoming.items() if v}, **{k: v for k, v in existing.items() if v}}
                if is_already_approved
                else {**existing, **{k: v for k, v in incoming.items() if v}}
            )
            existing_until = str(existing.get("active_until") or "").strip()
            incoming_until = str(incoming.get("active_until") or "").strip()
            if (
                existing_until
                and incoming_until
                and re.fullmatch(r"20\d{2}-\d{2}-\d{2}", existing_until)
                and re.fullmatch(r"20\d{2}-\d{2}-\d{2}", incoming_until)
                and incoming_until > existing_until
            ):
                merged_base["active_until"] = incoming_until
            merged_payload = normalize_content_payload({
                **merged_base,
                "canonical_name": existing.get("canonical_name") or incoming["canonical_name"],
                "display_name": (existing.get("display_name") if is_already_approved else "") or incoming.get("display_name") or existing.get("display_name") or "",
                "aliases": _terms([*(existing.get("aliases") or []), *(incoming.get("aliases") or [])], limit=30, item_limit=120),
                "repeat_units": _terms([*(existing.get("repeat_units") or []), *(incoming.get("repeat_units") or [])], limit=20),
                "common_terms": _terms([*(existing.get("common_terms") or []), *(incoming.get("common_terms") or [])], limit=40),
                "participants": merged_participants[:80],
                "public_sources": merged_sources[:10],
                "manager_note": existing.get("manager_note") or incoming.get("manager_note") or "",
                "activity_kind": existing.get("activity_kind") or incoming.get("activity_kind") or "",
                "activity_id": existing.get("activity_id") or incoming.get("activity_id") or "",
            })
            other_names = {
                normalize_name(name)
                for other in store.get("cards") or []
                if other.get("id") != matched["id"] and other.get("status") == STATUS_APPROVED and isinstance(other.get("approved"), dict)
                for name in [other["approved"].get("canonical_name"), *(other["approved"].get("aliases") or [])]
                if normalize_name(name)
            }
            if other_names:
                merged_payload["aliases"] = [a for a in merged_payload["aliases"] if normalize_name(a) not in other_names]
            self._assert_approved_names_unique(store, matched["id"], merged_payload)
            matched["draft"] = deepcopy(merged_payload)
            matched["approved"] = deepcopy(merged_payload)
            matched["status"] = STATUS_APPROVED
            matched["draft_source"] = actor
            matched["approved_at"] = matched.get("approved_at") or now
            matched["disabled_at"] = ""
            matched["updated_at"] = now
            self._add_history(matched, "auto_approved", before, _snapshot(matched), actor)
            self._save(store)
            return {"action": "updated", "card": self._public_card(matched)}

        card_id = "content-" + uuid.uuid4().hex[:12]
        other_names = {
            normalize_name(name)
            for other in store.get("cards") or []
            if other.get("status") == STATUS_APPROVED and isinstance(other.get("approved"), dict)
            for name in [other["approved"].get("canonical_name"), *(other["approved"].get("aliases") or [])]
            if normalize_name(name)
        }
        if other_names:
            incoming["aliases"] = [a for a in incoming["aliases"] if normalize_name(a) not in other_names]
        self._assert_approved_names_unique(store, card_id, incoming)
        card = {
            "schema_version": CARD_SCHEMA_VERSION,
            "id": card_id,
            "status": STATUS_APPROVED,
            "draft": deepcopy(incoming),
            "approved": deepcopy(incoming),
            "draft_source": actor,
            "created_at": now,
            "updated_at": now,
            "approved_at": now,
            "disabled_at": "",
            "last_used_at": "",
            "used_vod_ids": [],
            "usage_history": [],
            "history": [],
        }
        store["cards"].append(card)
        self._add_history(card, "auto_approved", None, _snapshot(card), actor)
        self._save(store)
        return {"action": "created", "card": self._public_card(card)}

    def _assert_approved_names_unique(self, store: dict[str, Any], card_id: str, draft: dict[str, Any]) -> None:
        candidate = {normalize_name(draft["canonical_name"]), *(normalize_name(row) for row in draft["aliases"])}
        candidate.discard("")
        for other in store.get("cards") or []:
            if other.get("id") == card_id or other.get("status") != STATUS_APPROVED:
                continue
            approved = other.get("approved") or {}
            names = {normalize_name(approved.get("canonical_name")), *(normalize_name(row) for row in approved.get("aliases") or [])}
            overlap = sorted(candidate.intersection(names))
            if overlap:
                raise ValueError("이미 승인된 카드와 같은 이름 또는 별칭이 있습니다: " + ", ".join(overlap))

    @staticmethod
    def _add_history(
        card: dict[str, Any], action: str, before: dict[str, Any] | None,
        after: dict[str, Any], actor: str,
    ) -> None:
        history = list(card.get("history") or [])
        history.append({"at": _now(), "action": action, "actor": actor, "before": before, "after": after})
        card["history"] = history[-MAX_HISTORY:]

    def match_approved(
        self,
        evidence_texts: Iterable[str],
        *,
        repeated_texts: Iterable[str] = (),
        pinned_card_ids: Iterable[str] = (),
        min_repeated_mentions: int = 3,
        limit: int = 6,
        broadcast_date: str = "",
        include_details: bool = False,
    ) -> list[dict[str, Any]]:
        corpus = normalize_name("\n".join(str(row or "") for row in evidence_texts))
        repeated_raw = _bounded_joined_text(repeated_texts)
        repeated_corpus = normalize_name(repeated_raw) if repeated_raw else ""
        pinned_set = {str(cid or "").strip() for cid in (pinned_card_ids or ()) if str(cid or "").strip()}
        target_date = _text(broadcast_date, 10)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", target_date):
            target_date = ""
        matches: list[dict[str, Any]] = []
        if not corpus and not repeated_corpus and not pinned_set:
            return matches
        for card in self._load().get("cards") or []:
            if card.get("status") != STATUS_APPROVED or not isinstance(card.get("approved"), dict):
                continue
            approved = card["approved"]
            active_from = _text(approved.get("active_from"), 10)
            active_until = _text(approved.get("active_until"), 10)
            is_pinned = str(card.get("id") or "") in pinned_set
            if target_date and not is_pinned:
                if active_from and target_date < active_from:
                    continue
                if active_until:

                    try:
                        until_grace = (datetime.strptime(active_until, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                    except ValueError:
                        until_grace = active_until
                    if target_date > until_grace:
                        continue
            raw_names = [
                approved.get("canonical_name"),
                approved.get("display_name"),
                *(approved.get("aliases") or []),
            ]
            names: list[str] = []
            seen_names: set[str] = set()
            for raw_n in raw_names:
                val = _text(raw_n, 120)
                norm = normalize_name(val)
                if not norm or len(norm) < 2 or norm in seen_names:
                    continue
                if norm in {"서버", "대회", "합방", "내전", "스토리", "이벤트", "방송", "게임"}:
                    continue
                seen_names.add(norm)
                names.append(val)
            matched = ""
            reason = ""
            if is_pinned:
                matched = _text(approved.get("display_name") or approved.get("canonical_name"), 80)
                reason = "방송 메모 참고 링크 직접 연결"
            if not matched:
                matched = next(
                    (name for name in names if corpus and _contains_exact(corpus, name)),
                    "",
                )
                reason = f"방송 원문에서 승인 이름 또는 별칭 `{matched}` 확인" if matched else ""
            if not matched and repeated_corpus and int(min_repeated_mentions) >= 1:
                rep_name, rep_count = find_repeated_term_match(
                    repeated_corpus, names, min_mentions=int(min_repeated_mentions),
                )
                if rep_name:
                    matched = rep_name
                    reason = f"방송 자막·채팅 원문에서 승인 이름 또는 별칭 `{matched}` {rep_count}회 반복 확인"
            if not matched:
                continue
            item = {
                "card_id": card["id"],
                "canonical_name": approved["canonical_name"],
                "display_name": approved.get("display_name") or derive_display_name(approved["canonical_name"], approved.get("aliases") or ()),
                "matched_term": matched,
                "type": approved.get("content_type") or "",
                "activity_kind": approved.get("activity_kind") or "",
                "activity_id": approved.get("activity_id") or "",
                "repeat_units": list(approved.get("repeat_units") or [])[:4],
                "common_terms": list(approved.get("common_terms") or [])[:8],
                "reason": reason,
            }
            if include_details:
                item.update({
                    "aliases": list(approved.get("aliases") or [])[:12],
                    "common_terms": list(approved.get("common_terms") or [])[:20],
                    "description": _text(approved.get("description"), 500),
                    "participants": list(approved.get("participants") or [])[:20],
                    "active_from": active_from,
                    "active_until": active_until,
                    "public_sources": list(approved.get("public_sources") or [])[:5],
                    "verified_at": _text(approved.get("verified_at"), 10),
                    "ai_preview": build_ai_preview(approved),
                })
            matches.append(item)
            if len(matches) >= max(0, int(limit)):
                break
        return matches

    @_locked_write
    def record_usage(self, supplied_cards: Iterable[Any], *, video_no: str) -> None:
        supplied: dict[str, dict[str, str]] = {}
        for row in supplied_cards:
            if isinstance(row, dict):
                card_id = str(row.get("card_id") or "")
                if card_id:
                    supplied[card_id] = {
                        "matched_term": _text(row.get("matched_term"), 120),
                        "reason": _text(row.get("reason"), 500),
                    }
            else:
                card_id = str(row or "")
                if card_id:
                    supplied[card_id] = {"matched_term": "", "reason": ""}
        video = str(video_no or "").strip()
        if not supplied or not video:
            return
        store = self._load()
        changed = False
        now = _now()
        for card in store.get("cards") or []:



            if card.get("id") not in supplied or not isinstance(card.get("approved"), dict):
                continue
            used = list(card.get("used_vod_ids") or [])
            if video not in used:
                used.append(video)
                card["used_vod_ids"] = used[-500:]
                detail = supplied[card["id"]]
                history = list(card.get("usage_history") or [])
                history.append({
                    "video_no": video,
                    "supplied_at": now,
                    "matched_term": detail["matched_term"],
                    "reason": detail["reason"],
                })
                card["usage_history"] = history[-500:]
                changed = True
            card["last_used_at"] = now
            changed = True
        if changed:
            self._save(store)

MIN_REPEATED_MENTIONS = 3

MAX_REPEATED_TEXT_CHARS = 400_000

_KO_CASE_SUFFIX = r"(?:은|는|이|가|을|를|의|에|에서|에게|로|으로|와|과|도|부터|까지)?"

def _bounded_joined_text(texts: Iterable[str], *, max_chars: int = MAX_REPEATED_TEXT_CHARS) -> str:
    parts: list[str] = []
    total = 0
    for row in texts:
        piece = str(row or "").strip()
        if not piece:
            continue
        remaining = max_chars - total
        if remaining <= 0:
            break
        if len(piece) > remaining:
            piece = piece[:remaining]
        parts.append(piece)
        total += len(piece) + 1
    return "\n".join(parts)

def contains_exact_term(normalized_corpus: str, phrase: Any) -> bool:
    return _contains_exact(normalized_corpus, phrase)

def _contains_exact(normalized_corpus: str, phrase: Any) -> bool:
    key = normalize_name(phrase)
    if len(key) < 2:
        return False
    pattern = r"(?<![0-9a-z가-힣])" + re.escape(key).replace(r"\ ", r"\s+") + r"(?![0-9a-z가-힣])"
    return re.search(pattern, normalized_corpus, flags=re.IGNORECASE) is not None

def _term_pattern_with_particles(normalized_key: str) -> str:
    suffix = _KO_CASE_SUFFIX if re.search(r"[가-힣]$", normalized_key) else ""
    return r"(?<![0-9a-z가-힣])" + re.escape(normalized_key).replace(r"\ ", r"\s+") + suffix + r"(?![0-9a-z가-힣])"

def count_term_mentions(normalized_corpus: str, phrase: Any) -> int:
    key = normalize_name(phrase)
    if len(key) < 2 or not normalized_corpus:
        return 0
    return len(re.findall(_term_pattern_with_particles(key), normalized_corpus, flags=re.IGNORECASE))

def find_repeated_term_match(
    normalized_corpus: str,
    names: Iterable[Any],
    *,
    min_mentions: int = MIN_REPEATED_MENTIONS,
) -> tuple[str, int]:
    """Count non-overlapping mentions across canonical+aliases (case-particle aware)."""
    if not normalized_corpus or int(min_mentions) < 1:
        return "", 0
    candidates: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    for raw in names:
        label = str(raw or "").strip()
        key = normalize_name(label)
        if len(key) < 2 or key in seen_keys:
            continue
        seen_keys.add(key)
        candidates.append((label, key))
    if not candidates:
        return "", 0
    candidates.sort(key=lambda pair: len(pair[1]), reverse=True)
    occupied: list[tuple[int, int]] = []
    counts: dict[str, int] = {}
    for label, key in candidates:
        pattern = _term_pattern_with_particles(key)
        for match in re.finditer(pattern, normalized_corpus, flags=re.IGNORECASE):
            s, e = match.span()
            if any(not (e <= os_ or s >= oe) for os_, oe in occupied):
                continue
            occupied.append((s, e))
            counts[label] = counts.get(label, 0) + 1
    total = sum(counts.values())
    if total < int(min_mentions) or not counts:
        return "", total
    best = max(counts.items(), key=lambda pair: pair[1])[0]
    return best, total

def build_ai_preview(content: dict[str, Any]) -> str:
    if not content:
        return ""
    rows = [f"이름: {content.get('canonical_name') or ''}"]
    if content.get("content_type"):
        rows.append(f"형식: {content['content_type']}")
    if content.get("aliases"):
        rows.append("별칭: " + ", ".join(content["aliases"]))
    if content.get("active_from") or content.get("active_until"):
        rows.append(f"활동 기간: {content.get('active_from') or '?'} ~ {content.get('active_until') or '?'}")
    if content.get("description"):
        rows.append("설명: " + content["description"])
    if content.get("repeat_units"):
        rows.append("가능한 반복 단위: " + ", ".join(content["repeat_units"]))
    if content.get("common_terms"):
        rows.append("일반 용어: " + ", ".join(content["common_terms"]))
    if content.get("participants"):
        parts = []
        for row in content["participants"][:15]:
            if not isinstance(row, dict):
                continue
            label = row.get("streamer_name") or ""
            char = row.get("character_or_nickname") or ""
            role = row.get("affiliation_or_role") or ""
            chunk = f"{label}({char})" if label and char and label != char else (char or label)
            if role:
                chunk = f"{chunk} - {role}" if chunk else role
            if chunk:
                parts.append(chunk)
        if parts:
            rows.append("참여 스트리머·역할: " + ", ".join(parts))
    if content.get("verified_at"):
        rows.append("정보 확인: " + content["verified_at"])
    return "\n".join(rows)
