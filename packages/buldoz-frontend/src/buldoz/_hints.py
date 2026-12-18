"""Hints ("did you mean …?") for user errors (12 § A7), shared by resources,
provider modules, options and exports. Standard library only, and cheap:
they only run on the error path."""

from __future__ import annotations

import re
from collections.abc import Iterable

__all__ = ["camel_to_snake", "closest", "did_you_mean"]


def closest(word: str, candidates: Iterable[str], *, naming: str | None = None) -> str | None:
    """The candidate ``word`` most likely meant, or None.

    In order: the type's naming property for ``name`` (Pulumi's ``name=`` /
    ``.name`` is CloudFormation's ``queue_name``, ``function_name``…); a close
    spelling (difflib); a candidate whose ``_``-separated words end or start
    with all of ``word``'s (``url`` → ``queue_url``, ``egress`` →
    ``security_group_egress``), the shortest first."""
    import difflib  # the error path only: not on the import budget

    pool = sorted(set(candidates))
    if not pool:
        return None
    if word == "name" and naming in pool:
        return naming
    folded = {c.lower(): c for c in pool}
    if word.lower() in folded and folded[word.lower()] != word:
        return folded[word.lower()]
    match = difflib.get_close_matches(word, pool, n=1, cutoff=0.6)
    if match:
        return match[0]
    words = word.lower().split("_")
    by_words = [c for c in pool
                if (parts := c.lower().split("_")) != words
                and (parts[-len(words):] == words or parts[:len(words)] == words)]
    return min(by_words, key=lambda c: (len(c), c)) if by_words else None


def did_you_mean(word: str, candidates: Iterable[str], *, naming: str | None = None) -> str:
    """``"; did you mean 'x'?"`` or ``""``."""
    match = closest(word, candidates, naming=naming)
    return f"; did you mean {match!r}?" if match else ""


def camel_to_snake(name: str) -> str:
    """``bucketName`` → ``bucket_name``, ``VPCId`` → ``vpc_id``."""
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    return re.sub(r"[^a-z0-9_]", "_", text.lower())
