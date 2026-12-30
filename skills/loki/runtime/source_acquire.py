"""Prepare one anonymous public replay for the selected caller; never author a report."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

SCHEMA = "loki.public-source.v1"
HEIGHTS = (144, 360, 480, 720, 1080)


def video_number(url):
    if re.fullmatch(r"[0-9]{1,16}", str(url)):
        return str(url)
    match = re.fullmatch(r"https://chzzk\.naver\.com/video/([0-9]{1,16})/?", str(url))
    if not match:
        raise ValueError("loki_single_public_vod_url_required")
    return match[1]


def digest(path):
    hasher = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def owned(root, value):
    value = str(value)
    if os.name == "nt" and value.startswith("\\\\?\\") and re.match(r"^[A-Za-z]:[\\/]", value[4:]):
        value = value[4:]
    path = Path(value)
    path = path if path.is_absolute() else root / path
    result = path.resolve()
    if not result.is_relative_to(root) or result == root:
        raise ValueError("loki_source_path_outside_workspace")
    current = root
    for part in path.absolute().relative_to(root).parts:
        current /= part
        if current.is_symlink() or current.exists() and getattr(current.stat(), "st_file_attributes", 0) & 0x400:
            raise ValueError("loki_source_link_forbidden")
    return result


def save(path, value, *, compact=False):
    """Atomically update only this acquisition's own checkpoint/receipt."""
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with temporary.open("x", encoding="utf-8", newline="\n") as stream:
        if compact:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(value, stream, ensure_ascii=False, indent=2)
    os.replace(temporary, path)


def verify_media(ffprobe, media, expected_duration):
    result = subprocess.run([str(ffprobe), "-v", "error", "-show_entries",
        "format=format_name,duration,start_time:stream=codec_type,duration,start_time,width,height", "-of", "json", str(media)],
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    if result.returncode:
        raise ValueError("loki_source_media_probe_failed")
    probe = json.loads(result.stdout)
    streams = probe.get("streams", [])
    kinds = {row.get("codec_type") for row in streams}
    if not {"audio", "video"} <= kinds:
        raise ValueError("loki_source_audio_video_required")
    duration = float(probe.get("format", {}).get("duration", 0))
    tolerance = max(5, expected_duration * .005)
    if not math.isfinite(duration) or abs(duration - expected_duration) > tolerance:
        raise ValueError("loki_source_media_duration_mismatch")
    for stream in streams:
        value = stream.get("duration")
        if stream.get("codec_type") in {"audio", "video"} and value not in (None, "N/A"):
            if not math.isfinite(float(value)) or abs(float(value) - expected_duration) > tolerance:
                raise ValueError("loki_source_stream_duration_mismatch")
    return dict(duration_sec=duration, format_name=probe["format"].get("format_name"),
                format_start_time=probe.get("format", {}).get("start_time"),
                streams=streams, time_basis="complete_vod_elapsed_seconds", source_start_sec=0)


@contextmanager
def download_processes(root, tools):
    """The existing downloader may probe local files; remote FFmpeg fallback is refused."""
    original = subprocess.run
    admitted = ContextVar("loki_source_probe", default=None)
    active = [True]
    allowed = {Path(row["path"]).resolve() for row in tools.values()}

    def validate(argv):
        if not isinstance(argv, (list, tuple)) or not argv or Path(str(argv[0])).resolve() not in allowed:
            raise PermissionError("loki_source_unadmitted_process")
        for argument in argv[1:]:
            text = str(argument)
            if "://" in text or re.match(r"^(?:https?|tcp|tls|crypto|concat|subfile|file):", text):
                raise PermissionError("loki_source_remote_ffmpeg_unavailable")

        for argument in argv[1:]:
            text = str(argument)
            if Path(text).is_absolute():
                owned(root, text)

    def audit(event, args):
        if not active[0]:
            return
        if event == "os.system":
            raise PermissionError("loki_source_shell_forbidden")
        if event == "subprocess.Popen":
            executable, argv = args[0], args[1]
            if args[3] is not None:
                raise PermissionError("loki_source_process_override")
            if isinstance(argv, str):
                bound = admitted.get()
                if os.name != "nt" or bound is None or argv != subprocess.list2cmdline(bound):
                    raise PermissionError("loki_source_process_argv")
                argv = bound
            validate(argv)
            if executable is not None and Path(str(executable)).resolve() != Path(str(argv[0])).resolve():
                raise PermissionError("loki_source_process_override")

    def run(argv, *args, **kwargs):
        if kwargs.get("shell") or kwargs.get("env") is not None or kwargs.get("executable"):
            raise PermissionError("loki_source_process_override")
        validate(argv)
        argv = [argv[0], "-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,matroska,webm,mpegts", *argv[1:]]
        token = admitted.set(tuple(argv))
        try:
            return original(argv, *args, **kwargs)
        finally:
            admitted.reset(token)

    sys.addaudithook(audit)
    subprocess.run = run
    try:
        yield
    finally:
        active[0] = False
        subprocess.run = original


EXECUTION_MODES = ("lite", "normal", "full")
CHAT_MODE_LIMITS = {
    "lite": dict(max_pages=500, max_seconds=90, max_rows=100_000),
    "normal": dict(max_pages=20000, max_seconds=1800, max_rows=1_000_000),
    "full": dict(max_pages=20000, max_seconds=1800, max_rows=1_000_000),
}


def collect_chat(network, video, duration, target, *, max_pages=20000, max_seconds=1800, max_rows=1_000_000):
    """Optional anonymous chat never determines whether speech preparation succeeds."""
    meta_path = target.with_name(target.stem + ".meta.json")
    if any(path.exists() or path.is_symlink() for path in (target, meta_path)):
        return dict(status="preserved_existing", path=str(target), meta_path=str(meta_path))
    ckpt_path = target.with_name(target.stem + ".checkpoint.json")
    rows, cursor, seen, skipped = [], 0, set(), 0
    if ckpt_path.is_file():
        try:
            saved = json.loads(ckpt_path.read_text(encoding="utf-8"))
            if saved.get("video_no") == video and isinstance(saved.get("rows"), list):
                for r in saved["rows"]:
                    row = dict(ms=r["ms"], msg=r["msg"])
                    uid = r.get("uid")
                    if type(uid) is int and 0 < uid <= len(saved["rows"]):
                        row["uid"] = uid
                    rows.append(row)
                cursor = int(saved.get("cursor", 0))
                skipped = int(saved.get("skipped", 0))
        except (OSError, ValueError, TypeError, KeyError):
            rows, cursor, skipped = [], 0, 0


    viewers, prior_windows = {}, {}
    prior_max = 0
    if rows:
        from pipeline.chat_analyzer import WINDOW_SEC

        width = WINDOW_SEC * 1000
        for row in rows:
            if "uid" in row:
                prior_max = max(prior_max, row["uid"])
                prior_windows.setdefault(row["ms"] // width, []).append(row)
    started = time.monotonic()
    status = "unavailable"
    try:
        for page_idx in range(max_pages):
            if cursor in seen or time.monotonic() - started > max_seconds:
                break
            seen.add(cursor)
            data = json.loads(network.public_document("https://api.chzzk.naver.com/service/v1/videos/" + video
                                                     + "/chats?playerMessageTime=" + str(cursor)))
            content = data.get("content") if isinstance(data, dict) else None
            if (not isinstance(content, dict) or data.get("code") != 200
                    or str(content.get("videoNo", video)) != video):
                break
            page = content.get("videoChats")
            if not isinstance(page, list):
                break
            for item in page:
                if not isinstance(item, dict):
                    skipped += 1
                    continue
                ms = item.get("playerMessageTime")
                if type(ms) in (int, float) and math.isfinite(ms) and 0 <= ms <= duration * 1000:
                    row = dict(ms=int(ms), msg=str(item.get("content") or "")[:2000])


                    if prior_windows:
                        for prior in prior_windows.pop(row["ms"] // width, ()):
                            prior.pop("uid")
                    key = item.get("userIdHash")
                    if isinstance(key, str) and re.fullmatch(r"[0-9a-fA-F]{32}", key):
                        row["uid"] = viewers.setdefault(key.lower(), prior_max + len(viewers) + 1)
                    rows.append(row)
                else:
                    skipped += 1
            next_cursor = content.get("nextPlayerMessageTime")
            if not page or next_cursor is None:
                status = "partial" if skipped else "complete"
                break
            if type(next_cursor) is not int or next_cursor < 0 or len(rows) >= max_rows:
                break
            cursor = next_cursor
            if (page_idx + 1) % 250 == 0:
                save(ckpt_path, dict(video_no=video, cursor=cursor, skipped=skipped, rows=rows))
    except (ValueError, OSError, RuntimeError, PermissionError):
        if rows:
            try:
                save(ckpt_path, dict(video_no=video, cursor=cursor, skipped=skipped, rows=rows))
            except OSError:
                pass
    if status != "complete":
        status = "partial" if rows else "unavailable"
    save(target, rows, compact=True)
    save(meta_path, dict(status=status, video_no=video, message_count=len(rows), clock_basis="vod_player_time",
                         unbound_clock_count=skipped))
    if ckpt_path.is_file():
        try:
            ckpt_path.unlink()
        except OSError:
            pass
    return dict(status=status, path=str(target), meta_path=str(meta_path),
                message_count=len(rows), unbound_clock_count=skipped)


def _broadcast_time(value):
    """CHZZK's public listing omits the UTC+09:00 suffix on local timestamps."""
    stamp = datetime.fromisoformat(str(value))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone(timedelta(hours=9)))


def _clip_offset(network, row, video, duration):


    uid, media = row["clipUID"], row.get("videoId")
    if not isinstance(media, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", media):
        return None
    url = ("https://api-videohub.naver.com/shortformhub/feeds/v3/card"
           f"?serviceType=CHZZK&seedMediaId={media}&mediaType=VOD")
    card = json.loads(network.public_document(url))["card"]
    content = card["content"]
    if (content.get("serviceType"), content.get("contentId"), content.get("mediaId")) != ("CHZZK", uid, media):
        return None
    anchors = set()
    for banner in card.get("shortFormBanners") or []:
        if not isinstance(banner, dict) or not isinstance(banner.get("link"), str):
            continue
        link = urlsplit(banner["link"])
        if (link.scheme, link.netloc, link.path) != ("https", "chzzk.naver.com", "/video/" + video):
            continue
        times = parse_qs(link.query, keep_blank_values=True, max_num_fields=32).get("currentTime", [])
        if len(times) != 1 or not re.fullmatch(r"[0-9]{1,8}", times[0]) or int(times[0]) >= duration:
            return None
        anchors.add(int(times[0]))
    return anchors.pop() if len(anchors) == 1 else None


def _clip_candidates(network, channel, start, end):
    url = f"https://api.chzzk.naver.com/service/v1/channels/{channel}/clips"
    cursor, seen, candidates = {}, set(), {}
    scanned = invalid = 0
    for _ in range(120):
        query = urlencode(dict(filterType="ALL", orderType="RECENT", size=30, **cursor))
        data = json.loads(network.public_document(url + "?" + query))
        content = data["content"]
        rows = content.get("data", content.get("clipList"))
        if data["code"] != 200 or not isinstance(rows, list) or len(rows) > 30:
            raise ValueError("loki_clip_page")
        older = False
        for row in rows:
            scanned += 1
            try:
                created = _broadcast_time(row.get("createdDate"))
            except (AttributeError, TypeError, ValueError, OverflowError):
                invalid += 1
                continue
            older |= created < start
            if not start <= created <= end:
                continue
            uid = row.get("clipUID")
            if (isinstance(uid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uid)
                    and row.get("ownerChannelId") == channel and not row.get("adult")
                    and not row.get("privateUserBlock") and row.get("blindType") in (None, "", "NONE")
                    and type(row.get("duration")) is int and row["duration"] > 0):
                candidates.setdefault(uid, row)
            else:
                invalid += 1
        following = (content.get("page") or {}).get("next")
        if older or not following:
            return list(candidates.values()), scanned, invalid, bool(invalid or (not older and len(rows) == 30))
        token = following.get("clipUID")
        if not rows or not isinstance(token, str) or not token or token in seen:
            break
        seen.add(token)
        cursor = {k: following[k] for k in ("clipUID", "readCount", "createdDate") if following.get(k) is not None}
    return list(candidates.values()), scanned, invalid, True


_SOURCE_ERRORS = (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError)


def collect_clips(network, video, channel_id, target, *, start_at=None, duration=None):
    """Keep only bounded, same-broadcast clip metadata, never media or another VOD's rows."""
    if target.exists() or target.is_symlink():
        return dict(status="preserved_existing", path=str(target))
    try:
        if (not re.fullmatch(r"[a-f0-9]{32}", channel_id or "") or type(duration) not in (int, float)
                or not 0 < duration <= 86400):
            raise ValueError("loki_clip_window")
        start = _broadcast_time(start_at)
        end = start + timedelta(seconds=duration, hours=1)
        rows, scanned, invalid, partial = _clip_candidates(network, channel_id, start, end)
    except _SOURCE_ERRORS:
        return dict(status="unavailable", clip_count=0)
    clips = []

    if len(rows) > 120:
        partial = True
        pool = [rows[i * (len(rows) - 1) // 119] for i in range(120)]
    else:
        pool = rows
    def resolve(row):
        try:
            return _clip_offset(network, row, video, duration), False
        except _SOURCE_ERRORS:
            return None, True

    failed = 0


    with ThreadPoolExecutor(max_workers=3) as executor:
        for base in range(0, len(pool), 3):
            batch = pool[base:base + 3]
            for row, (offset, error) in zip(batch, executor.map(resolve, batch)):
                failed += error
                if offset is None or offset + row["duration"] > duration:
                    continue
                clips.append(dict(clip_uid=row["clipUID"], title=str(row.get("clipTitle") or "")[:300],
                    duration=row["duration"], read_count=max(0, row["readCount"]) if type(row.get("readCount")) is int else 0,
                    created_date=row["createdDate"], video_no=video, offset_sec=offset, offset_status="ok",
                    source_vod_duration_sec=int(duration), creation_window_status="in_window"))
            if failed >= 3:
                break
    clips.sort(key=lambda clip: (clip["offset_sec"], clip["clip_uid"]))
    status = ("partial" if partial or failed or len(rows) != len(clips) else "ok" if clips else "no_clips")
    if failed and not clips:
        return dict(status="unavailable", clip_count=0)
    save(target, dict(schema_version=4, video_no=video, channel_id=channel_id,
        status="ok" if clips else status, acquisition_status=status,
        fetched_at=datetime.now(timezone.utc).isoformat(), filter_type="ALL", order_type="RECENT",
        window_start_at=start.isoformat(), window_end_at=end.isoformat(), window_status="ok",
        raw_clip_count=scanned, window_candidate_count=len(rows), excluded_invalid_date_count=invalid,
        excluded_unverified_count=len(rows)-len(clips), total=len(clips), with_offset=len(clips), clips=clips))
    return dict(status="ready" if status == "ok" else status, path=str(target), clip_count=len(clips))


def collect_timeline_comments(network, video, target, *, duration=86400):
    """Collect public posts, then use the same selection and private cache as the server."""
    from pipeline import timeline_comment_collector as timeline
    if target.exists() or target.is_symlink():
        return dict(status="preserved_existing", path=str(target))
    url = ("https://apis.naver.com/nng_main/nng_comment_api/v1/type/STREAMING_VIDEO"
           f"/id/{video}/comments")
    rows, seen, offset, partial = [], set(), 0, False
    try:
        for index in range(4):
            query = f"?limit=30&offset={offset}&orderType=POPULAR&pagingType=PAGE"
            content = json.loads(network.public_document(url + query))["content"]
            page = content["comments"]["data"]
            top = (content.get("bestComments") or []) if index == 0 else []
            if not isinstance(page, list) or not isinstance(top, list):
                raise ValueError("loki_comment_page")
            for entry in top + page:
                post = entry["comment"]
                replies = entry.get("replyComments") or []
                if not isinstance(replies, list):
                    raise ValueError("loki_comment_replies")
                partial |= int(post.get("replyCount") or 0) > len(replies)
                for item in [entry, *replies]:
                    comment = item["comment"]
                    body = comment["content"]
                    if not isinstance(body, str):
                        raise ValueError("loki_comment_body")
                    key = " ".join(body.split()).casefold()
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    times = timeline.extract_timecodes(body)
                    if any(not 0 <= timeline.timecode_to_seconds(t) < duration for t in times):
                        continue
                    if len(body) > 4000 or len(seen) > 160:
                        partial = True
                        continue
                    rows.append(dict(text=body, like_count=(item.get("buffNerf") or {}).get("buffCount"),
                                     reply_count=comment.get("replyCount"), source_order=len(rows)+1))
            offset += len(page)
            if len(page) < 30 or offset >= int(content["comments"].get("commentCount", offset + 1)):
                break
        else:
            partial = True
    except _SOURCE_ERRORS:
        if not rows:
            return dict(status="unavailable", comment_count=0)
        partial = True
    comments, learning = timeline.select_timeline_comments_with_learning(rows, platform="chzzk", max_selected=3)
    status = "partial" if partial else "ok" if comments else "no_timeline_comments"
    bundle = timeline.TimelineCommentBundle(
        video_no=video, source_url=f"https://chzzk.naver.com/video/{video}", status="ok" if comments else status,
        fetched_at=datetime.now(timezone.utc).isoformat(), total_comments_seen=len(seen),
        timeline_comment_count=sum(bool(timeline.extract_timecodes(r["text"])) for r in rows),
        comments=comments, selected_count=len(comments), candidate_learning=learning)
    bundle.anchors = timeline.build_private_timeline_anchors_for_bundle(bundle)

    save(target, dict(timeline._bundle_to_json(bundle), acquisition_status=status))
    return dict(status="ready" if status == "ok" else status, path=str(target), comment_count=len(comments))


def _move_stt_intermediates(root, source, attempt, media, *, variant=""):
    """Keep the transcriber's derived part files outside admitted source inputs."""

    pattern = re.compile(re.escape(media.stem) + r"_part[0-9]{3}(?:" + re.escape(media.suffix) + r"|\.wav)")

    cache = owned(root, root / ".cache" / "source-preparation" / f"vod-{source.name}" / (attempt.name + variant))
    for path in media.parent.iterdir():
        if not pattern.fullmatch(path.name):
            continue
        part = owned(root, path)
        if not part.is_file():
            continue
        target = owned(root, cache / path.name)
        if target.exists():
            raise FileExistsError("loki_source_intermediate_cache_collision")
        cache.mkdir(parents=True, exist_ok=True)
        part.rename(target)


def source_folder(root, work, video, *, max_input_bytes=None):
    """Preserve loose inputs. Only a verified projection may reach a new URL job."""
    folder = owned(root, work / video)
    if not video.isdecimal() or (folder / ".loki-source-preparation.json").exists():
        return folder
    child = owned(root, folder / ".loki-input" / video)
    if (child / ".loki-source-preparation.json").is_file():
        return child
    names = (video + "_chat.log.json", video + "_chat.log.meta.json", video + "_chat.log.checkpoint.json",
             "user_clips.json", "timeline_comments.json", video + "_context.md", "content_pack.json")
    local_video = list(folder.glob("*.mp4"))
    has_mapping = (folder / (video + "_live_vod_source.live-vod-source.json")).is_file()


    if ((local_video and (not has_mapping or len(local_video) > 1 or max_input_bytes is None
                          or local_video[0].is_symlink() or local_video[0].stat().st_size > max_input_bytes))
            or any((folder / name).exists() or (folder / name).is_symlink() for name in names)):
        if child.exists() and any(child.iterdir()):
            raise ValueError("loki_unowned_input_preserved")
        return child
    return folder


def prepare_spec_digest(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    data.pop("author", None)
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def support_hashes(source, attempt):
    paths = (source / (source.name + "_chat.log.json"), source / (source.name + "_chat.log.meta.json"),
             source / "user_clips.json", source / "timeline_comments.json", attempt / "source.subtitle_timing.json",
             source / (source.name + "_context.md"), source / "content_pack.json")
    return {p.relative_to(source).as_posix(): digest(owned(source, p)) for p in paths if p.is_file()}


def _reuse_assets(state, source, attempt, found, labels, media, *, speech):
    """Materialize only bound originals, before the normal missing-item branches."""
    from source_reuse import copy_verified
    used = state.setdefault("reused", {})
    if "media" in found and found["media"][1] == state["media"]["sha256"]:
        used.setdefault("media", labels["media"])
    if speech and "srt" in found and "speech" not in state:
        target = attempt / "source.srt"
        copy_verified(found["srt"], target)
        state["srt_sha256"] = found["srt"][1]
        state["speech"] = dict(status="ready", srt_path=str(target), clock="source_video_seconds",
                               srt_sha256=state["srt_sha256"], source_sha256=state["media"]["sha256"],
                               author_model_calls=0, reused=True)
        used["srt"] = labels["srt"]
        if ("timing" in found and used.get("media") == used["srt"]
                and json.loads(found["timing"][0].read_bytes())["source_sha256"] == state["media"]["sha256"]):
            copy_verified(found["timing"], target.with_suffix(".subtitle_timing.json"))
    for key, name in (("chat", source.name + "_chat.log.json"),
                      ("clips", "user_clips.json"), ("timeline_comments", "timeline_comments.json")):
        target = owned(source, source / name)
        if key not in found or key in state or target.exists():
            continue
        value = found[key]
        if key == "chat":
            rows, meta = value
            sidecar = owned(source, target.with_suffix(".meta.json"))
            if sidecar.exists():
                continue
            save(sidecar, meta)
            save(target, rows, compact=True)
            state[key] = dict(meta, path=str(target), meta_path=str(sidecar))
        else:
            save(target, value)
            status = value.get("acquisition_status", value["status"])
            counts = dict(clip_count=len(value["clips"])) if key == "clips" else dict(comment_count=len(value["comments"]))
            state[key] = dict(status="ready" if status == "ok" else status, path=str(target), **counts)
        used[key] = labels[key]


def run(workspace, vod, *, height=480, max_download_seconds=21600, mode=None, glossary_path=None,
        nemotron_turns_enabled=False, frame_sec=None):
    from pipeline.source_platforms import resolve_source
    reference = resolve_source(vod)
    video, vod = reference.work_id, reference.url
    if frame_sec is not None and (reference.platform != "chzzk" or type(frame_sec) not in (float, int)
            or not 0 <= frame_sec < 86400 or mode is not None or glossary_path or nemotron_turns_enabled):
        raise ValueError("loki_frame_single_chzzk_position_required")
    if mode is not None and mode not in EXECUTION_MODES:
        raise ValueError("loki_source_mode_invalid")
    if height not in HEIGHTS or type(max_download_seconds) is not int or not 60 <= max_download_seconds <= 21600:
        raise ValueError("loki_source_limits_invalid")
    root = Path(workspace).resolve(strict=True)
    from loki import configuration, validate_author_mode
    config = owned(root, root / "loki.json")
    root, work, policy = configuration(config)
    limit = min(policy["max_media_bytes"], 20_000_000_000)
    source = source_folder(root, work, video, max_input_bytes=policy["max_input_bytes"])
    source.mkdir(parents=True, exist_ok=True)
    checkpoint = owned(root, source / ".loki-source-preparation.json")
    lock = source / ".loki-source.lock"
    with lock.open("x", encoding="ascii") as stream:
        stream.write(str(os.getpid()))
    phase, state = "preflight", None
    old_env = {name: os.environ.get(name) for name in ("LOKI_WORKSPACE", "LOKI_SOURCE_PREPARATION", "PATH")}
    try:
        tools_path = owned(root, root / ".loki-tools.json")
        if tools_path.stat().st_size > 64_000:
            raise ValueError("loki_source_tools_receipt_invalid")
        tools = json.loads(tools_path.read_text(encoding="utf-8"))["tools"]
        binaries = {name: tools[name] for name in ("ffmpeg", "ffprobe")}
        online_tools = dict(binaries)
        if reference.platform == "youtube" and "node" in tools:
            online_tools["node"] = tools["node"]
        for name, row in online_tools.items():
            path = Path(row["path"]).resolve(strict=True)
            if (path.name.lower() not in {name, name + ".exe"} or not re.fullmatch(r"[a-f0-9]{64}", row["sha256"])
                    or digest(path) != row["sha256"]):
                raise ValueError("loki_source_tool_changed")
        os.environ["LOKI_WORKSPACE"] = str(root)
        os.environ["PATH"] = os.pathsep.join([*(str(Path(row["path"]).parent) for row in online_tools.values()), os.environ.get("PATH", "")])
        if frame_sec is not None:
            try:
                return _request_native_frame(root, video, checkpoint, frame_sec, binaries, limit)
            except (ValueError, PermissionError) as exc:
                if re.fullmatch(r"loki_[a-z0-9_]+", str(exc)):
                    raise
                raise ValueError("loki_frame_unavailable") from None
            except Exception:
                raise ValueError("loki_frame_unavailable") from None
        if checkpoint.exists():
            candidate = json.loads(checkpoint.read_text(encoding="utf-8"))
            if candidate.get("schema_version") != SCHEMA or candidate.get("vod") != vod.rstrip("/") or candidate.get("height") != height:
                raise ValueError("loki_source_resume_identity_changed")
            attempt = owned(root, candidate["attempt_directory"])
            if attempt.parent != source or not re.fullmatch(r"source-[a-f0-9]{12}", attempt.name):
                raise ValueError("loki_source_resume_attempt_changed")
            state = candidate
        else:
            attempt = owned(root, source / ("source-" + uuid.uuid4().hex[:12]))
            attempt.mkdir()
            state = dict(schema_version=SCHEMA, vod=vod.rstrip("/"), video_no=video, height=height,
                         attempt_directory=str(attempt), status="preparing",
                         source_calls=dict(download=0, stt=0, chat=0, clips=0, timeline_comments=0))
            save(checkpoint, state)

        def count_call(name, owner=state):

            if "source_calls" in owner:
                owner["source_calls"][name] += 1
                save(checkpoint, state)

        from content import network
        if not hasattr(network, "public_requests"):
            raise ValueError("loki_source_installed_public_adapter_required")
        from pipeline import downloader
        found, labels = {}, {}
        if "media" not in state:
            phase = "public_download"
            os.environ["LOKI_SOURCE_PREPARATION"] = str(root)
            if reference.platform == "chzzk":
                with network.public_requests(limit, max_download_seconds) as check, download_processes(root, binaries):
                    video_id, _, _, _, _, metadata = network.NetworkManager.get_video_info(video, {}, public_only=True)
                    if video_id:
                        state["video_id_sha256"] = hashlib.sha256(video_id.encode()).hexdigest()
                    duration = metadata["duration"]
                    if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 86400:
                        raise ValueError("loki_source_duration_unavailable_or_exceeds_limit")
                    def progress(*_args):
                        check()
                        if sum(p.stat().st_size for p in attempt.iterdir() if p.is_file()) > limit:
                            raise ValueError("loki_source_media_exceeds_limit")
                    media = None
                    if video_id:
                        from source_reuse import locations, find, copy_verified

                        def media_ok(path, fingerprint):

                            local = path.parent == source
                            imported = owned(root, path if local else attempt / "original.mp4")
                            if not local:
                                copy_verified((path, fingerprint), imported)
                            try:
                                probe = verify_media(binaries["ffprobe"]["path"], imported, duration)
                                if ((height < 720 or any(s.get("height", 0) >= height for s in probe["streams"]))
                                        and downloader._is_valid_media_file(str(imported),
                                            expected_duration_sec=int(duration), duration_tolerance=.995)):
                                    return True
                            except (ValueError, OSError, subprocess.SubprocessError):
                                pass
                            if not local:
                                cache = owned(root, root / ".cache" / "source-preparation" / attempt.name)
                                cache.mkdir(parents=True, exist_ok=True)
                                imported.rename(cache / ("rejected-" + uuid.uuid4().hex + ".mp4"))
                            return False

                        folders = locations(root, source, old_env["LOKI_WORKSPACE"])
                        found, labels = find(folders, video, dict(metadata, videoId=video_id), limit, media_ok=media_ok)
                        if "media" in found:
                            media = owned(root, found["media"][0] if labels["media"] == "current" else attempt / "original.mp4")
                    if media is None:
                        count_call("download")
                        media = owned(root, downloader.download_vod_media(video, {}, str(attempt), progress_func=progress,
                            expected_duration_sec=int(duration), target_height=height))
            else:
                from source_adapters import acquire_video
                count_call("download")
                acquired = acquire_video(reference, attempt, height=height, max_bytes=limit,
                    max_download_seconds=max_download_seconds, tools=binaries)
                metadata = acquired["metadata"]
                media = owned(root, acquired["media_path"])
                duration = metadata["duration"]
                if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 86400:
                    raise ValueError("loki_source_duration_unavailable_or_exceeds_limit")
            with download_processes(root, binaries):
                if (not media.is_relative_to(attempt) and labels.get("media") != "current") or media.stat().st_size > limit:
                    raise ValueError("loki_source_media_outside_attempt_or_limit")
                clock = verify_media(binaries["ffprobe"]["path"], media, duration)
                if reference.platform == "chzzk" and clock.get("format_name") == "mpegts":
                    if not media.is_relative_to(attempt):
                        raise ValueError("loki_source_existing_transport_stream_preserved")
                    clock = _remux_transport_stream(binaries, media, duration, limit)
                if not downloader._is_valid_media_file(str(media), expected_duration_sec=int(duration), duration_tolerance=.995):
                    raise ValueError("loki_source_media_audio_tail_invalid")
                state.update(media=dict(path=str(media), sha256=digest(media), bytes=media.stat().st_size),
                             metadata=metadata, clock=clock)
                if found:
                    _reuse_assets(state, source, attempt, found, labels, media,
                                  speech=not nemotron_turns_enabled and glossary_path is None)
                save(checkpoint, state)
        media = owned(root, state["media"]["path"])
        local_asset = state.get("reused", {}).get("media") == "current" and media.parent == source
        if (not local_asset and not media.is_relative_to(attempt)) or digest(media) != state["media"]["sha256"]:
            raise ValueError("loki_source_cached_media_changed")
        if (reference.platform == "chzzk" and state.get("status") != "ready"
                and state.get("video_id_sha256") and not {"speech", "chat", "clips", "timeline_comments"} <= state.keys()
                and phase == "preflight"):
            from source_reuse import locations, find
            folders = list(locations(root, source, old_env["LOKI_WORKSPACE"]))
            if folders:
                os.environ["LOKI_SOURCE_PREPARATION"] = str(root)
                with network.public_requests(4_000_000, 30):
                    video_id, _, _, _, _, metadata = network.NetworkManager.get_video_info(video, {}, public_only=True)
                if (not video_id or hashlib.sha256(video_id.encode()).hexdigest() != state["video_id_sha256"]
                        or any(metadata[k] != state["metadata"][k] for k in ("duration", "channelId", "liveOpenDate"))):
                    raise ValueError("loki_source_resume_identity_changed")
                found, labels = find(folders, video, dict(metadata, videoId=video_id), limit)
                _reuse_assets(state, source, attempt, found, labels, media,
                              speech=not nemotron_turns_enabled and glossary_path is None)
                save(checkpoint, state)
        if "chat" not in state:
            phase = "public_chat"
            os.environ["LOKI_SOURCE_PREPARATION"] = str(root)
            target = source / (video + "_chat.log.json")
            chat_limits = CHAT_MODE_LIMITS.get(mode) if mode is not None else None
            chat_timeout = chat_limits["max_seconds"] if chat_limits else CHAT_MODE_LIMITS["normal"]["max_seconds"]
            try:
                if reference.platform == "chzzk":
                    with network.public_requests(limit, chat_timeout):
                        count_call("chat")
                        if chat_limits:
                            state["chat"] = collect_chat(
                                network, video, state["metadata"]["duration"], target, **chat_limits)
                        else:
                            state["chat"] = collect_chat(network, video, state["metadata"]["duration"], target)
                else:
                    from source_adapters import collect_chat as collect_external_chat
                    count_call("chat")
                    state["chat"] = collect_external_chat(reference, state["metadata"]["duration"], target,
                        attempt_dir=attempt)
            except (OSError, ValueError, RuntimeError) as error:
                state["chat"] = dict(status="unavailable", path=str(target),
                    meta_path=str(target.with_suffix(".meta.json")),
                    error_code="optional_chat_" + type(error).__name__)
            save(checkpoint, state)
        if reference.platform == "chzzk":
            os.environ["LOKI_SOURCE_PREPARATION"] = str(root)
            if "clips" not in state:
                phase = "public_clips"
                try:
                    with network.public_requests(min(limit, 32_000_000), 12 if mode == "lite" else 30, 3):
                        count_call("clips")
                        state["clips"] = collect_clips(
                            network, video, state["metadata"].get("channelId"), source / "user_clips.json",
                            start_at=state["metadata"].get("liveOpenDate"), duration=state["metadata"]["duration"])
                except (OSError, ValueError, RuntimeError) as error:
                    state["clips"] = dict(status="unavailable", error_code="optional_clips_" + type(error).__name__)
                save(checkpoint, state)
            if "timeline_comments" not in state:
                phase = "public_comments"
                try:
                    with network.public_requests(min(limit, 4_000_000), 6, 3):
                        count_call("timeline_comments")
                        state["timeline_comments"] = collect_timeline_comments(
                            network, video, source / "timeline_comments.json", duration=state["metadata"]["duration"])
                except (OSError, ValueError, RuntimeError) as error:
                    state["timeline_comments"] = dict(
                        status="unavailable", error_code="optional_comments_" + type(error).__name__)
                save(checkpoint, state)
        if glossary_path is not None and "glossary" not in state:
            glossary_src = owned(root, glossary_path)
            if glossary_src.is_file():
                glossary_dst = source / "channel_glossary.json"
                if not glossary_dst.exists():
                    raw_text = glossary_src.read_text(encoding="utf-8-sig")
                    try:
                        parsed = json.loads(raw_text)
                    except ValueError:
                        parsed = {"terms": [line.strip() for line in raw_text.splitlines() if line.strip()]}
                    save(glossary_dst, parsed)
                state["glossary"] = dict(status="ready", path=str(glossary_dst), sha256=digest(glossary_dst))
                save(checkpoint, state)
        os.environ.pop("LOKI_SOURCE_PREPARATION", None)
        phase = "local_stt"
        variant = ".nemotron" if nemotron_turns_enabled else ""
        speech_state = state.setdefault("nemotron_turns", {"source_calls": {"stt": 0}}) if nemotron_turns_enabled else state
        if "speech" not in speech_state:
            from transcribe_source import run as transcribe
            turn_options = {"nemotron_turns_enabled": True} if nemotron_turns_enabled else {}

            stt_media = media
            if local_asset:
                from source_reuse import copy_verified
                stt_media = owned(root, attempt / ("stt-" + uuid.uuid4().hex + ".mp4"))
                copy_verified((media, state["media"]["sha256"]), stt_media)
            try:
                count_call("stt", speech_state)
                speech_state["speech"] = transcribe(root, stt_media, stt_media.with_name(f"source{variant}.srt"),
                                                    **turn_options)
                save(checkpoint, state)
            finally:
                if local_asset:
                    stt_media.unlink(missing_ok=True)
                    _move_stt_intermediates(root, source, attempt, stt_media, variant=variant)
        srt = owned(root, speech_state["speech"]["srt_path"])
        if not srt.is_relative_to(attempt) or (
                "srt_sha256" in speech_state and digest(srt) != speech_state["srt_sha256"]):
            raise ValueError("loki_source_cached_srt_changed")
        speech_state["srt_sha256"] = digest(srt)
        phase = "source_finalize"
        if not local_asset:
            _move_stt_intermediates(root, source, attempt, media, variant=variant)
        metadata = state["metadata"]
        vod_info = dict(video_no=video, title=metadata["title"], channel_id=metadata["channelId"],
            channel_name=metadata["channelName"], duration=math.ceil(state["clock"]["duration_sec"]),
            publish_date=metadata["liveOpenDate"], broadcast_start_at=metadata["liveOpenDate"],
            replay_publish_at=metadata["publishDate"], source_url=vod.rstrip("/"))
        if reference.platform != "chzzk":
            vod_info.update(source_platform=reference.platform, source_id=reference.native_id)
        base = attempt / f"base{variant}.md"
        if not base.exists():
            with base.open("x", encoding="utf-8") as stream:
                stream.write("")
        template = dict(vod_info=vod_info, source_work_dir=str(source), srt_path=str(srt),
                        media_path=str(media), base_path=str(base),
                        job_id="vod-" + video + "-" + attempt.name + variant.replace(".", "-"))
        if mode is not None:
            template["execution_mode"] = mode
        template_path = attempt / f"prepare-spec{variant}.template.json"
        author_mode = policy["author_mode"]
        existing = None
        if template_path.exists():
            existing = json.loads(template_path.read_text(encoding="utf-8-sig"))
            if any(existing.get(key) != value for key, value in template.items()):
                raise ValueError("loki_source_prepare_template_changed")
        if speech_state.get("chatgpt_session_id") and author_mode != "current_chatgpt":
            raise ValueError("loki_author_mode_mismatch")
        if speech_state.get("local_session_host") and author_mode != "current_" + speech_state["local_session_host"]:
            raise ValueError("loki_author_mode_mismatch")
        if existing is not None and "author" in existing:
            validate_author_mode(existing["author"], author_mode)
        if author_mode != "current_codex":
            host = author_mode.removeprefix("current_")
            author = existing.get("author") if existing is not None else None
            session_key = "chatgpt_session_id" if host == "chatgpt" else "local_session_id"
            pinned = speech_state.get(session_key)
            if author is None:
                if pinned:
                    raise ValueError("loki_source_author_changed")
                author = dict(host=host, session_id=uuid.uuid4().hex,
                    actual_model="unknown", identity_basis="workspace_local")
            validate_author_mode(author, author_mode)
            if pinned is not None and pinned != author["session_id"]:
                raise ValueError("loki_source_author_changed")
            if existing is None or "author" not in existing:
                save(template_path, dict(existing or template, author=author))
            speech_state[session_key] = author["session_id"]
            if host != "chatgpt":
                speech_state["local_session_host"] = host
            save(checkpoint, state)
        elif existing is None:
            save(template_path, template)
        next_action_text = (
            "Current ChatGPT must read the prepared originals, author and submit; the session ID is workspace-local, not a platform identity."
            if author_mode == "current_chatgpt" else
            "Current Codex must add its actual author identity to the spec, then prepare/read/author/submit."
            if author_mode == "current_codex" else
            f"Current {author_mode} must read the prepared originals, author and submit; the session ID is workspace-local, not a platform identity."
        )
        checks = support_hashes(source, attempt)
        for key, value in (("prepare_spec_sha256", prepare_spec_digest(template_path)), ("support_hashes", checks)):
            if speech_state.setdefault(key, value) != value:
                raise ValueError("loki_source_ready_inputs_changed")
        if "source_ready_at" not in speech_state:
            speech_state["source_ready_at"] = time.time()
            owner = os.environ.get("CODEX_THREAD_ID")
            if owner:
                speech_state["source_thread_sha256"] = hashlib.sha256(owner.encode()).hexdigest()
        result = dict(status="ready", schema_version=SCHEMA, video_no=video, workspace=str(root),
            source_ready_at=speech_state["source_ready_at"], reused=state.get("reused", {}),
            **({"source_calls": speech_state["source_calls"]} if "source_calls" in speech_state else {}),
            prepare_spec_sha256=speech_state["prepare_spec_sha256"], support_hashes=checks,
            **({"source_thread_sha256": speech_state["source_thread_sha256"]} if "source_thread_sha256" in speech_state else {}),
            prepare_spec_path=str(template_path), author_required=author_mode == "current_codex", source_work_dir=str(source),
            media=state["media"], srt_path=str(srt), srt_sha256=speech_state["srt_sha256"], clock=state["clock"],
            speech_receipt=speech_state["speech"].get("receipt_path"), cookies_used=False, model_author_calls=0,
            optional_chat=state.get("chat"),
            **(dict(execution_mode=mode) if mode is not None else {}),
            **(dict(optional_clips=state["clips"]) if "clips" in state else {}),
            **(dict(optional_timeline_comments=state["timeline_comments"]) if "timeline_comments" in state else {}),
            **(dict(optional_glossary=state["glossary"]) if "glossary" in state else {}),
            next_action=next_action_text)
        if nemotron_turns_enabled:
            result["nemotron_turns"] = speech_state["speech"]["nemotron_turns"]
        save(attempt / f"source-result{variant}.json", result)
        state["status"] = "ready"
        save(checkpoint, state)
        return result
    except Exception as error:
        if state is not None:
            save(owned(root, state["attempt_directory"]) / ("failure-" + uuid.uuid4().hex[:12] + ".json"),
                 dict(status="FAIL", stage=phase, error=type(error).__name__, message=str(error),
                      local_prepared_source_fallback=True))
        raise
    finally:
        for name, value in old_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        lock.unlink()


def _frame_segments(downloader, rows, position, end):
    from pipeline.live_vod_repair import hls_window
    from requests import Session
    high = [row for row in rows if row[0] >= 720]
    selected = downloader._prefer_m3u8_representation(high, 720)
    if selected is None:
        raise ValueError("loki_frame_native_720_unavailable")
    url, playlist = downloader._load_m3u8_media_snapshot(selected[1])
    window, trim = hls_window(url, playlist, position, end - position)
    segments = downloader._load_m3u8_segments_from_text(url, window)
    if not 1 <= len(segments) <= 16 or not math.isfinite(trim) or trim < 0:
        raise ValueError("loki_frame_window_unavailable")
    with Session() as session:
        data = b"".join(downloader._fetch_segment(session, part) for _, part in segments)
    return data, trim, len(segments)


def _native_jpeg(ffmpeg, data, trim, span):
    """Use the server's mapped-VOD PTS selection on local fragments only. Never scale."""
    from io import BytesIO
    from PIL import Image

    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info",
        "-threads", "1", "-filter_threads", "1", "-noautorotate", "-max_pixels", "8388608",
        "-i", "pipe:0", "-map", "0:v:0", "-vf",
        f"setpts=PTS-STARTPTS,select='gte(t,{trim:.9f})*lt(t,{trim + span:.9f})',showinfo",
        "-frames:v", "1", "-vsync", "0", "-an", "-sn", "-dn", "-c:v", "mjpeg",
        "-threads", "1", "-q:v", "2", "-f", "image2pipe", "pipe:1"]
    result = subprocess.run(command, input=data, capture_output=True, timeout=15, check=False)
    stamp = re.search(rb"\bn:\s*0\s+pts:\s*-?\d+\s+pts_time:([0-9.eE+-]+)", result.stderr)
    if result.returncode or not stamp or not 0 < len(result.stdout) <= 4_000_000:
        raise ValueError("loki_frame_decode_failed")
    offset = float(stamp[1]) - trim
    if not -1e-6 <= offset < span:
        raise ValueError("loki_frame_timestamp_unbound")
    with Image.open(BytesIO(result.stdout)) as image:
        if image.format != "JPEG" or image.height < 720:
            raise ValueError("loki_frame_native_720_unavailable")
        image.load()
        return result.stdout, list(image.size), max(0, offset)


def _request_native_frame(root, video, checkpoint, position, tools, limit):
    from content import network
    from pipeline import downloader
    if not hasattr(network, "public_requests"):
        raise ValueError("loki_source_installed_public_adapter_required")
    os.environ["LOKI_SOURCE_PREPARATION"] = str(root)
    with network.public_requests(min(limit, 32_000_000), 60) as check, download_processes(root, tools):
        manager = network.NetworkManager
        video_id, key, _, _, _, metadata = manager.get_video_info(video, {}, public_only=True)
        duration = metadata["duration"]
        if not isinstance(video_id, str) or not video_id:
            raise ValueError("loki_frame_native_720_unavailable")
        if not 0 <= position < duration <= 86400:
            raise ValueError("loki_frame_position_out_of_range")
        revision = hashlib.sha256(video_id.encode()).hexdigest()
        if checkpoint.exists():
            prior = json.loads(checkpoint.read_text(encoding="utf-8"))
            if (prior["video_no"] != video or prior.get("video_id_sha256", revision) != revision
                    or any(prior["metadata"].get(k) != metadata.get(k) for k in ("duration", "channelId", "liveOpenDate"))):
                raise ValueError("loki_frame_source_changed")
        rows, _, _ = manager.get_video_dash_manifest(video_id, key)
        end = min(position + .125, duration)
        data, trim, count = _frame_segments(downloader, rows, position, end)
        check()
        pixels, size, offset = _native_jpeg(tools["ffmpeg"]["path"], data, trim, end - position)
    folder = owned(root, root / ".cache" / "chzzk-frames" / video / uuid.uuid4().hex)
    folder.mkdir(parents=True, exist_ok=False)
    path = folder / "original.jpg"
    with path.open("xb") as out:
        out.write(pixels)
    result = dict(status="ready", kind="chzzk_original_frame", video_no=video, video_id_sha256=revision,
                  requested_sec=position, decoded_sec=position + offset, dimensions=size,
                  image_path=str(path), image_sha256=digest(path), segment_count=count,
                  segment_bytes=len(data), cookies_used=False, model_author_calls=0)
    save(folder / "receipt.json", result)
    return result


def _remux_transport_stream(binaries, media, duration, limit):
    """The parallel downloader joins TS segments even when its filename ends in .mp4."""
    temporary = media.with_name("remux-" + uuid.uuid4().hex + ".mp4")
    if temporary.exists() or temporary.is_symlink():
        raise FileExistsError("loki_source_remux_path_collision")
    try:
        result = subprocess.run([binaries["ffmpeg"]["path"], "-v", "error", "-nostdin", "-n",
            "-i", str(media), "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
            "-fs", str(limit), str(temporary)], capture_output=True, timeout=1800, check=False)
        if result.returncode or not temporary.is_file() or not 0 < temporary.stat().st_size < limit:
            raise ValueError("loki_source_remux_failed_or_exceeds_limit")
        clock = verify_media(binaries["ffprobe"]["path"], temporary, duration)
        if "mp4" not in (clock.get("format_name") or "").split(","):
            raise ValueError("loki_source_remux_container_mismatch")
        os.replace(temporary, media)
        return clock
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None):
    os.environ["PYTHONIOENCODING"] = "utf-8"
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--vod", required=True)
    parser.add_argument("--frame-sec", type=float, help="Fetch a single native 720p+ public CHZZK frame at VOD seconds")
    parser.add_argument("--height", type=int, choices=HEIGHTS, default=480)
    parser.add_argument("--max-download-seconds", type=int, default=21600)
    parser.add_argument("--mode", choices=EXECUTION_MODES, default=None)
    parser.add_argument("--glossary", default=None)
    parser.add_argument("--nemotron-turns", action="store_true",
                        help="Enable the optional local Nemotron 3 speaker-turn assist for this attempt")
    args = parser.parse_args(argv)
    try:
        result = run(args.workspace, args.vod, height=args.height, frame_sec=args.frame_sec,
                     max_download_seconds=args.max_download_seconds,
                     mode=args.mode, glossary_path=args.glossary, nemotron_turns_enabled=args.nemotron_turns)
    except (OSError, ValueError, RuntimeError, KeyError, PermissionError, subprocess.SubprocessError) as error:
        print(json.dumps(dict(status="FAIL", error=str(error), local_prepared_source_fallback=True), ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
