"""Frozen prior-broadcast summary catalog and bounded on-demand lookup (Module A).

Nothing here queries a live database during authoring or touches future VODs.
Every admissible prior report is hash-bound at prepare time with a 3-tier
fail-closed temporal guard, and returned excerpts strip all VOD timestamps
and current-world citation IDs so prior episodes stay background context only.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import hashlib

import json

from pathlib import Path

import re

import stat

from .contracts import EvidenceError, digest, native_path

from .index import atomic_json, build_lock

PROFILE = "frozen_prior_summaries_v1"

CATALOG_SCHEMA = "ew.prior_summary_catalog.v1"

RESULT_SCHEMA = "ew.prior_summary_result.v1"

MAX_CALLS_PER_JOB = 2

MAX_HITS = 3

MAX_EXCERPT_CHARS = 400

MAX_QUERY_CHARS = 200

MAX_REPORTS_DEFAULT = 64

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)\r\n]+\)")

_RAW_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_TIMESTAMP_RANGE_RE = re.compile(
    r"\[?\b\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:~|-|–|—)\s*\d{1,2}:\d{2}(?::\d{2})?)?\]?"
)

_E_REF_RE = re.compile(r"(?<![A-Za-z0-9_])e\d+(?![A-Za-z0-9_])")

_CHAT_OR_FRAME_REF_RE = re.compile(r"(?:chat-original|frame):[A-Za-z0-9_.:-]+")

_PARTICLE_SUFFIX_RE = re.compile(
    r"(?:에서는|에게는|으로는|에서|에게|으로|부터|까지|처럼|하고|이다|한다|했다|해요|했어|"
    r"은|는|이|가|을|를|의|에|와|과|도|만|로)$"
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9가-힣]{2,}")

_EPISODE_TOKEN_RE = re.compile(r"^\d+(?:일차|일|화|부|편|차|회)$")

_AFFINITY_STOPWORDS = frozenset({
    "방송", "다시보기", "오늘", "어제", "내일", "게임", "합방", "저챗", "저스트채팅",
    "풀버전", "라이브", "1부", "2부", "3부", "1일차", "2일차", "3일차", "4일차", "5일차",
})

def _assert_plain_path(path: Path) -> Path:
    resolved = native_path(path).resolve()
    for component in (resolved, *resolved.parents):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise EvidenceError("prior_summary_reparse_path_rejected")
    return resolved

def _is_plain_existing_file(path: Path) -> bool:
    try:
        resolved = _assert_plain_path(path)
    except (EvidenceError, OSError, ValueError):
        return False
    return resolved.is_file()

def _parse_epoch_ms(value: object) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, float) and value > 0:
        return int(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.isdigit():
        num = int(text)
        return num * 1000 if num < 10_000_000_000 else num
    normalized = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(text, fmt).replace(tzinfo=timezone(timedelta(hours=9)))
                break
            except ValueError:
                dt = None
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=9)))
    ms = int(dt.timestamp() * 1000)
    return ms if ms > 0 else None

def _parse_iso_date(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if not match:
        return ""
    try:
        date.fromisoformat(match.group(1))
    except ValueError:
        return ""
    return match.group(1)

def _extract_start_ms(meta: dict) -> int | None:
    for key in (
        "broadcast_start_at_ms",
        "origin_ms",
        "broadcast_start_at",
        "live_open_date",
        "liveOpenDate",
    ):
        parsed = _parse_epoch_ms(meta.get(key))
        if parsed is not None:
            return parsed
    return None

def _extract_duration_sec(meta: dict) -> float | None:
    for key in ("duration_sec", "duration"):
        val = meta.get(key)
        if type(val) in (int, float) and val > 0:
            return float(val)
    return None

def _classify_temporal_eligibility(
    *,
    prior_video_no: str,
    prior_platform: str,
    prior_start_ms: int | None,
    prior_duration_sec: float | None,
    prior_date: str,
    current_video_no: str,
    current_platform: str,
    current_start_ms: int | None,
    current_date: str,
) -> str | None:
    """Return time_basis if prior report is strictly before current broadcast, else None."""
    if not prior_video_no or prior_video_no == current_video_no:
        return None
    same_chzzk_digits = (
        current_platform == "chzzk"
        and prior_platform == "chzzk"
        and prior_video_no.isdigit()
        and current_video_no.isdigit()
    )
    if prior_start_ms is not None and current_start_ms is not None:
        if prior_start_ms > current_start_ms:
            return None
        if prior_duration_sec is not None:
            prior_end_ms = prior_start_ms + int(prior_duration_sec * 1000)
            if prior_end_ms <= current_start_ms:
                return "verified_broadcast_epoch"
            return None

        if prior_start_ms == current_start_ms:
            return None
        if prior_date and current_date:
            margin_day = (date.fromisoformat(current_date) - timedelta(days=1)).isoformat()
            if prior_date < margin_day:
                return "verified_start_with_date_margin"
            if prior_date <= current_date and same_chzzk_digits and int(prior_video_no) < int(current_video_no):
                return "verified_start_same_day_chzzk_order"
        return None

    if prior_date and current_date:
        margin_day = (date.fromisoformat(current_date) - timedelta(days=1)).isoformat()
        if prior_date < margin_day:
            return "strict_prior_date_margin"
        if prior_date <= current_date and same_chzzk_digits and int(prior_video_no) < int(current_video_no):
            return "same_day_chzzk_video_order"
        return None

    if same_chzzk_digits and int(prior_video_no) < int(current_video_no):
        return "chzzk_video_order_fallback"
    return None

def _candidate_metadata_files(root: Path) -> list[tuple[int, Path]]:
    """Discover report metadata files with priority (0=output flat, 1=work report, 2=job report)."""
    if not root.is_dir():
        return []
    candidates: list[tuple[int, Path]] = []
    for meta_path in sorted(root.glob("*_metadata.json")):
        candidates.append((0, meta_path))
    for pattern, priority in (
        ("*/report/*_metadata.json", 1),
        ("report/*_metadata.json", 1),
        ("*/current-conversation/*/report/*_metadata.json", 2),
        ("current-conversation/*/report/*_metadata.json", 2),
    ):
        for meta_path in sorted(root.glob(pattern)):
            candidates.append((priority, meta_path))
    return candidates

def _resolve_markdown_for_metadata(meta_path: Path) -> Path | None:
    stem = meta_path.name[: -len("_metadata.json")]
    for candidate in (
        meta_path.with_name(f"{stem}.md"),
        meta_path.with_name(f"{stem}_report.md"),
    ):
        if _is_plain_existing_file(candidate):
            return candidate.resolve()
    return None

def build_prior_summary_catalog(
    *,
    current_video_no: str,
    channel_id: str = "",
    channel_name: str = "",
    source_platform: str = "chzzk",
    current_start_ms: int | str | None = None,
    current_date: str = "",
    search_roots: tuple[str | Path, ...] | list[str | Path] = (),
    max_reports: int = MAX_REPORTS_DEFAULT,
) -> dict | None:
    """Build an immutable catalog of eligible prior summaries at prepare time."""
    cur_video = str(current_video_no or "").strip()
    if not cur_video:
        return None
    cur_platform = str(source_platform or "chzzk").strip().lower() or "chzzk"
    cur_start = _parse_epoch_ms(current_start_ms)
    cur_date = _parse_iso_date(current_date)
    chan_id = str(channel_id or "").strip()
    chan_name = str(channel_name or "").strip().casefold()

    best_by_video: dict[str, tuple[tuple[int, int], dict]] = {}
    for raw_root in search_roots:
        if not raw_root:
            continue
        try:
            root = _assert_plain_path(Path(raw_root))
        except (EvidenceError, OSError, ValueError):
            continue
        if not root.is_dir():
            continue
        for priority, meta_path in _candidate_metadata_files(root):
            if not _is_plain_existing_file(meta_path):
                continue
            md_path = _resolve_markdown_for_metadata(meta_path)
            if md_path is None:
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                md_bytes = md_path.read_bytes()
                md_stat = md_path.stat()
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(meta, dict):
                continue
            prior_video = str(meta.get("video_no") or "").strip()
            if not prior_video or prior_video == cur_video:
                continue
            meta_channel_id = str(meta.get("channel_id") or "").strip()
            meta_channel_name = str(meta.get("channel") or meta.get("streamer_id") or "").strip().casefold()
            if chan_id:
                if meta_channel_id != chan_id:
                    continue
            elif meta_channel_id and chan_name and meta_channel_name and meta_channel_name != chan_name:
                continue

            prior_platform = str(meta.get("source_platform") or "chzzk").strip().lower() or "chzzk"
            prior_start_ms = _extract_start_ms(meta)
            prior_duration_sec = _extract_duration_sec(meta)
            prior_date = _parse_iso_date(meta.get("broadcast_date") or meta.get("publish_date") or "")
            time_basis = _classify_temporal_eligibility(
                prior_video_no=prior_video,
                prior_platform=prior_platform,
                prior_start_ms=prior_start_ms,
                prior_duration_sec=prior_duration_sec,
                prior_date=prior_date,
                current_video_no=cur_video,
                current_platform=cur_platform,
                current_start_ms=cur_start,
                current_date=cur_date,
            )
            if time_basis is None:
                continue
            md_sha = hashlib.sha256(md_bytes).hexdigest()
            entry = {
                "video_no": prior_video,
                "source_platform": prior_platform,
                "channel_id": meta_channel_id,
                "title": str(meta.get("title") or "").strip()[:200],
                "broadcast_date": prior_date,
                "broadcast_start_ms": prior_start_ms,
                "time_basis": time_basis,
                "source_tier": "output" if priority == 0 else "work",
                "markdown_path": str(md_path),
                "markdown_sha256": md_sha,
            }
            rank = (-priority, int(getattr(md_stat, "st_mtime_ns", 0)))
            existing = best_by_video.get(prior_video)
            if existing is None or rank > existing[0]:
                best_by_video[prior_video] = (rank, entry)

    if not best_by_video:
        return None

    entries = [pair[1] for pair in best_by_video.values()]
    entries.sort(
        key=lambda row: (
            row["broadcast_date"]
            or (
                datetime.fromtimestamp(row["broadcast_start_ms"] / 1000, tz=timezone(timedelta(hours=9)))
                .date()
                .isoformat()
                if row["broadcast_start_ms"]
                else ""
            ),
            row["broadcast_start_ms"] or 0,
            int(row["video_no"]) if row["video_no"].isdigit() else 0,
            row["video_no"],
        ),
        reverse=True,
    )
    capped = entries[: max(1, int(max_reports))]
    return {
        "profile": PROFILE,
        "schema_version": CATALOG_SCHEMA,
        "current_video_no": cur_video,
        "entries": capped,
        "catalog_sha256": digest(capped),
    }

def validate_catalog(catalog: object, *, current_video_no: str | None = None) -> dict:
    if not isinstance(catalog, dict):
        raise EvidenceError("invalid_prior_summary_catalog")
    if (
        catalog.get("profile") != PROFILE
        or catalog.get("schema_version") != CATALOG_SCHEMA
        or not isinstance(catalog.get("entries"), list)
        or not catalog["entries"]
    ):
        raise EvidenceError("invalid_prior_summary_catalog")
    if current_video_no is not None and str(catalog.get("current_video_no")) != str(current_video_no):
        raise EvidenceError("prior_summary_catalog_video_mismatch")
    if digest(catalog["entries"]) != catalog.get("catalog_sha256"):
        raise EvidenceError("prior_summary_catalog_hash_mismatch")
    for row in catalog["entries"]:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("video_no"), str)
            or not row["video_no"]
            or row["video_no"] == str(catalog.get("current_video_no"))
            or not isinstance(row.get("markdown_path"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", str(row.get("markdown_sha256") or ""))
        ):
            raise EvidenceError("invalid_prior_summary_catalog_entry")
    affinity = catalog.get("affinity_terms")
    if affinity is not None:
        if (
            not isinstance(affinity, list)
            or len(affinity) > 32
            or any(not isinstance(item, str) or len(item.strip()) < 2 or len(item) > 120 for item in affinity)
        ):
            raise EvidenceError("invalid_prior_summary_catalog")
    return catalog

def extract_affinity_terms(*, content_context: dict | None = None, current_title: str = "") -> list[str]:
    """Derive bounded series/server affinity hints from active cards and title tokens."""
    terms: list[str] = []
    seen: set[str] = set()

    def _add(raw: object) -> None:
        text = str(raw or "").strip()
        key = text.casefold()
        if len(key) < 2 or key in seen or key.isdigit() or _EPISODE_TOKEN_RE.match(key):
            return
        if key in _AFFINITY_STOPWORDS:
            return
        seen.add(key)
        terms.append(text[:120])

    if isinstance(content_context, dict):
        for card in content_context.get("cards") or []:
            if not isinstance(card, dict):
                continue
            _add(card.get("canonical_name"))
            for alias in card.get("aliases") or []:
                _add(alias)
            if len(terms) >= 16:
                return terms[:16]

    title_added = 0
    for tok in _TOKEN_RE.findall(str(current_title or "")):
        stripped = _PARTICLE_SUFFIX_RE.sub("", tok)
        candidate = stripped if len(stripped) >= 2 else tok
        before = len(terms)
        _add(candidate)
        if len(terms) > before:
            title_added += 1
        if title_added >= 6 or len(terms) >= 16:
            break
    return terms[:16]

def attach_affinity_terms(
    catalog: dict | None,
    *,
    content_context: dict | None = None,
    current_title: str = "",
) -> dict | None:
    if catalog is None:
        return None
    merged: list[str] = []
    seen: set[str] = set()
    for raw in [
        *(catalog.get("affinity_terms") or []),
        *extract_affinity_terms(content_context=content_context, current_title=current_title),
    ]:
        text = str(raw or "").strip()
        key = text.casefold()
        if len(key) < 2 or len(text) > 120 or key in seen:
            continue
        seen.add(key)
        merged.append(text)
        if len(merged) >= 16:
            break
    out = dict(catalog)
    if merged:
        out["affinity_terms"] = merged
    return out

def configure(service, catalog: dict) -> None:
    service.prior_summaries_config = validate_catalog(catalog, current_video_no=service.video_no)

def strip_prior_timestamps_and_refs(text: str) -> str:
    """Strip VOD timestamps, links, and current-world citation IDs from prior summary text."""
    cleaned = _MD_LINK_RE.sub(r"\1", str(text or ""))
    cleaned = _RAW_URL_RE.sub("", cleaned)
    cleaned = _CHAT_OR_FRAME_REF_RE.sub("", cleaned)
    cleaned = _E_REF_RE.sub("", cleaned)
    cleaned = _TIMESTAMP_RANGE_RE.sub("", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\[\s*\]", "", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\s*\n\s*", " ", cleaned)
    return cleaned.strip()

def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(str(text or "").casefold()):
        stripped = _PARTICLE_SUFFIX_RE.sub("", raw)
        tok = stripped if len(stripped) >= 2 else raw
        if tok not in tokens:
            tokens.append(tok)
    return tokens

def _sections_from_markdown(markdown_text: str) -> list[tuple[str, str]]:
    """Split markdown into (heading, body_block) pairs cleanly."""
    blocks: list[tuple[str, str]] = []
    heading = ""
    buf: list[str] = []
    in_html_comment = False
    for raw_line in markdown_text.splitlines():
        line = raw_line.strip()
        if "<!--" in line:
            in_html_comment = True
        if in_html_comment:
            if "-->" in line:
                in_html_comment = False
            continue
        if not line:
            if buf:
                blocks.append((heading, "\n".join(buf)))
                buf = []
            continue
        if line.startswith("#"):
            if buf:
                blocks.append((heading, "\n".join(buf)))
                buf = []
            heading = line.lstrip("#").strip()
            continue
        buf.append(line)
    if buf:
        blocks.append((heading, "\n".join(buf)))
    return blocks

def _bounded_excerpt(text: str, limit: int = MAX_EXCERPT_CHARS) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    space = cut.rfind(" ")
    if space >= limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,.;:") + "…"

def _call_ledger_path(service) -> Path:
    return native_path(service.run_root) / "prior-summaries" / "calls.json"

def search_prior_summaries(service, *, question_id: str, query: str, limit: int = MAX_HITS) -> dict:
    """Bounded keyword search over frozen prior summaries (max 2 distinct queries per job)."""
    catalog = getattr(service, "prior_summaries_config", None)
    if not catalog:
        raise EvidenceError("prior_summaries_not_configured")
    validate_catalog(catalog, current_video_no=service.video_no)
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
        raise EvidenceError("invalid_prior_summary_query")
    if type(limit) is not int or not 1 <= limit <= MAX_HITS:
        raise EvidenceError("invalid_prior_summary_limit")

    query_tokens = _tokenize(query)
    if not query_tokens:
        raise EvidenceError("invalid_prior_summary_query")
    normalized_query = " ".join(query.strip().casefold().split())

    ledger_path = _call_ledger_path(service)
    with build_lock(ledger_path.parent):
        calls: list[str] = []
        if ledger_path.is_file():
            try:
                saved = json.loads(ledger_path.read_text(encoding="utf-8"))
                if isinstance(saved, dict) and isinstance(saved.get("queries"), list):
                    calls = [str(item) for item in saved["queries"]]
            except (OSError, ValueError):
                raise EvidenceError("prior_summary_ledger_invalid") from None
        if normalized_query not in calls:
            if len(calls) >= MAX_CALLS_PER_JOB:
                raise EvidenceError("query_budget_exhausted")
            calls.append(normalized_query)
            atomic_json(ledger_path, {"schema_version": "ew.prior_summary_calls.v1", "queries": calls})

    affinity_terms = [
        str(term).strip().casefold()
        for term in (catalog.get("affinity_terms") or [])
        if isinstance(term, str) and len(str(term).strip()) >= 2
    ]
    candidates: list[tuple[float, dict, str]] = []
    skipped_changed = 0
    for entry in catalog["entries"]:
        md_path = Path(entry["markdown_path"])
        if not _is_plain_existing_file(md_path):
            skipped_changed += 1
            continue
        try:
            raw_bytes = md_path.read_bytes()
        except OSError:
            skipped_changed += 1
            continue
        if hashlib.sha256(raw_bytes).hexdigest() != entry["markdown_sha256"]:
            skipped_changed += 1
            continue
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        title_text = entry.get("title") or ""
        title_cf = title_text.casefold()
        title_tokens = set(_tokenize(title_text))
        title_affinity_hit = bool(affinity_terms and any(aff in title_cf for aff in affinity_terms))
        for heading, block in _sections_from_markdown(text):
            combined_cleaned = strip_prior_timestamps_and_refs(f"{heading} {block}" if heading else block)
            if not combined_cleaned:
                continue
            combined_cf = combined_cleaned.casefold()
            block_tokens = set(_tokenize(combined_cleaned))
            heading_tokens = set(_tokenize(heading))
            overlap = sum(1 for tok in query_tokens if tok in block_tokens)
            if overlap == 0 and not any(tok in title_tokens for tok in query_tokens):
                continue
            score = (
                overlap * 3.0
                + sum(1.5 for tok in query_tokens if tok in heading_tokens)
                + sum(1.0 for tok in query_tokens if tok in title_tokens)
            )
            if normalized_query in combined_cf:
                score += 4.0
            if affinity_terms:
                affinity_bonus = (2.5 if title_affinity_hit else 0.0) + (
                    1.5 if any(aff in combined_cf for aff in affinity_terms) else 0.0
                )
                score += min(4.0, affinity_bonus)
            candidates.append((score, entry, _bounded_excerpt(combined_cleaned)))

    candidates.sort(
        key=lambda item: (
            item[0],
            item[1].get("broadcast_start_ms") or 0,
            item[1].get("broadcast_date") or "",
        ),
        reverse=True,
    )

    selected: list[dict] = []
    per_video_counts: dict[str, int] = {}
    deferred: list[tuple[float, dict, str]] = []
    seen_excerpts: set[tuple[str, str]] = set()
    for score, entry, excerpt in candidates:
        key = (entry["video_no"], excerpt)
        if key in seen_excerpts:
            continue
        seen_excerpts.add(key)
        if per_video_counts.get(entry["video_no"], 0) == 0:
            per_video_counts[entry["video_no"]] = 1
            selected.append(
                {
                    "prior_ref": f"prior:{entry['video_no']}",
                    "video_no": entry["video_no"],
                    "broadcast_date": entry.get("broadcast_date") or "",
                    "title": strip_prior_timestamps_and_refs(entry.get("title") or ""),
                    "excerpt": excerpt,
                }
            )
            if len(selected) >= limit:
                break
        else:
            deferred.append((score, entry, excerpt))

    if len(selected) < limit:
        for _score, entry, excerpt in deferred:
            selected.append(
                {
                    "prior_ref": f"prior:{entry['video_no']}",
                    "video_no": entry["video_no"],
                    "broadcast_date": entry.get("broadcast_date") or "",
                    "title": strip_prior_timestamps_and_refs(entry.get("title") or ""),
                    "excerpt": excerpt,
                }
            )
            if len(selected) >= limit:
                break

    return {
        "schema_version": RESULT_SCHEMA,
        "status": "complete" if selected else "empty",
        "source_id": service.source_id,
        "world_revision": service.world_revision,
        "question_id": question_id,
        "citable_as_current_evidence": False,
        "hits": selected,
        "calls_used": len(calls),
        "max_calls": MAX_CALLS_PER_JOB,
        "skipped_changed_entries": skipped_changed,
        "policy": (
            "Background summaries from earlier broadcasts only. Timestamps and current-VOD "
            "citation IDs are stripped. Never cite prior_ref in evidence_refs or treat prior "
            "events as occurring in this VOD."
        ),
    }
