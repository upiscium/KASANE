"""Server-side read scopes (Issue #69).

A *read scope* is a selector in the Retrieval Request ``scope`` grammar
(``global``, ``project/kasane``, ``private/team-a``).  It matches a knowledge ref
by the same rule retrieval uses for request selectors: the ref's logical path
(the ref without ``vault://``) equals the scope or continues it after a ``/``.
So ``project/kasane`` covers ``vault://project/kasane/x`` and not
``vault://project/kasane-evil/x``.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence


def logical_path(knowledge_ref: str) -> str:
    return knowledge_ref.removeprefix("vault://")


def selector_covers(selector: str, path: str) -> bool:
    """``path`` is ``selector`` itself or lies below it."""

    return path == selector or path.startswith(f"{selector}/")


def ref_in_scopes(knowledge_ref: str, scopes: Sequence[str] | None) -> bool:
    """Whether a ref is readable under ``scopes`` (``None``: no limit)."""

    if scopes is None:
        return True
    path = logical_path(knowledge_ref)
    return any(selector_covers(scope, path) for scope in scopes)


def selectors_outside(
    selectors: Iterable[str], scopes: Sequence[str] | None
) -> list[str]:
    """Request selectors that are not at or below an allowed scope.

    A selector *broader* than every allowed scope (``project`` when only
    ``project/kasane`` is allowed) is outside: it would ask for more than the
    server may serve.
    """

    if scopes is None:
        return []
    return [
        selector
        for selector in selectors
        if not any(selector_covers(scope, selector) for scope in scopes)
    ]


class ReadScopeError(ValueError):
    """A request asked for scopes this server instance does not serve."""
