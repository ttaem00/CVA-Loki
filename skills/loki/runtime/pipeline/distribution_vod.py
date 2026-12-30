"""Standalone jobs do not accept provider-issued source grants."""

def distribution_source(cfg, video_no=None):
    if "_distribution_vod_source" in cfg:
        raise ValueError("distribution_vod_source_mismatch")
    return None
