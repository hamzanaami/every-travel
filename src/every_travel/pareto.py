"""Pareto filtering over minimized criteria vectors.

Pareto is the filtering layer: it removes options that are worse on every criterion. Presentation
(labels, ordering) is done separately in ``search.label_options``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, TypeVar

T = TypeVar("T")


def dominates(a: Sequence[Any], b: Sequence[Any]) -> bool:
    """True if ``a`` is no worse than ``b`` on every criterion and strictly better on one."""
    if len(a) != len(b):
        raise ValueError("criteria vectors must have the same length")
    return all(x <= y for x, y in zip(a, b)) and any(x < y for x, y in zip(a, b))


def pareto_front(items: Sequence[T], key: Callable[[T], Sequence[Any]]) -> list[T]:
    """Items not dominated by any other item, in input order.

    Items with identical vectors do not dominate each other, so all of them are kept; callers that
    want one per vector should deduplicate. O(n^2), fine for the tens-to-hundreds of routes a
    search produces; switch to a sort-based skyline if that grows.
    """
    vectors = [tuple(key(item)) for item in items]
    return [
        item
        for i, item in enumerate(items)
        if not any(dominates(vectors[j], vectors[i]) for j in range(len(items)) if j != i)
    ]
