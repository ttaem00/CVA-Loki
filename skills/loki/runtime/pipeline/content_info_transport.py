"""Standalone content-reference transport boundary."""

def fetch_content_reference(url: str) -> tuple[bool, str, str]:
    from .content_info_ingest import _fetch_single_attempt

    return _fetch_single_attempt(url)
