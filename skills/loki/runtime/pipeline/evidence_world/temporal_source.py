"""This package reads VOD evidence, never a live session database."""

from .contracts import EvidenceError

def materialize(**kwargs):
    raise EvidenceError("temporal_session_missing")

def iter_temporal_records(asset):
    raise EvidenceError("temporal_session_missing")

def read_temporal(asset, record, payload):
    raise EvidenceError("temporal_session_missing")
