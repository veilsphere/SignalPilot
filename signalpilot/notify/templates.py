"""HTML Telegram message templates (parse_mode HTML)."""

from __future__ import annotations

import html
import math
import re
from typing import Any

_TAG_RE = re.compile(r"<[^>]+>")

def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def short_signal_id(signal_id: str) -> str:
    sid = (signal_id or "").strip()
    return sid[:8] if sid else "—"


def side_badge(side: str | None) -> str:
    s = (side or "").strip().lower()
    if s == "long":
        return "🟢 LONG"
    if s == "short":
        return "🔴 SHORT"
    return esc(side or "—")


def fmt_number(value: float | int | None, *, max_decimals: int = 8) -> str:
    if value is None:
        return ""
    try:
        x = float(value)
    except (TypeError, ValueError):
        return esc(value)
    if not math.isfinite(x):
        return ""
    if x == 0:
        return "0"
    ax = abs(x)
    if 0 < ax < 1e-4:
        s = f"{x:.12f}".rstrip("0").rstrip(".")
    elif ax >= 1e7:
        s = f"{x:.12g}"
    else:
        s = f"{x:.{max_decimals}f}".rstrip("0").rstrip(".")
    return s


def fmt_usd(value: float | None) -> str:
    if value is None:
        return ""
    try:
        x = float(value)
    except (TypeError, ValueError):
        return ""
    if x <= 0:
        return ""
    if x >= 100:
        return f"≈${x:.2f}"
    if x >= 1:
        return f"≈${x:.2f}"
    return f"≈${x:.4f}".rstrip("0").rstrip(".")


def _footer(signal_id: str) -> str:
    return f"<code>#{esc(short_signal_id(signal_id))}</code>"


def _header(emoji: str, title: str, symbol: str, side: str | None = None) -> str:
    sym = esc(symbol or "—")
    badge = side_badge(side) if side else ""
    head = f"{emoji} <b>{esc(title)}</b>  {sym}"
    if badge:
        head = f"{head}  {badge}"
    return head


def _line(label: str, value: str) -> str:
    if not value:
        return ""
    return f"<b>{esc(label)}</b>  {value}"


def render_entry_filled(
    *,
    signal_id: str,
    symbol: str,
    side: str,
    entry: float,
    size: float | None = None,
    notional_usd: float | None = None,
    leverage: float | int | None = None,
    sl: float | None = None,
    tp_prices: list[float] | None = None,
) -> str:
    lines = [
        _header("🚀", "Entry filled", symbol, side),
        _line("Entry", fmt_number(entry)),
    ]
    if sl is not None and sl > 0:
        lines.append(_line("SL", fmt_number(sl)))
    if tp_prices:
        tp_s = " · ".join(fmt_number(p) for p in tp_prices if p and p > 0)
        if tp_s:
            lines.append(_line("TP", tp_s))
    if size is not None and size > 0:
        sz = fmt_number(size)
        usd = fmt_usd(notional_usd)
        size_val = f"{sz} ({usd})" if usd else sz
        lines.append(_line("Size", size_val))
    if leverage is not None and float(leverage) > 0:
        lev = int(leverage) if float(leverage).is_integer() else float(leverage)
        lines.append(_line("Lev", f"{lev}x"))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_tp_hit(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    tp_index: int,
    closed_qty: float,
    remaining_qty: float,
    price: float | None = None,
) -> str:
    lines = [
        _header("🎯", f"TP{tp_index} hit", symbol, side),
        _line("Closed", fmt_number(closed_qty)),
        _line("Left", fmt_number(remaining_qty)),
    ]
    if price is not None and price > 0:
        lines.append(_line("Price", fmt_number(price)))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_sl_hit(
    *,
    signal_id: str,
    symbol: str,
    side: str,
    qty: float,
    price: float | None = None,
) -> str:
    lines = [
        _header("🛑", "Stop loss", symbol, side),
        _line("Size", fmt_number(qty)),
    ]
    if price is not None and price > 0:
        lines.append(_line("Price", fmt_number(price)))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_position_closed(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    reason: str,
    pnl_usdt: float | None = None,
) -> str:
    lines = [
        _header("🏁", "Position closed", symbol, side),
        _line("Reason", esc(reason)),
    ]
    if pnl_usdt is not None:
        sign = "+" if pnl_usdt >= 0 else ""
        lines.append(_line("PnL", f"{sign}{fmt_number(pnl_usdt)} USDT"))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_entry_skipped(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    reason: str,
    reason_code: str | None = None,
) -> str:
    human = esc(reason)
    if reason_code and reason_code != reason:
        human = f"{human} <i>({esc(reason_code)})</i>"
    lines = [
        _header("⚠️", "Entry skipped", symbol, side),
        _line("Reason", human),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_missed_signal(
    *,
    signal_id: str,
    symbol: str,
    reason: str,
) -> str:
    lines = [
        _header("⚠️", "Missed signal", symbol),
        _line("Reason", esc(reason)),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_position_mismatch(
    *,
    signal_id: str,
    symbol: str,
    kind: str,
    local_qty: float | None = None,
    venue_qty: float | None = None,
) -> str:
    title = "Position mismatch"
    lines = [_header("🔍", title, symbol)]
    if kind == "venue_flat" and local_qty is not None:
        lines.append(_line("Local", fmt_number(local_qty)))
        lines.append(_line("Venue", "0"))
    elif local_qty is not None and venue_qty is not None:
        lines.append(_line("Local", fmt_number(local_qty)))
        lines.append(_line("Venue", fmt_number(venue_qty)))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_unprotected_position(*, signal_id: str, symbol: str) -> str:
    lines = [
        _header("🔍", "No stop loss", symbol),
        _line("Status", "Open without resting SL"),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_venue_closed_site_open(*, signal_id: str, symbol: str) -> str:
    lines = [
        _header("🔍", "Site still open", symbol),
        _line("State", "Closed on venue, open on MyTraderBot"),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_mtb_unreachable(*, failures: int = 0, error: str = "") -> str:
    detail = esc(error[:200]) if error else "walk failed"
    return f"📡 <b>MyTraderBot unreachable</b>\n<b>Failures</b>  {failures}\n<b>Error</b>  {detail}"


def render_mtb_recovered() -> str:
    return "📡 <b>MyTraderBot recovered</b>\n<b>Status</b>  open-signal walk OK"


def render_trader_heartbeat_missing() -> str:
    return "💔 <b>Trader heartbeat</b>\n<b>Status</b>  missing (no trader_heartbeat.json)"


def render_trader_heartbeat_stale(*, age_s: int) -> str:
    return f"💔 <b>Trader heartbeat</b>\n<b>Status</b>  stale ({age_s}s since last tick)"


def render_trader_heartbeat_recovered() -> str:
    return "💚 <b>Trader heartbeat</b>\n<b>Status</b>  recovered"


def render_site_close_mirrored(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    detail: str = "",
) -> str:
    lines = [
        _header("✅", "Site close mirrored", symbol, side),
        _line("Action", "Flattened on exchange, SL/TP cancelled"),
    ]
    if detail:
        lines.append(_line("Note", esc(detail[:240])))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_site_close_failed(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    attempt: int,
    wait_s: int,
    error: str,
) -> str:
    lines = [
        _header("⚠️", "Site close pending", symbol, side),
        _line("Attempt", str(attempt)),
        _line("Retry", f"{wait_s}s"),
        _line("Error", esc(error[:200])),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_site_close_dry_run(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    detail: str = "",
) -> str:
    lines = [
        _header("🧪", "Dry-run site close", symbol, side),
        _line("Action", "Would mirror close on exchange"),
    ]
    if detail:
        lines.append(_line("Note", esc(detail[:240])))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def strip_html(text: str) -> str:
    return html.unescape(_TAG_RE.sub("", text or ""))


def render_samples() -> dict[str, str]:
    """Sample rendered messages (for docs/tests)."""
    sid = "7f3c9a12-b4e8-4d1c-9f02-8e5d6c7a1b90"
    sym = "RAY/USDT"
    side_short = "short"

    skip_ray = render_entry_skipped(
        signal_id="c41e8820-aa01",
        symbol=sym,
        side=side_short,
        reason="Max open trades (3/3)",
        reason_code="max_open_trades",
    )
    skip_link = render_entry_skipped(
        signal_id="d92f1103-bb44",
        symbol="LINK/USDT",
        side="long",
        reason="Symbol not in allowlist",
        reason_code="symbol_filtered",
    )
    skip_avax = render_entry_skipped(
        signal_id="e05a3371-cc55",
        symbol="AVAX/USDT",
        side="long",
        reason="Margin below minimum",
        reason_code="insufficient_margin",
    )
    digest_note = "\n".join(
        [
            "📋 <b>Digest</b> · 2025-12-03",
            "<b>Skips</b>",
            skip_ray,
            skip_link,
            skip_avax,
        ]
    )

    return {
        "entry_filled": render_entry_filled(
            signal_id=sid,
            symbol=sym,
            side=side_short,
            entry=1.3254,
            sl=1.5523,
            tp_prices=[1.2687],
            size=142.5,
            notional_usd=188.87,
            leverage=5,
        ),
        "tp_hit": render_tp_hit(
            signal_id=sid,
            symbol=sym,
            side=side_short,
            tp_index=1,
            closed_qty=71.25,
            remaining_qty=71.25,
            price=1.2687,
        ),
        "sl_hit": render_sl_hit(
            signal_id="9a8b7c6d-1111",
            symbol=sym,
            side=side_short,
            qty=142.5,
            price=1.5523,
        ),
        "position_closed": render_position_closed(
            signal_id=sid,
            symbol=sym,
            side=side_short,
            reason="TP1 on exchange",
            pnl_usdt=4.02,
        ),
        "site_close_mirror": render_site_close_mirrored(
            signal_id="f1e2d3c4-2222",
            symbol="SOL/USDT",
            side="long",
            detail="MyTraderBot marked closed; mirrored flatten on Binance USDT-M",
        ),
        "entry_skipped": render_entry_skipped(
            signal_id="c41e8820-aa01",
            symbol=sym,
            side=side_short,
            reason="Duplicate signal within coalesce window",
            reason_code="duplicate_signal",
        ),
        "entry_expired": render_entry_skipped(
            signal_id="b9e8f7a6-3333",
            symbol="INJ/USDT",
            side="long",
            reason="Entry order expired after 3600s",
            reason_code="entry_expired",
        ),
        "position_mismatch": render_position_mismatch(
            signal_id="a1b2c3d4-4444",
            symbol=sym,
            kind="qty_drift",
            local_qty=142.5,
            venue_qty=140.0,
        ),
        "unprotected_position": render_unprotected_position(
            signal_id="5e6f7a8b-5555",
            symbol=sym,
        ),
        "venue_closed_site_open": render_venue_closed_site_open(
            signal_id="6f7a8b9c-6666",
            symbol=sym,
        ),
        "mtb_unreachable": render_mtb_unreachable(
            failures=3,
            error="GET /api/open-signals: Connection timed out (10s)",
        ),
        "mtb_recovered": render_mtb_recovered(),
        "heartbeat_down": render_trader_heartbeat_stale(age_s=127),
        "heartbeat_recovered": render_trader_heartbeat_recovered(),
        "digest_note": digest_note,
    }