"""Standalone jobs cannot claim a live server's writer or transcript."""

from .editorial_contract import LIVE_VOD_CODEX_PIN_SCOPE

def _check_standalone(cfg):
    if "_" + LIVE_VOD_CODEX_PIN_SCOPE in cfg or cfg.get("live_finalize_archive") or cfg.get("live_finalize_source"):
        raise ValueError("loki_private_live_source_unavailable")

def live_vod_codex_author_pin(cfg, *, video_no=None):
    _check_standalone(cfg)
    return None
