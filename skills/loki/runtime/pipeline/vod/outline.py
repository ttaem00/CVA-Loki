"""Resolve the BroadcastMap authority consumed by normal VOD report rendering.

This module owns only source-path selection and saved/generated authority
precedence.  Generation, report projection, and VOD orchestration remain with
their established owners.
"""

from __future__ import annotations

def automatic_author_budget():
    from ..editorial_production_job import AUTHOR_ACTIVE_BUDGET_SCHEMA
    return dict(schema_version=AUTHOR_ACTIVE_BUDGET_SCHEMA, max_attempts=96,
                max_input_tokens=10_000_000, max_output_tokens=160_000, seconds=3600)
