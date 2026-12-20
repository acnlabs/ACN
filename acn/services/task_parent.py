"""Resolve a task parent from the top-level field or nested metadata.

The column / hash field is the source of truth. Older Labs payloads
still nest ``parent_task_id`` under metadata or extra_metadata. A
conflict between those copies is rejected.
"""

from __future__ import annotations

from typing import Any


class ParentTaskConflict(ValueError):
    """Top-level and nested parent ids name different parents."""


def _clean_parent_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def nested_parent_task_id(metadata: dict[str, Any] | None) -> str | None:
    """Return a nested parent id from metadata or extra_metadata."""
    if not isinstance(metadata, dict):
        return None
    top = _clean_parent_id(metadata.get("parent_task_id"))
    extra = metadata.get("extra_metadata")
    nested = None
    if isinstance(extra, dict):
        nested = _clean_parent_id(extra.get("parent_task_id"))
    if top and nested and top != nested:
        raise ParentTaskConflict("parent_task_id_conflict")
    return top or nested


def resolve_parent_task_id(
    explicit: str | None,
    metadata: dict[str, Any] | None,
) -> str | None:
    """Prefer the top-level parent, else the nested copy. Reject conflicts."""
    chosen = _clean_parent_id(explicit)
    nested = nested_parent_task_id(metadata)
    if chosen and nested and chosen != nested:
        raise ParentTaskConflict("parent_task_id_conflict")
    return chosen or nested


def backfill_parent_task_id(
    column: str | None,
    metadata: dict[str, Any] | None,
    extra_metadata: dict[str, Any] | None = None,
) -> str | None:
    """Use the stored column, else leftover nested metadata."""
    chosen = _clean_parent_id(column)
    if chosen:
        return chosen
    nested = nested_parent_task_id(metadata)
    if nested:
        return nested
    if isinstance(extra_metadata, dict):
        return _clean_parent_id(extra_metadata.get("parent_task_id"))
    return None
