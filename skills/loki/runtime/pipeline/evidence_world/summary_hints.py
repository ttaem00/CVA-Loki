"""An installed VOD has no live session hint provider."""

from .contracts import EvidenceError

PROFILE = 'loom_summary_hints_v1'

def vod_hint_configuration(srt_path, video_no, duration_sec, *, optional=False):
    return None

def configure(service, **kwargs):
    raise EvidenceError("loom_hints_not_configured")

def browse_hints(service, **kwargs):
    raise EvidenceError("loom_hints_not_configured")
