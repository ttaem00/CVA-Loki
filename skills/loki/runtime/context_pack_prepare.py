"""Prepare workspace content_cards.json and VOD content_pack.json before offline CVA-Loki authoring."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys

RUNTIME_DIR = Path(__file__).resolve().parent
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))


def _load_participants_json(path: str) -> list[dict]:
    if not path:
        return []
    raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    return raw if isinstance(raw, list) else []


def _parse_iso_dt(raw: object) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _is_card_fresh(card: dict, *, ttl_hours_active: int = 24) -> bool:
    updated_dt = _parse_iso_dt(card.get("updated_at"))
    if updated_dt is None:
        return False
    until = str(card.get("active_until") or "").strip()
    today_kst = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
    ttl = 168 if (until and until < today_kst) else max(1, int(ttl_hours_active))
    return (datetime.now(timezone.utc) - updated_dt).total_seconds() < ttl * 3600


def _stable_card_id(canonical_name: str, source_url: str = "") -> str:
    seed = f"{canonical_name.casefold()}|{source_url.casefold()}".encode("utf-8")
    return "card-" + hashlib.sha1(seed).hexdigest()[:12]


def _load_cards_file(path: Path) -> list[dict]:
    if not path.is_file() or path.is_symlink():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return []
    if isinstance(doc, dict) and isinstance(doc.get("cards"), list):
        return [dict(c) for c in doc["cards"] if isinstance(c, dict)]
    if isinstance(doc, list):
        return [dict(c) for c in doc if isinstance(c, dict)]
    return []


def _write_cards_file(path: Path, cards: list[dict], *, now_iso: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": "cva.content_cards.v1",
        "generated_at": now_iso,
        "cards": cards,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _scan_context_texts(target_dir: Path, video_no: str) -> list[str]:
    texts: list[str] = []
    for name in (f"{video_no}_context.md", "context.md", "memo.txt"):
        p = target_dir / name
        if p.is_file() and not p.is_symlink():
            try:
                texts.append(p.read_text(encoding="utf-8-sig", errors="replace")[:64_000])
            except OSError:
                continue
    return texts


def prepare_content_pack(
    *,
    work_dir: str | Path,
    video_no: str,
    canonical_name: str = "",
    content_type: str = "",
    description: str = "",
    aliases: list[str] | None = None,
    repeat_units: list[str] | None = None,
    common_terms: list[str] | None = None,
    url: str = "",
    text_file: str = "",
    participants_file: str = "",
    active_from: str = "",
    active_until: str = "",
    force_attach: bool = False,
    workspace: str | Path = "",
    dayline_dir: str | Path = "",
    cache_ttl_hours: int = 24,
) -> dict:
    from pipeline.content_info import (
        VALID_ACTIVITY_KINDS,
        derive_display_name,
        normalize_content_payload,
        normalize_name,
        normalize_reference_url,
    )
    from pipeline.content_info_ingest import (
        extract_content_card_draft,
        extract_reference_urls_from_texts,
        infer_dayline_activity_kind,
        make_dayline_activity_id,
    )

    schema_version = "cva.content_pack.v1"
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    video = str(video_no or "").strip()
    if not video:
        raise ValueError("video_no_required")
    work_root = Path(work_dir).expanduser().resolve()
    target_dir = work_root / video
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / "content_pack.json"

    ws_root = (
        Path(workspace).expanduser().resolve()
        if str(workspace or "").strip()
        else work_root.parent
    )
    cards_path = ws_root / "content_cards.json"
    existing_cards = _load_cards_file(cards_path)


    resolved_dayline = str(dayline_dir or os.environ.get("CVA_DAYLINE_WORKSPACE") or "").strip()
    if resolved_dayline:
        export_path = Path(resolved_dayline).expanduser().resolve() / "content_cards.export.json"
        existing_keys = {
            normalize_name(c.get("canonical_name") or ""): idx
            for idx, c in enumerate(existing_cards)
            if c.get("canonical_name")
        }
        for exp in _load_cards_file(export_path):
            cname = str(exp.get("canonical_name") or "").strip()
            if not cname:
                continue
            k = normalize_name(cname)
            if k in existing_keys:
                cur = existing_cards[existing_keys[k]]
                if str(cur.get("status") or "") == "disabled":
                    continue
                cur_dt = _parse_iso_dt(cur.get("updated_at"))
                exp_dt = _parse_iso_dt(exp.get("updated_at"))
                if cur_dt and (not exp_dt or exp_dt <= cur_dt):
                    continue
                merged_aliases = list(dict.fromkeys([
                    *(cur.get("aliases") or []),
                    *(exp.get("aliases") or []),
                ]))
                cur_desc = str(cur.get("description") or "").strip()
                exp_desc = str(exp.get("description") or "").strip()
                existing_cards[existing_keys[k]] = {
                    **exp,
                    **{key: val for key, val in cur.items() if val},
                    "aliases": merged_aliases,
                    "description": exp_desc if len(exp_desc) > len(cur_desc) else (cur_desc or exp_desc),
                    "activity_kind": exp.get("activity_kind") or cur.get("activity_kind") or "",
                    "activity_id": exp.get("activity_id") or cur.get("activity_id") or "",
                    "display_name": exp.get("display_name") or cur.get("display_name") or "",
                    "active_from": exp.get("active_from") or cur.get("active_from") or "",
                    "active_until": exp.get("active_until") or cur.get("active_until") or "",
                    "updated_at": exp.get("updated_at") or cur.get("updated_at") or "",
                }
            else:
                existing_keys[k] = len(existing_cards)
                existing_cards.append(exp)

    pasted_text = ""
    if text_file:
        pasted_text = Path(text_file).read_text(encoding="utf-8-sig")

    context_urls = extract_reference_urls_from_texts(_scan_context_texts(target_dir, video))
    explicit_url = str(url or "").strip()


    by_url: dict[str, int] = {}
    by_name: dict[str, int] = {}
    for idx, card in enumerate(existing_cards):
        cname = str(card.get("canonical_name") or "").strip()
        if cname:
            by_name[normalize_name(cname)] = idx
        urls_for_card = [card.get("source_url") or ""]
        for src in card.get("public_sources") or []:
            if isinstance(src, dict):
                urls_for_card.append(src.get("url") or "")
        for u in urls_for_card:
            nu = normalize_reference_url(u)
            if nu and nu not in by_url:
                by_url[nu] = idx

    def _upsert_card(card_payload: dict, *, src_url: str = "") -> tuple[dict, bool]:
        norm = normalize_content_payload({
            k: v for k, v in card_payload.items()
            if k not in {"schema_version", "force_attach", "cards", "generated_at", "status", "card_id", "updated_at", "source_url"}
        })
        if not norm.get("activity_kind") or norm["activity_kind"] not in VALID_ACTIVITY_KINDS:
            inferred = infer_dayline_activity_kind(
                f"{norm.get('canonical_name', '')} {norm.get('content_type', '')} {norm.get('description', '')}",
                norm,
            )
            norm["activity_kind"] = inferred
        if not norm.get("activity_id") and norm["activity_kind"] in {"server", "tournament", "collab"}:
            norm["activity_id"] = make_dayline_activity_id(norm["canonical_name"], norm.get("aliases") or [], norm["activity_kind"])
        if not norm.get("display_name"):
            norm["display_name"] = derive_display_name(norm["canonical_name"], norm.get("aliases") or [])

        key = normalize_name(norm["canonical_name"])
        idx = by_name.get(key)
        if idx is None and src_url:
            idx = by_url.get(normalize_reference_url(src_url))
        if idx is not None and str(existing_cards[idx].get("status") or "") == "disabled":
            return existing_cards[idx], False

        card_id = (
            str(existing_cards[idx].get("card_id") or "")
            if idx is not None
            else _stable_card_id(norm["canonical_name"], src_url)
        ) or _stable_card_id(norm["canonical_name"], src_url)

        entry = {
            "card_id": card_id,
            "status": "approved",
            "updated_at": now_iso,
            "source_url": src_url or ((norm.get("public_sources") or [{}])[0].get("url") or ""),
            **{k: v for k, v in norm.items() if k != "manager_note"},
        }
        if idx is not None:
            existing_cards[idx] = entry
        else:
            existing_cards.append(entry)
            by_name[key] = len(existing_cards) - 1
            if entry["source_url"]:
                nu = normalize_reference_url(entry["source_url"])
                if nu:
                    by_url[nu] = by_name[key]
        return entry, True

    base_card: dict = {}
    scanned_skipped: list[dict] = []
    if explicit_url or pasted_text:
        cached_card = by_url.get(normalize_reference_url(explicit_url)) if (explicit_url and not pasted_text) else None
        if cached_card is not None:
            cand = existing_cards[cached_card]
            if str(cand.get("status") or "") != "disabled" and _is_card_fresh(cand, ttl_hours_active=cache_ttl_hours):
                base_card = dict(cand)
        if not base_card:
            extracted = extract_content_card_draft(
                url=explicit_url,
                pasted_text=pasted_text,
                canonical_name_hint=canonical_name,
                content_type_hint=content_type,
            )
            if not extracted.get("ok"):
                if existing_cards:
                    _write_cards_file(cards_path, existing_cards, now_iso=now_iso)
                return {
                    "ok": False,
                    "status": extracted.get("status") or "paste_required",
                    "reason": extracted.get("reason") or "",
                    "message": extracted.get("message") or "",
                    "url": explicit_url,
                    "workspace_cards_path": str(cards_path),
                }
            base_card = dict(extracted["draft"])


    for ctx_url in context_urls:
        if explicit_url and normalize_reference_url(ctx_url) == normalize_reference_url(explicit_url):
            continue
        nu = normalize_reference_url(ctx_url)
        cached_idx = by_url.get(nu)
        if cached_idx is not None:
            cand = existing_cards[cached_idx]
            if str(cand.get("status") or "") == "disabled":
                scanned_skipped.append({"url": ctx_url, "reason": "disabled"})
                continue
            if _is_card_fresh(cand, ttl_hours_active=cache_ttl_hours):
                if not base_card:
                    base_card = dict(cand)
                continue
        try:
            ext = extract_content_card_draft(url=ctx_url)
        except Exception:
            scanned_skipped.append({"url": ctx_url, "reason": "extract_error"})
            continue
        if not ext.get("ok"):
            scanned_skipped.append({"url": ctx_url, "reason": str(ext.get("reason") or "paste_required")})
            continue
        saved_entry, active = _upsert_card(dict(ext["draft"]), src_url=ctx_url)
        if active and not base_card:
            base_card = dict(saved_entry)

    has_pack_target = bool(
        base_card
        or canonical_name
        or aliases
        or repeat_units
        or common_terms
        or participants_file
        or description
    )

    if not has_pack_target:
        if existing_cards:
            _write_cards_file(cards_path, existing_cards, now_iso=now_iso)
        return {
            "ok": True,
            "status": "workspace_synced",
            "path": "",
            "workspace_cards_path": str(cards_path),
            "cards_count": len(existing_cards),
            "scanned_urls": context_urls,
            "skipped": scanned_skipped,
        }

    if canonical_name:
        base_card["canonical_name"] = canonical_name
    if content_type:
        base_card["content_type"] = content_type
    if description:
        base_card["description"] = description
    if aliases:
        base_card["aliases"] = list(dict.fromkeys([*(base_card.get("aliases") or []), *aliases]))
    if repeat_units:
        base_card["repeat_units"] = list(dict.fromkeys([*(base_card.get("repeat_units") or []), *repeat_units]))
    if common_terms:
        base_card["common_terms"] = list(dict.fromkeys([*(base_card.get("common_terms") or []), *common_terms]))
    if participants_file:
        base_card["participants"] = _load_participants_json(participants_file)
    if active_from:
        base_card["active_from"] = active_from
    if active_until:
        base_card["active_until"] = active_until

    saved_entry, active = _upsert_card(base_card, src_url=explicit_url)
    _write_cards_file(cards_path, existing_cards, now_iso=now_iso)

    pack = {
        "schema_version": schema_version,
        "generated_at": now_iso,
        "force_attach": bool(force_attach),
        **{k: v for k, v in saved_entry.items() if k not in {"card_id", "status", "updated_at", "source_url"}},
    }
    target_path.write_text(json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "status": "written",
        "path": str(target_path),
        "workspace_cards_path": str(cards_path),
        "canonical_name": pack["canonical_name"],
        "display_name": pack.get("display_name") or pack["canonical_name"],
        "activity_kind": pack.get("activity_kind") or "",
        "activity_id": pack.get("activity_id") or "",
        "force_attach": pack["force_attach"],
        "cards_count": len(existing_cards),
        "active": active,
        "skipped": scanned_skipped,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--video-no", required=True)
    parser.add_argument("--workspace", default="")
    parser.add_argument("--dayline-dir", default="")
    parser.add_argument("--cache-ttl-hours", type=int, default=24)
    parser.add_argument("--canonical-name", default="")
    parser.add_argument("--content-type", default="")
    parser.add_argument("--description", default="")
    parser.add_argument("--aliases", nargs="*", default=[])
    parser.add_argument("--repeat-units", nargs="*", default=[])
    parser.add_argument("--common-terms", nargs="*", default=[])
    parser.add_argument("--url", default="")
    parser.add_argument("--text-file", default="")
    parser.add_argument("--participants-file", default="")
    parser.add_argument("--active-from", default="")
    parser.add_argument("--active-until", default="")
    parser.add_argument("--force-attach", action="store_true")
    args = parser.parse_args(argv)

    result = prepare_content_pack(
        work_dir=args.work_dir,
        video_no=args.video_no,
        canonical_name=args.canonical_name,
        content_type=args.content_type,
        description=args.description,
        aliases=args.aliases,
        repeat_units=args.repeat_units,
        common_terms=args.common_terms,
        url=args.url,
        text_file=args.text_file,
        participants_file=args.participants_file,
        active_from=args.active_from,
        active_until=args.active_until,
        force_attach=args.force_attach,
        workspace=args.workspace,
        dayline_dir=args.dayline_dir,
        cache_ttl_hours=args.cache_ttl_hours,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
