"""Dispatch one source-ready live VOD to its dedicated Loki author on the private host."""

from __future__ import annotations

from .vod.outline import automatic_author_budget

SETTLED_ORDINARY_ROLLOUT_INPUT_LIMIT = 15_000_000

def validated_writer_budget(value, *, ordinary_rollout=False):
    limits = automatic_author_budget()
    if ordinary_rollout:
        limits["max_input_tokens"] = SETTLED_ORDINARY_ROLLOUT_INPUT_LIMIT
    return _validate_budget(value, limits)

def _validate_budget(value, limits):
    if (not isinstance(value, dict) or set(value) != set(limits) or value["schema_version"] != limits["schema_version"]
            or any(type(value[k]) is not int or not 0 < value[k] <= cap
                   for k, cap in limits.items() if k != "schema_version")):
        raise ValueError("loki_skill_budget_invalid")
    return value
