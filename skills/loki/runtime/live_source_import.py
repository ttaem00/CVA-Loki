"""Read-only candidates from one approved CHZZK folder. Never follow paths in a receipt."""
from __future__ import annotations

from datetime import timedelta
import hashlib
import json
from pathlib import Path
import re
import stat

from pipeline.asr_segments import parse_srt_segments
from pipeline.utils import stable_artifact_key

if __package__:
    from .multimodal_setup import digest, plain_path
else:
    from multimodal_setup import digest, plain_path


_INVALID = (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError)


def _regular(path, limit):
    info = plain_path(path).stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
        raise ValueError("unusable_source_file")


def _read(path):
    _regular(path, 50_000_000)
    return path.read_bytes()


def _clock(folder, video, metadata):
    channel, duration, native = metadata["channelId"], metadata["duration"], metadata["videoId"]
    if (not re.fullmatch(r"[a-f0-9]{32}", channel) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", native)
            or type(duration) not in (int, float) or not 0 < duration <= 86400):
        raise ValueError("invalid_vod_identity")
    try:
        proof = json.loads(_read(folder / f"{video}_live_vod_source.live-vod-source.json"))
    except FileNotFoundError:
        return None
    clock = proof["mapping"]


    identity = dict(video_no=video, video_id=native, duration_sec=round(float(duration), 3))
    expected = {hashlib.sha256(json.dumps(dict(identity, manifest=family), sort_keys=True,
                                          separators=(",", ":")).encode()).hexdigest()
                for family in ("dash", "live_rewind")}
    if (proof["policy"] != "missing-only-vod301-v1" or str(proof["video_no"]) != video
            or not re.fullmatch(channel + r"-[1-9][0-9]{0,15}", proof["archive"])
            or clock["archive"] != proof["archive"] or clock["status"] != "aligned"
            or str(clock["videoNo"]) != video or clock["sourceIdentity"] not in expected
            or not re.fullmatch(r"[0-9a-f]{64}", clock["sourceRevision"])
            or type(clock["originMs"]) is not int or type(clock["durationMs"]) is not int
            or clock["durationMs"] != round(duration * 1000)
            or type(clock["clockToleranceMs"]) is not int or not 0 <= clock["clockToleranceMs"] <= 100):
        raise ValueError("incompatible_vod_clock")
    return proof


def _subtitles(path, proof):
    raw = _read(path)
    if hashlib.sha256(raw).hexdigest() != proof["srt_sha256"]:
        return None
    cues = parse_srt_segments(raw.decode("utf-8-sig"))
    if not cues or len(cues) != proof["cue_count"]:
        return None
    expected = {(row["start_ms"], row["end_ms"]) for row in proof["origins"]}
    previous = 0
    for cue in cues:
        start, end = round(cue["start_sec"] * 1000), round(cue["end_sec"] * 1000)
        if (not cue["text"] or start < previous or end > proof["mapping"]["durationMs"]
                or (start, end) not in expected):
            return None
        previous = start
    return path, proof["srt_sha256"]


def _clip_snapshot(raw, video, metadata):
    if __package__:
        from .source_acquire import _broadcast_time
    else:
        from source_acquire import _broadcast_time

    data = json.loads(raw)
    channel, duration = metadata["channelId"], metadata["duration"]
    start = _broadcast_time(metadata["liveOpenDate"])
    end = start + timedelta(seconds=duration, hours=1)
    rows = data["clips"]
    if (data["schema_version"] != 4 or str(data["video_no"]) != video or data["channel_id"] != channel
            or data["window_status"] != "ok" or _broadcast_time(data["window_start_at"]) != start
            or _broadcast_time(data["window_end_at"]) != end or not isinstance(rows, list)
            or type(data["total"]) is not int or data["total"] != len(rows)
            or data["status"] != ("ok" if rows else "no_clips")
            or not rows and (data.get("with_offset", 0) or data.get("window_candidate_count", 0))
            or data.get("acquisition_status", data["status"]) != data["status"]):
        return None
    clips, seen = [], set()
    for row in rows:
        if row.get("offset_status") != "ok" or row.get("manual_override"):
            continue
        uid, offset, length = row["clip_uid"], row["offset_sec"], row["duration"]
        if (str(row.get("video_no")) != video or row.get("owner_channel_id") != channel
                or row.get("source_vod_duration_sec") != duration or row.get("creation_window_status") != "in_window"
                or not start <= _broadcast_time(row["created_date"]) <= end
                or type(offset) is not int or type(length) is not int or not 0 <= offset < offset + length <= duration
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uid) or uid in seen or not isinstance(row["title"], str)):
            continue
        seen.add(uid)
        clips.append(dict(clip_uid=uid, title=row["title"][:300], duration=length, created_date=row["created_date"],
                          read_count=max(0, row["read_count"]) if type(row.get("read_count")) is int else 0,
                          video_no=video, offset_sec=offset, offset_status="ok",
                          source_vod_duration_sec=duration, creation_window_status="in_window"))
    if rows and not clips:
        return None
    clips.sort(key=lambda row: (row["offset_sec"], row["clip_uid"]))
    return dict(schema_version=4, video_no=video, channel_id=channel, status=data["status"],
                acquisition_status="partial" if len(clips) != len(rows) else data["status"],
                fetched_at=_broadcast_time(data["fetched_at"]).isoformat(),
                window_start_at=start.isoformat(), window_end_at=end.isoformat(), window_status="ok",
                total=len(clips), with_offset=len(clips), excluded_unverified_count=len(rows) - len(clips), clips=clips)


def _clips(folder, video, metadata):
    cache = plain_path(folder / "summary-sources")
    snapshots = [folder / "user_clips.json"]
    if cache.is_dir():
        snapshots.extend(scope / "user_clips.json" for scope in cache.iterdir()
                         if re.fullmatch("[0-9a-f]{32}", scope.name))
    selected = None
    for path in snapshots:
        try:
            candidate = _clip_snapshot(_read(path), video, metadata)
        except _INVALID:
            continue
        if candidate is not None:
            if selected is not None and selected != candidate:
                return None
            selected = candidate
    return selected


def candidates(folder: Path, video: str, metadata: dict, *, media_limit=20_000_000_000,
               include_media=True, media_ok=None) -> dict:
    """Probe each candidate with media_ok(path, sha256) before selecting the verified copy."""
    try:
        if (not re.fullmatch(r"[0-9]{1,16}", video) or folder.name != video or ".." in folder.parts
                or not folder.is_absolute() or folder.drive.startswith("\\\\")):
            return {}
        folder = plain_path(folder)
        proof = _clock(folder, video, metadata)
    except _INVALID:
        return {}

    result = {}
    try:
        clips = _clips(folder, video, metadata)
        if clips:
            result["clips"] = clips
    except _INVALID:
        pass

    if proof is None:
        return result
    try:
        subtitle = _subtitles(folder / f"{video}_live_vod_source.srt", proof)
        if subtitle:
            result["srt"] = subtitle
    except _INVALID:
        pass
    for height in (1080, 720, 480, 360, 144) if include_media else ():
        media = folder / f"{stable_artifact_key(video, 'media')}_{height}p.mp4"
        try:
            _regular(media, min(media_limit, 20_000_000_000))
            with media.open("rb") as stream:
                if stream.read(12)[4:8] != b"ftyp":
                    continue
            sha256 = digest(media)
            if media_ok is not None and not media_ok(media, sha256):
                continue
            result["media"] = media, sha256
            break
        except _INVALID:
            continue
    return result
