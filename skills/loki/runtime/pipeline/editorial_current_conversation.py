"""Prepared-source authoring by the current conversation, without a transport.

prepare/read/submit are local adapters, not provider calls. Submit creates a new
owned report family; manager save and public publication remain separate actions.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right

from copy import deepcopy

import hashlib

import json

import os

from pathlib import Path

import re

import subprocess

import sys

import time

from .loki_version_policy import uses_loki_308_profile

from .evidence_world.contracts import (
    EvidenceError, SourcePolicy, canonical_json, digest, file_hash, native_path, scoped_path_resolver,
)

from .evidence_world.index import build_lock

from .evidence_world.records import assert_asset_fresh

from .evidence_world.service import EvidenceWorldService

from .editorial_production_job import (
    bind_current_conversation_job, current_conversation_job_binding,
    current_conversation_author_owner,
)

SCHEMA = "chzz.current_conversation_prepared.v1"

_CONTEXT_NOTE_FIELDS = {
    'question_id': 'string: the question being tracked',
    'text': 'string: a working hypothesis, not original evidence',
    'read_ids': 'nonempty distinct list of actual read_id values returned by this job',
}

_QUICK_CONTRACT = dict(
    required_fields=[
        'base_revision', 'summary', 'summary_evidence_refs',
        'ranges', 'points', 'stories', 'proposals',
        'group_outcomes', 'unresolved_questions',
    ],
    id_rules='Unique IDs: ranges=r1.., points=p1.., stories=s1.. Copy exact e<N> from exact [start_sec,end_sec,text] order match, stt_citation_refs, or duplicate_stt_record_refs (never guess first duplicate); cite chat as chat-original:<record_id>.',
    alignment_rules=('story_beats lie inside proposal source_spans and cite refs in those spans. '
                     'Each source span [start_sec, end_sec] stays within covered native D1 bounds (contiguous D1 may join; '
                     'split across unmapped/omitted gaps), and assigned playback cues must overlap positively '
                     '(span.start_sec < cue.end_sec and cue.start_sec < span.end_sec). Keep distant premises in '
                     'Story.used_evidence_ids or Point.evidence_refs. Point-only and Point-free Highlights are valid. '
                     'D1 omits parent_id; D2 requires valid parent_id and content; Point.d2_ref cites D2. '
                     'Stories match points 1:1 in order by point_ref. estimated_edited_duration={min_sec,max_sec,category:"short"|"medium"|"long"}. '
                     'group_outcomes covers broadcast_flow_context.inputs[].ref. If multimodal_final_review is ready and unused, '
                     'set multimodal_decision={"decision":"defer","reason":"..."}. Original-anchored ranges use only start_evidence_ref and end_evidence_ref.'),
    editorial_principles=('Preserve entertainment and exchanges regardless of clip length. Keep supported smaller exchanges '
                          'when a broader interpretation fails. Check distant premises, purpose and counterevidence. '
                          'Before submitting, scan the D2 gaps across the broadcast and check the originals '
                          'for real activity in large gaps. Confirm uncertain names in the source or use roles. '
                          'Reconcile working notes before submitting.'),
    revision_rules='Set JSON base_revision from prepare.base_revision. Use prepare.prepared_revision only for CLI --expected-revision.',
    image_example="Optional ranges[].image or proposals[].image = {frame_ref, alt, caption}. Use an inspected frame inside that range or span and describe what it shows.",
    minimal_skeleton=dict(
        base_revision='<prepare.base_revision>',
        summary='A later reply changes the initial claim.',
        summary_evidence_refs=['e1', 'e3'],
        ranges=[
            dict(id='r1', level='D1', title='Conversation', content='A claim and a later reply.',
                 start_evidence_ref='e1', end_evidence_ref='e3', evidence_refs=['e1', 'e3']),
            dict(id='r2', level='D2', parent_id='r1', title='Reply', content='The later reply changes the claim.',
                 start_evidence_ref='e3', end_evidence_ref='e3', evidence_refs=['e3']),
        ],
        points=[dict(id='p1', title='Quiet reply', content='The reply contradicts the claim.',
                     d2_ref='r2', start_evidence_ref='e3', evidence_refs=['e3'])],
        stories=[dict(story_ref='s1', point_ref='p1', title='Quiet reply', why_notable='The claim changes.',
                      used_evidence_ids=['e3'], roles=dict(setup=[], performance=[], event=['e3'], reaction=[], result=[]))],
        proposals=[dict(story_refs=['s1'], point_refs=['p1'], title='Reply', story_summary='A quiet rebuttal.',
                        selection_reason='The reply changes the earlier claim.',
                        source_spans=[dict(start_sec=10, end_sec=12, story_roles=['conversation'],
                                           evidence_refs=['e3'], reason='The actual reply.')],
                        story_beats=[dict(role='core_event', span_indexes=[0], evidence_refs=['e3'], reason='The reply.')],
                        estimated_edited_duration=dict(min_sec=2, max_sec=2, category='short'),
                        missing_information=[], uncertainties=[])],
        group_outcomes=[dict(flow_refs=['broadcast'], range_refs=['r1', 'r2'], terminal_state='represented',
                             reason='The map covers the claim and reply.', evidence_refs=['e1', 'e3'])],
        unresolved_questions=[],
    ),
    tool_examples={
        'envelope': {
            'schema_version': 'ew.tool.v1',
            'source_id': '<author_input.source_id>',
            'world_revision': '<author_input.world_revision>',
            'question_id': '<your_question_id>',
            'action': '<action>',
            'args': {},
        },
        'read_evidence': {'intervals_sec': [[0, 120], [1800, 1920]], 'families': ['stt', 'chat'], 'context_cues': 2, 'max_bytes': 16000},
        'search_evidence': {'query': {'text': '<topic keywords>', 'families': ['stt']}},
        'browse_evidence': {'view': 'coverage', 'order': 'chronological'},
        'remember': {'question_id': '<your_question_id>', 'text': '<hypothesis>', 'read_ids': ['<returned read_id>']},
        'read_frames': {'start_sec': 120, 'duration_sec': 10, 'inspection_mode': 'scene'},
        'continuation_cli': 'continuation --job-root <job> --expected-revision <rev> --read-id <returned read_id>',
    },
)

class SubmissionRejected(ValueError):
    """A repairable validation failure, with the original error code intact."""
    def __init__(self, rejection):
        super().__init__(rejection['error'])
        self.rejection = rejection

def _json(path):
    raw = native_path(path).read_bytes()
    value = json.loads(raw.decode("utf-8-sig"))
    if raw != native_path(path).read_bytes():
        raise ValueError("current_conversation_input_changed_during_read")
    return value, hashlib.sha256(raw).hexdigest()

def _create(path, value):
    path = native_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = value if isinstance(value, bytes) else (canonical_json(value) + "\n").encode("utf-8")
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError("current_conversation_immutable_artifact_changed")
        return
    with path.open("xb") as stream:
        stream.write(data)

def _code_hashes(prompt_path=None):
    files = [Path(__file__).with_name(name) for name in (
        "editorial_current_conversation.py", "editorial_current_sources.py",
        "editorial_full_author.py", "editorial_production_job.py",
        "editorial_supplemental_sources.py", "editorial_embedding_index.py",
        "editorial_context_author.py", "editorial_signal_scoring.py", "highlight_prompt_assets.py")]
    files.append(Path(prompt_path) if prompt_path is not None else
        Path(__file__).resolve().parents[1] / 'prompts/highlight/editorial_full_author_302.md')
    navigation = Path(__file__).with_name('editorial_multimodal_navigation.py')
    if navigation.is_file():
        files.append(navigation)
    files.extend(path for name in ('service.py', 'prior_summaries.py', 'vector_clusters.py', 'pageindex_tree.py', 'cluster_navigation.py')
                 if (path := Path(__file__).with_name('evidence_world') / name).is_file())
    return {str(p): file_hash(p) for p in files}

def _mint(prepared):
    i = prepared["identity"]
    return bind_current_conversation_job(work_root=i["work_root"], run_root=i["run_root"],
        video_no=i["video_no"], source_assets=i["source_assets"], job_id=i["job_id"],
        code_version=i["code_version"], base_revision=i["base_revision"], author=i["author"],
        selected_pipeline=i["selected_pipeline"])

_VERIFIED_WIRE_HINTS_SEAL: dict[str, tuple[str | None, bool, str | None]] = {}

def _prepared_stat(root: Path):
    try:
        st = (root / "prepared.json").stat()
        return (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None

def _remember_wire_hints_seal(root: Path, prepared: dict) -> None:
    resolved = native_path(root).resolve()
    key = str(resolved)
    if key in _VERIFIED_WIRE_HINTS_SEAL:
        _VERIFIED_WIRE_HINTS_SEAL.pop(key, None)
    elif len(_VERIFIED_WIRE_HINTS_SEAL) >= 16:
        _VERIFIED_WIRE_HINTS_SEAL.pop(next(iter(_VERIFIED_WIRE_HINTS_SEAL)), None)
    _VERIFIED_WIRE_HINTS_SEAL[key] = (
        prepared.get("prepared_revision"),
        "wire_read_hints_sha256" in prepared,
        prepared.get("wire_read_hints_sha256"),
        _prepared_stat(resolved),
    )

def _load(job_root):
    root = native_path(job_root).resolve()
    prepared, _ = _json(root / "prepared.json")
    body = {k: v for k, v in prepared.items() if k != "prepared_revision"}
    if (prepared.get("schema_version") != SCHEMA or digest(body) != prepared.get("prepared_revision")
            or native_path(prepared["identity"]["run_root"]).resolve() != root
            or not (root / 'author-input.json').is_file()
            or file_hash(root / 'author-input.json') != prepared.get('input_sha256')):
        raise ValueError("current_conversation_prepared_changed")
    if file_hash(prepared["base_path"]) != prepared["identity"]["base_revision"]:
        raise ValueError("current_conversation_base_changed")
    job = _mint(prepared)
    if current_conversation_job_binding(job) != prepared["identity"]:
        raise ValueError("current_conversation_identity_changed")
    if digest(prepared["source"]) != prepared["source_sha256"]:
        raise ValueError("current_conversation_native_snapshot_changed")
    if prepared.get('authoring_time'):
        _authoring_time(root, prepared)
    for artifact in prepared.get("orientation_artifacts", []):
        if file_hash(artifact["path"]) != artifact["sha256"]:
            raise ValueError("current_conversation_orientation_changed")
    for asset in prepared.get('source_bundle', {}).get('frozen_assets', []):
        if asset['family'] != 'media' and file_hash(asset['path']) != asset['sha256']:
            raise ValueError('current_conversation_support_source_changed')
    from .live_vod_chat import is_bound_chat, descriptor_status
    for asset in prepared['identity']['source_assets']:
        if asset['family'] == 'chat' and is_bound_chat(asset['path']):
            descriptor_status(asset['path'])
    from .evidence_world.contracts import AssetBinding
    assert_asset_fresh(AssetBinding(**prepared["source"]["asset"]))
    _remember_wire_hints_seal(root, prepared)
    return root, prepared, job

def _service(root, prepared):
    manifest, sha = _json(prepared["world_manifest_path"])
    if sha != prepared["world_manifest_sha256"] or manifest["world_revision"] != prepared["world_revision"]:
        raise ValueError("current_conversation_world_changed")
    frozen_assets = prepared["identity"].get("source_assets", []) + prepared.get(
        "source_bundle", {}).get("frozen_assets", [])
    has_frozen_audio = any(asset["family"] in {"audio_features", "audio_events"}
                           for asset in frozen_assets)
    service = EvidenceWorldService(root=native_path(prepared["world_manifest_path"]).parent,
        manifest=manifest, run_root=root / "source-reads",
        owner=current_conversation_author_owner(prepared["identity"]["author"]),
        sealed_optional_audio=not has_frozen_audio)


    service.configure_read(prepared.get('read_page_policy', 'family_serial_v1'))
    for asset in service.assets.values():
        assert_asset_fresh(asset)
    features = prepared.get('navigation_features')
    service.configure_retrieval(prepared.get('retrieval'), search_mode=prepared.get('search_mode', 'lexical'),
        **(dict(runtime=prepared.get('multimodal_runtime'), index_root=features['index_root'],
                query_root=features['query_root']) if features else {}))
    service.configure_hierarchy(prepared.get('hierarchy'))
    if features and features.get('cluster_reader'):
        service.configure_cluster_reader(features['cluster_reader'],defer_details=True)
    if prepared.get('summary_hints'):
        service.configure_summary_hints(**{k:v for k,v in prepared['summary_hints'].items() if k != 'profile'})
    if prepared.get('prior_summaries'):
        service.configure_prior_summaries(prepared['prior_summaries'])
    return service

def _orientation_binding(value, path, source, source_dir):
    """Check same-source context without turning a prior judgment into authority."""
    binding = value.get("binding") or value.get("native_timing") or {}
    existing_source = value.get("source")
    if isinstance(existing_source, dict) and isinstance(existing_source.get("asset"), dict):
        asset = existing_source["asset"]
        binding = dict(source_id=asset.get("source_id"), stt_sha256=asset.get("bytes_sha256"),
            clock_sha256=digest(asset.get("clock_authority")), source_revision=existing_source.get("sha256"))
        if (str(value.get("video_no", source["asset"]["video_no"])) != source["asset"]["video_no"]
                or not isinstance(value.get("packet"), dict)):
            raise ValueError("current_conversation_normal_input_source_mismatch")
    if isinstance(value.get("source_material"), dict):
        binding = value["source_material"].get("source") or binding
    if not isinstance(binding, dict):
        raise ValueError("current_conversation_orientation_binding_shape")
    if binding.get("source_id") is not None and binding["source_id"] != source["asset"]["source_id"]:
        raise ValueError("current_conversation_orientation_wrong_source")
    stt_sha = binding.get("stt_sha256") or (binding.get("source_revision")
        if "native_timing" in value or "source_material" in value else None)
    if stt_sha is not None and stt_sha != source["asset"]["bytes_sha256"]:
        raise ValueError("current_conversation_orientation_wrong_transcript")
    if binding.get("clock_sha256") is not None and binding["clock_sha256"] != digest(source["asset"]["clock_authority"]):
        raise ValueError("current_conversation_orientation_wrong_clock")
    if not native_path(path).resolve().is_relative_to(source_dir) and (
            binding.get("source_id") != source["asset"]["source_id"] or stt_sha is None):
        raise ValueError("current_conversation_orientation_source_binding_required")
    return dict(source_id=source["asset"]["source_id"], stt_sha256=source["asset"]["bytes_sha256"],
        clock_sha256=digest(source["asset"]["clock_authority"]),
        original_binding=deepcopy(binding), prior_world_revision_is_not_current_read_receipt=True)

def _check_approval_window(approved):
    if approved is not None and not approved <= time.time() < approved + 90 * 60:
        raise ValueError("authoring_window_elapsed")

def prepare(spec):
    """Refresh public support into this job; reuse STT without ASR or model calls."""
    from .editorial_full_author import build_broadcast_flow_context, full_source_context, RESPONSE_FIELDS, OPTIONAL_RESPONSE_FIELDS
    from .models import VODInfo
    required = {"vod_info", "work_root", "source_work_dir", "srt_path", "base_path", "job_id",
                "code_version", "author"}
    if (not isinstance(spec, dict) or not required <= set(spec)
            or set(spec) - required - {"summary_pipeline_version", "packet_path", "orientation_paths", "hierarchy", "navigation_path", "media_path", "multimodal_runtime", "summary_hints", "prior_summaries", "source_output_dir", "source_data_dir", "retrieval", "read_page_policy", "search_mode", "authoring_minutes", "signal_priority_profile", "source_snapshot", "author_prompt_profile", "feature_profile", "read_index_root", "execution_mode", "source_ready_at", "authoring_approved_at"}):
        raise ValueError("current_conversation_prepare_spec_shape")
    from .editorial_current_sources import EXECUTION_MODES, MODE_DEFAULT_AUTHORING_MINUTES
    execution_mode = spec.get('execution_mode')
    if 'execution_mode' in spec and (not isinstance(execution_mode, str) or execution_mode not in EXECUTION_MODES):
        raise ValueError('current_conversation_execution_mode_invalid')
    minutes = spec.get('authoring_minutes')
    if 'authoring_minutes' in spec and (type(minutes) is not int or minutes <= 0):
        raise ValueError('current_conversation_authoring_minutes_must_be_positive_integer')
    ready = spec.get("source_ready_at")
    if "source_ready_at" in spec and (type(ready) not in (int, float) or not 0 < ready <= time.time()
                                      or minutes != 90):
        raise ValueError("current_conversation_source_ready_time_invalid")
    approved = spec.get("authoring_approved_at")
    if "authoring_approved_at" in spec and (ready is None or type(approved) not in (int, float)
                                              or not ready <= approved <= time.time()):
        raise ValueError("current_conversation_authoring_approval_invalid")
    spec_sha256 = digest(spec)
    if minutes is None and execution_mode is not None:
        minutes = MODE_DEFAULT_AUTHORING_MINUTES[execution_mode]
    vod = VODInfo(**spec["vod_info"])
    video = str(vod.video_no)
    source_dir = native_path(spec["source_work_dir"]).resolve()
    work = native_path(spec["work_root"]).resolve()
    if not source_dir.is_relative_to(work / video):
        raise ValueError("current_conversation_source_outside_vod")

    if (not isinstance(spec["job_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}", spec["job_id"])):
        raise ValueError("current_conversation_job_id_path_invalid")
    root = (work / video / "current-conversation" / spec["job_id"]).resolve()
    if not root.is_relative_to((work / video).resolve()):
        raise ValueError("current_conversation_job_root_outside_vod")


    from .utils import stable_artifact_key, validate_artifact_path_budget
    validate_artifact_path_budget(root / "report", stable_artifact_key(video, "00000000"),
        suffixes=(".md", ".html", ".metadata.json", ".md.part", ".html.part", ".metadata.json.part"))
    base = native_path(spec["base_path"]).resolve()
    base_revision = file_hash(base)
    with build_lock(root):
        if (root / "prepared.json").exists():
            _, saved, _ = _load(root)
            if saved["spec_sha256"] != spec_sha256:
                raise ValueError("current_conversation_prepare_identity_changed")
            return _prepare_receipt(root, saved)
        _check_approval_window(approved)
        source_binding = {}
        if vod.source_platform != "chzzk" or video.startswith(("youtube-", "soop-")):
            from .source_platforms import source_from_fields
            reference = source_from_fields(video, vod.source_platform, vod.source_id, vod.source_url)
            if (reference.work_id != video or reference.platform != vod.source_platform
                    or not vod.source_id or not vod.source_url):
                raise ValueError("current_conversation_source_work_identity_mismatch")
            source_binding = dict(source_platform=reference.platform, source_native_id=reference.native_id)
        author_owner = current_conversation_author_owner(spec["author"])
        preparation_started = time.time()
        from .loki_version_policy import current_pipeline, new_job_defaults, select_new_pipeline
        selected_pipeline = select_new_pipeline(spec.get("summary_pipeline_version", "latest"))
        spec = dict(spec)
        requested_feature_profile = spec.get('feature_profile')
        for key, value in new_job_defaults(selected_pipeline).items():
            spec.setdefault(key, value)
        from .editorial_current_sources import NAVIGATION_PROFILE
        feature_profile = spec.get('feature_profile')
        if feature_profile is not None and feature_profile != NAVIGATION_PROFILE:
            raise ValueError('current_conversation_feature_profile')
        if 'read_index_root' in spec:
            if (feature_profile != NAVIGATION_PROFILE or not isinstance(spec['read_index_root'], str)
                    or not spec['read_index_root'].strip()):
                raise ValueError('current_conversation_read_index_root_invalid')
            read_root = native_path(spec['read_index_root']).resolve()
            if (read_root.name != 'embedding-index'
                    or not read_root.is_relative_to(source_dir / 'current-conversation')
                    or read_root.is_relative_to(root)):
                raise ValueError('current_conversation_read_index_root_outside_source')
        if 'source_data_dir' in spec and spec['source_data_dir'] is not None:
            if not isinstance(spec['source_data_dir'], str) or not spec['source_data_dir'].strip():
                raise ValueError('current_conversation_source_data_dir_invalid')
        from .highlight_prompt_assets import load_full_author_prompt
        prompt_asset = load_full_author_prompt(spec.get('author_prompt_profile'),
            chronological_overview=selected_pipeline == current_pipeline())
        if spec.get('signal_priority_profile') is not None:
            from .editorial_context_author import SIGNAL_PRIORITY_PROFILE
            if spec['signal_priority_profile'] != SIGNAL_PRIORITY_PROFILE:
                raise ValueError('unknown_signal_priority_profile')
        from .evidence_world.read_pages import POLICIES
        read_page_policy = spec.get('read_page_policy', 'balanced_compact_v1')
        if not isinstance(read_page_policy, str) or read_page_policy not in POLICIES:
            raise ValueError('unknown_read_page_policy')
        search_mode = spec.get('search_mode', 'lexical')
        if not isinstance(search_mode, str) or search_mode not in {'lexical', 'hybrid_branch_v1', 'hybrid_dbsf_v1'}:
            raise ValueError('unsupported_default_search_mode')
        if not vod.duration or vod.duration <= 0:
            raise ValueError("current_conversation_duration_required")
        from .vod.process import _prepare_current_conversation_sources
        snapshot = None
        if 'source_snapshot' in spec:
            from .editorial_current_sources import frozen_source_snapshot
            sources, snapshot = frozen_source_snapshot(spec, source_dir=source_dir, root=root)
        else:
            sources = _prepare_current_conversation_sources(vod=vod, spec=spec, source_dir=source_dir,
                root=root, work=work, selected_pipeline=selected_pipeline)
        chunks, source, prepared_media_path, chat_source_path, comment_dir, clip_path = sources
        _create(root / "source-identity.json", spec["vod_info"])
        service = EvidenceWorldService.prepare(video_no=video, srt_path=spec["srt_path"],
            source_work_dir=source_dir, cache_root=root / "evidence-world-cache",
            run_root=root / "source-reads", duration_sec=vod.duration,
            policy=SourcePolicy(allowed_families=("stt", "chat", "clip", "audio_features"), required_families=("stt",)),
            owner=author_owner, clip_source_path=clip_path,
            chat_source_path=chat_source_path, **source_binding)
        service.configure_read(read_page_policy)
        service.configure_hierarchy(spec.get('hierarchy'))
        from .evidence_world.summary_hints import vod_hint_configuration
        requested_hints = spec.get('summary_hints')
        summary_hints = (deepcopy(requested_hints) if requested_hints is not None
                         else vod_hint_configuration(spec['srt_path'], video, vod.duration,
                                                     optional=uses_loki_308_profile(selected_pipeline)))
        if summary_hints:
            try:
                service.configure_summary_hints(**{k:v for k,v in summary_hints.items() if k != 'profile'})
            except EvidenceError as error:


                if (not uses_loki_308_profile(selected_pipeline) or requested_hints is not None
                        or str(error) != 'loom_hints_node_unavailable'):
                    raise
                summary_hints = None
        from .evidence_world.prior_summaries import build_prior_summary_catalog, validate_catalog
        requested_prior = spec.get('prior_summaries')
        if requested_prior is False:
            prior_summaries_catalog = None
        elif requested_prior is not None:
            prior_summaries_catalog = validate_catalog(deepcopy(requested_prior), current_video_no=video)
        else:
            prior_roots = [r for r in (spec.get('source_output_dir'), work.parent / 'output', work) if r]
            prior_summaries_catalog = build_prior_summary_catalog(
                current_video_no=video,
                channel_id=vod.channel_id,
                channel_name=vod.channel_name,
                source_platform=vod.source_platform,
                current_start_ms=vod.broadcast_start_at or vod.publish_date,
                current_date=vod.publish_date,
                search_roots=prior_roots,
            )
        if prior_summaries_catalog is not None:
            service.configure_prior_summaries(prior_summaries_catalog)
        assets = [dict(family=a.family, path=a.source_locator["path"], sha256=a.bytes_sha256)
                  for a in service.assets.values() if a.bytes_sha256 is not None]
        assets.append(dict(family="metadata", path=str(root / "source-identity.json"),
                           sha256=file_hash(root / "source-identity.json")))
        job = bind_current_conversation_job(work_root=work, run_root=root, video_no=video,
            source_assets=assets, job_id=spec["job_id"], code_version=spec["code_version"],
            base_revision=base_revision, author=spec["author"], selected_pipeline=selected_pipeline)
        identity = current_conversation_job_binding(job)
        orientation_artifacts, orientations = [], []
        from .editorial_current_sources import prepare_sources
        bundle = prepare_sources(service=service, source_dir=source_dir, vod=vod,
                                 base_path=base, chunks=chunks, comment_source_dir=comment_dir,
                                 data_dir=spec.get("source_data_dir"))
        media = None
        media_path = prepared_media_path
        if media_path:
            media_path = native_path(media_path).resolve()
            if not media_path.is_relative_to(source_dir):
                raise ValueError('current_conversation_media_outside_source')
            media_sha = None
            if snapshot is not None:
                frozen_media = snapshot.get('media_source')
                if not frozen_media or native_path(frozen_media['path']).resolve() != media_path:
                    raise ValueError('current_conversation_snapshot_media_changed')
                from .live_original_vod_archive import resolve_saved_original
                if resolve_saved_original(media_path, video_no=video, work_dir=work,
                        expected_sha256=frozen_media['sha256']) is not None:
                    media_sha = frozen_media['sha256']
            if media_sha is None:
                if not media_path.is_file():
                    raise ValueError('current_conversation_media_outside_source')
                media_sha = file_hash(media_path)
            media = dict(path=str(media_path), sha256=media_sha)
            bundle['frozen_assets'].append(dict(family='media', **media))
        if snapshot is not None:
            from .editorial_current_sources import assert_snapshot_sources
            assert_snapshot_sources(snapshot, assets, bundle,
                [a.public() for a in service.assets.values()])
            orientation_artifacts.append(dict(kind='frozen_source_snapshot', **deepcopy(spec['source_snapshot'])))
        packet = deepcopy(bundle['packet'])
        existing_broadcast_map = None
        if spec.get("packet_path"):
            packet, packet_sha = _json(spec["packet_path"])
            if not isinstance(packet, dict):
                raise ValueError("current_conversation_packet_shape")
            packet_binding = _orientation_binding(packet, spec["packet_path"], source, source_dir)
            if isinstance(packet.get("source"), dict) and isinstance(packet.get("packet"), dict):
                existing_broadcast_map = deepcopy(packet.get("outline"))
                packet = packet["packet"]
            elif isinstance(packet.get("source_material"), dict):
                material = packet["source_material"]
                packet = dict(chat_rows=material.get("chat") or [],
                    support_proposals=material.get("discovery_signals") or [],
                    navigation_source_reads=material.get("navigation_context"))
                for field in ('supplemental_sources', 'live_manager_context', 'live_manager_context_clock', 'elio_story_context', 'content_context'):
                    if field in material:
                        packet[field] = deepcopy(material[field])
            packet = deepcopy(packet)


            packet = {**deepcopy(bundle['packet']), **packet}


            if 'elio_story_context' in bundle['packet']:
                packet['elio_story_context'] = deepcopy(bundle['packet']['elio_story_context'])
            else:
                packet.pop('elio_story_context', None)
            if 'content_context' in bundle['packet']:
                packet['content_context'] = deepcopy(bundle['packet']['content_context'])
            else:
                packet.pop('content_context', None)

            for field in ("_media_frames", "_delivered_media_frames"):
                packet.pop(field, None)
            orientation_artifacts.append(dict(kind="existing_author_packet",
                path=str(native_path(spec["packet_path"]).resolve()), sha256=packet_sha,
                source_binding=packet_binding))
        paths = spec.get("orientation_paths", [])
        if not isinstance(paths, list):
            raise ValueError("current_conversation_orientation_paths_shape")
        for path in paths:
            orientation, sha = _json(path)
            if not isinstance(orientation, dict):
                raise ValueError("current_conversation_orientation_shape")
            binding = dict(kind="existing_source_orientation", path=str(native_path(path).resolve()), sha256=sha,
                source_binding=_orientation_binding(orientation, path, source, source_dir))
            orientation_artifacts.append(binding)
            orientations.append(dict(binding=binding, content=orientation,
                authority="source-bound orientation only; prior author/model judgments are not current decisions",
                current_writer_pixels_seen="UNVERIFIED"))
        flow_context = build_broadcast_flow_context(source=source, base_revision=base_revision,
            existing_broadcast_map=existing_broadcast_map, orientations=orientations)
        packet['_broadcast_flow_context'] = flow_context
        if spec.get('signal_priority_profile') is not None:
            packet['signal_priority_profile'] = spec['signal_priority_profile']
        else:
            packet.pop('signal_priority_profile', None)
        from .evidence_world.signal_view import chat_peak_overview, defer_chat_wording

        packet['chat_rows'] = []
        navigation_reads = packet.get('navigation_source_reads') or {}
        if 'signal_orientation' in navigation_reads:
            navigation_reads['signal_orientation'] = defer_chat_wording(navigation_reads['signal_orientation'])
        if prior_summaries_catalog is not None:
            from .evidence_world.prior_summaries import attach_affinity_terms
            prior_summaries_catalog = attach_affinity_terms(
                prior_summaries_catalog,
                content_context=packet.get('content_context'),
                current_title=vod.title,
            )
            service.configure_prior_summaries(prior_summaries_catalog)
        view, source_evidence = full_source_context(source=source, packet=packet)
        if os.environ.get('LOKI_CONFIG_PATH') and not os.environ.get('CHZZ_LOKI_QUEUE_AUTHOR_JOB'):

            view['discovery_signals'] = [chat_peak_overview(row) for row in view['discovery_signals']]
        prompt_root = Path(__file__).resolve().parents[1]
        prompt_path = prompt_root / prompt_asset.relative_path
        prompt_text = prompt_path.read_text(encoding='utf-8-sig')
        prompt_source_hashes = {}
        if prompt_asset.supplement_path is not None:
            supplement = prompt_root / prompt_asset.supplement_path
            prompt_source_hashes = {str(path): file_hash(path) for path in (prompt_path, supplement)}
            frontmatter, _ = prompt_text.split("\n---\n", 1)
            prompt_text = frontmatter + "\n---\n" + prompt_asset.body
            prompt_path = root / "author-prompt.md"
            _create(prompt_path, prompt_text.encode("utf-8"))
        prompt = dict(path=str(prompt_path), sha256=file_hash(prompt_path),
                      version=prompt_asset.version, text=prompt_text)
        navigation = None
        if spec.get('navigation_path'):
            navigation, sha = _json(spec['navigation_path'])
            from .editorial_multimodal_navigation import validate_navigation
            _, evidence = full_source_context(source=source, packet=packet)
            navigation = validate_navigation(navigation, source=source,
                evidence_catalog=evidence['evidence_catalog'], world_revision=service.world_revision,
                media_hashes={media['sha256']} if media else None)
            orientation_artifacts.append(dict(kind='multimodal_navigation',
                path=str(native_path(spec['navigation_path']).resolve()), sha256=sha))
        multimodal_runtime = None
        multimodal_context = None
        from .editorial_multimodal_navigation import resolve_local_runtime, LocalNavigationSession
        frozen_features = snapshot is not None and feature_profile is None
        reuse_navigation = (uses_loki_308_profile(selected_pipeline) and requested_feature_profile == NAVIGATION_PROFILE
                            and snapshot is not None and snapshot.get('feature_profile') == feature_profile
                            and not {'multimodal_runtime', 'retrieval', 'hierarchy', 'read_index_root'} & spec.keys())
        if frozen_features and any(key in spec and spec[key] != snapshot.get(key)
                for key in ('multimodal_runtime', 'retrieval')):
            raise ValueError('current_conversation_snapshot_runtime_changed')
        multimodal_runtime = (deepcopy(snapshot.get('multimodal_runtime'))
            if frozen_features or reuse_navigation else resolve_local_runtime(spec.get('multimodal_runtime')))
        retrieval = (deepcopy(snapshot.get('retrieval')) if frozen_features
                     else spec.get('retrieval'))
        hierarchy = deepcopy(spec.get('hierarchy'))
        features = None
        from .editorial_current_sources import build_local_chunk_hints, should_use_cached_only_navigation
        lite_cached_only = should_use_cached_only_navigation(execution_mode, service=service, runtime=multimodal_runtime)
        if feature_profile is not None:
            from .editorial_current_sources import frozen_navigation_features, prepare_navigation_features
            if reuse_navigation:
                features = frozen_navigation_features(snapshot, service=service, source_dir=source_dir,
                                                      derived_root=root / 'derived')
            if features is None:
                features = prepare_navigation_features(service=service, source_dir=source_dir,
                    runtime=None if reuse_navigation else multimodal_runtime, derived_root=root / 'derived',
                    retrieval=retrieval, hierarchy=hierarchy, cached_only=lite_cached_only,
                    **(dict(read_index_root=spec['read_index_root']) if 'read_index_root' in spec else {}))
            retrieval, hierarchy = features['retrieval'], features['hierarchy']
            service.configure_hierarchy(hierarchy)
            if features.get('cluster_reader'):
                service.configure_cluster_reader(features['cluster_reader'], defer_details=reuse_navigation)
            if features.get('selected_index_manifest'):
                orientation_artifacts.append(dict(kind='cached_document_index_manifest',
                    **features['selected_index_manifest']))
            if features['clusters']:
                orientation_artifacts.append(dict(kind='document_vector_navigation',
                    path=features['clusters']['path'], sha256=features['clusters']['sha256']))
        elif retrieval is None and multimodal_runtime is not None and snapshot is None:
            from .editorial_embedding_index import prepare_optional
            from .editorial_multimodal_navigation import _local_runtime_assets


            explicit_lexical = uses_loki_308_profile(selected_pipeline) and spec.get('search_mode') == 'lexical'
            _, missing_asset = _local_runtime_assets(multimodal_runtime)
            retrieval=prepare_optional(service,source_dir=source_dir,runtime=multimodal_runtime,
                                       cached_only=explicit_lexical or missing_asset is not None or lite_cached_only)
        if execution_mode == 'lite' and retrieval is None:
            search_mode = 'lexical'
        local_chunk_hints = (build_local_chunk_hints(chunks, vod.duration)
                             if execution_mode == 'full' and not summary_hints else None)
        service.configure_retrieval(retrieval, search_mode=search_mode,
            **(dict(runtime=multimodal_runtime, index_root=features['index_root'],
                    query_root=features['query_root']) if features else {}))
        if multimodal_runtime is not None:
            multimodal_context = LocalNavigationSession(source=source, service=service, media_ref=media,
                runtime=multimodal_runtime, root=root / 'multimodal',
                **(dict(cache_root=features['derived_root']) if features else {})).snapshot()
        from .editorial_media_request import probe_media_coverage_summary
        media_coverage = probe_media_coverage_summary(
            media['path'] if media is not None else None,
            duration_sec=vod.duration,
            media_context_path=root / 'media-context.json',
        )
        duplicate_stt_record_refs = _duplicate_stt_record_refs(source.get('records') or [])
        anonymous_voice_turns = _load_anonymous_speaker_turns(
            source_dir=source_dir,
            transcript_path=source['asset']['source_locator']['path'],
            source_sha256=source['asset']['bytes_sha256'],
            duration_sec=vod.duration,
        )
        _create(root / "author-input.json", dict(
            quick_contract=_QUICK_CONTRACT,
            **(dict(execution_mode=execution_mode) if execution_mode is not None else {}),
            **(dict(local_chunk_hints=local_chunk_hints) if local_chunk_hints is not None else {}),
            **(dict(duplicate_stt_record_refs=duplicate_stt_record_refs) if duplicate_stt_record_refs else {}),
            base_revision=base_revision,
            source_material=dict(view, broadcast=dict(title=vod.title, channel_name=vod.channel_name)),
            media_coverage=media_coverage,
            response_fields=sorted(RESPONSE_FIELDS), source_id=service.source_id,
            response_optional_fields=dict(collaboration_periods='Optional source_evidence/provisional periods '
                'with actual original evidence_refs. Never claim manager/verified authority or invent member_vods.'),
            editorial_priority_contract='Point/proposal editorial_priority is optional: '
                '{tier:focus|normal|later,reason:<source-grounded review reason>,basis:author}. '
                'It does not select content, change cut boundaries or reorder the list. Story has no independent priority.',
            world_revision=service.world_revision, availability=service.admission(),
            **(dict(navigation_features=dict(profile=feature_profile,
                clusters=features['clusters'], derived=True, original_read=False,
                outside_navigation='source_order',
                **(dict(cluster_reader=features['cluster_reader']) if features.get('cluster_reader') else {}),
                guidance='Search the current question, follow a hit related_group_action when available, '
                         'then member original read actions. Follow returned continuation for unread members. '
                         'Source-order and optional hierarchy remain available. '
                         'Document cosine groups are navigation, not events, cut boundaries or importance. '
                         'Source-order, low-signal and unindexed originals remain available. '
                         'Preview grids sample only preserved media coverage in windows of at most120seconds; '
                         'scene/ocr keep their stated resolution requirements. No provider acquisition fallback. '
                         'Open the actual returned grid image, then individual precision frames if needed.')) if features else {}),
            source_read_contract=("Native CLI --action <file.json> takes a file path. Save this complete EW envelope: "
                + canonical_json(dict(schema_version='ew.tool.v1', source_id=service.source_id,
                    world_revision=service.world_revision, question_id='<your question ID>',
                    action='<action>', args={}))
                + " Set your action and args inside this binding. For read_evidence use "
                + "args={intervals_sec:[[start_sec,end_sec],...],families:['stt' or 'chat'],context_cues:2}, "
                + "or exact record_ids returned by a tool; citation refs such as e1 are not record_ids. "
                + "Input STT rows contain original text and help locate content, but reading those rows "
                + "does not enter this job's read ledger. Before adopting/citing a claim in the first complete "
                + "JSON, genuinely read its needed originals through this job and check their meaning; "
                + "do not postpone all writing until all originals are read. Do not collect receipts without "
                + "reading or delete supported citations merely to pass. Wait for a running command on the "
                + "same job to finish before dependent read/frame/draft commands; independent jobs are separate. "
                + "Original read receipts record delivery only, not understanding. "
                + "The CLI sends ew.owner_read.v1 for compact pages: merge record_defaults with "
                + "zip(record_columns, each record_rows entry) to recover exact original text, IDs and clocks. "
                + "Full provenance remains in the immutable read_id artifact. A next_cursor means unread "
                + "originals remain; call continuation --read-id <returned read_id> with this job root and "
                + "expected revision, then execute its next_original_action unchanged. It preserves the "
                + "same read selector, families, question, page budget and cursor. Do not assemble a cursor-only action. "
                + "A page boundary never establishes meaning completeness."
                + (" Optional prior-broadcast lookup is available via action='search_prior_summaries' "
                + "with args={question_id:'q_prior_1',query:'<term>',limit:3} (max 2 distinct queries/job; "
                + "citable_as_current_evidence=false; never cite prior_ref in evidence_refs or treat prior events as happening in this VOD)."
                   if prior_summaries_catalog is not None else "")),
            working_draft_contract=dict(command='draft', fields_argument='--fields',
                fields_optional=True, field_names=sorted(RESPONSE_FIELDS | OPTIONAL_RESPONSE_FIELDS),
                provisional=True, original_evidence=False,
                policy='Optional same-writer partial author fields; omit --fields to reopen. '
                    'Supplied fields replace the whole field, including explicit []; omitted fields retain. '
                    'Notes never apply to draft fields. Submit still requires your complete final JSON '
                    'and never adds or merges draft content automatically.'),
            read_page_policy=read_page_policy,
            search_mode=search_mode,
            **(dict(authoring_time_contract=dict(minutes=minutes,
                control='approved_handoff_deadline' if approved is not None else 'advisory_current_conversation',
                status_command='status',
                arguments=['--job-root', '--expected-revision'],
                policy=('The writing window starts at manager approval and includes preparation. '
                        'Check status and submit before the deadline.' if approved is not None else
                    'The writing window starts at source readiness and includes preparation. '
                        'Use status to check the remaining time before submission.' if ready is not None else
                    'The requested minutes replace legacy 10-15 minute examples for this job. '
                    'Writing starts after this input is ready. Query status for current time; '
                    'on overrun finish preserved work, keeping unsupported work pending. '
                    'No model cancellation or transport budget reset is available.'))) if minutes is not None else {}),
            existing_orientation=orientations, broadcast_flow_context=flow_context, author_prompt=prompt,
            retrieval_contract=service.retrieval_contract(), multimodal_navigation=navigation,
            **(dict(source_search_contract=("For this job's STT/chat topic searches, omit query.mode to use "
                "retrieval_contract.text_default_mode, including when an older author prompt illustrates "
                "explicit hybrid_branch_v1. Explicit exact/lexical remains available for literal wording. "
                "Mixed media families keep the full lexical scope; search hits still require original reading."))
               if service.search_mode != 'lexical' else {}),
            **(dict(multimodal_context=multimodal_context) if multimodal_runtime is not None else {}),
            **(dict(multimodal_final_review=dict(policy='consume_or_defer_v1',
                response_optional_field='multimodal_decision',
                instruction="When ready, consume a source-bound multimodal result and compare useful originals before final writing. Otherwise include multimodal_decision={decision:'defer',reason:<specific reason>}; availability is not use."))
                if multimodal_runtime is not None else {}),
            media_source=media,
            media_read_contract=dict(actions=['read_frames', 'read_frame_page'],
                image_selection=dict(frame_ref='a returned frame ref', alt='short visible description', caption='image caption'),
                policy="Use the same complete EW envelope. read_frames args={start_sec,duration_sec,"
                    "inspection_mode:'scene'|'ocr'|'preview'} uses numeric seconds for one continuous window, "
                    "not intervals_sec. read_frame_page args={cursor:returned_cursor} uses its returned cursor. "
                    "Availability and window limits follow the actual selected media profile. Select only "
                    "inspected same-source pixels inside the authored range or source span; returned "
                    "locators alone do not prove viewing."),
            retained_collaboration=deepcopy(bundle['retained_collaboration']),
            context_memory_contract=dict(commands=['remember', 'memory'],
                notes_are_hypotheses=True, original_reads_required=True,
                expected_revision_argument='--expected-revision',
                expected_revision_from='prepare.prepared_revision',
                remember=dict(note_argument='--note', note_shape=_CONTEXT_NOTE_FIELDS),
                memory=dict(query_argument='--query', query_optional=True))))
        manifest_path = service.root / "manifest.json"
        prepared = dict(schema_version=SCHEMA, identity=identity, spec_sha256=spec_sha256,
            **(dict(execution_mode=execution_mode) if execution_mode is not None else {}),
            code_hashes={**_code_hashes(prompt_path), **prompt_source_hashes},
            source=source, source_sha256=digest(source),
            duplicate_stt_record_refs=duplicate_stt_record_refs,
            base_path=str(base), vod_info=deepcopy(spec["vod_info"]), packet=packet,
            source_bundle=bundle, retrieval=deepcopy(retrieval), read_page_policy=read_page_policy,
            search_mode=search_mode,
            **(dict(summary_hints=summary_hints) if summary_hints else {}),
            **(dict(prior_summaries=prior_summaries_catalog) if prior_summaries_catalog else {}),
            hierarchy=hierarchy, multimodal_navigation=navigation, media_source=media,
            **(dict(feature_profile=feature_profile, navigation_features=features) if features else {}),
            **(dict(multimodal_runtime=multimodal_runtime) if multimodal_runtime is not None else {}),
            **(dict(multimodal_final_review=dict(policy='consume_or_defer_v1',
                initial_context=deepcopy(multimodal_context))) if multimodal_runtime is not None else {}),
            orientation_artifacts=orientation_artifacts,
            world_manifest_path=str(manifest_path), world_manifest_sha256=file_hash(manifest_path),
            world_revision=service.world_revision, input_sha256=file_hash(root / "author-input.json"))
        if 'signal_priority_trace' in source_evidence:
            prepared['signal_priority_trace'] = source_evidence['signal_priority_trace']
        if spec.get('author_prompt_profile') is not None:
            prepared['author_prompt_profile'] = spec['author_prompt_profile']
        if ready is not None:
            prepared["source_ready_at"] = ready
        if approved is not None:
            prepared["authoring_approved_at"] = approved
        if minutes is not None:
            clock_path = root / 'authoring-time.json'
            clock_identity = dict(minutes=minutes, spec_sha256=spec_sha256, input_sha256=prepared['input_sha256'])
            if approved is not None:
                clock_identity['started_at'] = approved
            if clock_path.exists():
                clock, _ = _json(clock_path)
                if any(clock.get(key) != value for key, value in clock_identity.items()):
                    raise ValueError('current_conversation_authoring_time_identity_changed')
            else:
                started = time.time()
                clock_identity.setdefault('started_at', ready if ready is not None else started)
                _create(clock_path, dict(clock_identity, preparation_seconds=max(0, started - preparation_started)))
            prepared['authoring_time'] = dict(path=str(clock_path), sha256=file_hash(clock_path))
        prepared["prepared_revision"] = None
        wire_hints = dict(
            schema_version='chzz.wire_read_hints.v1',
            duplicate_stt_record_refs=duplicate_stt_record_refs,
        )
        if anonymous_voice_turns is not None:
            wire_hints['anonymous_voice_turns'] = anonymous_voice_turns
        hints_path = root / "wire-read-hints.json"
        _create(hints_path, wire_hints)
        prepared['wire_read_hints_sha256'] = file_hash(hints_path)
        prepared.pop("prepared_revision", None)
        prepared["prepared_revision"] = digest(prepared)
        _create(root / "prepared.json", prepared)
        return _prepare_receipt(root, prepared)

def _prepare_receipt(root, prepared):
    receipt = dict(job_root=str(root), prepared_revision=prepared["prepared_revision"],
        base_revision=prepared["identity"]["base_revision"], author_input_path=str(root / "author-input.json"),
        author_input_sha256=prepared["input_sha256"], world_revision=prepared["world_revision"],
        source_id=prepared["source"]["asset"]["source_id"], external_transport_calls=0)
    if prepared.get('authoring_time'):
        receipt['authoring_time'] = _authoring_time(root, prepared)
    return receipt

def _authoring_time(root, prepared):
    """Observe the opt-in clock; no deadline, read authority or budget is changed."""
    binding = prepared.get('authoring_time')
    if not binding:
        return None
    path = root / 'authoring-time.json'
    if native_path(binding['path']).resolve() != path.resolve() or file_hash(path) != binding['sha256']:
        raise ValueError('current_conversation_authoring_time_changed')
    terminal = root / 'submission-result.json'
    if terminal.exists():
        return _json(terminal)[0].get('authoring_time')
    clock, _ = _json(path)
    observed = time.time()
    elapsed = max(0, observed - clock['started_at'])
    allowance = clock['minutes'] * 60
    return dict(minutes=clock['minutes'], started_at=clock['started_at'], observed_at=observed,
        preparation_seconds=clock['preparation_seconds'], elapsed_seconds=elapsed,
        remaining_seconds=max(0, allowance - elapsed), overrun_seconds=max(0, elapsed - allowance),
        phase='overdue' if elapsed >= allowance else 'writing',
        control='approved_handoff_deadline' if 'authoring_approved_at' in prepared else 'advisory_current_conversation',
        can_cancel_inflight_generation=False,
        clock_basis='unix_wall_clock; system clock adjustments affect observation',
        tool_wait_seconds=None, repair_seconds=None, connection_recovery_seconds=None,
        manager_saved=False)

def _merge_sec_intervals(intervals):
    ordered = sorted((round(float(a), 2), round(float(b), 2)) for a, b in intervals if b >= a)
    merged = []
    for start, end in ordered:
        if merged and start <= merged[-1][1] + 1.0:
            merged[-1] = [merged[-1][0], max(merged[-1][1], end)]
        else:
            merged.append([start, end])
    return merged

def _reassemble_read_record(record_id, pieces, native=None):
    """Reassemble sliced read records with O(1) fast path for unsplit complete rows."""
    slice_keys = ("raw_char_total", "raw_char_start", "raw_char_end")
    sliced = [row for row in pieces if any(key in row for key in slice_keys)]
    if not sliced:
        complete = [row for row in pieces if row.get("fragment_complete", True) is not False]
        if not complete:
            return None
        texts = [row["raw_text"] for row in complete if isinstance(row.get("raw_text"), str)]
        if texts and len(set(texts)) > 1:
            raise ValueError("current_conversation_read_fragment_conflict")
        text = texts[0] if texts else ""
    elif any(
        type(row.get("raw_char_total")) is not int
        or type(row.get("raw_char_start")) is not int
        or type(row.get("raw_char_end")) is not int
        or not isinstance(row.get("raw_text"), str)
        or row["raw_char_total"] < 0
        or row["raw_char_start"] < 0
        or row["raw_char_end"] < row["raw_char_start"]
        or row["raw_char_end"] > row["raw_char_total"]
        or len(row["raw_text"]) != row["raw_char_end"] - row["raw_char_start"]
        for row in sliced
    ):
        return None
    elif len(sliced) == 1:
        row = sliced[0]
        if row["raw_char_start"] != 0 or row["raw_char_end"] != row["raw_char_total"]:
            return None
        text = row["raw_text"]
    else:
        text, end = "", 0
        total = sliced[0]["raw_char_total"]
        for row in sorted(sliced, key=lambda r: (r["raw_char_start"], r["raw_char_end"])):
            start, finish = row["raw_char_start"], row["raw_char_end"]
            if row["raw_char_total"] != total or start > end:
                return None
            if start < end and text[start:min(end, finish)] != row["raw_text"][:min(end, finish) - start]:
                raise ValueError("current_conversation_read_fragment_conflict")
            if finish > end:
                text += row["raw_text"][end - start:]
                end = finish
        if end != total:
            return None
    if native and record_id in native and text != native[record_id]["raw_text"]:
        raise ValueError("current_conversation_read_native_text_changed")
    return text

def _session_read_summary(root, prepared):
    """Summarize delivered original read windows without mutating read pages."""
    stt_windows, chat_windows, read_ids, record_ids = [], [], set(), set()
    pages, used_cursors, open_cursors, seen_open, fragments = [], set(), [], set(), {}
    action_dir = root / 'action-results'
    if action_dir.is_dir():
        for path in sorted(action_dir.glob('*.json')):
            entry, _ = _json(path)
            action_args = ((entry.get('action') or {}).get('args') or {})
            if action_args.get('cursor'):
                used_cursors.add(action_args['cursor'])
            page = entry.get('result') or {}
            if not page.get('read_id'):
                continue
            pages.append(page)
            read_ids.add(page['read_id'])
            for row in page.get('records') or []:
                rid = row.get('record_id')
                if rid:
                    fragments.setdefault(rid, []).append(row)
    source_records = ((prepared.get("source") or {}).get("records") or []) if isinstance(prepared, dict) else []
    native = {r["record_id"]: r for r in source_records if isinstance(r, dict) and "record_id" in r}
    for rid, pieces in fragments.items():
        if _reassemble_read_record(rid, pieces, native) is None:
            continue
        record_ids.add(rid)
        row = pieces[0]
        ti = next((p.get('time_index') for p in pieces
                   if isinstance(p.get('time_index'), dict) and 'start_us' in p.get('time_index')), None) or {}
        if 'start_us' in ti:
            s = ti['start_us'] / 1_000_000
            e = ti.get('end_us', ti['start_us']) / 1_000_000
            if row.get('family') == 'stt':
                stt_windows.append((s, max(s, e)))
            elif row.get('family') == 'chat':
                chat_windows.append((s, max(s, e)))
    for page in pages:
        cursor = page.get('next_cursor')
        if cursor and cursor not in used_cursors and page['read_id'] not in seen_open:
            seen_open.add(page['read_id'])
            open_cursors.append(dict(
                read_id=page['read_id'],
                next_cursor=cursor,
                question_id=page.get('question_id'),
            ))
    return dict(
        completed_read_count=len(read_ids),
        distinct_read_record_count=len(record_ids),
        already_delivered_stt_windows_sec=_merge_sec_intervals(stt_windows),
        already_delivered_chat_windows_sec=_merge_sec_intervals(chat_windows),
        open_cursors=open_cursors,
        partial_read_ids=[row['read_id'] for row in open_cursors],
    )

def _unreconciled_note_reads(root, prepared, payload):
    """Non-blocking check: warn when remember() notes cite reads absent from final citations."""
    from .evidence_world.context_session import memory as recall
    try:
        service = _service(root, prepared)
        recalled = recall(service)
    except Exception:
        return []
    notes = recalled.get('notes') if isinstance(recalled, dict) else []
    if not notes:
        return []
    ref_ids = {'e' + str(r['ordinal'] + 1): r['record_id'] for r in prepared['source']['records']}
    cited_record_ids = set()
    for ref in _citation_paths(payload):
        if ref in ref_ids:
            cited_record_ids.add(ref_ids[ref])
        elif ref.startswith('chat-original:'):
            cited_record_ids.add(ref[len('chat-original:'):])
    warnings = []
    for note in notes:
        payload_dict = note.get('payload') if isinstance(note.get('payload'), dict) else {}
        note_read_ids = payload_dict.get('read_ids') or note.get('read_ids') or []
        qid = note.get('question_id') or 'note'
        matched = False
        for rid in note_read_ids:
            try:
                page = service.load_read(rid)
            except Exception:
                continue
            page_records = {row.get('record_id') for row in page.get('records') or [] if row.get('record_id')}
            if page_records & cited_record_ids:
                matched = True
                break
        if note_read_ids and not matched:
            warnings.append(f'unreconciled_note_reads:{qid}:{",".join(note_read_ids[:3])}')
    return warnings

def _job_status(job_root, expected_revision, *, include_read_summary=False):
    root, prepared, _ = _load(job_root)
    if expected_revision != prepared['prepared_revision']:
        raise ValueError('current_conversation_prepare_conflict')
    state, clock = 'not_submitted', _authoring_time(root, prepared)
    if native_path(root / 'submission.json').exists():
        state = 'accepted_render_pending'
        if native_path(root / 'submission-result.json').exists():
            state = 'terminal_record_present'
    result = dict(prepared_revision=prepared['prepared_revision'], submission_state=state, authoring_time=clock)
    if include_read_summary:
        result['read_summary'] = _session_read_summary(root, prepared)
        if prepared.get('execution_mode'):
            result['execution_mode'] = prepared['execution_mode']
    return result

def _local_job_status(job_root, expected_revision, *, include_read_summary=False):
    prepared_file = job_root / 'prepared.json'
    if prepared_file.is_file():
        if sys.platform == 'win32':
            from .vod_search_index import _plain
            _plain(prepared_file)
            _plain(job_root / 'build.lock')
        try:


            record, _ = _json(prepared_file)
            identity = record.get('identity') if isinstance(record, dict) else None
            run_root = identity.get('run_root') if isinstance(identity, dict) else None
            if not isinstance(run_root, str):
                raise ValueError('current_conversation_prepared_changed')
            bound_root = native_path(run_root)
            if sys.platform == 'win32':
                _plain(bound_root)
            if bound_root.resolve() != job_root.resolve():
                raise ValueError('current_conversation_prepared_changed')
            with build_lock(job_root, create_root=False):
                return _job_status(job_root, expected_revision, include_read_summary=include_read_summary)
        except FileNotFoundError:
            if prepared_file.exists():
                raise
    for name in ('prepared.json', 'submission.json', 'submission-result.json'):
        try:
            (job_root / name).lstat()
        except FileNotFoundError:
            continue
        raise ValueError('current_conversation_prepared_changed')
    return None

def status(job_root, *, expected_revision, include_read_summary=False):
    """Observe the current job or reopen its verified published copy."""
    from .editorial_native_retained import native_retained_saved_read

    with scoped_path_resolver(None):
        logical_job = native_path(job_root)
        current = _local_job_status(logical_job, expected_revision, include_read_summary=include_read_summary)
        if current is not None:
            return current
        try:
            with native_retained_saved_read(logical_job) as retained:
                saved = (_job_status(logical_job, expected_revision, include_read_summary=include_read_summary)
                         if retained else None)
        except (OSError, ValueError):
            current = _local_job_status(logical_job, expected_revision, include_read_summary=include_read_summary)
            if current is not None:
                return current
            raise

        current = _local_job_status(logical_job, expected_revision, include_read_summary=include_read_summary)
        if current is not None:
            return current
        if saved is None:
            raise FileNotFoundError(logical_job / 'prepared.json')
        return saved

def read(job_root, action, *, expected_revision):
    root, prepared, _ = _load(job_root)
    with build_lock(root):
        if expected_revision != prepared["prepared_revision"]:
            raise ValueError("current_conversation_prepare_conflict")
        if (root / "submission.json").exists():
            raise ValueError("current_conversation_submission_frozen")
        service = _service(root, prepared)

        from .evidence_world.context_session import act
        if isinstance(action, dict) and action.get('action') in {'read_frames', 'read_frame_page'}:
            if (set(action) != {'schema_version', 'source_id', 'world_revision', 'question_id', 'action', 'args'}
                    or action['schema_version'] != 'ew.tool.v1'
                    or action['source_id'] != service.source_id or action['world_revision'] != service.world_revision
                    or not isinstance(action['question_id'], str) or not action['question_id'].strip()):
                raise ValueError('author_media_action_invalid')
            media, _ = _frame_session(root, prepared)
            if media is None:
                return dict(status='pending', error_code='media_not_collected', question_id=action['question_id'],
                    frame_refs=[], frames=[], pixels_seen='UNVERIFIED', audio_listened=False)
            result = _frame_page_result(media, media.dispatch(action), include_grid=bool(prepared.get('feature_profile')))
        else:
            result = act(service, action)
        _create(root / "action-results" / (digest([action, result]) + ".json"),
                dict(action=action, result=result, result_sha256=digest(result)))
        return result

def _duplicate_stt_record_refs(records):
    """Map record_id -> exact e<N> only for STT cues sharing identical (start, end, text)."""
    groups = {}
    for rec in records or ():
        if not isinstance(rec, dict) or rec.get('family', 'stt') != 'stt':
            continue
        ordinal = rec.get('ordinal')
        rid = rec.get('record_id')
        if type(ordinal) is not int or not isinstance(rid, str):
            continue
        ti = rec.get('time_index') if isinstance(rec.get('time_index'), dict) else None
        if ti is not None and 'start_us' in ti and 'end_us' in ti:
            start_key, end_key = ti['start_us'], ti['end_us']
        elif 'time_sec' in rec or 'start_sec' in rec:
            start_key, end_key = rec.get('time_sec', rec.get('start_sec')), rec.get('end_sec')
        else:
            continue
        text_key = rec.get('raw_text') if 'raw_text' in rec else rec.get('text')
        if text_key is None:
            continue
        key = (start_key, end_key, text_key)
        groups.setdefault(key, []).append((rid, f"e{ordinal + 1}"))
    out = {}
    for items in groups.values():
        if len(items) > 1:
            for rid, ref in items:
                out[rid] = ref
    return out

def _highlight_media_status(highlights, media_coverage, *, fallback_reason=None):
    """Summarize highlight representative-image availability without altering authored items."""
    windows = (media_coverage or {}).get('windows_sec') or []
    duration_sec = (media_coverage or {}).get('duration_sec')
    missing_ids = []
    missing_reasons = {}
    for idx, row in enumerate(highlights or ()):
        if row.get('image') is not None:
            continue
        hid = row.get('highlight_id') or f"h{idx + 1}"
        missing_ids.append(hid)
        spans = row.get('source_spans') or []
        covered = False
        for span in spans:
            try:
                s, e = float(span['start_sec']), float(span['end_sec'])
            except (KeyError, TypeError, ValueError):
                continue
            if any(w[0] < e and s < w[1] for w in windows if isinstance(w, list) and len(w) == 2):
                covered = True
                break
        if fallback_reason:
            reason = fallback_reason
        elif not windows:
            reason = (media_coverage or {}).get('error') or 'media_not_collected'
        elif not covered:
            reason = 'window_out_of_range'
        else:
            reason = 'display_frame_unavailable'
        missing_reasons[hid] = reason
    if not missing_ids:
        state = 'complete'
    elif not windows and (fallback_reason or (media_coverage or {}).get('status') == 'unavailable'):
        state = 'media_unavailable'
    else:
        state = 'partial_media_pending'
    return dict(
        state=state,
        missing_highlight_ids=missing_ids,
        missing_reasons=missing_reasons,
        preserved_windows_sec=windows,
        duration_sec=duration_sec,
        media_available=bool((media_coverage or {}).get('available')),
    )

def _frame_page_result(session, result, *, include_grid=False):
    """Return this page's actual owned image locators for the current writer."""
    frame_refs = list(result.get('frame_refs', []))
    frames = [dict(frame_ref=ref, source_sec=session.active[ref]['source_sec'],
                   image=deepcopy(session.active[ref]['image']),
                   **{key:deepcopy(session.active[ref][key]) for key in ('time_binding', 'source_interval_sec')
                      if key in session.active[ref]}) for ref in frame_refs]
    grid = session.active_grid if include_grid and result.get('status') != 'pending' and frame_refs else None
    if isinstance(grid, dict):
        cell_refs = {cell.get('frame_ref') for cell in (grid.get('cells') or ()) if isinstance(cell, dict)}
        if cell_refs != set(frame_refs):
            grid = None
    else:
        grid = None
    return dict(result, frames=frames,
                **(dict(preview_grid=deepcopy(grid)) if grid is not None else {}),
                pixels='Inspect the returned local images; paths are not a visual interpretation.',
                pixels_seen='UNVERIFIED', audio_listened=False)

def _frame_session(root, prepared):
    """Reuse the source media owner and replay only pages returned by this job."""
    from .editorial_media_request import current_conversation_media_session
    session = current_conversation_media_session(root=root, prepared=prepared)
    delivered = {}
    if session is None:
        return None, delivered
    for path in sorted((root / 'action-results').glob('*.json')):
        entry, _ = _json(path)
        action = entry['action']
        if action.get('action') not in {'read_frames', 'read_frame_page'}:
            continue
        if digest(entry['result']) != entry['result_sha256']:
            raise ValueError('current_conversation_read_changed')
        result = _frame_page_result(session, session.dispatch(action), include_grid=bool(prepared.get('feature_profile')))
        if result != entry['result']:

            legacy_ok = (
                bool(prepared.get('feature_profile'))
                and result.get('status') == 'pending'
                and not result.get('frame_refs')
                and not result.get('frames')
                and 'preview_grid' not in result
                and isinstance(entry['result'], dict)
                and isinstance(entry['result'].get('preview_grid'), dict)
                and {**result, 'preview_grid': entry['result']['preview_grid']} == entry['result']
            )
            if not legacy_ok:
                raise ValueError('current_conversation_frame_read_changed')
            session.active = {}
            session.active_grid = None
        delivered.update({ref:deepcopy(session.active[ref]) for ref in result.get('frame_refs', [])})
    return session, delivered

def remember(job_root, note, *, expected_revision):
    root, prepared, _ = _load(job_root)
    with build_lock(root):
        if expected_revision != prepared['prepared_revision'] or (root / 'submission.json').exists():
            raise ValueError('current_conversation_note_conflict')
        if not isinstance(note, dict) or set(note) != _CONTEXT_NOTE_FIELDS.keys():
            raise ValueError('current_conversation_note_shape')
        from .evidence_world.context_session import remember as retain
        return retain(_service(root, prepared), **note)

def memory(job_root, *, expected_revision, query=None):
    from .editorial_native_retained import native_retained_saved_read
    with native_retained_saved_read(job_root):
        root, prepared, _ = _load(job_root)
        if expected_revision != prepared['prepared_revision']:
            raise ValueError('current_conversation_memory_conflict')
        from .evidence_world.context_session import memory as recall
        return recall(_service(root, prepared), query=query)

def continuation(job_root, *, read_id, expected_revision):
    """Recover an exact delivered query without enlarging or mutating read pages."""
    from .editorial_native_retained import native_retained_saved_read
    with native_retained_saved_read(job_root):
        return _continuation(job_root, read_id=read_id, expected_revision=expected_revision)

def _continuation(job_root, *, read_id, expected_revision):
    root, prepared, _ = _load(job_root)
    if expected_revision != prepared['prepared_revision']:
        raise ValueError('current_conversation_prepare_conflict')
    page = _service(root, prepared).load_read(read_id)
    original = None
    for path in sorted((root / 'action-results').glob('*.json')):
        entry, _ = _json(path)
        result, action = entry['result'], entry['action']
        if result.get('read_id') != read_id:
            continue
        if (digest(result) != entry['result_sha256'] or digest(result) != digest(page)
                or path.stem != digest([action, result])):
            raise ValueError('current_conversation_read_changed')
        if (action.get('action') == 'read_evidence' and 'read_id' not in action.get('args', {})
                and any(key in action.get('args', {}) for key in ('record_ids', 'intervals_sec', 'intervals_utc_ms'))):
            original = action
    if original is None:
        raise ValueError('current_conversation_original_read_action_missing')
    from .editorial_author_source import _read_continuation_action
    return dict(read_id=read_id, original_evidence=False,
                next_original_action=_read_continuation_action(page, original, root))

def draft(job_root, fields=None, *, expected_revision):
    """Retain this writer's provisional fields; submit never consumes this file."""
    from .editorial_full_author import RESPONSE_FIELDS, OPTIONAL_RESPONSE_FIELDS
    from .evidence_world.index import atomic_json
    root, prepared, _ = _load(job_root)
    with build_lock(root):
        if (expected_revision != prepared['prepared_revision']
                or fields is not None and (root / 'submission.json').exists()):
            raise ValueError('current_conversation_draft_conflict')
        if fields is not None and (not isinstance(fields, dict)
                or set(fields) - RESPONSE_FIELDS - OPTIONAL_RESPONSE_FIELDS):
            raise ValueError('current_conversation_draft_fields')
        path = root / 'current-draft.json'
        prior = {}
        if path.exists():
            saved, _ = _json(path)
            body = {key:value for key, value in saved.items() if key != 'draft_revision'}
            if (saved.get('schema_version') != 'chzz.current_writer_draft.v1'
                    or saved.get('prepared_revision') != expected_revision
                    or saved.get('draft_revision') != digest(body) or not isinstance(saved.get('fields'), dict)):
                raise ValueError('current_conversation_draft_changed')
            prior = saved['fields']
        updates = deepcopy(fields) if fields is not None else {}
        application = dict(applied_fields=sorted(updates),
            changed_fields=sorted(key for key in updates if key not in prior or updates[key] != prior[key]),
            retained_fields=sorted(set(prior) - set(updates)), notes_apply_to_draft=False)
        body = dict(schema_version='chzz.current_writer_draft.v1', prepared_revision=expected_revision,
                    fields={**prior, **updates})
        revision = digest(body)
        if fields is not None:
            atomic_json(path, dict(body, draft_revision=revision))
        return dict(draft=body['fields'], draft_revision=revision, provisional=True,
                    original_evidence=False, meaning_complete=False, draft_application=application)

def _navigation_media_hashes(prepared):
    media = prepared.get('media_source')
    if media is None:
        return None
    from .live_original_vod_archive import resolve_saved_original
    identity = prepared['identity']
    path = native_path(media['path'])
    retained = resolve_saved_original(path, video_no=identity['video_no'], work_dir=identity['work_root'],
        expected_sha256=media['sha256'])
    if retained is None and (not path.is_file() or file_hash(path) != media['sha256']):
        raise ValueError('current_conversation_support_source_changed')
    return {media['sha256']}

def multimodal(job_root, action, *, expected_revision):
    """Use the same bounded local media retrieval tool as the normal author."""
    from .editorial_multimodal_navigation import LocalNavigationSession, unavailable_navigation
    root, prepared, _ = _load(job_root)
    with build_lock(root):
        if expected_revision != prepared['prepared_revision'] or (root / 'submission.json').exists():
            raise ValueError('current_conversation_navigation_conflict')
        if prepared.get('multimodal_runtime') is None:
            raise ValueError('current_conversation_multimodal_runtime_not_configured')
        session = LocalNavigationSession(source=prepared['source'], service=_service(root, prepared),
            media_ref=prepared.get('media_source'), runtime=prepared['multimodal_runtime'],
            root=root / 'multimodal',
            **(dict(cache_root=prepared['navigation_features']['derived_root'])
               if prepared.get('navigation_features') else {}))
        try:
            result = session.execute(action)
        except ValueError as exc:
            result = unavailable_navigation(exc, session)
        entry = dict(prepared_revision=expected_revision, result=result,
            **(dict(action=deepcopy(action)) if result.get('status') == 'unavailable' else {}),
            authority='retrieval candidates only; actual original reads required')
        _create(root / 'navigation-results' / (digest(entry) + '.json'), entry)
        return result

def _navigation_packet(root, prepared):


    packet = deepcopy(prepared['packet'])
    _, _, chats = _reads(root, prepared)
    rows = {r['ref']: r for r in packet.get('chat_rows', [])}
    rows.update({r['ref']: r for r in chats})
    packet['chat_rows'] = list(rows.values())
    return packet

def _navigation_receipts(root, prepared):
    from .editorial_full_author import full_source_context
    from .editorial_multimodal_navigation import validate_navigation, RECOVERABLE_LOCAL_ERRORS
    _, evidence = full_source_context(source=prepared['source'], packet=_navigation_packet(root, prepared))
    if prepared.get('multimodal_navigation'):
        _navigation_media_hashes(prepared)
    receipts = []
    for path in sorted((root / 'navigation-results').glob('*.json')):
        entry, sha = _json(path)
        if path.stem != digest(entry) or entry.get('prepared_revision') != prepared['prepared_revision']:
            raise ValueError('current_conversation_navigation_changed')
        result = entry['result']
        if result.get('status') == 'unavailable':
            action = entry.get('action') or {}
            context = result.get('multimodal_context') or {}
            if (set(result) != {'status', 'reason', 'multimodal_context', 'read_actions', 'original_read'}
                    or result['reason'] not in RECOVERABLE_LOCAL_ERRORS
                    or result['original_read'] is not False or result['read_actions'] != []
                    or any(context.get(k) is not False for k in
                           ('original_read', 'writer_pixels_seen', 'audio_listened', 'meaning_complete'))
                    or action.get('schema_version') != 'ew.tool.v1'
                    or action.get('action') != 'navigate_multimodal'
                    or action.get('source_id') != prepared['source']['asset']['source_id']
                    or action.get('world_revision') != prepared['world_revision']):
                raise ValueError('current_conversation_unavailable_navigation_changed')
            receipts.append(dict(path=str(path), sha256=sha, status='unavailable',
                reason=result['reason'], navigation_pages=[], original_read=False))
            continue
        pages = result.get('navigation_pages') or [result['navigation']]
        media_hashes = _navigation_media_hashes(prepared)


        chat_ids = sorted({original['ref'][len('chat-original:'):]
            for page in pages for candidate in page.get('candidates', [])
            for original in candidate.get('originals', [])
            if isinstance(original.get('ref'), str) and original['ref'].startswith('chat-original:')})
        catalog = dict(evidence['evidence_catalog'])
        service = _service(root, prepared)
        with service.open() as db:
            for offset in range(0, len(chat_ids), 256):
                batch = chat_ids[offset:offset + 256]
                placeholders = ','.join('?' for _ in batch)
                for row in db.execute("SELECT payload_json FROM records WHERE family='chat' AND record_id IN ("
                                      + placeholders + ')', batch):
                    record = json.loads(row[0])
                    if record['source_id'] != service.source_id:
                        raise ValueError('current_conversation_navigation_wrong_chat_source')
                    projected = dict(ref='chat-original:' + record['record_id'], text=record['raw_text'],
                        time_sec=record['time_index']['start_us'] / 1_000_000 if record.get('time_index') else None)
                    _, native = full_source_context(source=prepared['source'], packet=dict(chat_rows=[projected]))
                    catalog.update(native['evidence_catalog'])
        for page in pages:
            validate_navigation(page, source=prepared['source'],
                evidence_catalog=catalog, world_revision=prepared['world_revision'],
                media_hashes=media_hashes)
        receipts.append(dict(path=str(path), sha256=sha, navigation_pages=pages))
    return receipts

def _reads(root, prepared):
    service = _service(root, prepared)
    receipts, complete_ids, chats, fragments = [], set(), {}, {}
    for path in sorted((root / "action-results").glob("*.json")):
        entry, sha = _json(path)
        page = entry["result"]
        if digest(page) != entry["result_sha256"]:
            raise ValueError("current_conversation_read_changed")
        if not page.get("read_id"):
            continue
        saved = service.load_read(page["read_id"])
        if digest(saved) != digest(page):
            raise ValueError("current_conversation_read_receipt_mismatch")
        receipts.append(dict(read_id=page["read_id"], sha256=sha, result_sha256=digest(page), path=str(path)))
        for row in page["records"]:
            fragments.setdefault(row["record_id"], []).append(row)
    native = {r["record_id"]: r for r in prepared["source"]["records"]}
    for record_id, pieces in fragments.items():
        text = _reassemble_read_record(record_id, pieces, native)
        if text is None:
            continue
        complete_ids.add(record_id)
        row = pieces[0]
        if row["family"] == "chat" and row.get("time_index"):
            chats[record_id] = dict(ref="chat-original:" + record_id,
                time_sec=row["time_index"]["start_us"] / 1000000, text=text)
    return receipts, complete_ids, list(chats.values())

def _citation_paths(value, path=()):
    refs = {}
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"summary_evidence_refs", "evidence_refs", "used_evidence_ids",
                       "start_evidence_ref", "end_evidence_ref", "frame_ref"}:
                if isinstance(item, str):
                    refs.setdefault(item, []).append([*path, key])
                elif isinstance(item, list):
                    for index, ref in enumerate(item):
                        if isinstance(ref, str):
                            refs.setdefault(ref, []).append([*path, key, index])
            else:
                for ref, paths in _citation_paths(item, (*path, key)).items():
                    refs.setdefault(ref, []).extend(paths)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            for ref, paths in _citation_paths(item, (*path, index)).items():
                refs.setdefault(ref, []).extend(paths)
    return refs

def _multimodal_final_review(prepared, payload, navigation_receipts):
    """Fresh-job final condition; never impose a new call on an old job."""
    review = prepared.get('multimodal_final_review') or {}
    decision = payload.get('multimodal_decision')
    consumed = bool(navigation_receipts or prepared.get('multimodal_navigation'))
    if decision is not None and (not isinstance(decision, dict)
            or set(decision) != {'decision', 'reason'} or decision['decision'] != 'defer'
            or not isinstance(decision['reason'], str) or not decision['reason'].strip()
            or len(decision['reason'].encode('utf-8')) > 8000):
        raise ValueError('current_conversation_multimodal_defer_invalid')
    if (review.get('policy') == 'consume_or_defer_v1'
            and review.get('initial_context', {}).get('status') == 'ready'
            and not consumed and decision is None):
        raise ValueError('current_conversation_multimodal_use_or_specific_defer_required')
    return dict(policy=review.get('policy'), source_bound_results=len(navigation_receipts),
        prepared_navigation_delivered=bool(prepared.get('multimodal_navigation')),
        decision=deepcopy(decision), initial_status=review.get('initial_context', {}).get('status'),
        semantic_adoption='UNVERIFIED; compare authored output and original reads')

def _require_authored_submission(response, result, duration_sec):
    if result["completion_state"] == "authored":
        return

    proposals = result["unresolved_proposals"]
    flows = result["unresolved_group_outcomes"]
    findings = []
    for problem in proposals:
        index = problem["proposal_index"]
        proposal = response["proposals"][index]
        spans = proposal.get("source_spans") if isinstance(proposal, dict) else None
        intervals = []
        for span in spans[:8] if isinstance(spans, list) else ():
            if isinstance(span, dict):
                bounds = [span.get("start_sec"), span.get("end_sec")]
                if all(type(value) in (int, float) and 0 <= value <= duration_sec for value in bounds):
                    intervals.append(bounds)
        findings.append(dict(path=["proposals", index], error=problem["reason"], intervals_sec=intervals))
    error = ValueError("current_conversation_submission_incomplete")
    error.submission_diagnostics = dict(
        completion_state=result["completion_state"],
        proposal_count=len(proposals),
        proposal_findings=findings,
        unresolved_flow_count=len(flows),
        flow_findings=[dict(state=row["terminal_state"], flow_refs=row.get("flow_refs", [])[:8])
                       for row in flows[:8]],
    )
    raise error

def submit(job_root, response_path, *, expected_revision, validate_only=False, include_read_summary=False):
    """Validate one new author response; terminal unknown submissions are never resent."""
    from .editorial_full_author import _prepare_author_highlight_images, validate_current_conversation_response
    from .editorial_highlight_projection import build_qg1_preview, validate_qg1_preview_payload
    root, prepared, job = _load(job_root)
    payload, raw_sha = _json(response_path)
    with build_lock(root):
        if expected_revision != prepared["prepared_revision"]:
            raise ValueError("current_conversation_prepare_conflict")
        submission = root / "submission.json"
        terminal = root / "submission-result.json"
        if submission.exists() and not validate_only:
            prior, _ = _json(submission)
            if prior["raw_response_sha256"] != raw_sha:
                raise ValueError("current_conversation_submit_conflict")
            if not terminal.exists():
                raise ValueError("current_conversation_submit_unsettled_no_resend")
            report = _json(terminal)[0]
            if (file_hash(root / "response.raw.json") != raw_sha
                    or digest(_json(root / "result.json")[0]) != report["result_sha256"]):
                raise ValueError("current_conversation_submitted_artifact_changed")
            return report
        _check_approval_window(prepared.get("authoring_approved_at"))
        raw = native_path(response_path).read_bytes()
        if hashlib.sha256(raw).hexdigest() != raw_sha:
            raise ValueError("current_conversation_response_changed")
        if not validate_only:
            candidate = root / "response-candidates" / (raw_sha + ".json")
            candidate.parent.mkdir(parents=True, exist_ok=True)
            if candidate.exists():
                if candidate.read_bytes() != raw:
                    raise ValueError("current_conversation_response_archive_changed")
            else:
                with candidate.open("xb") as stream:
                    stream.write(raw)
        receipts, complete_ids, chats = _reads(root, prepared)
        ref_ids = {"e" + str(r["ordinal"] + 1): r["record_id"] for r in prepared["source"]["records"]}
        cited = _citation_paths(payload)
        packet = deepcopy(prepared["packet"])
        packet.update(chat_rows=chats, chat_source_revision=digest(prepared["identity"]["source_assets"]))
        media = None
        try:
            missing = [dict(ref=ref, record_id=ref_ids[ref], paths=cited[ref])
                       for ref in sorted(cited) if ref in ref_ids and ref_ids[ref] not in complete_ids]
            if not receipts or missing:
                error = ValueError('current_conversation_cited_original_not_read')
                error.submission_diagnostics = dict(missing_originals=missing,
                    original_read_required=not bool(receipts),
                    instruction='Read these exact originals through this job, including every page. '
                        'Search, notes and navigation do not grant read authority. Preserve the response '
                        'and unrelated items; resubmit only after genuine reads or a supported local correction.')
                raise error
            if any(ref.startswith('frame:') for ref in cited):
                media, frames = _frame_session(root, prepared)
                packet['_delivered_media_frames'] = frames
            navigation_receipts = _navigation_receipts(root, prepared)
            multimodal_review = _multimodal_final_review(prepared, payload, navigation_receipts)
            semantic_payload = {k:v for k,v in payload.items() if k != 'multimodal_decision'}
            result = validate_current_conversation_response(semantic_payload, job=job, source=prepared["source"],
                packet=packet, duration_sec=prepared["vod_info"]["duration"], raw_sha256=raw_sha,
                source_reads=receipts)
            if not validate_only and ("authoring_approved_at" in prepared
                                      or os.environ.get("CHZZ_LOKI_QUEUE_AUTHOR_JOB") == root.name):
                _require_authored_submission(semantic_payload, result, prepared["vod_info"]["duration"])
        except ValueError as exc:
            diagnostics = deepcopy(getattr(exc, 'submission_diagnostics', {}))
            for field in ('item_path', 'range_findings', 'flow_findings'):
                if hasattr(exc, field):
                    diagnostics[field] = deepcopy(getattr(exc, field))
            rejection = dict(schema_version='chzz.current_conversation_rejection.v1', status='rejected',
                raw_response_sha256=raw_sha, prepared_revision=expected_revision,
                error=str(exc), diagnostics=diagnostics, external_transport_calls=0)


            if not validate_only:
                _create(root / 'response-rejections' / (raw_sha + '-' + digest(rejection) + '.json'), rejection)
            raise SubmissionRejected(rejection) from exc
        quality = dict(schema_version="chzz.editorial_highlight_quality.v1",
            authority_revision_id=result["authority_revision_id"], cumulative_call_count=0,
            selected_model=prepared["identity"]["author"]["actual_model"],
            model_calls=[], completion_state=result["completion_state"], stable_saved_public_changed=False)
        result['navigation_receipts'] = navigation_receipts
        result['full_author_receipt']['multimodal_final_review'] = multimodal_review


        supplemental = prepared['packet'].get('supplemental_sources', {})
        elio = prepared['packet'].get('elio_story_context', {})
        navigation_pages = [p for r in result['navigation_receipts'] for p in r.get('navigation_pages', [])]
        result['full_author_receipt']['supporting_inputs'] = dict(
            manager_memo=dict(projection_sha256=supplemental.get('projection_sha256'),
                delivered_characters=len(supplemental.get('manager_context', ''))),
            timeline_comments=dict(anchors=len(supplemental.get('timeline_comment_context', {}).get('anchors', [])),
                full_selected_comment_bodies=len(supplemental.get('timeline_comment_context', {}).get('private_comment_semantic_context', {}).get('comments', []))),
            elio=dict(projection_sha256=elio.get('projection_sha256'),
                delivered_pages=[dict(url=p['url'], page_sha256=p.get('page_sha256'), story=p.get('story'), fragment=p.get('fragment'))
                    for p in elio.get('pages', []) if p['status'] == 'available'],
                unavailable_pages=[dict(url=p['url'], reason=p['reason']) for p in elio.get('pages', []) if p['status'] != 'available']),
            **({'content_context': dict(
                projection_sha256=prepared['packet']['content_context']['projection_sha256'],
                card_ids=[c['card_id'] for c in prepared['packet']['content_context']['cards']],
                canonical_names=[c['canonical_name'] for c in prepared['packet']['content_context']['cards']],
            )} if prepared['packet'].get('content_context') is not None else {}),
            **({'prior_summaries': dict(
                catalog_sha256=prepared['prior_summaries']['catalog_sha256'],
                entry_count=len(prepared['prior_summaries']['entries']),
                video_nos=[entry['video_no'] for entry in prepared['prior_summaries']['entries']],
            )} if prepared.get('prior_summaries') is not None else {}),
            multimodal=dict(navigation_receipts=len(result['navigation_receipts']), navigation_pages=len(navigation_pages),
                original_reread_required=True, whole_broadcast=False, pixels_delivered=False, audio_listened=False),
            policy='Input delivery and source-bound navigation only; semantic adoption requires original comparison and author judgment.')
        projected = result["full_author_projection"]
        from .editorial_full_author import bind_collaboration_lane
        retained = prepared['source_bundle']['retained_collaboration']
        bind_collaboration_lane(result, retained=retained.get('collaboration_periods'),
            retained_diagnostics=retained.get('collaboration_diagnostics'),
            duration_sec=prepared['vod_info']['duration'])
        media_warnings = []
        highlight_media_status = None
        if uses_loki_308_profile(prepared['identity']['selected_pipeline']) and result.get('highlights'):
            from .editorial_media_request import (
                _safe_media_unavailable_code, current_conversation_media_session, probe_media_coverage_summary,
            )
            media_init_error = None
            media_ref = prepared.get('media_source')
            media_coverage = probe_media_coverage_summary(
                media_ref['path'] if media_ref is not None else None,
                duration_sec=prepared['vod_info']['duration'],
                media_context_path=root / 'media-context.json',
            )
            if validate_only:

                highlight_media_status = _highlight_media_status(result['highlights'], media_coverage)
                for hid in highlight_media_status['missing_highlight_ids']:
                    media_warnings.append(
                        f"highlight_image_pending_media_coverage:{hid}:{highlight_media_status['missing_reasons'][hid]}"
                    )
            else:


                try:
                    if media is None and any(row.get('image') is None for row in result['highlights']):
                        from .media_tools.contracts import MediaToolError
                        try:
                            media = current_conversation_media_session(root=root, prepared=prepared)
                        except (OSError, ValueError, MediaToolError, subprocess.SubprocessError) as exc:
                            safe_code = _safe_media_unavailable_code(exc)
                            if safe_code is None:
                                if isinstance(exc, MediaToolError):
                                    raise ValueError(f"editorial_media_integrity_failed:{exc.code}") from exc
                                raise
                            media_init_error = safe_code
                            media = None
                    result['highlights'] = _prepare_author_highlight_images(
                        result['highlights'], media, allow_missing_images=True
                    )
                except ValueError as exc:
                    rejection = dict(schema_version='chzz.current_conversation_rejection.v1', status='rejected',
                        raw_response_sha256=raw_sha, prepared_revision=expected_revision,
                        error=str(exc), diagnostics=deepcopy(getattr(exc, 'submission_diagnostics', {})),
                        external_transport_calls=0)
                    _create(root / 'response-rejections' / (raw_sha + '-' + digest(rejection) + '.json'), rejection)
                    raise SubmissionRejected(rejection) from exc
                if (root / 'media-context.json').is_file():
                    media_coverage = probe_media_coverage_summary(
                        media_ref['path'] if media_ref is not None else None,
                        duration_sec=prepared['vod_info']['duration'],
                        media_context_path=root / 'media-context.json',
                    )
                highlight_media_status = _highlight_media_status(
                    result['highlights'], media_coverage, fallback_reason=media_init_error
                )
            result['highlight_media_status'] = highlight_media_status
        preview = build_qg1_preview(broadcast_map=projected["outline"], editorial_result=result,
            quality=quality, story_selection=projected["story_shadow"]["story_point_selection"],
            source_broadcast_map=projected["outline"], projection_mode="qg1_review_candidate")
        validate_qg1_preview_payload(preview, expected_broadcast_map=projected["outline"])
        if validate_only:
            warnings = list(_unreconciled_note_reads(root, prepared, payload)) + media_warnings
            rejected = result.get("rejected_proposals") or []
            unresolved_outcomes = result.get("unresolved_group_outcomes") or []
            for rej in rejected:
                warnings.append(f"rejected_proposal:{rej.get('proposal_index')}:{rej.get('reason')}")
            if unresolved_outcomes:
                warnings.append("unresolved_group_outcomes_present")
            dry_run = dict(
                status='valid_dry_run',
                completion_state=result['completion_state'],
                accepted_highlight_count=len(result.get('highlights') or []),
                prepared_revision=expected_revision,
                raw_response_sha256=raw_sha,
                warnings=warnings,
                written=False,
                external_transport_calls=0,
            )
            if highlight_media_status is not None:
                dry_run['highlight_media_status'] = highlight_media_status
            if rejected:
                dry_run['rejected_proposals'] = rejected
            if unresolved_outcomes:
                dry_run['unresolved_group_outcomes'] = unresolved_outcomes
            if include_read_summary:
                dry_run['read_summary'] = _session_read_summary(root, prepared)
            return dry_run

        raw = native_path(response_path).read_bytes()
        if hashlib.sha256(raw).hexdigest() != raw_sha:
            raise ValueError("current_conversation_response_changed")
        output = root / "report"
        if output.exists() and any(output.iterdir()):
            raise ValueError("current_conversation_new_report_only")

        _check_approval_window(prepared.get("authoring_approved_at"))
        _create(submission, dict(prepared_revision=expected_revision, raw_response_sha256=raw_sha,
            state="accepted_render_pending", author=prepared["identity"]["author"], external_transport_calls=0))
        with (root / "response.raw.json").open("xb") as stream:
            stream.write(raw)
        _create(root / "result.json", result)
        _create(root / "quality.json", quality)
        _create(root / "qg1-review-candidate.json", preview)
        paths = _render(prepared, result, preview, output)
        report = dict(status="new_normal_report_created", prepared_revision=expected_revision,
            raw_response_sha256=raw_sha, result_sha256=digest(result), paths=paths,
            external_transport_calls=0, manager_saved=False, published=False,
            original_report_changed=False, completion_state=result["completion_state"])
        clock = _authoring_time(root, prepared)
        if clock is not None:
            report['authoring_time'] = dict(clock, phase='generated_report')
        _create(terminal, report)
        return report

def _render(prepared, result, preview, output):
    from .models import VODInfo
    from .summary.report_generation import generate_reports
    from .outline.render import project_manager_outline_markdown
    projected = result["full_author_projection"]
    outline = dict(projected["outline"], points=preview["broadcast_map"]["points"])
    authority = dict(outline=outline, source_kind="generated_runtime_projection",
        revision_id=result["authority_revision_id"],
        source_path=str(native_path(prepared["identity"]["run_root"]) / "result.json"),
        manager_markdown=project_manager_outline_markdown(outline,
            duration_sec=prepared["vod_info"]["duration"]))
    paths = generate_reports(projected["summary"], VODInfo(**prepared["vod_info"]),
        prepared['source_bundle']['report']['signal_highlights'],
        prepared['source_bundle']['report']['chats'], str(output),
        srt_path=prepared["source"]["asset"]["source_locator"]["path"],
        authoritative_broadcast_map=authority, editorial_review_packet=preview,
        summary_pipeline_requested=prepared["identity"]["selected_pipeline"],
        summary_pipeline_actual=prepared["identity"]["selected_pipeline"],
        producer_code_version=prepared["identity"]["code_version"],
        artifact_discriminator="current-conversation:" + prepared["prepared_revision"],
        llm_provider_provenance=result["full_author_receipt"],
        work_dir=native_path(prepared["identity"]["work_root"]),
        job_local_index="authoring_approved_at" in prepared and bool(os.environ.get("LOKI_WORKSPACE")),
        **_report_source_kwargs(prepared))
    return dict(markdown=paths[0], html=paths[1], metadata=paths[2])

def _report_source_kwargs(prepared):
    from .editorial_current_sources import report_kwargs
    kwargs = report_kwargs(prepared['source_bundle'])
    kwargs.pop('chats')
    kwargs.pop('signal_highlights')
    return kwargs

def _load_anonymous_speaker_turns(*, source_dir, transcript_path, source_sha256, duration_sec=None):
    """Load hash-bound anonymous voice-change/overlap hints if staged alongside the SRT."""
    import math
    def _finite_num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    try:
        candidate = native_path(source_dir) / (native_path(transcript_path).stem + '.anonymous_turns.json')
        if not candidate.is_file():
            return None
        data = json.loads(candidate.read_text(encoding='utf-8-sig'))
        if (not isinstance(data, dict)
                or data.get('schema_version') != 'chzz.anonymous_voice_turns.v1'
                or data.get('source_sha256') != source_sha256
                or data.get('speaker_names_verified') is not False):
            return None
        if (duration_sec is not None and _finite_num(duration_sec)
                and _finite_num(data.get('duration_sec'))
                and abs(float(data['duration_sec']) - float(duration_sec)) > 2.0):
            return None
        transitions = [round(float(x), 2) for x in (data.get('transitions_sec') or ()) if _finite_num(x)]
        overlaps = [[round(float(pair[0]), 2), round(float(pair[1]), 2)]
                    for pair in (data.get('overlaps_sec') or ())
                    if isinstance(pair, (list, tuple)) and len(pair) == 2
                    and _finite_num(pair[0]) and _finite_num(pair[1])
                    and float(pair[1]) > float(pair[0])]
        if not transitions and not overlaps:
            return None
        return dict(transitions_sec=sorted(transitions), overlaps_sec=sorted(overlaps))
    except (OSError, ValueError, TypeError, OverflowError):
        return None

def _stt_page_windows_sec(result):
    """Return merged (start_sec, end_sec) intervals across STT rows (supports time_index)."""
    import math
    intervals = []
    def _is_num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    def _push(start_val, end_val):
        if _is_num(start_val):
            s = float(start_val)
            e = float(end_val) if _is_num(end_val) and float(end_val) >= s else s
            intervals.append((s, e))
    def _push_time_index(ti):
        if isinstance(ti, dict) and _is_num(ti.get('start_us')) and _is_num(ti.get('end_us')):
            _push(float(ti['start_us']) / 1_000_000.0, float(ti['end_us']) / 1_000_000.0)
            return True
        return False
    for row in result.get('records') or ():
        if isinstance(row, dict) and row.get('family', 'stt') == 'stt':
            if not _push_time_index(row.get('time_index')):
                _push(row.get('time_sec', row.get('start_sec')), row.get('end_sec'))
    cols = result.get('record_columns')
    rows = result.get('record_rows')
    defaults = result.get('record_defaults') or {}
    if isinstance(cols, list) and isinstance(rows, list) and rows:
        fam_idx = cols.index('family') if 'family' in cols else None
        ti_idx = cols.index('time_index') if 'time_index' in cols else None
        s_idx = cols.index('start_sec') if 'start_sec' in cols else (cols.index('time_sec') if 'time_sec' in cols else None)
        e_idx = cols.index('end_sec') if 'end_sec' in cols else None
        for row in rows:
            if not isinstance(row, list):
                continue
            fam = row[fam_idx] if fam_idx is not None and fam_idx < len(row) else defaults.get('family', 'stt')
            if fam != 'stt':
                continue
            ti = row[ti_idx] if ti_idx is not None and ti_idx < len(row) else defaults.get('time_index')
            if _push_time_index(ti):
                continue
            sv = row[s_idx] if s_idx is not None and s_idx < len(row) else defaults.get('start_sec', defaults.get('time_sec'))
            ev = row[e_idx] if e_idx is not None and e_idx < len(row) else defaults.get('end_sec')
            _push(sv, ev)
    if not intervals:
        return []
    intervals.sort()
    merged = [list(intervals[0])]
    for s, e in intervals[1:]:
        if s <= merged[-1][1] + 5.0:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged]

def _stt_row_clock_sec(ti, start_val, end_val):
    import math
    def _is_num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    if isinstance(ti, dict) and _is_num(ti.get('start_us')) and _is_num(ti.get('end_us')):
        s = float(ti['start_us']) / 1_000_000.0
        e = float(ti['end_us']) / 1_000_000.0
        return s, max(s, e)
    if _is_num(start_val):
        s = float(start_val)
        e = float(end_val) if _is_num(end_val) and float(end_val) >= s else s
        return s, e
    return None

def _compute_voice_tags(stt_items, transitions, overlaps):
    """Map STT row index -> compact anonymous voice marker using binary search."""
    if not stt_items or (not transitions and not overlaps):
        return {}, {}
    ov_starts = [ov[0] for ov in overlaps]
    max_ov_dur = max(((ov[1] - ov[0]) for ov in overlaps), default=0.0)
    row_tags = {}
    cue_tags = {}
    prev_end = None
    for row_idx, rid, s, e in stt_items:
        parts = []
        if transitions:
            if prev_end is not None and 0.0 <= s - prev_end <= 5.0:
                entry_lo = max(prev_end - 0.55, s - 0.65)
            else:
                entry_lo = s - 0.45
            entry_hi = min(e, s + 0.45)
            if entry_hi >= entry_lo and bisect_right(transitions, entry_hi) > bisect_left(transitions, entry_lo):
                parts.append('turn')
            if e - s > 0.70:
                inner_lo, inner_hi = s + 0.45, e - 0.20
                if inner_hi >= inner_lo and bisect_right(transitions, inner_hi) > bisect_left(transitions, inner_lo):
                    parts.append('turn_within')
        if overlaps:
            ov_lo = max(s + 0.05, s)
            ov_hi = max(e - 0.05, s)
            scan_start = bisect_left(ov_starts, ov_lo - max_ov_dur)
            scan_end = bisect_left(ov_starts, ov_hi)
            for k in range(scan_start, scan_end):
                ov_s, ov_e = overlaps[k]
                if ov_e > ov_lo and ov_s < ov_hi:
                    parts.append('overlap')
                    break
        if parts:
            tag = '+'.join(parts)
            row_tags[row_idx] = tag
            if isinstance(rid, str) and rid:
                cue_tags[rid] = tag
        prev_end = e
    return row_tags, cue_tags

def _attach_anonymous_voice_hints(result, anon_turns):
    """Attach untruncated window hints and cue-local voice_hint markers without mutating stored pages."""
    if not isinstance(anon_turns, dict):
        return result, None
    windows = _stt_page_windows_sec(result)
    if not windows:
        return result, None
    transitions = sorted(anon_turns.get('transitions_sec') or ())
    overlaps = sorted(anon_turns.get('overlaps_sec') or ())
    page_transitions = [t for t in transitions if any(s <= t <= e for s, e in windows)]
    page_overlaps = [ov for ov in overlaps if any(ov[0] < e and ov[1] > s for s, e in windows)]
    stt_items = []
    is_compact = (result.get('schema_version') == 'ew.owner_read.v1'
                  and isinstance(result.get('record_columns'), list)
                  and isinstance(result.get('record_rows'), list))
    if is_compact:
        cols = result['record_columns']
        rows = result['record_rows']
        defaults = result.get('record_defaults') or {}
        fam_idx = cols.index('family') if 'family' in cols else None
        rid_idx = cols.index('record_id') if 'record_id' in cols else None
        ti_idx = cols.index('time_index') if 'time_index' in cols else None
        s_idx = cols.index('start_sec') if 'start_sec' in cols else (cols.index('time_sec') if 'time_sec' in cols else None)
        e_idx = cols.index('end_sec') if 'end_sec' in cols else None
        for idx, row in enumerate(rows):
            if not isinstance(row, list):
                continue
            fam = row[fam_idx] if fam_idx is not None and fam_idx < len(row) else defaults.get('family', 'stt')
            if fam != 'stt':
                continue
            rid = row[rid_idx] if rid_idx is not None and rid_idx < len(row) else defaults.get('record_id')
            ti = row[ti_idx] if ti_idx is not None and ti_idx < len(row) else defaults.get('time_index')
            sv = row[s_idx] if s_idx is not None and s_idx < len(row) else defaults.get('start_sec', defaults.get('time_sec'))
            ev = row[e_idx] if e_idx is not None and e_idx < len(row) else defaults.get('end_sec')
            clock = _stt_row_clock_sec(ti, sv, ev)
            if clock is not None:
                stt_items.append((idx, rid, clock[0], clock[1]))
    else:
        for idx, row in enumerate(result.get('records') or ()):
            if not isinstance(row, dict) or row.get('family', 'stt') != 'stt':
                continue
            clock = _stt_row_clock_sec(row.get('time_index'), row.get('start_sec', row.get('time_sec')), row.get('end_sec'))
            if clock is not None:
                stt_items.append((idx, row.get('record_id'), clock[0], clock[1]))
    row_tags, cue_tags = _compute_voice_tags(stt_items, transitions, overlaps)
    if not page_transitions and not page_overlaps and not row_tags:
        return result, None
    wired = result
    if row_tags:
        if is_compact:
            cols = result['record_columns']
            rows = result['record_rows']
            if 'voice_hint' not in cols:
                wired = {
                    **result,
                    'record_columns': [*cols, 'voice_hint'],
                    'record_rows': [[*row, row_tags.get(idx)] for idx, row in enumerate(rows)],
                }
        elif isinstance(result.get('records'), list):
            wired = {
                **result,
                'records': [
                    ({**row, 'voice_hint': row_tags[idx]} if idx in row_tags and isinstance(row, dict) else row)
                    for idx, row in enumerate(result['records'])
                ],
            }
    payload = dict(
        transitions_sec=page_transitions,
        overlaps_sec=page_overlaps,
        note='anonymous voice-change/overlap hints only; speaker names unverified',
    )
    if cue_tags:
        payload['cue_hints'] = cue_tags
    return wired, payload

def _stt_citation_refs_for_wire(result, *, dups):
    """Map duplicate-cue STT record_id -> exact e<N> on CLI wire without mutating stored artifacts."""
    if not dups:
        return {}
    record_ids = set()
    for row in result.get('records') or ():
        if isinstance(row, dict) and row.get('family', 'stt') == 'stt' and isinstance(row.get('record_id'), str):
            record_ids.add(row['record_id'])
    cols = result.get('record_columns')
    rows = result.get('record_rows')
    defaults = result.get('record_defaults') or {}
    if isinstance(cols, list) and isinstance(rows, list) and rows:
        if 'record_id' in cols:
            rid_idx = cols.index('record_id')
            fam_idx = cols.index('family') if 'family' in cols else None
            for row in rows:
                if not isinstance(row, list) or rid_idx >= len(row):
                    continue
                fam = row[fam_idx] if fam_idx is not None and fam_idx < len(row) else defaults.get('family', 'stt')
                if fam == 'stt' and isinstance(row[rid_idx], str):
                    record_ids.add(row[rid_idx])
        elif isinstance(defaults.get('record_id'), str):

            fam_idx = cols.index('family') if 'family' in cols else None
            for row in rows:
                if not isinstance(row, list):
                    continue
                fam = row[fam_idx] if fam_idx is not None and fam_idx < len(row) else defaults.get('family', 'stt')
                if fam == 'stt':
                    record_ids.add(defaults['record_id'])
                    break
    return {rid: dups[rid] for rid in record_ids if rid in dups}

def _is_full_prepared(prepared) -> bool:
    return isinstance(prepared, dict) and (
        prepared.get('schema_version') == SCHEMA
        or ('spec_sha256' in prepared and 'identity' in prepared)
    )

def _resolve_wire_hints_seal(root, prepared):
    """Resolve authoritative (has_seal_key, expected_sha, full_prepared) for wire-read-hints.json."""
    if _is_full_prepared(prepared):
        return 'wire_read_hints_sha256' in prepared, prepared.get('wire_read_hints_sha256'), prepared
    if isinstance(prepared, dict) and 'wire_read_hints_sha256' in prepared:
        return True, prepared['wire_read_hints_sha256'], prepared
    if root is not None:
        resolved = native_path(root).resolve()
        cached = _VERIFIED_WIRE_HINTS_SEAL.get(str(resolved))
        if cached is not None:
            cached_rev, has_key, expected_sha, cached_stat = cached
            if (cached_stat == _prepared_stat(resolved)
                    and (not isinstance(prepared, dict) or 'prepared_revision' not in prepared or cached_rev == prepared['prepared_revision'])):
                return has_key, expected_sha, prepared
        prepared_file = root / 'prepared.json'
        if os.path.lexists(prepared_file):
            _, full_prepared, _ = _load(root)
            return 'wire_read_hints_sha256' in full_prepared, full_prepared.get('wire_read_hints_sha256'), full_prepared
        if isinstance(prepared, dict) and 'prepared_revision' in prepared:
            return False, None, prepared
    return None, None, prepared

def _load_wire_read_hints(root, *, prepared=None):
    """Load and authenticate compact wire-read-hints.json against prepared.json's seal."""
    if root is None:
        return None
    has_seal_key, expected_sha, verified_prepared = _resolve_wire_hints_seal(root, prepared)
    hints_path = root / 'wire-read-hints.json'
    if hints_path.is_symlink():
        raise ValueError('current_conversation_wire_hints_changed')
    if has_seal_key is True and (not isinstance(expected_sha, str) or not re.fullmatch(r'[0-9a-f]{64}', expected_sha)):
        raise ValueError('current_conversation_wire_hints_changed')
    if not os.path.lexists(hints_path):
        if has_seal_key and expected_sha:
            raise ValueError('current_conversation_wire_hints_changed')
        return None
    if not hints_path.is_file():
        raise ValueError('current_conversation_wire_hints_changed')
    if has_seal_key is not True:
        raise ValueError('current_conversation_wire_hints_changed')
    try:
        raw = hints_path.read_bytes()
    except OSError as exc:
        raise ValueError('current_conversation_wire_hints_changed') from exc
    if expected_sha is not None and hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError('current_conversation_wire_hints_changed')
    try:
        data = json.loads(raw.decode('utf-8-sig'))
    except ValueError as exc:
        raise ValueError('current_conversation_wire_hints_changed') from exc
    if not isinstance(data, dict) or data.get('schema_version') != 'chzz.wire_read_hints.v1':
        raise ValueError('current_conversation_wire_hints_changed')
    if (isinstance(verified_prepared, dict) and 'prepared_revision' in data
            and data['prepared_revision'] != verified_prepared.get('prepared_revision')):
        raise ValueError('current_conversation_wire_hints_changed')
    return data

def cli_result_json(result, *, job_root=None, include_read_summary=False, _prepared=None):
    """Share the exact bounded read wire with the standalone Loki CLI."""
    if isinstance(result, dict):
        if result.get('schema_version') == 'ew.read_result.v1' and result.get('read_page_policy') == 'balanced_compact_v1':
            from .evidence_world.owner_payload import compact_read
            result = compact_read(result)
        if result.get('schema_version') in {'ew.owner_read.v1', 'ew.read_result.v1'}:
            if _prepared is not None or job_root is not None:
                root = native_path(job_root).resolve() if job_root is not None else None
                _, _, prepared = _resolve_wire_hints_seal(root, _prepared)
                hints = _load_wire_read_hints(root, prepared=prepared)
                if (include_read_summary or hints is None) and root is not None and not _is_full_prepared(prepared):
                    if os.path.lexists(root / 'prepared.json'):
                        root, prepared, _ = _load(root)
                        hints = _load_wire_read_hints(root, prepared=prepared)
                additions = {}
                if include_read_summary and root is not None and prepared is not None:
                    additions['session_read_summary'] = _session_read_summary(root, prepared)
                if hints is not None:
                    dups = hints.get('duplicate_stt_record_refs') or {}
                    anon_turns = hints.get('anonymous_voice_turns')
                elif prepared is not None:
                    dups = (prepared['duplicate_stt_record_refs']
                            if 'duplicate_stt_record_refs' in prepared
                            else _duplicate_stt_record_refs((prepared.get('source') or {}).get('records') or ()))
                    anon_turns = None
                else:
                    dups, anon_turns = {}, None
                stt_refs = _stt_citation_refs_for_wire(result, dups=dups)
                if stt_refs:
                    additions['stt_citation_refs'] = stt_refs
                result, voice_slice = _attach_anonymous_voice_hints(result, anon_turns)
                if voice_slice is not None:
                    additions['anonymous_voice_turns'] = voice_slice
                if additions:
                    result = {**result, **additions}
            return canonical_json(result)
    return json.dumps(result, ensure_ascii=False, indent=2) + '\n'
