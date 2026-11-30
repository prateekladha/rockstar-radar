"""Shared server-side list helpers — the single place every DB-backed list page drives its
sorting and pagination (and, where it applies, its filtering). The browser never slices, filters
or re-sorts a page: the server returns exactly the rows to render, so page sizes stay consistent
and every page behaves the same way.

Portable across SQLite (tests/local) and Oracle (prod): ORDER BY columns only, offset/limit
pagination, no dialect-specific full-text. Sorting is whitelist-driven (injection-safe — the client
sends a key, never a column name).
"""
from __future__ import annotations

from typing import Sequence


def apply_sort(query, sort: str, sort_map: dict[str, Sequence], default: str):
    """ORDER BY from a WHITELIST. `sort_map` maps a client key -> the list of ORDER BY expressions
    for that key. An unknown or empty key falls back to `default`. The client can only pick a key
    that exists in the map, so a column name can never arrive from the request."""
    cols = sort_map.get((sort or '').strip()) or sort_map[default]
    return query.order_by(*cols)


def paginate(query, page: int, page_size: int) -> tuple[int, list]:
    """(total, page_of_items). total is the full filtered count (for the pager); items is just this
    page. One COUNT + one windowed SELECT — the DB does the paging, not the client."""
    total = query.count()
    items = query.offset((page - 1) * page_size).limit(page_size).all()
    return total, items


def envelope(total: int, page: int, page_size: int, **extra) -> dict:
    """Standard list response envelope so every page's pager reads the same fields. `pages` is
    computed server-side (ceil) so the client never divides total by page_size itself."""
    pages = max(1, (total + page_size - 1) // page_size)
    return {'total': total, 'page': page, 'page_size': page_size, 'pages': pages, **extra}
