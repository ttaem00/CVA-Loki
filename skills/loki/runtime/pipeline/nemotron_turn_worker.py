"""Contained inference worker for the optional Nemotron 3 turn adapter."""

from __future__ import annotations

import math

from pathlib import Path

import wave

MODEL_REVISION = "f667ed73aee57d40cc39428eb768b4fd87a0a29e"

MODEL_HASHES = {
    "config.json": "dd795ec07ffa09acf18d231aa3fa8642aa5c521760953754e02559a7413b6873",
    "model.safetensors": "c074d86335b3b794f8fa5edc25594558f128bdb3914d27806a3a5a2e44963cb6",
    "processor_config.json": "91726746788a024a2f0f2f699a6c3667f0d74e6a0e9288fc44fe3018e23af68e",
}

def _read_wav(path: Path):
    import numpy as np

    with wave.open(str(path), "rb") as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000):
            raise RuntimeError("audio_contract_mismatch")
        frames = audio.readframes(audio.getnframes())
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0

def _infer(model, processor, audio, *, time_offset: float) -> dict:
    import torch

    from pipeline.speaker_turns import derive_anonymous_evidence

    inputs = processor(audio, sampling_rate=16000).to(model.device, dtype=model.dtype)
    with torch.inference_mode():
        logits = model(**inputs).logits.detach().cpu()
    extracted = processor.extract_speaker_dict(logits)[0]
    segments = [
        {
            "start": round(float(row["Start"]), 3),
            "end": round(float(row["End"]), 3),
            "speaker": int(row["Speaker"]),
        }
        for row in extracted
        if math.isfinite(float(row["Start"]))
        and math.isfinite(float(row["End"]))
        and float(row["End"]) > float(row["Start"])
    ]
    anonymous = derive_anonymous_evidence(
        {"segments": segments}, time_offset=time_offset
    )




    return {
        "transitions": anonymous["transitions"],
        "strict_transitions": anonymous.get("strict_transitions", []),
        "overlaps": anonymous["overlaps"],
        "backends": ["nemotron3"],
    }
