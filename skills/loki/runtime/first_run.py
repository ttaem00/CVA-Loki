"""Start a public replay from a registered Loki plugin, using the host as author."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

sys.dont_write_bytecode = True

import install
import loki

HERE = Path(__file__).resolve().parent


def bootstrap(workspace, mode, device, *, installed_only=False):
    manifest = loki.verify_release()
    identity = install.digest(HERE / "source-manifest.json")
    if workspace is None and HERE.parts[-4:] == (".agents", "skills", "loki", "runtime"):
        if (HERE.parents[3] / "installation-result.json").is_file():
            workspace = HERE.parents[3]
    root = install.plain_path(workspace or Path.home() / "Loki" / (mode[8:] + "-" + identity[:12]))
    nested = HERE.is_relative_to(root)
    if root.is_relative_to(HERE) or (nested and HERE != root / ".agents/skills/loki/runtime"):
        raise ValueError("separate_workspace_required")
    result = install.plain_path(root / "installation-result.json")
    owner = install.plain_path(root / ".loki-install-owner.json")
    if not result.exists():
        if installed_only:
            raise ValueError("prepared_installation_required")
        if nested:
            raise ValueError("unowned_workspace_preserved")

        if root.exists() and any(root.iterdir()) and not owner.is_file():
            raise ValueError("unowned_workspace_preserved")
        setup = install.Installer(root)
        try:
            receipt = setup.install("setup", author_mode=mode, device=device)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise ValueError("setup_failed_" + setup.stage) from exc
        reused = False
    else:
        receipt = loki.load_json(result)
        reused = True

    env = install.plain_path(root / ".venv")
    python = install.plain_path(env / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    config = install.plain_path(root / "loki.json")


    pinned = loki.load_json(owner, 64000)
    expected = {"schema_version": install.OWNER_SCHEMA, "workspace": str(root),
                "environment": str(env), "source_identity": receipt["source_identity"]}
    if (pinned != expected or receipt["schema_version"] != "loki.installation-result.v1"
            or receipt["status"] != "PASS" or receipt["version"] != manifest["version"]
            or receipt["features"] != "multimodal" or receipt["workspace"] != str(root)
            or receipt.get("author_mode", "current_codex") != mode
            or receipt["config"] != str(config) or receipt["python"] != str(python)
            or not python.is_file() or not install.plain_path(env / "pyvenv.cfg").is_file()):
        raise ValueError("installation_changed_preserved")
    installed = install.plain_path(receipt["installed_runtime"])
    if (nested and (receipt["mode"] != "skill" or installed != HERE)
            or receipt["mode"] not in {"plugin", "skill", "setup"}
            or install.digest(install.plain_path(installed / "source-manifest.json")) != identity):
        raise ValueError("installation_runtime_changed_preserved")
    if receipt["mode"] == "setup" and receipt["source_identity"] != identity:
        bundle = installed.parent.parent.parent
        if (installed != bundle / "skills/loki/runtime" or
                install.digest(install.plain_path(bundle / "release-manifest.json")) != receipt["source_identity"]):
            raise ValueError("installation_source_changed_preserved")
    if device == "cpu" and (receipt["device_selection"]["selected"] != "cpu"
                            or receipt["device_selection"]["actual"] != "cpu"):
        raise ValueError("existing_installation_requires_separate_cpu_workspace")
    return root, python, config, manifest, reused


def command(python, *args, collector_thread=None):
    proc = subprocess.run([str(python), "-B", *map(str, args)], cwd=HERE,
                          encoding="utf-8", errors="replace", capture_output=True, env=command_environment(args[0], collector_thread))
    try:
        value = json.loads(proc.stderr if proc.returncode and not proc.stdout.strip() else proc.stdout)
    except ValueError:
        raise ValueError("command_no_valid_receipt") from None
    if not isinstance(value, dict):
        raise ValueError("command_invalid_receipt")
    if proc.returncode:
        raise ValueError(value.get("error", "command_failed"))
    return value


def command_environment(script, collector_thread=None):
    env = os.environ.copy()
    env.pop("LOKI_SOURCE_CALLER_DIR", None)
    if script == HERE / "source_acquire.py":
        env["LOKI_SOURCE_CALLER_DIR"] = str(Path.cwd())
        if collector_thread:
            env["CODEX_THREAD_ID"] = collector_thread
    return env


def prepared_source(root, config, reference, height, *, required):
    """Resolve one acquisition from its checkpoint, never from a caller-supplied path."""
    from source_acquire import source_folder
    _, work, policy = loki.configuration(config)
    video = reference.work_id
    folder = source_folder(root, work, video, max_input_bytes=policy["max_input_bytes"])
    checkpoint = loki.contained(root, folder / ".loki-source-preparation.json")
    if not required and not checkpoint.exists():
        return None
    state = loki.load_json(checkpoint)
    if not required and state.get("status") != "ready":
        return None
    attempt = loki.contained(root, state["attempt_directory"])
    if (state["status"] != "ready" or state["schema_version"] != "loki.public-source.v1"
            or state["vod"] != reference.url.rstrip("/") or state["video_no"] != video
            or state["height"] != height or attempt.parent != folder
            or not re.fullmatch(r"source-[a-f0-9]{12}", attempt.name)
            or (folder / ".loki-source.lock").exists()):
        raise ValueError("prepared_source_identity_changed")
    return loki.prepared_receipt(root, folder, state, attempt)[0]


def writer_outcome(events, owner, budget=None):
    """Surface host settlement independently of the existence of report files."""
    outcome = dict(status="unconfirmed")
    expected = {}
    if owner:
        request = loki.load_json(events.with_name("writer-request.json"))
        skill = str(Path(request["runtime"]).parent / "SKILL.md")
        expected = {
            "intent": budget, "resolution": dict(path=skill, digest=request["skill_sha256"],
                                                model=owner["actual_model"], effort="medium"),
            "thread": dict(thread_id=owner["thread_id"], model=owner["actual_model"], prior=0, effort="medium"),
            "dispatch": {}, "ack": dict(turn_id=owner["turn_id"]),
            "turn_started": dict(thread_id=owner["thread_id"], turn_id=owner["turn_id"], model=owner["actual_model"]),
            "user": dict(skill_match=True, path=skill), "turn_end": dict(turn_id=owner["turn_id"])}
    seen = set()
    try:
        with events.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.endswith("\n") or outcome["status"] in ("completed", "hold"):
                    return dict(status="unconfirmed")
                row = json.loads(line)
                kind = row["kind"]
                if kind in expected:
                    if kind in seen or not expected[kind].items() <= row.items():
                        return dict(status="unconfirmed")
                    if kind == "resolution":
                        if row["name"] not in ("loki", "loki:loki"):
                            return dict(status="unconfirmed")
                        expected["user"]["name"] = row["name"]
                    if kind == "dispatch" and seen != {"intent", "resolution", "thread"}:
                        return dict(status="unconfirmed")
                    if kind == "turn_end" and seen != expected.keys() - {"turn_end"}:
                        return dict(status="unconfirmed")
                    seen.add(kind)
                if kind == "turn_end":
                    outcome.update(turn_status=row["status"], usage=row["usage"])
                elif kind == "exit" and owner and row["status"] == "completed":
                    usage = row["usage"]
                    if (seen == expected.keys() and outcome["status"] == "unconfirmed"
                            and outcome.get("turn_status") == "completed" and outcome.get("usage") == usage
                            and 0 <= usage["cachedInputTokens"] <= usage["inputTokens"] <= 20_000_000
                            and 0 <= usage["reasoningOutputTokens"] <= usage["outputTokens"] <= 160_000
                            and usage["inputTokens"] and usage["outputTokens"]):
                        outcome["status"] = "completed"
                elif kind in ("hold", "unsettled"):
                    if kind == "unsettled":
                        outcome.update(status=kind, usage=row["usage"], unsettled=True)
                    elif not outcome.get("unsettled"):
                        outcome["status"] = kind
                    if re.fullmatch("codex_[a-z_]{1,80}", row.get("reason", "")):
                        outcome["reason"] = row["reason"]
    except (OSError, ValueError, KeyError, TypeError):
        return dict(status="unconfirmed")
    return outcome


def existing_author(root, template, cli, report, *, claiming=False):
    """Keep retries with the original writer, including while rendering is unsettled."""
    bound = loki.contained(root, template.with_name("author-spec.json"))
    spec = loki.load_json(template)
    _, work, _ = loki.configuration(cli[-1])
    job = loki.contained(root, work / spec["vod_info"]["video_no"] / "current-conversation" / spec["job_id"])
    prepared = loki.contained(root, job / "prepared.json")
    if claiming and "author" not in spec and (not prepared.exists() or (bound.exists() and not (job / "submission.json").exists())):
        return False
    if not (bound.exists() or prepared.exists() or "author" in spec):
        return False
    owner = loki.load_json(bound)["author"] if bound.exists() else spec.get("author")
    if "author" in spec and spec["author"] != owner:
        raise ValueError("author_changed_preserved")
    state = "not_submitted"
    if prepared.exists():
        saved = loki.load_json(prepared)
        if owner and owner != saved["identity"]["author"]:
            raise ValueError("author_changed_preserved")
        owner = saved["identity"]["author"]
        revision = saved["prepared_revision"]
        state = command(*cli, "status", "--job-root", job, "--expected-revision", revision)["submission_state"]
        report.update(job_root=str(job), prepared_revision=revision)
    if not loki.codex_identity_available(owner):
        raise ValueError("author_changed_preserved")
    report.update(status="resume_original_author" if state == "not_submitted" else "existing_submission",
                  owner_thread_id=owner["thread_id"], submission_state=state)
    if "authoring_approved_at" in report:
        report["writer_host"] = writer_outcome(loki.writer_events(root, template.parent), owner, report["authoring_budget"])
    if state == "not_submitted" and "authoring_approved_at" in report and "author" not in spec:
        if time.time() >= report["authoring_budget"]["deadline_unix"]:
            raise ValueError("authoring_window_elapsed")
        loki.check_writer(root, template.parent, owner, inspecting=True)
    if state == "terminal_record_present" and "authoring_approved_at" in report:
        from pipeline.evidence_world.contracts import digest
        from pipeline.report_artifact_family import validate_report_artifact_family
        accepted = loki.load_json(loki.contained(root, job / "submission.json"))
        result = loki.load_json(loki.contained(root, job / "submission-result.json"))
        raw = loki.contained(root, job / "response.raw.json")
        projection = loki.contained(root, job / "result.json")
        if (result.get("completion_state") != "authored" or result.get("status") != "new_normal_report_created"
                or accepted.get("author") != owner or accepted.get("prepared_revision") != revision
                or result.get("prepared_revision") != revision or not raw.is_file() or not projection.is_file()
                or accepted.get("raw_response_sha256") != result.get("raw_response_sha256")
                or install.digest(raw) != result.get("raw_response_sha256")
                or digest(json.loads(projection.read_bytes())) != result.get("result_sha256")):
            raise ValueError("writer_submission_unconfirmed")
        paths = [loki.contained(root, result["paths"][k]) for k in ("markdown", "html", "metadata")]
        if any(p.parent != job / "report" or not p.stat().st_size for p in paths):
            raise ValueError("writer_submission_unconfirmed")
        validate_report_artifact_family(*paths)
        report["report_html"] = str(paths[1])
        if report["writer_host"]["status"] != "completed":
            report["status"] = "writer_hold"
    if bound.exists():
        report["prepare_spec_path"] = str(bound)
    return True


def approval_time(root, attempt, ready, events):
    started = loki.approved_start(root, attempt, ready)
    if events.name != "writer-events.jsonl":

        with loki.contained(root, attempt / "writer-events.jsonl").open(encoding="utf-8") as rows:
            first = json.loads(rows.readline())
        if started is None or first["kind"] != "intent" or not loki.writer_budget(started).items() <= first.items():
            raise ValueError("writer_approval_mismatch")
    return started


def staged_writer(args, report, root, source, template, cli, request, reference, received):
    ready = source.get("source_ready_at")
    if type(ready) not in (int, float) or not 0 < ready <= time.time():
        raise ValueError("invalid_source_ready_at")
    sender = source.get("source_thread_sha256")
    attempt = template.parent
    approval = loki.contained(root, attempt / "writer-approval.json")
    events = loki.writer_events(root, attempt)
    handoff = dict(role="loki_writer", runtime=str(HERE), workspace=str(root), mode=args.mode,
                   vod=reference.url, entry="first_run.py --from-prepared")
    old = loki.load_json(request) if request.exists() else None
    legacy = old is not None and old.get("role") == "loki_writer"
    if (legacy or approval.exists() or events.exists() or events.name != "writer-events.jsonl"
            or (old is not None and template.with_name("author-spec.json").exists())):
        started = approval_time(root, attempt, ready, events)
        report["authoring_budget"] = loki.writer_budget(ready if started is None else started)
        if started is not None:
            report["authoring_approved_at"] = started
    if args.start_summary is not None and old is not None and (legacy or args.start_summary != install.digest(request)):
        raise ValueError("writer_approval_mismatch")
    if existing_author(root, template, cli, report, claiming=args.from_prepared):
        return
    if not isinstance(sender, str) or not re.fullmatch(r"[a-f0-9]{64}", sender):
        report.update(status="host_identity_required")
        return
    if not legacy:
        skill = install.plain_path(HERE.parent / "SKILL.md")
        staged = dict(schema_version="loki.writer-request.v2", **{k: handoff[k] for k in ("vod", "mode", "runtime")},
                      source_sha256=install.digest(loki.contained(root, attempt / "source-result.json")),
                      runtime_sha256=install.digest(HERE / "source-manifest.json"), skill_sha256=install.digest(skill))
        if old is None:
            if args.from_prepared or args.start_summary is not None or events.exists() or approval.exists():
                raise ValueError("writer_approval_required")
            loki.write_new(request, staged)
        elif old != staged:
            raise ValueError("loki_handoff_identity_changed")
        key = install.digest(request)
        report["request_sha256"] = key
        approved = "authoring_approved_at" in report
        if not approved and args.from_prepared:
            raise ValueError("writer_approval_required")
        if not approved and args.start_summary is None:
            report.update(status="awaiting_approval", choices=["요약 시작", "나중에 작성"])
            return
        if approved and time.time() >= report["authoring_budget"]["deadline_unix"]:
            raise ValueError("authoring_window_elapsed")
        if approved and not args.from_prepared and args.start_summary is None and not events.exists() and events.name != "writer-events.jsonl":
            report.update(status="resume_before_dispatch")
            return
        if args.start_summary is not None and not events.exists():
            if approved and events.name == "writer-events.jsonl":

                report.update(status="writer_already_requested")
                return
            if received < ready:
                raise ValueError("writer_approval_mismatch")
            loki.check_originals(root, source, template)
            if not approved:
                loki.write_new(approval, dict(request_sha256=key, authoring_approved_at=received))
                report.update(authoring_approved_at=received, authoring_budget=loki.writer_budget(received))
            handoff["authoring_budget"] = report["authoring_budget"]
            import writer_host
            report.update(stage="writer")
            writer = writer_host.run(handoff, skill, events)
            report.update(writer=writer)
            if (not existing_author(root, template, cli, report)
                    or report.get("status") != "existing_submission"
                    or report.get("owner_thread_id") != writer["thread_id"]
                    or report.get("submission_state") != "terminal_record_present"):
                raise ValueError("writer_submission_unconfirmed")
            report.update(status="completed")
            return
    if time.time() >= report["authoring_budget"]["deadline_unix"]:
        raise ValueError("authoring_window_elapsed")
    if legacy and old != dict(handoff, authoring_budget=report["authoring_budget"]):
        raise ValueError("loki_handoff_identity_changed")
    if not args.from_prepared:
        if not legacy and events.exists():
            report["writer_host"] = writer_outcome(events, None)
        report.update(status="writer_already_requested")
        return
    return sender


def collector_identified(args):
    if not args.thread_id or args.thread_id.strip().lower() in {"", "undefined", "unknown", "null", "none"}:
        return False
    if os.environ.get("CODEX_THREAD_ID") and os.environ["CODEX_THREAD_ID"] != args.thread_id:
        raise ValueError("collector_identity_changed")
    return True


def pending_summaries(args):
    """List unapproved jobs and confirmed pre-dispatch holds without opening an author."""
    root, _, config, _, _ = bootstrap(args.workspace, args.author_mode, args.device, installed_only=True)
    _, work, _ = loki.configuration(config)
    results = []
    for entry in sorted(work.iterdir()) if work.exists() else ():
        try:
            directory = loki.contained(root, entry)
            if not directory.is_dir():
                continue
            for folder in (directory, directory / ".loki-input" / directory.name):
                checkpoint = loki.contained(root, folder / ".loki-source-preparation.json")
                if not checkpoint.is_file():
                    continue
                state = loki.load_json(checkpoint)
                if state.get("status") != "ready" or state.get("video_no") != directory.name:
                    continue
                attempt = loki.contained(root, state["attempt_directory"])
                if attempt.parent != folder or not re.fullmatch("source-[a-f0-9]{12}", attempt.name):
                    continue
                request = loki.contained(root, attempt / "writer-request.json")
                if not request.is_file() or loki.contained(root, attempt / "author-spec.json").exists():
                    continue
                info = {}
                events = loki.writer_events(root, attempt)
                if events.exists():
                    continue
                if loki.contained(root, attempt / "writer-approval.json").exists():
                    approved = approval_time(root, attempt, state["source_ready_at"], events)
                    if events.name == "writer-events.jsonl" or time.time() >= loki.writer_budget(approved)["deadline_unix"]:
                        continue
                    info.update(status="resume_before_dispatch", authoring_approved_at=approved)
                elif events.name != "writer-events.jsonl":
                    continue
                item = loki.load_json(request, 64000)
                if (item.get("schema_version") != "loki.writer-request.v2" or item.get("vod") != state["vod"]
                        or item["runtime"] != str(HERE)):
                    continue
                source, spec = loki.prepared_receipt(root, folder, state, attempt)
                if ("author" in spec or not source["author_required"]
                        or install.digest(attempt / "source-result.json") != item["source_sha256"]):
                    continue
                results.append(dict(video_no=directory.name, title=spec["vod_info"].get("title", ""),
                                    vod=state["vod"], mode=item["mode"], source_ready_at=source["source_ready_at"],
                                    request_sha256=install.digest(request), **info))
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            continue
    return results


def run(args, report):
    received = time.time()
    if sys.version_info < (3, 11):
        raise ValueError("python_3_11_or_newer_required")
    from pipeline.source_platforms import resolve_source
    if args.pending:
        if args.author_mode != "current_codex" or args.vod:
            raise ValueError("pending_requires_codex_workspace")
        report.update(status="pending_summaries", pending=pending_summaries(args))
        return
    if not args.vod:
        raise ValueError("vod_required")
    reference = resolve_source(args.vod)
    split = args.source_only or args.from_prepared or args.start_summary is not None
    if split and args.author_mode != "current_codex":
        raise ValueError("handoff_requires_current_codex")
    if args.source_only:
        if not collector_identified(args):
            report.update(status="host_identity_required")
            return
    report.update(stage="install", video_no=reference.work_id)
    root, python, config, manifest, reused = bootstrap(args.workspace, args.author_mode, args.device, installed_only=split and not args.source_only)
    report.update(stage="doctor", workspace=str(root), python=str(python), runtime=str(HERE),
                  version=manifest["version"], reused_installation=reused)
    cli = (python, HERE / "loki.py", "--config", config)
    check = command(*cli, "doctor")
    if (check["status"] != "ready" or check["version"] != manifest["version"]
            or check["source_commit"] != manifest["source_commit"] or check["workspace"] != str(root)
            or check["author"] != args.author_mode or check["network"] != "deny"
            or (args.device == "cpu" and check["embedding_device"] != "cpu")
            or not all(check[k] is True for k in ("media_tools_ready", "multimodal_model_ready", "speech_ready"))):
        raise ValueError("installation_not_ready")
    if args.setup_only:
        report.update(status="installed")
        return
    report.update(stage="source")
    height = {"lite": 360, "normal": 480, "full": 720}[args.mode]
    implicit = not split and args.author_mode == "current_codex"
    source = prepared_source(root, config, reference, height, required=split and not args.source_only) if split or implicit else None
    if implicit and source is None:
        if not collector_identified(args):
            report.update(status="host_identity_required")
            return


    mode_args = ("--mode", args.mode)
    if args.source_only and source is not None and "source_ready_at" not in source:
        if "execution_mode" not in source and args.mode == "normal":
            mode_args = ()
        template = loki.contained(root, source["prepare_spec_path"])
        if existing_author(root, template, cli, report):
            return
        source = None
    if source is None:
        source = command(python, HERE / "source_acquire.py", "--workspace", root, "--vod", reference.url,
                         *mode_args, "--height", height,
                         collector_thread=args.thread_id if args.source_only or implicit else None)
    if (source["status"] != "ready" or source["workspace"] != str(root)
            or source["video_no"] != reference.work_id or source.get("execution_mode", "normal") != args.mode
            or source["author_required"] is not (args.author_mode == "current_codex")):
        raise ValueError("source_receipt_mismatch")
    template = loki.contained(root, source["prepare_spec_path"])
    request = loki.contained(root, template.with_name("writer-request.json"))


    if implicit and "source_ready_at" in source:
        split = True
    if not split and request.exists():
        raise ValueError("independent_writer_required")
    report.update(stage="author", prepare_spec_path=str(template))
    for name in ("optional_chat", "optional_clips", "optional_timeline_comments"):
        row = source.get(name) or {}
        report[name] = {k: row[k] for k in (
            "status", "acquisition_status", "message_count", "clip_count", "comment_count", "error_code") if k in row}
    for name in ("source_ready_at", "reused", "source_calls"):
        if name in source:
            report[name] = source[name]
    if split:
        sender = staged_writer(args, report, root, source, template, cli, request, reference, received)
        if sender is None:
            return
    if source["author_required"]:
        author = dict(thread_id=args.thread_id, turn_id=args.turn_id, actual_model=args.actual_model)
        if not loki.codex_identity_available(author):
            report.update(status="host_identity_required")
            return
        spec = loki.load_json(template)
        if "author" in spec and spec["author"] != author:
            raise ValueError("author_changed_preserved")
        if args.from_prepared:
            observed = os.environ.get("CODEX_THREAD_ID")
            if not observed:
                report.update(status="host_identity_required")
                return
            if (observed != args.thread_id
                    or os.environ.get("CODEX_TURN_ID", args.turn_id) != args.turn_id
                    or sender == hashlib.sha256(args.thread_id.encode()).hexdigest()):
                raise ValueError("independent_writer_required")
            spec.update(authoring_minutes=90, source_ready_at=source["source_ready_at"])
            if "authoring_approved_at" in report:
                if not template.with_name("author-spec.json").exists():
                    loki.check_writer(root, template.parent, author)
                spec["authoring_approved_at"] = report["authoring_approved_at"]
        spec["author"] = author
        bound = loki.contained(root, template.with_name("author-spec.json"))
        if not bound.exists():
            if args.from_prepared:
                loki.check_originals(root, source, template)
            loki.write_new(bound, spec)
        else:
            original = loki.load_json(bound)
            prior = original["author"]
            if (not loki.codex_identity_available(prior) or original != dict(spec, author=prior)
                    or prior["thread_id"] != args.thread_id
                    or prior["actual_model"] != args.actual_model):
                raise ValueError("author_changed_preserved")
            if prior["turn_id"] != args.turn_id:
                report.update(status="resume_original_author", prepare_spec_path=str(bound))
                return
        template = bound
    report.update(stage="prepare", prepare_spec_path=str(template))
    job = command(*cli, "prepare", "--spec", template)
    report.update(status="ready_for_author", **{k: job[k] for k in
                  ("job_root", "prepared_revision", "author_input_path", "base_revision",
                   "author_input_sha256", "world_revision", "source_id")})
    if "authoring_time" in job:
        report["authoring_time"] = job["authoring_time"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vod")
    parser.add_argument("--workspace")
    parser.add_argument("--author-mode", choices=loki.AUTHOR_MODES, default="current_codex")
    parser.add_argument("--mode", choices=("lite", "normal", "full"), default="normal")
    parser.add_argument("--device", choices=("auto", "cpu"), default="auto")
    stage = parser.add_mutually_exclusive_group()
    stage.add_argument("--setup-only", action="store_true")
    stage.add_argument("--source-only", action="store_true")
    stage.add_argument("--pending", action="store_true")
    stage.add_argument("--from-prepared", action="store_true")
    stage.add_argument("--start-summary", metavar="REQUEST_SHA256")
    parser.add_argument("--thread-id", default=os.environ.get("CODEX_THREAD_ID"))
    parser.add_argument("--turn-id", default=os.environ.get("CODEX_TURN_ID"))
    parser.add_argument("--actual-model")
    args = parser.parse_args(argv)
    report = dict(status="FAIL", stage="preflight")
    try:
        run(args, report)
    except (KeyError, TypeError, AttributeError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        report["status"] = "FAIL"
        code = str(exc)
        report["error"] = code if re.fullmatch(r"[a-zA-Z0-9_]{1,96}", code) else type(exc).__name__
    print(json.dumps(report))
    return 1 if report["status"] == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
