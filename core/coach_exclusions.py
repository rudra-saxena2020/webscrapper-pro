"""Permanent exclusions for Coach products that must not reach Main."""

from __future__ import annotations

import re
from collections.abc import Iterable


_RESTORED_RELOVED_RE = re.compile(
    r"\b(?:restored|reloved|re[\s-]+loved)\b",
    re.IGNORECASE,
)


def is_coach_restored_or_reloved(product: dict) -> bool:
    """Return whether a Coach product belongs to the excluded collections.

    Titles and handles are the primary identity signals. Tags and product type
    are included as a safety net for legacy rows whose title/handle was edited.
    """
    fields = (
        product.get("title"),
        product.get("handle"),
        product.get("tags"),
        product.get("product_type"),
        product.get("product_category"),
    )
    searchable = " ".join(str(value or "") for value in fields)
    return bool(_RESTORED_RELOVED_RE.search(searchable))


def filter_coach_products(products: Iterable[dict]) -> tuple[list[dict], list[dict]]:
    """Split products into allowed and permanently excluded groups."""
    allowed: list[dict] = []
    excluded: list[dict] = []
    for product in products:
        if is_coach_restored_or_reloved(product):
            excluded.append(product)
        else:
            allowed.append(product)
    return allowed, excluded