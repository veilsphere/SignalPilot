"""Shared server-side pager helpers for dashboard list pages."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode


def clamp_page(page: int, *, pages: int) -> int:
    pages = max(1, pages)
    return min(max(1, page), pages)


def page_bounds(*, page: int, page_size: int, total: int) -> tuple[int, int, int]:
    """Return (clamped_page, pages, offset)."""
    pages = max(1, (total + page_size - 1) // page_size) if total else 1
    page = clamp_page(page, pages=pages)
    offset = (page - 1) * page_size
    return page, pages, offset


def page_range(*, page: int, page_size: int, total: int) -> tuple[int, int]:
    """Inclusive 1-based row range for display (e.g. 1–25 of 120)."""
    if total <= 0:
        return 0, 0
    start = (page - 1) * page_size + 1
    end = min(page * page_size, total)
    return start, end


def pager_slot_numbers(*, page: int, pages: int) -> list[int | None]:
    """Compact page numbers: first, last, current ±2, None = ellipsis."""
    if pages <= 1:
        return [1]
    keep: set[int] = {1, pages, page}
    for n in (page - 2, page - 1, page + 1, page + 2):
        if 1 <= n <= pages:
            keep.add(n)
    ordered = sorted(keep)
    out: list[int | None] = []
    prev = 0
    for n in ordered:
        if prev and n - prev > 1:
            out.append(None)
        out.append(n)
        prev = n
    return out


def build_pager_context(
    *,
    base_path: str,
    page: int,
    page_size: int,
    total: int,
    query: dict[str, str] | None = None,
    prev_key: str = "pager_prev",
    next_key: str = "pager_next",
) -> dict[str, Any]:
    page, pages, _offset = page_bounds(page=page, page_size=page_size, total=total)
    start, end = page_range(page=page, page_size=page_size, total=total)
    q = {k: v for k, v in (query or {}).items() if v and v != "all"}
    slots = pager_slot_numbers(page=page, pages=pages)

    def href(p: int) -> str:
        params = dict(q)
        params["page"] = str(p)
        qs = urlencode(params)
        return f"{base_path}?{qs}" if qs else base_path

    slot_items: list[dict[str, Any]] = []
    for s in slots:
        if s is None:
            slot_items.append({"ellipsis": True})
        else:
            slot_items.append({"n": s, "href": href(s), "current": s == page})
    return {
        "pager_page": page,
        "pager_pages": pages,
        "pager_total": total,
        "pager_page_size": page_size,
        "pager_range_start": start,
        "pager_range_end": end,
        "pager_slot_items": slot_items,
        "pager_href_prev": href(page - 1) if page > 1 else None,
        "pager_href_next": href(page + 1) if page < pages else None,
        "pager_prev_key": prev_key,
        "pager_next_key": next_key,
        "pager_show_nav": pages > 1,
    }
