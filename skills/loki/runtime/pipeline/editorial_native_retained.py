"""A standalone job has only its original local read path."""

from contextlib import nullcontext

def native_retained_saved_read(job_root):
    return nullcontext()

def align_retained_clock(archive, video_no, output):
    from .media_tools.contracts import MediaToolError

    raise MediaToolError("display_clock_unverified", "the archived display clock is unavailable")

def published_frozen_original(logical, *, work, video_no, sha256, duration_sec):
    return None
