"""Tag property values in both registry formats (02 ``ownership.tag_format``):
``list_kv`` ``[{Key, Value}]`` and ``map`` ``{k: v}``. The ``tag`` operation
of the cloud operation API (``extension``) always takes the list form."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

__all__ = ["dropped_tags", "put_tags", "tag_map", "tags_in_format", "tags_list"]

# Keys the cloud reserves (AWS: ``aws:cloudformation:stack-name``…): never written, never removed.
RESERVED_PREFIX = "aws:"


def tag_map(value: Any) -> dict[str, str]:
    """A tag property's value in either format → ``{k: v}``."""
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {t["Key"]: t.get("Value", "") for t in value or []}


def tags_list(tags: dict[str, str]) -> list[dict[str, str]]:
    """``{k: v}`` → ``[{Key, Value}]``, sorted by key."""
    return [{"Key": k, "Value": v} for k, v in sorted(tags.items())]


def tags_in_format(tags: dict[str, str], tag_format: str | None) -> Any:
    """``{k: v}`` as a tag property value: a map for ``map``, else ``list_kv``."""
    return dict(sorted(tags.items())) if tag_format == "map" else tags_list(tags)


def dropped_tags(owned: Iterable[str], wanted: dict[str, str]) -> list[str]:
    """The tag keys to remove from an object: those the engine wrote before
    (``owned``, engine 03 § owned_tags: the request's ``prior.owned_tags``)
    that the program no longer wants ("an owned tag removed from the program
    is removed from the object"). Never a key the engine did not write (a
    foreign tag survives), never a key the cloud reserves (``aws:``)."""
    return sorted(k for k in set(owned) if k not in wanted and not k.lower().startswith(RESERVED_PREFIX))


def put_tags(current: dict[str, str], owned: Iterable[str], wanted: dict[str, str]) -> dict[str, str]:
    """The whole tag set a put-style tag write (a composite's ``tags`` step,
    S3 ``PutBucketTagging``) sends (engine 05 § apply, Tags; simulation
    finding F8): the object's ``current`` tags without the owned keys the
    program dropped (``dropped_tags``), plus the ``wanted`` ones. Every other
    key on the object — another tool's — is written back as it is; keys the
    cloud reserves (``aws:``) are never written."""
    dropped = set(dropped_tags(owned, wanted))
    kept = {k: v for k, v in current.items() if k not in dropped and not k.lower().startswith(RESERVED_PREFIX)}
    return {**kept, **wanted}
