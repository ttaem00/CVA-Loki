import copy

import os

import json

import hashlib

import math

import time

import re

import zlib

import numpy as np

import wave

from collections import Counter

SAMPLE_RATE = 16000

WHISPER_MAX_CHUNK_SEC = 15

ASR_CANONICAL_POLICY_REVISION = "whisper-token-bound-canonical-v1"

WHISPER_BATCH_CANDIDATES = (1, 2, 4)

WHISPER_BATCH_BYTES_PER_ITEM = 512 * 1024 * 1024

WHISPER_BATCH_MIN_RESERVE_BYTES = 2 * 1024 * 1024 * 1024

COMPRESSION_RATIO_THRESHOLD = 2.0

def resolve_whisper_batch_size(device, torch_module, environ=None):
    """Whisper batch를 명시적 override 또는 현재 여유 VRAM으로 결정한다.

    반환값은 ``(batch_size, reason)``. GPU 제품명은 판단에 사용하지 않는다.
    ``WHISPER_BATCH_SIZE``가 있으면 기존 운영 계약대로 그 값을 우선한다.
    """
    env = os.environ if environ is None else environ
    override = env.get("WHISPER_BATCH_SIZE")
    if override is not None:
        try:
            requested = max(1, int(override))
        except (TypeError, ValueError):
            requested = 4
            return requested, f"override_invalid={override!r}; fallback={requested}"
        return requested, f"override={requested}"

    if device != "cuda":
        return 1, "cpu_safe_default"

    try:
        free_bytes, total_bytes = torch_module.cuda.mem_get_info()
    except Exception as exc:
        return 4, f"cuda_memory_unavailable={type(exc).__name__}; fallback=4"

    reserve_bytes = max(
        WHISPER_BATCH_MIN_RESERVE_BYTES,
        int(total_bytes * 0.15),
    )
    usable_bytes = max(0, int(free_bytes) - reserve_bytes)
    capacity = max(1, usable_bytes // WHISPER_BATCH_BYTES_PER_ITEM)
    selected = max(
        candidate
        for candidate in WHISPER_BATCH_CANDIDATES
        if candidate <= capacity
    )
    reason = (
        f"adaptive free={free_bytes / (1024 ** 3):.1f}GiB "
        f"total={total_bytes / (1024 ** 3):.1f}GiB "
        f"reserve={reserve_bytes / (1024 ** 3):.1f}GiB"
    )
    return selected, reason

def next_lower_whisper_batch_size(current):
    """OOM 후 같은 청크를 재시도할 절반 이하의 안전 후보를 반환한다."""
    if current <= 1:
        return 1
    ceiling = max(1, current // 2)
    return max(
        candidate
        for candidate in WHISPER_BATCH_CANDIDATES
        if candidate <= ceiling
    )

def is_cuda_oom(exc, torch_module):
    """PyTorch 버전 차이를 흡수한 CUDA OOM 판정."""
    oom_types = []
    for owner in (torch_module, getattr(torch_module, "cuda", None)):
        oom_type = getattr(owner, "OutOfMemoryError", None)
        if isinstance(oom_type, type):
            oom_types.append(oom_type)
    if oom_types and isinstance(exc, tuple(oom_types)):
        return True
    return isinstance(exc, RuntimeError) and "out of memory" in str(exc).lower()

def format_timestamp(seconds):
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds % 1) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

def load_audio(audio_path):
    with wave.open(audio_path, "rb") as wf:
        frames = wf.readframes(wf.getnframes())
        audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if len(audio) == 0:
        raise ValueError(f"오디오 파일이 비어 있습니다: {audio_path}")
    return audio

def compression_ratio(text):
    """텍스트의 zlib 압축률. 높을수록 반복적(환각 가능성)."""
    text_bytes = text.encode("utf-8")
    return len(text_bytes) / len(zlib.compress(text_bytes))

def is_hallucination(text):
    """환각 여부를 종합 판단한다."""
    text = text.strip()
    if not text:
        return True


    if len(text) > 10 and compression_ratio(text) > COMPRESSION_RATIO_THRESHOLD:
        return True


    words = text.split()
    if len(words) >= 6:

        for n in range(2, min(6, len(words) // 2 + 1)):
            ngrams = [" ".join(words[i:i+n]) for i in range(len(words) - n + 1)]
            counts = Counter(ngrams)
            if counts.most_common(1)[0][1] >= 3:
                return True


    if len(set(words)) == 1 and len(words) >= 3:
        return True

    return False

def get_speech_segments(audio, vad_model, vad_utils):
    """Silero VAD로 음성 구간만 추출한다. [(start_sample, end_sample), ...]"""
    import torch

    get_speech_timestamps = vad_utils[0]
    audio_tensor = torch.from_numpy(audio).float()

    speech_timestamps = get_speech_timestamps(
        audio_tensor,
        vad_model,
        sampling_rate=SAMPLE_RATE,
        threshold=0.5,
        min_speech_duration_ms=250,
        min_silence_duration_ms=500,
        speech_pad_ms=300,
    )

    segments = []
    for ts in speech_timestamps:
        segments.append((ts["start"], ts["end"]))

    return segments

def merge_vad_into_chunks(
    speech_segments,
    total_samples,
    max_chunk_sec=WHISPER_MAX_CHUNK_SEC,
):
    """VAD 결과를 설정된 최대 길이 이하의 chunk로 묶는다."""
    max_samples = max_chunk_sec * SAMPLE_RATE
    if max_samples <= 0:
        raise ValueError("max_chunk_sec must be greater than zero")

    chunks = []
    current_start = None
    current_end = None

    for raw_start, raw_end in speech_segments:
        seg_start = max(0, min(int(raw_start), total_samples))
        seg_end = max(seg_start, min(int(raw_end), total_samples))
        cursor = seg_start

        while cursor < seg_end:
            if current_start is None:
                current_start = cursor
                current_end = cursor

            chunk_limit = current_start + max_samples
            if cursor >= chunk_limit:
                if current_end > current_start:
                    chunks.append((current_start, current_end))
                current_start = cursor
                current_end = cursor
                chunk_limit = current_start + max_samples

            current_end = max(current_end, min(seg_end, chunk_limit))
            cursor = current_end

            if current_end >= chunk_limit:
                chunks.append((current_start, current_end))
                current_start = None
                current_end = None

    if current_start is not None:
        chunks.append((current_start, current_end))

    return chunks

def parse_whisper_tokens(decoded_text, audio_duration_sec=30.0):
    """Whisper 출력에서 timestamp 토큰을 파싱한다.
    반환: (segments, last_timestamp)"""
    segments = []
    last_ts = 0.0
    audio_duration_sec = max(0.0, float(audio_duration_sec))

    pattern = r"<\|(\d+\.\d+)\|>(.*?)<\|(\d+\.\d+)\|>"
    matches = re.findall(pattern, decoded_text)

    for start_str, text, end_str in matches:
        text = text.strip()
        if not text:
            continue
        start = min(float(start_str), audio_duration_sec)
        end = min(float(end_str), audio_duration_sec)
        if end <= start:
            continue
        segments.append({"start": start, "end": end, "text": text})
        last_ts = max(last_ts, end)

    if not segments:
        clean = re.sub(r"<\|.*?\|>", "", decoded_text).strip()
        if clean:
            segments.append({"start": 0, "end": audio_duration_sec, "text": clean})
            last_ts = audio_duration_sec

    all_ts = re.findall(r"<\|(\d+\.\d+)\|>", decoded_text)
    if all_ts:
        last_ts = max(
            last_ts,
            min(audio_duration_sec, max(float(t) for t in all_ts)),
        )

    return segments, last_ts

def bind_whisper_segment_origins(tokenizer, token_ids, segments, *, audio_duration_sec,
                                 part_num, chunk_index, global_chunk_index):
    """Prove segment ownership by original token positions, never by word/time proximity.

    The existing parser remains authoritative. Ambiguous/fallback parses retain
    their accepted cues but receive no canonical word alignment.
    """
    ids = [int(value) for value in token_ids]
    if len(ids) > 8192 or any(value < 0 for value in ids):
        raise ValueError("asr_token_sequence_unbounded")
    sequence_sha = hashlib.sha256(json.dumps(ids, separators=(",", ":")).encode("ascii")).hexdigest()
    candidates = []
    try:
        labels = tokenizer.convert_ids_to_tokens(ids)
        if len(labels) != len(ids):
            raise ValueError("asr_token_labels_invalid")
        timestamps = []
        for index, label in enumerate(labels):
            match = re.fullmatch(r"<\|(\d+\.\d+)\|>", str(label))
            if match:
                timestamps.append((index, min(float(match.group(1)), audio_duration_sec)))


        for offset in range(0, len(timestamps)-1, 2):
            (left, start), (right, end) = timestamps[offset:offset+2]
            text = tokenizer.decode(ids[left+1:right], skip_special_tokens=False).strip()
            if text and end > start:
                candidates.append({"start": start, "end": end, "text": text,
                                   "span_start": left, "span_end_exclusive": right+1})
        exact = len(candidates) == len(segments) and all(
            candidate["text"] == segment["text"] and candidate["start"] == segment["start"]
            and candidate["end"] == segment["end"]
            for candidate, segment in zip(candidates, segments))
    except (AttributeError, TypeError, ValueError, IndexError):
        exact = False
    bindings = []
    for index, segment in enumerate(segments):
        candidate = candidates[index] if exact else None
        origin = {"policy_revision": ASR_CANONICAL_POLICY_REVISION,
                  "part_num": part_num, "chunk_index": chunk_index,
                  "global_chunk_index": global_chunk_index, "sequence_sha256": sequence_sha,
                  "segment_index": index,
                  "token_start": candidate["span_start"]+1 if candidate else None,
                  "token_end_exclusive": candidate["span_end_exclusive"]-1 if candidate else None}
        bindings.append({"origin": origin,
                         "binding_status": "exact_token_span" if exact else "unbound",
                         "span_start": candidate["span_start"] if candidate else None,
                         "span_end_exclusive": candidate["span_end_exclusive"] if candidate else None,
                         "accepted_by_legacy_filter": not is_hallucination(segment["text"]),
                         "text": segment["text"]})
    return bindings

def _append_existing_whisper_word_alignment(
    model,
    processor,
    device,
    torch_dtype,
    audio,
    retained_batches,
    word_alignment_sink,
    time_offset=0,
    log_func=print,
    heartbeat_func=None,
    evaluate_speech_support=False,
):
    """Align already-generated Whisper tokens without a second ASR decode.

    The primary transcript remains authoritative. This optional pass only
    exposes word times from decoder cross-attention so anonymous speaker turns
    can split an existing cue. A failed batch leaves the baseline SRT intact.
    """
    import torch
    from transformers.utils import ModelOutput

    if not retained_batches:
        return 0
    if not hasattr(model, "_extract_token_timestamps"):
        raise RuntimeError("Whisper token timestamp extraction is unavailable")
    if not hasattr(processor.tokenizer, "_decode_asr"):
        raise RuntimeError("Whisper word timestamp decoding is unavailable")
    alignment_heads = getattr(model.generation_config, "alignment_heads", None)
    if alignment_heads is None:
        raise RuntimeError("Whisper alignment heads are unavailable")

    config = model.config
    had_attention_setting = hasattr(config, "_attn_implementation")
    original_attention_setting = getattr(config, "_attn_implementation", None)
    aligned_words = 0
    total_batches = len(retained_batches)
    total_chunks = sum(len(batch["chunks"]) for batch in retained_batches)
    completed_chunks = 0
    skipped_batches = 0
    log_func(
        f"    [화자 전환 정렬] 시작: {total_batches}개 배치, "
        f"{total_chunks}개 청크 (기존 Whisper 토큰으로 단어 시각 계산)"
    )
    try:


        config._attn_implementation = "eager"
        for batch_number, retained in enumerate(retained_batches, start=1):
            try:
                valid_rows = [index for index, prefix in enumerate(retained["decoder_prefix_ids"]) if prefix]
                if not valid_rows:
                    completed_chunks += len(retained["chunks"])
                    continue


                retained = {**retained,
                    "chunks": [retained["chunks"][index] for index in valid_rows],
                    "sequences": retained["sequences"][valid_rows],
                    "decoder_prefix_ids": [retained["decoder_prefix_ids"][index] for index in valid_rows],
                    "segment_bindings": [retained["segment_bindings"][index] for index in valid_rows]}
                chunk_audios = [audio[start:end] for start, end in retained["chunks"]]
                processed = processor(
                    chunk_audios,
                    sampling_rate=SAMPLE_RATE,
                    return_tensors="pt",
                    return_attention_mask=True,
                )
                input_features = processed.input_features.to(device, dtype=torch_dtype)
                attention_mask = processed.attention_mask.to(device)
                generated = retained["sequences"].to(device)
                prefixes = retained["decoder_prefix_ids"]
                if not prefixes or any(prefix != prefixes[0] for prefix in prefixes):
                    raise ValueError("asr_decoder_prefix_batch_mismatch")
                prefix = torch.tensor(prefixes, device=device, dtype=generated.dtype)
                prefix_count = prefix.shape[1]
                sequences = torch.cat([prefix, generated], dim=1)

                with torch.no_grad():
                    teacher = model(
                        input_features=input_features,
                        attention_mask=attention_mask,
                        decoder_input_ids=sequences[:, :-1],
                        output_attentions=True,
                        use_cache=False,
                        return_dict=True,
                    )
                token_timestamps = model._extract_token_timestamps(
                    ModelOutput(
                        cross_attentions=(teacher.cross_attentions,),
                        sequences=sequences,
                    ),
                    alignment_heads,
                    time_precision=0.02,
                    num_frames=attention_mask.sum(-1),
                    num_input_ids=prefix_count,
                )
                token_timestamps = token_timestamps[:, prefix_count:]




                original_logps = reversed_logps = None
                if evaluate_speech_support:
                    with torch.no_grad():
                        original_logps = teacher.logits.float().log_softmax(-1).gather(
                            -1, sequences[:, 1:].unsqueeze(-1)).squeeze(-1).cpu().tolist()


                    teacher = None
                    reversed_processed = processor(
                        [chunk[::-1].copy() for chunk in chunk_audios],
                        sampling_rate=SAMPLE_RATE, return_tensors="pt",
                        return_attention_mask=True)
                    with torch.no_grad():
                        reversed_teacher = model(
                            input_features=reversed_processed.input_features.to(device, dtype=torch_dtype),
                            attention_mask=reversed_processed.attention_mask.to(device),
                            decoder_input_ids=sequences[:, :-1], output_attentions=False,
                            use_cache=False, return_dict=True)
                        reversed_logps = reversed_teacher.logits.float().log_softmax(-1).gather(
                            -1, sequences[:, 1:].unsqueeze(-1)).squeeze(-1).cpu().tolist()
                    reversed_teacher = reversed_processed = None
                decode_time_precision = (
                    processor.feature_extractor.chunk_length
                    / model.config.max_source_positions
                )
                for index, (start_sample, end_sample) in enumerate(retained["chunks"]):
                    absolute_chunk_start = start_sample / SAMPLE_RATE + time_offset
                    bindings = retained.get("segment_bindings", [])
                    chunk_binding = bindings[index] if index < len(bindings) else {}
                    raw_chunk = chunk_binding.get("raw_chunk")
                    chunk_words = []
                    row_ids = generated[index].detach().cpu().tolist()
                    row_sha = hashlib.sha256(json.dumps(row_ids, separators=(",", ":")).encode("ascii")).hexdigest()
                    for binding in chunk_binding.get("segments", []):
                        if binding.get("binding_status") != "exact_token_span":
                            continue
                        left, right = binding["span_start"], binding["span_end_exclusive"]
                        origin = binding.get("origin", {})
                        if (type(left) is not int or type(right) is not int
                                or not 0 <= left < right <= len(row_ids)
                                or origin.get("sequence_sha256") != row_sha
                                or origin.get("token_start") != left+1
                                or origin.get("token_end_exclusive") != right-1
                                or processor.tokenizer.decode(row_ids[left+1:right-1], skip_special_tokens=False).strip() != binding["text"]
                                or binding["accepted_by_legacy_filter"] != (not is_hallucination(binding["text"]))):
                            continue
                        text_positions = [position for position in range(left+1, right-1)
                            if row_ids[position] < processor.tokenizer.eos_token_id]
                        if evaluate_speech_support and raw_chunk is not None and text_positions:
                            positions = [prefix_count+position-1 for position in text_positions]
                            original_mean = sum(original_logps[index][position] for position in positions)/len(positions)
                            reversed_mean = sum(reversed_logps[index][position] for position in positions)/len(positions)
                            gain = original_mean-reversed_mean
                            if not all(math.isfinite(value) for value in (original_mean, reversed_mean, gain)):
                                raise ValueError("asr_ordered_audio_support_nonfinite")
                            raw_segment = raw_chunk["segments"][origin["segment_index"]]
                            raw_segment["speech_support"] = {
                                "policy": "whisper-ordered-audio-support-v1", "threshold": 2.0,
                                "text_token_count": len(positions),
                                "mean_text_log_probability": original_mean,
                                "reversed_mean_text_log_probability": reversed_mean,
                                "ordered_audio_gain": gain,
                                "state": "uncertainty_hold" if gain < 2.0 else "model_supported_unverified",
                                "meaning": "ordered_native_text_support_not_speech_truth"}



                        _, optional = processor.tokenizer._decode_asr(
                            [{"tokens": generated[index:index+1, left:right],
                              "token_timestamps": token_timestamps[index:index+1, left:right]}],
                            return_timestamps="word", return_language=False,
                            time_precision=decode_time_precision,
                        )
                        decoded_words = optional.get("chunks", [])
                        segment_words = []
                        timed_words = []
                        unavailable_word_times = 0
                        valid = "".join(str(word.get("text") or "") for word in decoded_words).strip() == binding["text"]
                        for raw_word in decoded_words:
                            timestamp = raw_word.get("timestamp") or (None, None)
                            if len(timestamp) != 2 or any(type(value) not in (int, float)
                                    or not math.isfinite(value) for value in timestamp):
                                valid = False
                                continue
                            in_range = 0 <= timestamp[0] <= timestamp[1] <= (end_sample-start_sample)/SAMPLE_RATE+0.001
                            if not in_range:
                                valid = False
                            word = {"text": str(raw_word.get("text") or ""),
                                "start": absolute_chunk_start+float(timestamp[0]),
                                "end": absolute_chunk_start+float(timestamp[1]),
                                "origin": dict(binding["origin"]),
                                "binding_status": "exact_token_span"}
                            if in_range and timestamp[0] == timestamp[1]:




                                word["timestamp_status"] = "unavailable_zero_duration"
                                unavailable_word_times += 1
                            elif in_range:
                                timed_words.append(word)
                            segment_words.append(word)
                        if raw_chunk is not None:
                            raw_chunk["aligned_segments"].append({
                                "origin": dict(binding["origin"]), "words": segment_words,
                                "alignment_status": ("partially_bound" if timed_words else "timing_unavailable")
                                    if valid and unavailable_word_times else "bound" if valid else "unbound",
                                "timestamp_unavailable_count": unavailable_word_times,
                                "accepted_by_legacy_filter": binding["accepted_by_legacy_filter"]})
                        if valid and binding["accepted_by_legacy_filter"]:
                            chunk_words.extend(timed_words)
                    word_alignment_sink.extend(chunk_words)
                    aligned_words += len(chunk_words)
                    if raw_chunk is not None:
                        raw_chunk["alignment_completed"] = True
                completed_chunks += len(retained["chunks"])
                log_func(
                    f"    [화자 전환 정렬] 진행: {batch_number}/{total_batches} 배치, "
                    f"{completed_chunks}/{total_chunks} 청크, {aligned_words}개 단어"
                )
                if heartbeat_func is not None:
                    heartbeat_func()
            except Exception as exc:
                skipped_batches += 1
                log_func(
                    f"    [화자 전환 정렬] {batch_number}/{total_batches} 배치 "
                    f"건너뜀 ({len(retained['chunks'])}개 청크): {exc}"
                )
            finally:


                teacher = input_features = attention_mask = sequences = None
                generated = prefix = token_timestamps = None
                reversed_teacher = reversed_processed = None
                original_logps = reversed_logps = None
    finally:
        if had_attention_setting:
            config._attn_implementation = original_attention_setting
        else:
            try:
                delattr(config, "_attn_implementation")
            except AttributeError:
                pass

    log_func(
        f"    [화자 전환 정렬] 완료: {completed_chunks}/{total_chunks} 청크, "
        f"{aligned_words}개 단어, 건너뛴 배치 {skipped_batches}개"
    )
    return aligned_words

def bind_whisper_decoder_prefix(row_ids, segments, pad_token_id):
    """Bind the aggregate output to every native generation span, including reseeks."""
    if not segments:
        if any(token != pad_token_id for token in row_ids):
            raise ValueError("asr_decoder_prefix_unavailable")
        return [], []
    prefix = None
    aggregate, spans = [], []
    for segment in segments:
        full_ids, tokens = segment["full_ids"], segment["tokens"]
        bounds = segment["idxs"]
        if (len(bounds) != 2 or any(type(index) is not int for index in bounds)
                or not 0 < bounds[0] < bounds[1] <= len(full_ids)
                or list(tokens) != full_ids[bounds[0]:bounds[1]]):
            raise ValueError("asr_decoder_prefix_binding_invalid")
        if prefix is None:
            prefix = full_ids[:bounds[0]]
        if bounds[0] < len(prefix) or full_ids[:len(prefix)] != prefix:
            raise ValueError("asr_decoder_prefix_binding_invalid")
        spans.append({"aggregate_start": len(aggregate), "aggregate_end": len(aggregate)+len(tokens),
                      "native_start": bounds[0], "native_end": bounds[1], "native_sequence": full_ids})
        aggregate.extend(tokens)
    if row_ids[:len(aggregate)] != aggregate or any(token != pad_token_id for token in row_ids[len(aggregate):]):
        raise ValueError("asr_decoder_prefix_binding_invalid")
    return prefix, spans

def transcribe_audio(
    model, processor, device, torch_dtype,
    vad_model, vad_utils,
    audio_path,
    time_offset=0, part_num=0, total_parts=0,
    log_func=print,
    progress_func=None,
    chunk_offset=0,
    total_chunks_global=0,
    precomputed_speech_segments=None,
    preloaded_audio=None,
    stop_event=None,
    initial_prompt_text: str | None = None,
    turn_candidate_times=None,
    word_alignment_sink=None,
    retain_word_alignment: bool = False,
    defer_word_alignment: bool = False,
    alignment_request_sink=None,
    raw_decode_sink=None,
    require_speech_support: bool = False,
    recognition_language: str = "ko",
):
    """
    반환: (entries, total_chunks_in_this_part)
    preloaded_audio: VAD prescan 시 이미 로드한 ndarray → 재로드 생략
    stop_event: threading.Event — set() 시 루프 중단 후 부분 결과 반환
    """
    import torch
    if recognition_language not in ("auto", "ko", "ja", "en"):
        raise ValueError("asr_recognition_language_invalid")

    if require_speech_support and (raw_decode_sink is None or not retain_word_alignment
            or defer_word_alignment):
        raise ValueError("asr_speech_support_raw_alignment_required")

    log_func(f"\n  [{part_num}/{total_parts}] 자막 생성 중: {audio_path}")
    log_func(f"  시간 오프셋: {format_timestamp(time_offset)}")
    t_start = time.time()

    audio = preloaded_audio if preloaded_audio is not None else load_audio(audio_path)
    total_samples = len(audio)
    total_duration = total_samples / SAMPLE_RATE


    if precomputed_speech_segments is not None:
        speech_segments = precomputed_speech_segments
        log_func("  VAD 결과 재사용 (사전 분석)")
    else:
        log_func(f"  VAD 분석 중... (총 {total_duration:.0f}초)")
        speech_segments = get_speech_segments(audio, vad_model, vad_utils)

    speech_duration = sum(e - s for s, e in speech_segments) / SAMPLE_RATE
    if total_duration > 0:
        log_func(f"  음성 구간: {speech_duration:.0f}초 / {total_duration:.0f}초 ({speech_duration/total_duration*100:.0f}%)")
    else:
        log_func(f"  음성 구간: {speech_duration:.0f}초")

    if not speech_segments:
        log_func("  음성 없음, 건너뜀")
        return [], 0


    chunks = merge_vad_into_chunks(speech_segments, total_samples)
    total_chunks = len(chunks)

    entries = []
    count = 0
    turn_candidate_times = sorted(float(value) for value in (turn_candidate_times or []))
    word_alignment_sink = word_alignment_sink if word_alignment_sink is not None else []
    turn_alignment_requests = []





    _prompt_text = initial_prompt_text or (
        "안녕하세요, 환영합니다. 오늘도 재밌게 해봅시다! 자, 그러면 시작할게요."
        if recognition_language == "ko" else None
    )
    prompt_ids = (processor.get_prompt_ids(_prompt_text, return_tensors="pt").to(device)
                  if _prompt_text else None)



    batch_size, batch_reason = resolve_whisper_batch_size(device, torch)
    log_func(f"  Whisper GPU 배치: {batch_size} ({batch_reason})")

    bi = 0
    while bi < len(chunks):
        if stop_event is not None and stop_event.is_set():
            log_func("  [취소] 처리 중단됨")
            break

        batch = chunks[bi:bi + batch_size]
        chunk_audios = [audio[s:e] for s, e in batch]
        chunk_start_secs = [s / SAMPLE_RATE for s, _ in batch]
        input_features = None
        predicted_ids = None
        try:
            inputs = processor(
                chunk_audios,
                sampling_rate=SAMPLE_RATE,
                return_tensors="pt",
            )
            input_features = inputs.input_features.to(device, dtype=torch_dtype)

            with torch.no_grad():
                generation_config = copy.deepcopy(model.generation_config)
                generation_config.language = None
                generated_result = model.generate(
                    input_features,


                    generation_config=generation_config,
                    language=None if recognition_language == "auto" else recognition_language,
                    task="transcribe",
                    return_timestamps=True,
                    return_segments=True,
                    prompt_ids=prompt_ids,

                    condition_on_prev_tokens=False,
                    compression_ratio_threshold=1.35,
                    no_speech_threshold=0.6,
                    logprob_threshold=-1.0,
                    temperature=(0.0, 0.2, 0.4, 0.6, 0.8, 1.0),

                    num_beams=5,
                    no_repeat_ngram_size=3,
                    repetition_penalty=1.2,
                    length_penalty=1.0,
                )

            predicted_ids = generated_result["sequences"]
            generated_sequences = predicted_ids.detach().cpu().tolist()
            decoder_prefixes, decoder_generation_spans = [], []
            for row_index, row_ids in enumerate(generated_sequences):
                native_segments = [{"idxs": segment["idxs"],
                    "tokens": segment["tokens"].detach().cpu().tolist(),
                    "full_ids": segment["result"]["sequences"].detach().cpu().tolist()}
                    for segment in generated_result["segments"][row_index]]
                prefix, spans = bind_whisper_decoder_prefix(row_ids, native_segments, processor.tokenizer.pad_token_id)
                decoder_prefixes.append(prefix)
                decoder_generation_spans.append(spans)



            decoded_all = [processor.tokenizer.decode(row_ids,
                skip_special_tokens=False, decode_with_timestamps=True)
                for row_ids in generated_sequences]




            if turn_candidate_times or retain_word_alignment:
                retained_batch = {
                        "chunks": list(batch),
                        "sequences": predicted_ids.detach().cpu(),
                        "decoder_prefix_ids": decoder_prefixes,
                        "segment_bindings": [],
                    }
                turn_alignment_requests.append(retained_batch)
            else:
                retained_batch = None
            generated_sequences = predicted_ids.detach().cpu().tolist()
            del input_features, predicted_ids
        except Exception as exc:
            if device != "cuda" or not is_cuda_oom(exc, torch) or batch_size <= 1:
                raise
            previous_batch = batch_size
            batch_size = next_lower_whisper_batch_size(batch_size)
            del input_features, predicted_ids
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass
            log_func(
                f"  [GPU 메모리 자동 조정] batch {previous_batch} → "
                f"{batch_size}; 같은 청크부터 재시도"
            )
            continue

        for bj, (decoded, chunk_start_sec, chunk_bounds) in enumerate(
            zip(decoded_all, chunk_start_secs, batch)
        ):
            ci = bi + bj
            chunk_duration_sec = (chunk_bounds[1] - chunk_bounds[0]) / SAMPLE_RATE
            segments, _ = parse_whisper_tokens(
                decoded,
                audio_duration_sec=chunk_duration_sec,
            )
            bindings = bind_whisper_segment_origins(processor.tokenizer, generated_sequences[bj], segments,
                audio_duration_sec=chunk_duration_sec, part_num=part_num, chunk_index=ci,
                global_chunk_index=chunk_offset+ci)

            raw_chunk = None
            if raw_decode_sink is not None:
                raw_chunk = {
                    "part_num": part_num,
                    "chunk_index": ci,
                    "source_start_sec": chunk_bounds[0] / SAMPLE_RATE + time_offset,
                    "source_end_sec": chunk_bounds[1] / SAMPLE_RATE + time_offset,
                    "decoded_text": decoded,
                    "policy_revision": ASR_CANONICAL_POLICY_REVISION,
                    "generated_token_ids": generated_sequences[bj],
                    "decoder_prefix_ids": decoder_prefixes[bj],
                    "native_generation_spans": decoder_generation_spans[bj],
                    "global_chunk_index": chunk_offset+ci,
                    "segments": [],
                    "aligned_segments": [],
                    "alignment_completed": False,
                }

            for segment_index, seg in enumerate(segments):
                abs_start = seg["start"] + chunk_start_sec + time_offset
                abs_end = seg["end"] + chunk_start_sec + time_offset
                binding = bindings[segment_index]
                rejected = not binding["accepted_by_legacy_filter"]
                if raw_chunk is not None:
                    raw_chunk["segments"].append({
                        "segment_index": segment_index,
                        "start": abs_start,
                        "end": abs_end,
                        "text": seg["text"],
                        "accepted_by_legacy_filter": not rejected,
                        "decision_reason": "legacy_repetition_filter_rejected" if rejected else "legacy_filter_accepted_not_semantically_verified",
                        "origin": dict(binding["origin"]),
                        "binding_status": binding["binding_status"],
                    })

                if rejected:
                    log_func(f"    [환각 필터] {seg['text'][:50]}...")
                    continue

                count += 1
                entries.append({"start": abs_start, "end": abs_end, "text": seg["text"],
                                "origin": dict(binding["origin"]),
                                "binding_status": binding["binding_status"]})
                log_func(f"    #{count} [{format_timestamp(abs_start)} --> {format_timestamp(abs_end)}] {seg['text']}")

            if raw_chunk is not None:
                raw_decode_sink.append(raw_chunk)
            if retained_batch is not None:
                retained_batch["segment_bindings"].append({"segments": bindings, "raw_chunk": raw_chunk})


            elapsed = time.time() - t_start
            current_chunk = chunk_offset + ci + 1
            effective_total = total_chunks_global if total_chunks_global > 0 else total_chunks
            progress_pct = (current_chunk / effective_total * 100) if effective_total > 0 else 0
            log_func(f"    -- chunk {ci+1}/{total_chunks} ({progress_pct:.0f}%) | {elapsed:.0f}초 경과")

            if progress_func is not None:
                progress_func(current_chunk, effective_total)

        bi += len(batch)

    if defer_word_alignment and alignment_request_sink is not None:
        alignment_request_sink.extend(turn_alignment_requests)
    elif turn_alignment_requests:
        try:
            aligned_word_count = _append_existing_whisper_word_alignment(
                model,
                processor,
                device,
                torch_dtype,
                audio,
                turn_alignment_requests,
                word_alignment_sink,
                time_offset=time_offset,
                log_func=log_func,
                evaluate_speech_support=require_speech_support,
            )
            log_func(f"  화자 전환 단어 정렬: {aligned_word_count}개")
        except Exception as exc:
            log_func(f"  [화자 전환 정렬 미적용] {exc}")

    if require_speech_support:
        accepted_origins = set()
        for retained in turn_alignment_requests:
            for chunk_binding in retained["segment_bindings"]:
                for segment in chunk_binding["raw_chunk"]["segments"]:
                    support = segment.get("speech_support")
                    accepted = (segment["accepted_by_legacy_filter"] and support is not None
                        and support["state"] == "model_supported_unverified")
                    segment["accepted_for_live_projection"] = accepted
                    if not accepted and segment["accepted_by_legacy_filter"]:
                        segment["decision_reason"] = "speech_support_uncertainty_hold" if support else "speech_support_unavailable_hold"
                    if accepted:
                        accepted_origins.add(json.dumps(segment["origin"], sort_keys=True))
        entries = [entry for entry in entries
            if json.dumps(entry["origin"], sort_keys=True) in accepted_origins]
        word_alignment_sink[:] = [word for word in word_alignment_sink
            if json.dumps(word["origin"], sort_keys=True) in accepted_origins]

    elapsed = time.time() - t_start
    log_func(f"  완료: {len(entries)}개 자막 ({elapsed:.1f}초 소요)")

    if device == "cuda":
        try:
            torch.cuda.empty_cache()
        except Exception:
            pass

    return entries, total_chunks
