"""Read VOD originals from a mapped work directory. Never import a job or its author."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import uuid

if __package__:
    from .multimodal_setup import plain_path
else:
    from multimodal_setup import plain_path

INVALID = (ValueError, OSError, TypeError, KeyError, AttributeError, OverflowError, RecursionError)


def _load(path, limit=64_000):
    path = plain_path(path)
    if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > limit:
        raise ValueError("source_size")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _roots(root, caller, prior):

    for key in ("LOKI_SOURCE_WORK_DIR", "CHZZ_RUNTIME_WORK_DIR", "LOKI_WORK_DIR"):
        if os.environ.get(key):
            yield key, Path(os.environ[key])
    for key in ("CHZZ_PIPELINE_RUNTIME_ROOT", "CHZZ_RUNTIME_DATA_ROOT",
                "CHZZ_REPORT_ADMIN_DATA_ROOT", "REPORT_ADMIN_DATA_ROOT"):
        if os.environ.get(key):
            yield key, Path(os.environ[key]) / "work"
    for location in (prior, caller):
        if not location or not Path(location).is_absolute():
            continue
        folder = Path(location)
        try:
            conf = _load(folder / "loki.json")
            work = Path(conf["work_dir"])
            if (conf["schema_version"] == "loki.workspace.v1" and work.parts and not work.anchor
                    and ".." not in work.parts and plain_path(folder) != root):
                yield "installation", folder / work
        except INVALID:
            pass
    for project in (Path(caller), root, root.parent):
        if (project.is_absolute() and (project / "pipeline/runtime_root.py").is_file()
                and (project / "scripts/Resolve-AgentTempRoot.ps1").is_file()):
            yield "project", project.with_name(project.name + ".runtime-data") / "work"


def locations(root, source, prior=None):
    seen = set()
    if source.parent.name == ".loki-input" and source.parent.parent.name == source.name:
        loose = plain_path(source.parent.parent)
        if not (loose / ".loki-source.lock").exists():
            seen.add(loose)
            yield "workspace", loose
    if (source / (source.name + "_live_vod_source.live-vod-source.json")).is_file():
        yield "current", source
    for name, work in _roots(root, os.environ.get("LOKI_SOURCE_CALLER_DIR") or Path.cwd(), prior):
        if not work.is_absolute() or ".." in work.parts or work.drive.startswith("\\\\"):
            continue
        try:
            folder = plain_path(work / source.name)
            if folder in seen:
                continue
            selected = plain_path(folder / ".loki-input" / source.name)
            if not (folder / ".loki-source-preparation.json").exists() and (selected / ".loki-source-preparation.json").is_file():
                folder = selected
            if (folder == source or folder in seen or not folder.is_dir()
                    or (folder / ".loki-source.lock").exists()):
                continue
        except INVALID:
            continue
        seen.add(folder)
        yield name, folder


def _verified(path, expected, limit):
    path = plain_path(path)
    if (not re.fullmatch("[a-f0-9]{64}", expected) or not path.is_file()
            or path.stat().st_nlink != 1 or not 0 < path.stat().st_size <= limit):
        return None
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() == expected:
            return path, expected


def _source(folder, video, metadata, limit, job):
    """Rebase only fixed raw filenames. A receipt cannot direct reads outside this VOD."""
    from pipeline.asr_segments import parse_srt_segments

    result = {}
    try:
        attempt = Path(job["attempt_directory"]).name
        if (not re.fullmatch("source-[a-f0-9]{12}", attempt)
                or job["clock"]["time_basis"] != "complete_vod_elapsed_seconds"
                or job["clock"]["source_start_sec"] != 0):
            return result
        base = folder / attempt
        name = Path(job["media"]["path"]).name
        if job.get("reused", {}).get("media") == "current":
            from pipeline.utils import stable_artifact_key
            key = stable_artifact_key(video, "media")
            media_path = folder / name if name in {f"{key}_{h}p.mp4" for h in (144, 360, 480, 720, 1080)} else None
        else:
            media_path = base / name if re.fullmatch(r"[A-Za-z0-9_.-]+\.mp4", name) else None
        if media_path:
            media = _verified(media_path, job["media"]["sha256"], limit)
            if media:
                result["media"] = media
        speech = job["speech"]
        if (speech["status"] == "ready" and speech["clock"] == "source_video_seconds"
                and speech["source_sha256"] == job["media"]["sha256"]
                and speech["srt_sha256"] == job["srt_sha256"]):
            srt = _verified(base / "source.srt", job["srt_sha256"], 50_000_000)
            if srt:
                cues = parse_srt_segments(srt[0].read_text(encoding="utf-8-sig"))
                duration = job["clock"]["duration_sec"]
                if (cues and abs(duration - metadata["duration"]) <= max(5, metadata["duration"] * .005)
                        and all(0 <= row["start_sec"] < row["end_sec"] <= math.ceil(duration) for row in cues)):
                    result["srt"] = srt
                    timing = base / "source.subtitle_timing.json"
                    if timing.exists():
                        bound = _load(timing, 50_000_000)
                        if (_matches(job, folder, timing) and bound.get("baseline_sha256") == srt[1]
                                and bound.get("schema_version") == "chzz.subtitle-timing-evidence.v1"
                                and bound.get("source_sha256") == speech["source_sha256"]):
                            result["timing"] = timing, hashlib.sha256(timing.read_bytes()).hexdigest()
    except INVALID:
        pass
    return result


def _matches(job, folder, path):
    if "support_hashes" not in job:
        return True
    expected = job["support_hashes"].get(path.relative_to(folder).as_posix())
    return bool(expected and _verified(path, expected, 50_000_000))


def _support(folder, video, metadata, key, job):
    duration = metadata["duration"]
    names = {"chat": (video + "_chat.log.json", video + "_chat.log.meta.json"),
             "clips": ("user_clips.json",), "timeline_comments": ("timeline_comments.json",)}
    if not all(_matches(job, folder, folder / name) for name in names[key]):
        return None
    if key == "chat":
        data = _load(folder / (video + "_chat.log.json"), 50_000_000)
        meta = _load(folder / (video + "_chat.log.meta.json"))
        if (meta["video_no"] == video and meta["status"] in ("complete", "partial")
                and meta["clock_basis"] == "vod_player_time" and type(data) is list
                and meta["message_count"] == len(data) and (data or meta["status"] == "complete")
                and all(type(r) is dict and not set(r) - {"ms", "msg", "uid"} and type(r["ms"]) is int
                        and 0 <= r["ms"] <= duration * 1000 and isinstance(r["msg"], str)
                        and len(r["msg"]) <= 2000 and ("uid" not in r or type(r["uid"]) is int
                        and 0 < r["uid"] <= len(data)) for r in data)):
            return data, {k: meta[k] for k in ("video_no", "status", "clock_basis", "message_count",
                                                "unbound_clock_count") if k in meta}
    elif key == "clips":
        from pipeline.chzzk_user_clips import _bundle_from_json
        from datetime import timedelta
        if __package__:
            from .source_acquire import _broadcast_time
        else:
            from source_acquire import _broadcast_time
        start = _broadcast_time(metadata["liveOpenDate"])
        end = start + timedelta(seconds=duration, hours=1)
        obj = _load(folder / "user_clips.json", 8_000_000)
        rows = obj["clips"]
        if set(obj) - {"schema_version", "video_no", "channel_id", "status", "acquisition_status", "fetched_at",
                       "filter_type", "order_type", "window_start_at", "window_end_at", "window_status",
                       "raw_clip_count", "window_candidate_count", "excluded_invalid_date_count",
                       "excluded_unverified_count", "total", "with_offset", "clips"}:
            return None
        if (obj["video_no"] == video and obj["channel_id"] == metadata["channelId"]
                and obj["window_status"] == "ok" and _broadcast_time(obj["window_start_at"]) == start
                and _broadcast_time(obj["window_end_at"]) == end and obj["with_offset"] == len(rows)
                and (rows or not obj.get("window_candidate_count", 0))
                and obj.get("acquisition_status", obj["status"]) in {"ok", "partial", "no_clips"}
                and (rows or obj.get("acquisition_status", "no_clips") == "no_clips")
                and obj["status"] == ("ok" if rows else "no_clips") and obj["total"] == len(rows)
                and _bundle_from_json(obj) is not None
                and all(r["video_no"] == video and r["offset_status"] == "ok"
                        and r["source_vod_duration_sec"] == duration and r["creation_window_status"] == "in_window"
                        and start <= _broadcast_time(r["created_date"]) <= end
                        and 0 <= r["offset_sec"] < r["offset_sec"] + r["duration"] <= duration
                        and not set(r) - {"clip_uid", "title", "duration", "read_count", "created_date",
                                         "video_no", "offset_sec", "offset_status", "source_vod_duration_sec",
                                         "creation_window_status"} for r in rows)):
            return obj
    else:
        from pipeline import timeline_comment_collector as timeline
        obj = _load(folder / "timeline_comments.json", 4_000_000)
        if (obj["video_no"] == video and obj["platform"] == "chzzk"
                and obj["source_url"] == "https://chzzk.naver.com/video/" + video
                and obj.get("acquisition_status", obj["status"]) in {"ok", "partial", "no_comments", "no_timeline_comments"}
                and (obj["comments"] or obj.get("acquisition_status", obj["status"]) in {"no_comments", "no_timeline_comments"})
                and obj["status"] in ({"ok"} if obj["comments"] else {"no_comments", "no_timeline_comments"})
                and obj["selected_count"] == len(obj["comments"]) and obj["fetched_at"]
                and all(0 <= a["sec"] < duration for a in obj["anchors"])
                and all(0 <= timeline.timecode_to_seconds(tc) < duration
                        for c in obj["comments"] for tc in c["timecodes"])):
            parsed = timeline._bundle_from_json(obj)
            if parsed and len(parsed.comments) == len(obj["comments"]):

                clean = timeline._bundle_to_json(parsed)
                _, clean["candidate_learning"] = timeline.select_timeline_comments_with_learning(
                    [], platform="chzzk", max_selected=3)
                clean["acquisition_status"] = obj.get("acquisition_status", obj["status"])
                return clean


def _prefer_chat(existing, candidate):

    rows, meta = existing
    other, info = candidate
    if meta["status"] != info["status"]:
        return bool(other) and info["status"] == "complete"
    return (len(rows) == len(other) and not any("uid" in row for row in rows)
            and any("uid" in row for row in other)
            and all(a["ms"] == b["ms"] and a["msg"] == b["msg"] for a, b in zip(rows, other)))


def find(folders, video, metadata, limit, *, media_ok=None):
    if __package__:
        from .live_source_import import candidates
    else:
        from live_source_import import candidates
    result, origins = {}, {}
    for label, folder in folders:
        try:
            receipt = folder / ".loki-source-preparation.json"
            job = _load(receipt) if label != "current" and receipt.exists() else {}
            if job and (job["schema_version"] != "loki.public-source.v1" or job["video_no"] != video or job["vod"] != "https://chzzk.naver.com/video/" + video
                        or job.get("video_id_sha256") != hashlib.sha256(metadata["videoId"].encode()).hexdigest()
                        or any(job["metadata"].get(k) != metadata[k] for k in ("channelId", "duration", "liveOpenDate"))):
                continue
        except INVALID:
            continue
        found = _source(folder, video, metadata, limit, job) if job else {}
        if "media" in found and "media" not in result and media_ok and not media_ok(*found["media"]):
            found.pop("media")
        current = result.keys() | found.keys()
        if not {"media", "srt", "clips"} <= current and not job:
            try:
                for name, value in candidates(folder, video, metadata, media_limit=limit,
                                              include_media="media" not in current, media_ok=media_ok).items():
                    found.setdefault(name, value)
            except INVALID:
                pass
        for key in ("chat", "clips", "timeline_comments"):
            if key == "clips" and not job:

                continue
            if key not in found and (key not in result or key == "chat"):
                try:
                    entry = _support(folder, video, metadata, key, job)
                    if entry is not None:
                        found[key] = entry
                except INVALID:
                    pass
        for key, value in found.items():
            if key == "timing" and result.get("srt") != found.get("srt"):
                continue
            if key not in result or (key == "chat" and _prefer_chat(result[key], value)):
                result[key], origins[key] = value, label
    return result, origins


def copy_verified(pair, target):
    """Exclusive copy so a later editor can never change the original."""
    path, expected = pair
    target = plain_path(target)
    if target.exists():
        if _verified(target, expected, path.stat().st_size):
            return
        raise ValueError("loki_source_import_collision")
    temporary = target.with_name("." + uuid.uuid4().hex + ".part")
    try:
        hasher = hashlib.sha256()
        with plain_path(path).open("rb") as src, temporary.open("xb") as out:
            while block := src.read(1024 * 1024):
                out.write(block)
                hasher.update(block)
        if hasher.hexdigest() != expected:
            raise ValueError("loki_source_import_changed")

        os.link(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
