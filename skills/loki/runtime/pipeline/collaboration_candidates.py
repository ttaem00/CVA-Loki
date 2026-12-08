"""Roster candidates and explicit source-backed collaboration periods.

Prose mentions, voices and the host's own name do not authorize a participant
identity or a participation interval.
"""

from __future__ import annotations

from copy import deepcopy

import hashlib

import json

import logging

import math

from pathlib import Path

import re

import unicodedata

from .editor_comment_parser import EditorCommentParserError, parse_editor_documents

_NAME = re.compile(r"[\w가-힣][\w가-힣.-]{0,63}\Z")

_KINDS = {"viewer_comment", "manager_context", "vod_title"}

_LOG = logging.getLogger(__name__)

_LIVE_ROSTER_LABEL = re.compile(r"\((?:[\w.-]+[ \t]+)+합방[ \t]*[:：][ \t]*([^()\r\n]+)\)[ \t]*$", re.MULTILINE)

_LIVE_ACTIVITY_START = re.compile(r"(.+?)\s+(?:시작|start)$", re.IGNORECASE)

_LIVE_ACTIVITY_END = re.compile(r"(.+?)\s+(?:종료|끝|end)$", re.IGNORECASE)

_LIVE_MEMBER_CHANGE = re.compile(r"(.+?)\s+(합류|이탈)$")

_ROUND_TITLE = r"(?:제[ \t]*)?(\d+)[ \t]*(판|라운드|세트|경기|게임)"

_LIVE_ROUND = re.compile(_ROUND_TITLE + r"(?=\s|\(|$)")

_MEMO_HEADING = re.compile(
    r"^([ \t]*)(#{1,6})[ \t]+(\d{1,3}:\d{2}(?::\d{2})?"
    r"(?:[ \t]*[~–-][ \t]*\d{1,3}:\d{2}(?::\d{2})?)?[ \t]+)(.*)$"
)

_OPEN_TEAM_LIST = re.compile(
    _ROUND_TITLE + r"[ \t]*\((?=[^():]*[,，])[^():]+[ \t]+(?:vs\.?|versus)[ \t]+[^():]+\)",
    re.IGNORECASE,
)

_UNRESOLVED_NAMES = {"없음", "미확인", "불명", "unknown"}

_BARE_WITH = re.compile(r"(?im)^(?P<title>[^\r\n]*?)(?<!\w)(?P<roster>w[./])(?P<names>[^()\r\n]+)$")

_STANDALONE_ROSTER = re.compile(r"(?m)^[ \t]*\(((?:합방|참여|함께)[ \t]*[:：][^()\r\n]+)\)[ \t]*$")

def _collected_documents(video, directory):
    """Read preserved v3/v4 private bodies without migrating collector caches.

    v3 predates thread ordering, which roster lookup does not need. The normal
    collector still owns freshness/refetch policy; this is source recovery only.
    """
    cache = directory / "timeline_comments.json"
    try:
        if not cache.is_file() or cache.stat().st_size > 2000000:
            return []
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return []
    if (not isinstance(data, dict) or data.get("schema_version") not in {3, 4}
            or str(data.get("video_no")) != video or data.get("status") != "ok"
            or data.get("source_url") != f"https://chzzk.naver.com/video/{video}"
            or not isinstance(data.get("comments"), list) or len(data["comments"]) > 100):
        return []
    documents = [{"raw": c["private_prompt_body"]} for c in data["comments"]
                 if isinstance(c, dict) and isinstance(c.get("private_prompt_body"), str)]
    if sum(len(d["raw"]) for d in documents) > 250000:
        return []
    return documents

def comment_collaboration_periods(documents, video_no, duration_sec, *, host_name=""):
    """Project bounded source context through the original TTaempad parser.

    Comment/memo chapter scopes are provisional replay lookup evidence, not
    verified attendance. Missing ends and conflicting scopes remain unknown.
    No source text, author, comment ID or filesystem locator goes public.
    """
    from .chatgpt_export.contract.collaboration_periods import validate_collaboration_periods
    if not documents or not re.fullmatch(r"[1-9][0-9]{0,19}", str(video_no)):
        return []
    if (not isinstance(documents, list) or len(documents) > 100
            or any(not isinstance(d, dict) or not isinstance(d.get("raw"), str) for d in documents)
            or sum(len(d["raw"]) for d in documents) > 250000):
        _LOG.warning("collaboration_comment_input_limit video_no=%s", video_no)
        return []
    try:
        parsed = parse_editor_documents(documents, video_no=video_no, duration_sec=duration_sec)["periods"]
    except EditorCommentParserError:
        _LOG.warning("collaboration_comment_parser_failed video_no=%s", video_no)
        return []
    source_refs = {f"comment-{i + 1}": ("manager-context-" if d.get("manager_context") else "comment-") + hashlib.sha256(
        (str(video_no) + "\n" + d["raw"]).encode("utf-8")).hexdigest()[:32]
        for i, d in enumerate(documents)}
    priorities = {f"comment-{i + 1}": 0 if d.get("manager_context") else 1 for i, d in enumerate(documents)}
    intervals = []
    for row in parsed:
        names = list(dict((_key(n), n) for n in row["members"]
                          if isinstance(n, str) and _key(n) != _key(host_name)).values())
        if not names and row["mode"] != "none":
            continue
        item = dict(id="source-range", start_sec=row["start_sec"], end_sec=row["end_sec"],
                    members=names, source_kind="source_evidence", support_status="provisional",
                    evidence_refs=[source_refs[row["document_id"]]])
        try:
            validate_collaboration_periods([item], duration_sec)
        except ValueError:
            continue
        intervals.append((item, priorities[row["document_id"]]))
    return _merge_collaboration_periods(intervals, duration_sec)

def _merge_collaboration_periods(intervals, duration_sec, *, overrides=None):
    from .chatgpt_export.contract.collaboration_periods import validate_collaboration_periods



    boundaries = sorted({t for row, _ in intervals for t in (row["start_sec"], row["end_sec"])})
    result = []
    for start, end in zip(boundaries, boundaries[1:]):
        covered = [(r, priority) for r, priority in intervals if r["start_sec"] <= start and end <= r["end_sec"]]
        priority = min((p for _, p in covered), default=1)
        active = [r for r, p in covered if p == priority]
        if overrides:
            overridden = {overrides.get(row["id"]) for row in active}
            active = [row for row in active if row["id"] not in overridden]
        if not active or len({tuple(sorted(_key(n) for n in r["members"])) for r in active}) != 1:
            continue
        refs = sorted({ref for r in active for ref in r["evidence_refs"]})
        if result and result[-1]["end_sec"] == start and result[-1]["members"] == active[0]["members"] and result[-1]["evidence_refs"] == refs:
            result[-1]["end_sec"] = end
        else:
            result.append(dict(active[0], id="comment-period-" + str(len(result) + 1),
                               start_sec=start, end_sec=end, evidence_refs=refs))
    if len(result) > 128:
        return []
    validate_collaboration_periods(result, duration_sec)
    return result

def _live_activity_subject(title, pattern):
    match = pattern.fullmatch(title.strip())
    return _key(re.sub(r"\s+(?:게임|game)$", "", match[1], flags=re.IGNORECASE).strip()) if match else ""

def _live_activity_end(entry, entries):
    subject = _live_activity_subject(entry["title"], _LIVE_ACTIVITY_START)
    if not subject:
        return None
    end_times = {
        candidate["startSec"] for candidate in entries
        if (candidate["parentId"] == entry["entryId"]
            or candidate["entryId"] == entry.get("boundarySourceEntryId"))
        and candidate.get("startSec") is not None
        and _live_activity_subject(candidate["title"], _LIVE_ACTIVITY_END) == subject
    }
    return next(iter(end_times)) if len(end_times) == 1 else None

def _live_roster_changes(entries, periods_by_entry, *, host_name, offset_sec):
    declared = {entry["entryId"] for entry in entries if entry.get("participants")}
    changes = {}
    for entry in entries:
        parent_id = entry.get("parentId")
        if (parent_id not in declared or parent_id not in periods_by_entry or entry["role"] != "chapter"
                or entry.get("participants") or entry.get("participantCandidates")
                or entry.get("explicitEndSec") is not None or entry.get("startSec") is None):
            continue
        match = _LIVE_MEMBER_CHANGE.fullmatch(entry["title"])
        if not match:
            continue
        name, action = match.groups()
        parent, _ = periods_by_entry[parent_id]

        if _key(name) == _key(host_name) or (not _NAME.fullmatch(name) and name not in parent["members"]):
            continue
        at = round(entry["startSec"] + offset_sec, 3)
        if parent["start_sec"] <= at < parent["end_sec"]:
            changes.setdefault(parent_id, []).append((at, name, action == "합류"))
    return changes

def _apply_live_roster_changes(period, changes):
    if not changes:
        yield period
        return
    members = {_key(name): name for name in period["members"]}
    start = period["start_sec"]
    for at, name, joined in sorted(changes):
        if start < at and len(members) <= 32:
            yield dict(period, start_sec=start, end_sec=at, members=list(members.values()))
        if joined:
            members.setdefault(_key(name), name)
        else:
            members.pop(_key(name), None)
        start = at
    if len(members) <= 32:
        yield dict(period, start_sec=start, members=list(members.values()))

def _live_memo_for_parser(note):
    """Make memo shorthand visible to the existing name and alias parser."""
    def wrap_with(match):
        names = re.split(r"[,，]", match["names"])
        if any(not _NAME.fullmatch(name.strip()) or _key(name) in _UNRESOLVED_NAMES
               for name in names):
            return match[0]
        return f'{match["title"]}({match["roster"]}{match["names"]})'

    note = _LIVE_ROSTER_LABEL.sub(r"(합방: \1)", note)
    note = _STANDALONE_ROSTER.sub(r"\1", note)
    note = _BARE_WITH.sub(wrap_with, note)



    rows, depth = [], None
    for line in note.splitlines():
        heading = _MEMO_HEADING.fullmatch(line)
        if heading:
            indent, marks, clock, title = heading.groups()
            if len(marks) == depth and depth < 6 and _OPEN_TEAM_LIST.fullmatch(title.strip()):
                line = f"{indent}{marks}# {clock}{title}"
            elif len(marks) <= (depth or 6):
                activity = _LIVE_ACTIVITY_START.fullmatch(title.strip())
                depth = len(marks) if activity and activity[1].endswith("합방") else None
        elif line.strip():
            depth = None
        rows.append(line)
    return "\n".join(rows)

def _saved_round_end(entry, saved_map, start, duration):
    """Use a unique, sourced end event inside the corresponding saved chapter."""
    from .timeline_comment_anchors import timecode_to_seconds

    round_title = _LIVE_ROUND.match(entry["title"])
    if not round_title or not isinstance(saved_map, dict):
        return None

    def same_round(title):
        match = _LIVE_ROUND.match(title.strip()) if isinstance(title, str) else None
        return match is not None and match.groups() == round_title.groups()

    def seconds(value):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,3}:[0-5][0-9](?::[0-5][0-9])?", value):
            return -1
        return timecode_to_seconds(value)

    chapters, points = saved_map.get("d2"), saved_map.get("points")
    if not isinstance(chapters, list) or not isinstance(points, list):
        return None
    matches = [
        chapter for chapter in chapters if isinstance(chapter, dict) and isinstance(chapter.get("id"), str)
        and same_round(chapter.get("title")) and abs(seconds(chapter.get("start")) - start) <= 1
    ]
    if len(matches) != 1:
        return None
    chapter, = matches


    limit = min(seconds(chapter.get("end")), duration)
    lookup = entry.get("participantCandidates") or {}
    for end, basis in ((entry.get("resolvedEndSec"), entry.get("endBasis")),
                       (lookup.get("contextEndSec"), lookup.get("contextEndBasis"))):
        if isinstance(end, (int, float)) and basis not in {None, "unknown", "media_end"}:
            limit = min(limit, end - entry["startSec"] + start)
    ends = set()
    for point in points:
        if not isinstance(point, dict) or not isinstance(point.get("id"), str):
            continue
        title = point.get("title")
        at = seconds(point.get("timestamp"))
        if (same_round(title) and re.fullmatch(_ROUND_TITLE + r"\s+(?:종료|끝)", title.strip())
                and point.get("evidence_refs") and point.get("d2_ref") == chapter["id"]
                and start < at <= limit):
            ends.add((at, point["id"]))
    return next(iter(ends)) if len(ends) == 1 else None

def project_live_collaboration_notes(context, video_no, duration_sec, *, host_name, vod_origin_ms,
                                     saved_map=None):
    """Project the caller's verified, same-VOD ManagerCue snapshot after writing.

    Channel profile text can describe other broadcasts. Use only current active,
    manager-confirmed entries, then require an explicit scope or matching end.
    The caller supplies the verified VOD start for the snapshot's broadcast clock.
    """
    from .chatgpt_export.contract.collaboration_periods import validate_collaboration_periods

    video = str(video_no)
    empty = {"periods": [], "candidates": []}
    if not isinstance(context, dict) or not re.fullmatch(r"[1-9][0-9]{0,19}", video):
        return empty
    notes = list(dict.fromkeys(
        row[text_key] for family, text_key in (("events", "text_raw"), ("directives", "text_raw"), ("scenes", "claim"))
        for row in context.get(family, [])
        if row.get("status") == "active" and row.get("author_kind") == "manager"
        and row.get("confidence") == "manager_confirmed"
        and isinstance(row.get(text_key), str) and row[text_key].strip()
    ))
    if not notes or len(notes) > 100 or sum(map(len, notes)) > 250000:
        return empty
    documents = [{"raw": _live_memo_for_parser(note), "manager_context": True} for note in notes]
    try:
        parsed = parse_editor_documents(documents, video_no=video)
    except EditorCommentParserError:
        _LOG.warning("collaboration_live_notes_unavailable video_no=%s", video)
        return empty
    candidates = _roster_rows(parsed["roster_candidates"], source_kind="manager_context", host_name=host_name)
    broadcast_start = context.get("broadcast_start_at_ms")
    if (type(broadcast_start) is not int or broadcast_start <= 0
            or type(vod_origin_ms) is not int or vod_origin_ms <= 0
            or type(duration_sec) not in (int, float) or not math.isfinite(duration_sec) or duration_sec <= 0):
        return {"periods": [], "candidates": candidates}
    offset_sec = (broadcast_start - vod_origin_ms) / 1000
    source_refs = {f"comment-{index}": "manager-context-" + hashlib.sha256(
        (video + "\n" + note).encode("utf-8")).hexdigest()[:32] for index, note in enumerate(notes, 1)}


    overlapping_documents = {doc["documentId"] for doc in parsed["documents"]
                             if any(d["code"] == "explicit_overlap" for d in doc["diagnostics"])}
    intervals_by_entry = {}
    for index, entry in enumerate(parsed["entries"], 1):
        roster = (entry.get("effectiveParticipants") if entry.get("participants")
                  else entry.get("participantCandidates"))
        if (not roster or entry["documentId"] in overlapping_documents
                or entry["geometry"] != "interval" or entry["startSec"] is None
                or any(person.get("conflict") for person in roster.get("identities", []))):
            continue
        start = round(entry["startSec"] + offset_sec, 3)
        end = entry.get("explicitEndSec")
        if end is None and entry.get("participants"):
            end = _live_activity_end(entry, parsed["entries"])
        refs = [source_refs[entry["documentId"]]]
        if end is None:
            saved_end = _saved_round_end(entry, saved_map, start, duration_sec)
            if saved_end is None:
                continue
            end_sec, point_id = saved_end
            digest = hashlib.sha256(point_id.encode("utf-8")).hexdigest()[:32]
            refs.append("summary-point-" + digest)
        else:
            end_sec = round(end + offset_sec, 3)
        names = list(dict((_key(name), name) for name in roster.get("names", []) if _key(name) != _key(host_name)).values())
        if (not names and roster.get("mode") != "none"
                or any(_key(name) in _UNRESOLVED_NAMES for name in names)):
            continue
        item = dict(id=f"live-note-{index}", start_sec=start, end_sec=end_sec, members=names,
                    source_kind="source_evidence", support_status="provisional", evidence_refs=refs)
        try:
            validate_collaboration_periods([item], duration_sec)
        except ValueError:
            continue
        intervals_by_entry[entry["entryId"]] = (item, entry.get("parentId") if entry.get("participants") else None)
    overrides = {}
    for child, parent_id in intervals_by_entry.values():
        parent = intervals_by_entry.get(parent_id)
        if parent is not None:
            parent_period, _ = parent
            if parent_period["start_sec"] <= child["start_sec"] and child["end_sec"] <= parent_period["end_sec"]:
                overrides[child["id"]] = parent_period["id"]
    changes = _live_roster_changes(parsed["entries"], intervals_by_entry, host_name=host_name, offset_sec=offset_sec)
    intervals = [(period, 0) for entry_id, (item, _) in intervals_by_entry.items()
                 for period in _apply_live_roster_changes(item, changes.get(entry_id, []))]
    periods = _merge_collaboration_periods(intervals, duration_sec, overrides=overrides)
    return {"periods": periods, "candidates": merge_period_roster_candidates(candidates, periods)}

def load_comment_collaboration_periods(video_no, work_root, duration_sec, *, host_name=""):
    """Reuse the exact-VOD Loki comment cache and existing manager memo."""
    video = str(video_no)
    if not work_root or not re.fullmatch(r"[1-9][0-9]{0,19}", video):
        return []
    root = Path(work_root)
    directory = root if root.name == video else root / video
    documents = _collected_documents(video, directory)
    memo = directory / f"{video}_context.md"
    if memo.is_file() and memo.stat().st_size <= 1000000:
        try:
            documents.append({"raw": memo.read_text(encoding="utf-8"), "manager_context": True})
        except (OSError, UnicodeError):
            _LOG.warning("collaboration_context_unreadable video_no=%s", video)
    return comment_collaboration_periods(documents, video, duration_sec, host_name=host_name)

def merge_period_roster_candidates(candidates, periods):
    """Use the same names for small report chips and the existing public reader."""
    rows = list(candidates)
    for period in periods:
        names = list(period["members"])
        if not names:
            continue
        kind = "manager_context" if any(ref.startswith("manager-context-") for ref in period.get("evidence_refs", [])) else "viewer_comment"


        identity = (kind, tuple(sorted(_key(n) for n in names)))
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:24]
        rows.append(dict(id="roster-" + digest, members=names, source_kind=kind,
                         support_status="provisional", lookup_scope="document"))
    return public_collaboration_candidates(list({r["id"]: r for r in rows}.values())[:128])

def _key(name):
    return unicodedata.normalize("NFKC", name).casefold()

def _public_name(name):
    return (isinstance(name, str) and bool(name) and name == name.strip() and len(name) <= 64
            and not any(unicodedata.category(c).startswith("C") for c in name))

def _bounded_roster_rows(rows, *, source_kind):
    if len(rows) > 128:
        _LOG.warning("collaboration_roster_projection_partial source_kind=%s projected_rows=128 omitted_rows=%s omitted_names=%s",
                     source_kind, len(rows) - 128, sum(len(row["members"]) for row in rows[128:]))
    return rows[:128]

def _roster_rows(rosters, *, source_kind, host_name=""):
    """Only the existing public name contract escapes the internal parser."""
    result, seen = [], set()
    for roster in rosters:
        names = roster["members"]
        if not names or any(not _public_name(n) for n in names):
            continue
        names = list(dict((_key(n), n) for n in names if _key(n) != _key(host_name)).values())


        for start in range(0, len(names), 32):
            members = names[start:start + 32]
            identity = (source_kind, tuple(sorted(_key(n) for n in members)))
            if identity in seen:
                continue
            seen.add(identity)
            digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:24]
            result.append(dict(id="roster-" + digest, members=members, source_kind=source_kind,
                               support_status="provisional", lookup_scope="document"))
    return _bounded_roster_rows(result, source_kind=source_kind)

def roster_candidates(text, *, source_kind, host_name=""):
    """Parse a raw text or document batch once; titles keep explicit with lists."""
    if not isinstance(source_kind, str) or source_kind not in _KINDS:
        raise ValueError("collaboration_candidate_source_invalid")
    if source_kind == "vod_title":

        match = re.search(r"(?:\bw[./]|\bwith\b)\s*([\w가-힣.-]+(?:\s*[,，]\s*[\w가-힣.-]+)*)", str(text), re.I)
        return _roster_rows([{"members": [part.strip() for part in re.split(r"[,，]", match[1])]}] if match else [],
                            source_kind=source_kind, host_name=host_name)
    if isinstance(text, list):
        documents = text
    elif isinstance(text, str) and text.strip():
        documents = [{"raw": text}]
    else:
        return []
    try:
        parsed = parse_editor_documents(documents)
    except EditorCommentParserError:
        _LOG.warning("collaboration_roster_parser_failed source_kind=%s", source_kind)
        return []
    return _roster_rows(parsed["roster_candidates"], source_kind=source_kind, host_name=host_name)

def public_collaboration_candidates(rows):
    """Allow-list the wire contract; no raw comments, memo or private locators."""
    if not isinstance(rows, list) or len(rows) > 128:
        raise ValueError("collaboration_candidates_invalid")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {
                "id", "members", "source_kind", "support_status", "lookup_scope"}
                or not isinstance(row["id"], str)
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", row["id"])
                or row["id"] in seen or not isinstance(row["source_kind"], str)
                or row["source_kind"] not in _KINDS
                or row["support_status"] != "provisional" or row["lookup_scope"] != "document"):
            raise ValueError("collaboration_candidate_shape_invalid")
        names = row["members"]
        if (not isinstance(names, list) or not 1 <= len(names) <= 32

                or any(not _public_name(n) for n in names)
                or len({_key(n) for n in names}) != len(names)):
            raise ValueError("collaboration_candidate_members_invalid")
        seen.add(row["id"])
    return deepcopy(rows)

def load_collaboration_candidates(video_no, work_root, *, host_name="", title=""):
    """Reuse collected sources of this exact VOD without fetches or model calls."""
    video = str(video_no)
    if not re.fullmatch(r"[1-9][0-9]{0,19}", video):
        return []
    rows = roster_candidates(title, source_kind="vod_title", host_name=host_name)
    if not work_root:
        return rows
    root = Path(work_root)
    directory = root if root.name == video else root / video
    documents = _collected_documents(video, directory)
    memo = directory / f"{video}_context.md"
    if memo.is_file() and memo.stat().st_size <= 1000000:
        try:
            text = memo.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            _LOG.warning("collaboration_context_unreadable video_no=%s", video)
        else:
            documents.append({"raw": text, "manager_context": True})
    if documents:
        try:
            parsed = parse_editor_documents(documents, video_no=video)
        except EditorCommentParserError:
            _LOG.warning("collaboration_roster_parser_failed video_no=%s", video)
        else:
            kinds = {f"comment-{i + 1}": "manager_context" if doc.get("manager_context") else "viewer_comment"
                     for i, doc in enumerate(documents)}
            for candidate in parsed["roster_candidates"]:
                rows.extend(_roster_rows([candidate], source_kind=kinds[candidate["document_id"]], host_name=host_name))
    unique = {row["id"]: row for row in rows}
    return public_collaboration_candidates(_bounded_roster_rows(list(unique.values()), source_kind="mixed"))
