"""Workspace-local tools for the selected current conversation to author Loki reports."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

sys.dont_write_bytecode = True

SCHEMA = "loki.workspace.v1"
AUTHOR_MODES = (
    "current_codex",
    "current_chatgpt",
    "current_claude",
    "current_antigravity",
    "current_gemini_cli",
    "current_gemini_web",
    "current_claude_web",
    "current_local_llm",
)
AUTHOR_MODE_MAP = {
    mode: "current_conversation_" + mode.removeprefix("current_")
    for mode in AUTHOR_MODES
}
DEFAULTS = {"schema_version": SCHEMA, "language": "ko", "max_input_bytes": 50_000_000,
            "max_media_bytes": 20_000_000_000, "features": "core", "multimodal_runtime": None,
            "network": "deny", "author_mode": "current_codex", "work_dir": "work"}


def load_json(path, max_bytes=50_000_000):
    path = Path(path)
    if path.stat().st_size > max_bytes:
        raise ValueError("loki_input_exceeds_policy")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_new(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def contained(root, path):
    value = str(path)
    if os.name == "nt" and value.startswith("\\\\?\\"):
        value = "\\\\" + value[8:] if value.startswith("\\\\?\\UNC\\") else value[4:]
    path = value
    path = Path(path)
    if not path.is_absolute():
        path = root / path
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or resolved == root:
        raise ValueError("loki_path_outside_workspace")

    current = root
    for part in path.absolute().relative_to(root).parts:
        current /= part

        native = str(current.absolute())
        if os.name == "nt" and not native.startswith("\\\\?\\"):
            native = "\\\\?\\UNC\\" + native[2:] if native.startswith("\\\\") else "\\\\?\\" + native
        checked = Path(native)
        try:
            info = checked.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("loki_workspace_link_forbidden")
    return resolved


def configuration(path):
    path = Path(path).resolve(strict=True)
    value = load_json(path, 64_000)
    if not isinstance(value, dict) or set(value) != set(DEFAULTS):
        raise ValueError("loki_configuration_shape")
    if (value["schema_version"] != SCHEMA or value["language"] not in {"ko", "en"}
            or type(value["max_input_bytes"]) is not int or not 1024 <= value["max_input_bytes"] <= 200_000_000
            or type(value["max_media_bytes"]) is not int or not 1024 <= value["max_media_bytes"] <= 100_000_000_000
            or value["features"] not in {"core", "media", "multimodal"}
            or value["multimodal_runtime"] is not None and (
                not isinstance(value["multimodal_runtime"], dict)
                or set(value["multimodal_runtime"]) != {"path", "sha256"})
            or value["network"] != "deny" or value["author_mode"] not in AUTHOR_MODE_MAP
            or not isinstance(value["work_dir"], str) or Path(value["work_dir"]).is_absolute()):
        raise ValueError("loki_configuration_policy")
    root = path.parent
    work = contained(root, value["work_dir"])
    work.mkdir(parents=True, exist_ok=True)
    return root, work, value


def codex_identity_available(author):
    if not isinstance(author, dict):
        return False
    for key in ("thread_id", "turn_id", "actual_model"):
        value = author.get(key)
        if not isinstance(value, str) or value.strip().lower() in {"", "undefined", "null", "none"}:
            return False
        if key != "actual_model" and value.strip().lower() == "unknown":
            return False
    return True


def validate_author_mode(author, author_mode):
    """Use the current-conversation owner, never infer a platform identity."""
    from pipeline.editorial_production_job import current_conversation_author_mode
    if author_mode not in AUTHOR_MODE_MAP:
        raise ValueError("loki_author_mode_mismatch")
    expected = AUTHOR_MODE_MAP[author_mode]
    if current_conversation_author_mode(author) != expected:
        raise ValueError("loki_author_mode_mismatch")


def isolate(root, config_path=None):
    os.environ["LOKI_WORKSPACE"] = str(root)
    os.environ["LOKI_CONFIG_PATH"] = str(contained(root, config_path or root / "loki.json"))
    _, current_work, _ = configuration(Path(os.environ["LOKI_CONFIG_PATH"]))
    os.environ["LOKI_WORK_DIR"] = str(current_work)
    os.environ.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
                      HF_HUB_DISABLE_TELEMETRY="1", TRANSFORMERS_OFFLINE="1")
    os.environ.update(HF_HOME=str(contained(root, root / ".cache/huggingface")),
                      HF_TOKEN_PATH=str(contained(root, root / ".cache/huggingface/token")),
                      TORCH_HOME=str(contained(root, root / ".cache/torch")))

    for key in ("CHZZ_EDITORIAL_MULTIMODAL_RUNTIME_PATH", "CHZZ_PIPELINE_RUNTIME_ROOT",
                "CHZZ_RUNTIME_DATA_ROOT", "CHZZ_REPORT_ADMIN_DATA_ROOT", "REPORT_ADMIN_DATA_ROOT",
                "LOKI_SOURCE_PREPARATION", "LOKI_SOURCE_CALLER_DIR", "LOKI_SOURCE_WORK_DIR", "CHZZ_RUNTIME_WORK_DIR"):
        os.environ.pop(key, None)




    if load_json(Path(os.environ["LOKI_CONFIG_PATH"]), 64_000)["features"] == "multimodal":
        import lancedb.background_loop

    spec = importlib.util.spec_from_file_location("loki_local_tools", Path(__file__).with_name("local_tools.py"))
    tools = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tools)
    tools.install(Path(root).resolve())


def multimodal_runtime(root, policy):
    ref = policy["multimodal_runtime"]
    if ref is None:
        return None
    if not isinstance(ref.get("sha256"), str):
        raise ValueError("loki_multimodal_runtime_hash")
    path = contained(root, ref["path"])
    if hashlib.sha256(path.read_bytes()).hexdigest() != ref["sha256"]:
        raise ValueError("loki_multimodal_runtime_changed")
    value = load_json(path, 16_384)
    if (not isinstance(value, dict) or set(value) != {"model_ref", "sdk_root", "limits", "device"}
            or value["device"] not in {"cpu", "cuda", "mps"}):
        raise ValueError("loki_multimodal_runtime_shape")
    model_ref = value["model_ref"]
    if not isinstance(model_ref, dict) or set(model_ref) != {"path", "sha256"}:
        raise ValueError("loki_multimodal_model_ref")
    model_path = contained(root, model_ref["path"])
    sdk = contained(root, value["sdk_root"])
    if not sdk.is_relative_to(root / ".venv"):
        raise ValueError("loki_multimodal_sdk_outside_environment")
    model = load_json(model_path, 64_000)
    if hashlib.sha256(model_path.read_bytes()).hexdigest() != model_ref["sha256"]:
        raise ValueError("loki_multimodal_model_manifest_changed")
    contained(root, model["root"])
    from pipeline.editorial_multimodal_navigation import validate_local_runtime
    return validate_local_runtime(value)


def prepared_receipt(root, folder, state, attempt):
    """Match the frozen template and local support files to the acquisition receipt."""
    from source_acquire import prepare_spec_digest, support_hashes
    video = folder.name
    source = load_json(contained(root, attempt / "source-result.json"))
    template = contained(root, attempt / "prepare-spec.template.json")
    spec = load_json(template)
    if (source["schema_version"] != state["schema_version"] or source["prepare_spec_path"] != str(template)
            or source["video_no"] != video or source["workspace"] != str(root)
            or source["source_work_dir"] != str(folder) or spec["source_work_dir"] != str(folder)
            or spec["job_id"] != "vod-" + video + "-" + attempt.name
            or spec["vod_info"]["video_no"] != video or spec["vod_info"]["source_url"] != state["vod"]
            or spec.get("execution_mode") != source.get("execution_mode")
            or spec["base_path"] != str(attempt / "base.md")
            or source["media"] != state["media"] or spec["media_path"] != state["media"]["path"]
            or spec["srt_path"] != source["srt_path"] or source["srt_path"] != state["speech"]["srt_path"]
            or ("prepare_spec_sha256" in state and prepare_spec_digest(template) != state["prepare_spec_sha256"])
            or any(source.get(k) != state.get(k) for k in ("source_ready_at", "source_thread_sha256", "prepare_spec_sha256",
                                                          "srt_sha256", "clock", "support_hashes"))):
        raise ValueError("prepared_source_receipt_changed")
    if "support_hashes" in state and support_hashes(folder, attempt) != state["support_hashes"]:
        raise ValueError("prepared_source_support_changed")
    return source, spec


def check_originals(root, source, template):
    if contained(root, template.with_name("base.md")).stat().st_size:
        raise ValueError("prepared_base_not_empty")
    for path, digest in ((source["srt_path"], source["srt_sha256"]), (source["media"]["path"], source["media"]["sha256"])):
        asset = contained(root, path)
        local = (source.get("reused", {}).get("media") == "current" and path == source["media"]["path"]
                 and asset.parent == template.parent.parent and asset.suffix.lower() == ".mp4")
        if not local and not asset.is_relative_to(template.parent):
            raise ValueError("prepared_source_asset_outside_attempt")
        with asset.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("prepared_source_asset_changed")


def writer_budget(started):
    return dict(started_at=started, deadline_unix=started + 5400,
                max_seconds=5400, max_input_tokens=20_000_000, max_output_tokens=160_000)


def approved_start(root, attempt, ready):
    """Only an explicit start of this exact prepared request can start a new clock."""
    request = contained(root, attempt / "writer-request.json")
    approval = contained(root, attempt / "writer-approval.json")
    if not request.is_file():
        raise ValueError("writer_approval_required")
    staged = load_json(request)
    if staged.get("role") == "loki_writer" and not approval.exists():
        if staged.get("authoring_budget") != writer_budget(ready):
            raise ValueError("loki_handoff_identity_changed")
        return None
    if not approval.exists():
        raise ValueError("writer_approval_required")
    record = load_json(approval)
    approved = record["authoring_approved_at"]
    if (type(approved) not in (float, int) or not ready <= approved <= time.time()
            or record["request_sha256"] != hashlib.sha256(request.read_bytes()).hexdigest()
            or staged["source_sha256"] != hashlib.sha256(
                contained(root, attempt / "source-result.json").read_bytes()).hexdigest()):
        raise ValueError("loki_handoff_identity_changed")
    return approved


def writer_events(root, attempt):


    path = contained(root, attempt / "writer-events.jsonl")
    index = 0
    while path.exists():
        last = None
        with path.open(encoding="utf-8") as rows:
            for row in rows:
                if not row.endswith("\n"):
                    return path
                kind = json.loads(row)["kind"]
                if ((last is None and kind != "intent") or last == "hold"
                        or kind not in {"intent", "resolution", "thread", "hold"}):
                    return path
                last = kind
        if last != "hold":
            return path
        index += 1
        path = contained(root, attempt / f"writer-events-{index}.jsonl")
    return path


def check_writer(root, attempt, author, *, inspecting=False):
    path = writer_events(root, attempt)
    matched = active = False
    with path.open(encoding="utf-8") as events:
        for row in events:
            if not row.endswith("\n"):
                break
            event = json.loads(row)
            if event["kind"] == "thread":
                matched = (event["thread_id"] == author["thread_id"] and event["prior"] == 0
                           and event["model"] == author["actual_model"] == "gpt-6.2-sol")
            if event["kind"] == "turn_started":
                active = matched and event["thread_id"] == author["thread_id"] and event["turn_id"] == author["turn_id"]
            if event["kind"] in ("turn_end", "hold", "unsettled", "exit"):
                raise ValueError("writer_no_longer_active")
    if not active or (not inspecting and os.environ.get("CODEX_TURN_ID", author["turn_id"]) != author["turn_id"]):
        raise ValueError("loki_handoff_identity_changed")


def prepare_spec(root, work, policy, path):
    spec = load_json(path, policy["max_input_bytes"])
    if not isinstance(spec, dict):
        raise ValueError("loki_prepare_spec_shape")


    allowed = {"vod_info", "work_root", "source_work_dir", "srt_path", "base_path", "job_id",
               "code_version", "author", "packet_path", "orientation_paths", "hierarchy", "retrieval", "media_path",
               "search_mode", "read_page_policy", "authoring_minutes", "source_ready_at", "authoring_approved_at", "author_prompt_profile", "feature_profile",
               "signal_priority_profile", "execution_mode"}
    if set(spec) - allowed:
        raise ValueError("loki_unavailable_prepare_option")
    if spec.get("author") is not None or policy["author_mode"] != "current_codex":
        validate_author_mode(spec.get("author"), policy["author_mode"])
        if policy["author_mode"] == "current_codex" and not codex_identity_available(spec["author"]):
            raise ValueError("host_identity_required")


    if ("source_ready_at" not in spec and Path(path).name == "author-spec.json"
            and Path(path).parent.name.startswith("source-")):
        template_path = contained(root, Path(path).with_name("prepare-spec.template.json"))
        if template_path.is_file() and spec != dict(load_json(template_path), author=spec.get("author")):
            raise ValueError("loki_handoff_identity_changed")
    original = spec.copy()
    spec["work_root"] = str(work)
    for key in ("source_work_dir", "srt_path", "base_path", "packet_path", "media_path"):
        if key in spec:
            spec[key] = str(contained(root, spec[key]))
    spec["orientation_paths"] = [str(contained(root, p)) for p in spec.get("orientation_paths", [])]
    source = Path(spec["source_work_dir"])
    if not source.is_relative_to(work) or not Path(spec["srt_path"]).is_relative_to(source):
        raise ValueError("loki_source_outside_work")


    if "source_ready_at" not in spec:
        job = re.fullmatch(r"vod-" + re.escape(source.name) + r"-(source-[a-f0-9]{12})", str(spec.get("job_id")))
        if job and contained(root, source / job[1] / "writer-request.json").exists():
            raise ValueError("loki_handoff_identity_changed")
    media = Path(spec["media_path"]) if spec.get("media_path") else None
    if media is not None:
        if policy["features"] == "core":
            raise ValueError("loki_media_feature_not_installed")
        video = str(spec["vod_info"]["video_no"])
        if (source.name != video or not media.is_relative_to(source) or not media.is_file()
                or media.suffix.lower() not in {".mp4", ".mkv", ".mov", ".webm"}):
            raise ValueError("loki_media_requires_vod_owned_video")
        if media.stat().st_size > policy["max_media_bytes"]:
            raise ValueError("loki_media_exceeds_policy")
    if "source_ready_at" in spec:
        checkpoint = load_json(contained(root, source / ".loki-source-preparation.json"))
        attempt = contained(root, checkpoint["attempt_directory"])
        if not os.environ.get("CODEX_THREAD_ID") or not checkpoint.get("source_thread_sha256"):
            raise ValueError("host_identity_required")
        if (policy["author_mode"] != "current_codex" or spec.get("authoring_minutes") != 90
                or attempt.parent != source or contained(root, path) != attempt / "author-spec.json"
                or checkpoint.get("source_ready_at") != spec["source_ready_at"]
                or checkpoint.get("video_no") != spec["vod_info"]["video_no"]
                or checkpoint.get("status") != "ready"
                or checkpoint.get("source_thread_sha256") == hashlib.sha256(spec["author"]["thread_id"].encode()).hexdigest()
                or os.environ["CODEX_THREAD_ID"] != spec["author"]["thread_id"]):
            raise ValueError("loki_handoff_identity_changed")
        approved = approved_start(root, attempt, spec["source_ready_at"])
        if approved != spec.get("authoring_approved_at"):
            raise ValueError("loki_handoff_identity_changed")
        extra = {}
        if approved is not None:
            check_writer(root, attempt, spec["author"])
            extra["authoring_approved_at"] = approved


        job_id = "vod-" + source.name + "-" + attempt.name
        prepared = contained(root, work / source.name / "current-conversation" / job_id / "prepared.json")
        if not prepared.exists():
            receipt, template = prepared_receipt(root, source, checkpoint, attempt)
            if ("author" in template or receipt["status"] != "ready" or receipt["author_required"] is not True
                    or original != dict(template, author=spec["author"], authoring_minutes=90,
                                        source_ready_at=receipt["source_ready_at"], **extra)):
                raise ValueError("loki_handoff_identity_changed")
            check_originals(root, receipt, attempt / "prepare-spec.template.json")
        spec.update(prior_summaries=False, summary_hints=False)
    for orientation in spec["orientation_paths"]:
        if Path(orientation).stat().st_size > policy["max_input_bytes"]:
            raise ValueError("loki_input_exceeds_policy")
    for key in ("srt_path", "base_path", "packet_path"):
        if key in spec and Path(spec[key]).stat().st_size > policy["max_input_bytes"]:
            raise ValueError("loki_input_exceeds_policy")
    for source_path in source.rglob("*"):
        if source_path.is_file():
            contained(root, source_path)
            if source_path.resolve() != media and source_path.stat().st_size > policy["max_input_bytes"]:
                raise ValueError("loki_input_exceeds_policy")
    manifest = load_json(Path(__file__).with_name("source-manifest.json"))
    spec["code_version"] = manifest["source_commit"]
    spec["source_output_dir"] = str(root / "output")
    spec["source_data_dir"] = str(root / "data")
    if policy["features"] == "multimodal":
        spec["multimodal_runtime"] = multimodal_runtime(root, policy)
        if spec["multimodal_runtime"] is None:
            raise ValueError("loki_multimodal_setup_required")
    return spec


def verify_release():
    here = Path(__file__).resolve().parent
    manifest = load_json(here / "source-manifest.json")
    if not isinstance(manifest.get("version"), str) or not manifest["version"].strip():
        raise ValueError("loki_release_version_missing")
    for row in manifest["files"]:
        candidate = contained(here, row["source_path"])
        if hashlib.sha256(candidate.read_bytes()).hexdigest() != row["export_sha256"]:
            raise ValueError("loki_release_source_changed: " + row["source_path"])
    return manifest


def main(argv=None):
    os.environ["PYTHONIOENCODING"] = "utf-8"
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="Workspace-local loki.json; required except init")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("--directory", required=True)
    init.add_argument("--author-mode", choices=AUTHOR_MODES, default="current_codex")
    sub.add_parser("doctor")
    prep = sub.add_parser("prepare")
    prep.add_argument("--spec", required=True)
    for command in ("read", "submit", "remember", "memory", "status", "continuation", "draft"):
        child = sub.add_parser(command)
        child.add_argument("--job-root", required=True)
        child.add_argument("--expected-revision", required=True)
        field = {"read": "action", "submit": "response", "remember": "note"}.get(command)
        if field:
            child.add_argument("--" + field, required=True)
            if command == "submit":
                child.add_argument("--validate-only", action="store_true")
                child.add_argument("--include-read-summary", action="store_true")
            elif command == "read":
                child.add_argument("--include-read-summary", action="store_true")
        elif command == 'memory':
            child.add_argument("--query")
        elif command == 'continuation':
            child.add_argument('--read-id', required=True)
        elif command == 'draft':
            child.add_argument('--fields')
            child.add_argument('--receipt-only', action='store_true')
        elif command == 'status':
            child.add_argument('--include-read-summary', action='store_true')
    pack = sub.add_parser("export-pack")
    pack.add_argument("--job-root", required=True)
    pack.add_argument("--expected-revision", required=True)
    pack.add_argument("--output", required=True)
    imp = sub.add_parser("import-draft")
    imp.add_argument("--job-root", required=True)
    imp.add_argument("--expected-revision", required=True)
    imp.add_argument("--draft", required=True)
    imp.add_argument("--validate-only", action="store_true")
    exp = sub.add_parser("export")
    exp.add_argument("--report", required=True)
    exp.add_argument("--format", choices=("comment", "markers-csv", "fcpxml"), required=True)
    exp.add_argument("--output")
    args = parser.parse_args(argv)
    if args.command == "init":
        root = Path(args.directory).absolute()
        if root.exists() and any(root.iterdir()):
            raise ValueError("loki_init_requires_empty_directory")
        root.mkdir(parents=True, exist_ok=True)
        write_new(root / "loki.json", dict(DEFAULTS, author_mode=args.author_mode))
        (root / "base.md").write_text("", encoding="utf-8")
        (root / "work").mkdir()
        print(json.dumps({"config": str(root / "loki.json"), "workspace": str(root)}))
        return 0
    if not args.config:
        parser.error("--config <workspace/loki.json> is required")
    manifest = verify_release()
    root, work, policy = configuration(args.config)
    isolate(root, args.config)
    if args.command == "doctor":
        dependencies = ["numpy", "requests", "bs4", "PIL"]
        if policy["features"] == "multimodal":
            dependencies += ["torch", "transformers", "accelerate", "sherpa_onnx", "silero_vad", "Cryptodome"]
        missing = [name for name in dependencies if importlib.util.find_spec(name) is None]
        tools_ready = (root / ".loki-tools.json").is_file()
        model_ready, speech_ready, speech_error = False, False, None
        if policy["features"] == "multimodal" and policy["multimodal_runtime"] is not None:
            from pipeline.editorial_multimodal_navigation import _local_runtime_assets
            _, reason = _local_runtime_assets(multimodal_runtime(root, policy))
            model_ready = not reason
        if policy["features"] == "multimodal" and (root / ".loki-speech.json").is_file():
            try:
                from speech_setup import load_runtime
                load_runtime(root)
                speech_ready = True
            except (ValueError, OSError, ImportError) as error:
                speech_error = str(error)
        ready = not missing and (policy["features"] == "core" or tools_ready) and (
            policy["features"] != "multimodal" or model_ready and speech_ready)
        result = {"status": "ready" if ready else "setup_required", "version": manifest["version"], "source_commit": manifest["source_commit"],
                  "workspace": str(root), "network": "deny", "author": policy["author_mode"],
                  "model_transport": "disabled", "publish": "unavailable", "writer_language": policy["language"],
                  "missing_dependencies": missing, "features": policy["features"],
                  "media_tools_ready": tools_ready, "multimodal_model_ready": model_ready,
                  "speech_ready": speech_ready, "speech_error": speech_error,
                  "speech_verification": "assets_only_not_transcription" if speech_ready else None,
                  "embedding_device": multimodal_runtime(root, policy)["device"] if model_ready else None}
    else:
        from pipeline import editorial_current_conversation as current
        if args.command == "prepare":
            result = current.prepare(prepare_spec(root, work, policy, args.spec))
            result["writer_preferences"] = {"language": policy["language"]}
        elif args.command == "export":
            import exporters
            report_path = contained(root, args.report)
            out_path = contained(root, args.output) if args.output else None
            result = exporters.export_report(report_path, fmt=args.format, output_path=out_path)
        else:
            job = contained(root, args.job_root)
            if not job.is_relative_to(work):
                raise ValueError("loki_job_outside_work")
            saved_identity = job / "prepared.json"
            if saved_identity.is_file():
                try:
                    saved = json.loads(contained(root, saved_identity).read_text(encoding="utf-8-sig"))
                    author = saved["identity"]["author"]
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise ValueError("loki_job_author_mode_invalid") from error
                validate_author_mode(author, policy["author_mode"])
                if saved.get("source_ready_at") is not None and args.command not in ("status", "export-pack"):
                    if not os.environ.get("CODEX_THREAD_ID"):
                        raise ValueError("host_identity_required")
                    if os.environ["CODEX_THREAD_ID"] != author["thread_id"]:
                        raise ValueError("loki_handoff_identity_changed")
                    if "authoring_approved_at" in saved:
                        attempt = contained(root, saved["base_path"]).parent
                        if approved_start(root, attempt, saved["source_ready_at"]) != saved["authoring_approved_at"]:
                            raise ValueError("loki_handoff_identity_changed")
                        check_writer(root, attempt, author)
            if args.command == "export-pack":
                import exporters
                out_path = contained(root, args.output)
                result = exporters.export_web_pack(job, out_path, expected_revision=args.expected_revision)
            elif args.command == "import-draft":
                import exporters
                draft_path = contained(root, args.draft)
                if draft_path.stat().st_size > policy["max_input_bytes"]:
                    raise ValueError("loki_input_exceeds_policy")
                try:
                    result = exporters.import_web_draft(
                        job, draft_path, expected_revision=args.expected_revision,
                        validate_only=args.validate_only)
                except current.SubmissionRejected as error:
                    print(json.dumps(error.rejection, ensure_ascii=False, indent=2), file=sys.stderr)
                    return 2
            elif args.command == "memory":
                result = current.memory(job, expected_revision=args.expected_revision, query=args.query)
            elif args.command == 'continuation':
                result = current.continuation(job, read_id=args.read_id, expected_revision=args.expected_revision)
            elif args.command == 'draft':
                if args.receipt_only and not args.fields:
                    raise ValueError('draft_receipt_requires_fields')
                fields = None
                if args.fields:
                    path = contained(root, args.fields)
                    fields = load_json(path, policy['max_input_bytes'])
                result = current.draft(job, fields, expected_revision=args.expected_revision)
                if args.receipt_only:
                    result = {k: v for k, v in result.items() if k != 'draft'}
            elif args.command == 'status':
                status_kwargs = {"expected_revision": args.expected_revision}
                if args.include_read_summary:
                    status_kwargs["include_read_summary"] = True
                result = current.status(job, **status_kwargs)
            elif args.command == "submit":
                response = contained(root, args.response)
                if response.stat().st_size > policy["max_input_bytes"]:
                    raise ValueError("loki_input_exceeds_policy")
                try:
                    submit_kwargs = {"expected_revision": args.expected_revision}
                    if args.validate_only:
                        submit_kwargs["validate_only"] = True
                    if getattr(args, "include_read_summary", False):
                        submit_kwargs["include_read_summary"] = True
                    result = current.submit(job, response, **submit_kwargs)
                except current.SubmissionRejected as error:
                    print(json.dumps(error.rejection, ensure_ascii=False, indent=2), file=sys.stderr)
                    return 2
            else:
                field = "action" if args.command == "read" else "note"
                path = contained(root, getattr(args, field))
                if path.stat().st_size > policy["max_input_bytes"]:
                    raise ValueError("loki_input_exceeds_policy")
                value = load_json(path, policy["max_input_bytes"])
                operation = current.multimodal if args.command == "read" and isinstance(value, dict) and value.get("action") == "navigate_multimodal" else getattr(current, args.command)
                result = operation(job, value, expected_revision=args.expected_revision)
    if args.command == 'read':
        include_summary = bool(getattr(args, 'include_read_summary', False))
        print(current.cli_result_json(result, job_root=job,
                                      include_read_summary=include_summary), end='')
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, KeyError) as error:
        print(json.dumps({"status": "error", "error": str(error)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(2)
