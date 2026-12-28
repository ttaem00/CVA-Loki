"""Prepare one anonymous public replay for the selected caller; never author a report."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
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


def save(path, value):
    """Atomically update only this acquisition's own checkpoint/receipt."""
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with temporary.open("x", encoding="utf-8", newline="\n") as stream:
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
                rows = saved["rows"]
                cursor = int(saved.get("cursor", 0))
                skipped = int(saved.get("skipped", 0))
        except (OSError, ValueError, TypeError):
            rows, cursor, skipped = [], 0, 0
    started = time.monotonic()
    status = "unavailable"
    try:
        for page_idx in range(max_pages):
            if cursor in seen or time.monotonic() - started > max_seconds:
                break
            seen.add(cursor)
            data = json.loads(network.public_document("https://api.chzzk.naver.com/service/v1/videos/" + video
                                                     + "/chats?playerMessageTime=" + str(cursor)))
            content = data.get("content") or {}
            if data.get("code") != 200:
                break
            page = content.get("videoChats") or []
            for item in page:
                ms = item.get("playerMessageTime")
                if type(ms) in (int, float) and math.isfinite(ms) and 0 <= ms <= duration * 1000:
                    rows.append(dict(ms=int(ms), msg=str(item.get("content") or "")[:2000]))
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
    save(target, rows)
    save(meta_path, dict(status=status, video_no=video, message_count=len(rows), clock_basis="vod_player_time",
                         unbound_clock_count=skipped))
    if ckpt_path.is_file():
        try:
            ckpt_path.unlink()
        except OSError:
            pass
    return dict(status=status, path=str(target), meta_path=str(meta_path))


def collect_clips(network, video, channel_id, target):
    """Optional anonymous CHZZK clips; never blocks source preparation."""
    if target.exists() or target.is_symlink():
        return dict(status="preserved_existing", path=str(target))
    clips = []
    status = "unavailable"
    try:
        url = f"https://api.chzzk.naver.com/service/v1/videos/{video}/clips?orderType=POPULAR&size=50"
        data = json.loads(network.public_document(url))
        if data.get("code") == 200:
            items = ((data.get("content") or {}).get("data")) or []
            for row in items:
                if not isinstance(row, dict):
                    continue
                clips.append(dict(
                    clip_uid=str(row.get("clipUID") or ""),
                    title=str(row.get("clipTitle") or "")[:300],
                    duration_sec=row.get("duration"),
                    read_count=int(row.get("readCount") or 0),
                    created_date=row.get("createdDate"),
                    video_no=video,
                ))
            status = "ready" if clips else "no_clips"
    except (ValueError, OSError, RuntimeError, PermissionError):
        status = "unavailable"
    payload = dict(video_no=video, channel_id=channel_id or "", status=status,
                   order_type="POPULAR", clips=clips)
    save(target, payload)
    return dict(status=status, path=str(target), clip_count=len(clips))


def collect_timeline_comments(network, video, target):
    """Optional anonymous CHZZK VOD comments with timestamps; never blocks preparation."""
    if target.exists() or target.is_symlink():
        return dict(status="preserved_existing", path=str(target))
    comments = []
    status = "unavailable"
    try:
        url = f"https://api.chzzk.naver.com/service/v1/videos/{video}/comments?size=50&sort=POPULAR"
        data = json.loads(network.public_document(url))
        if data.get("code") == 200:
            items = ((data.get("content") or {}).get("data")) or []
            for row in items:
                comment = row.get("comment") if isinstance(row, dict) else None
                if not isinstance(comment, dict):
                    continue
                text = str(comment.get("content") or "").strip()
                if text:
                    comments.append(dict(
                        comment_id=str(comment.get("commentId") or ""),
                        content=text[:4000],
                        like_count=int(comment.get("likeCount") or 0),
                        created_date=comment.get("createdDate"),
                    ))
            status = "ready" if comments else "no_timeline_comments"
    except (ValueError, OSError, RuntimeError, PermissionError):
        status = "unavailable"
    payload = dict(video_no=video, source_url=f"https://chzzk.naver.com/video/{video}",
                   status=status, comments=comments)
    save(target, payload)
    return dict(status=status, path=str(target), comment_count=len(comments))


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
    source = owned(root, work / video)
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
                         attempt_directory=str(attempt), status="preparing")
            save(checkpoint, state)
        from content import network
        if not hasattr(network, "public_requests"):
            raise ValueError("loki_source_installed_public_adapter_required")
        from pipeline import downloader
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
                    media = owned(root, downloader.download_vod_media(video, {}, str(attempt), progress_func=progress,
                        expected_duration_sec=int(duration), target_height=height))
            else:
                from source_adapters import acquire_video
                acquired = acquire_video(reference, attempt, height=height, max_bytes=limit,
                    max_download_seconds=max_download_seconds, tools=binaries)
                metadata = acquired["metadata"]
                media = owned(root, acquired["media_path"])
                duration = metadata["duration"]
                if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 86400:
                    raise ValueError("loki_source_duration_unavailable_or_exceeds_limit")
            with download_processes(root, binaries):
                if not media.is_relative_to(attempt) or media.stat().st_size > limit:
                    raise ValueError("loki_source_media_outside_attempt_or_limit")
                clock = verify_media(binaries["ffprobe"]["path"], media, duration)
                if reference.platform == "chzzk" and clock.get("format_name") == "mpegts":
                    clock = _remux_transport_stream(binaries, media, duration, limit)
                if not downloader._is_valid_media_file(str(media), expected_duration_sec=int(duration), duration_tolerance=.995):
                    raise ValueError("loki_source_media_audio_tail_invalid")
                state.update(media=dict(path=str(media), sha256=digest(media), bytes=media.stat().st_size),
                             metadata=metadata, clock=clock)
                save(checkpoint, state)
        media = owned(root, state["media"]["path"])
        if not media.is_relative_to(attempt) or digest(media) != state["media"]["sha256"]:
            raise ValueError("loki_source_cached_media_changed")
        if "chat" not in state:
            phase = "public_chat"
            os.environ["LOKI_SOURCE_PREPARATION"] = str(root)
            target = source / (video + "_chat.log.json")
            chat_limits = CHAT_MODE_LIMITS.get(mode) if mode is not None else None
            chat_timeout = chat_limits["max_seconds"] if chat_limits else 60
            try:
                if reference.platform == "chzzk":
                    with network.public_requests(limit, chat_timeout):
                        if chat_limits:
                            state["chat"] = collect_chat(
                                network, video, state["metadata"]["duration"], target, **chat_limits)
                        else:
                            state["chat"] = collect_chat(network, video, state["metadata"]["duration"], target)
                else:
                    from source_adapters import collect_chat as collect_external_chat
                    state["chat"] = collect_external_chat(reference, state["metadata"]["duration"], target,
                        attempt_dir=attempt)
            except (OSError, ValueError, RuntimeError) as error:
                state["chat"] = dict(status="unavailable", path=str(target),
                    meta_path=str(target.with_suffix(".meta.json")),
                    error_code="optional_chat_" + type(error).__name__)
            save(checkpoint, state)
        if mode in {"normal", "full"} and reference.platform == "chzzk":
            os.environ["LOKI_SOURCE_PREPARATION"] = str(root)
            if "clips" not in state:
                phase = "public_clips"
                try:
                    with network.public_requests(limit, 60):
                        state["clips"] = collect_clips(
                            network, video, state["metadata"].get("channelId"), source / "user_clips.json")
                except (OSError, ValueError, RuntimeError) as error:
                    state["clips"] = dict(status="unavailable", error_code="optional_clips_" + type(error).__name__)
                save(checkpoint, state)
            if "timeline_comments" not in state:
                phase = "public_comments"
                try:
                    with network.public_requests(limit, 60):
                        state["timeline_comments"] = collect_timeline_comments(
                            network, video, source / "timeline_comments.json")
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
        speech_state = state.setdefault("nemotron_turns", {}) if nemotron_turns_enabled else state
        if "speech" not in speech_state:
            from transcribe_source import run as transcribe
            turn_options = {"nemotron_turns_enabled": True} if nemotron_turns_enabled else {}
            speech_state["speech"] = transcribe(root, media, media.with_name(f"source{variant}.srt"), **turn_options)
            save(checkpoint, state)
        srt = owned(root, speech_state["speech"]["srt_path"])
        if not srt.is_relative_to(attempt) or (
                "srt_sha256" in speech_state and digest(srt) != speech_state["srt_sha256"]):
            raise ValueError("loki_source_cached_srt_changed")
        speech_state["srt_sha256"] = digest(srt)
        phase = "source_finalize"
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
        result = dict(status="ready", schema_version=SCHEMA, video_no=video, workspace=str(root),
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
