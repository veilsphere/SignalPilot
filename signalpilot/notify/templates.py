"""HTML Telegram message templates (parse_mode HTML)."""

from __future__ import annotations

import html
import math
import re
from typing import Any

from signalpilot.gui.i18n import t

_TAG_RE = re.compile(r"<[^>]+>")


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _tg(key: str, lang: str, **fmt: Any) -> str:
    text = t(key, lang)
    if fmt:
        try:
            return text.format(**fmt)
        except (KeyError, ValueError):
            return text
    return text


def short_signal_id(signal_id: str) -> str:
    sid = (signal_id or "").strip()
    return sid[:8] if sid else "—"


def _ltr(value: str) -> str:
    if not value:
        return ""
    return f"<code>{esc(value)}</code>"


def side_badge(side: str | None, *, lang: str = "en") -> str:
    s = (side or "").strip().lower()
    if s == "long":
        return f"🟢 {esc(_tg('tg_side_long', lang))}"
    if s == "short":
        return f"🔴 {esc(_tg('tg_side_short', lang))}"
    return esc(side or "—")


def fmt_number(value: float | int | None, *, max_decimals: int = 8) -> str:
    if value is None:
        return ""
    try:
        x = float(value)
    except (TypeError, ValueError):
        return esc(str(value))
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


def _header(
    emoji: str,
    title: str,
    symbol: str | None = None,
    side: str | None = None,
    *,
    lang: str = "en",
) -> str:
    badge = side_badge(side, lang=lang) if side else ""
    head = f"{emoji} <b>{esc(title)}</b>"
    if symbol is not None:
        sym = esc(symbol or "—")
        head = f"{head}  {sym}"
    if badge:
        head = f"{head}  {badge}"
    return head


def _line_i18n(label_key: str, value: str, lang: str) -> str:
    if not value:
        return ""
    return f"<b>{esc(_tg(label_key, lang))}</b>  {value}"


_ENTRY_EXPIRED_RE = re.compile(r"(\d+)\s*s", re.I)
_SCALED_CONTRACT_PREFIX = "unsupported_scaled_contract"


def _reason_lookup_code(code: str) -> str:
    text = (code or "").strip()
    if text.startswith(_SCALED_CONTRACT_PREFIX):
        return _SCALED_CONTRACT_PREFIX
    return text


def _reason_locale_key(code: str) -> str:
    return f"tg_reason_{_reason_lookup_code(code)}"


def _has_reason_locale(code: str, lang: str) -> bool:
    key = _reason_locale_key(code)
    return _tg(key, lang) != key


def _localized_reason_phrase(
    reason: str,
    lang: str,
    *,
    reason_code: str | None = None,
    **fmt: Any,
) -> str:
    code = (reason_code or "").strip()
    if not code and _has_reason_locale(reason, lang):
        code = reason.strip()
    if code:
        key = _reason_locale_key(code)
        params = dict(fmt)
        if code == "entry_expired" and "seconds" not in params:
            m = _ENTRY_EXPIRED_RE.search(reason)
            if m:
                params["seconds"] = int(m.group(1))
        if code == "max_open_trades" and "current" not in params:
            m = re.search(r"\((\d+)/(\d+)\)", reason)
            if m:
                params["current"], params["max"] = m.group(1), m.group(2)
        localized = _tg(key, lang, **params)
        if localized != key:
            return localized
    return reason


def _reason_value_html(
    reason: str,
    lang: str,
    *,
    reason_code: str | None = None,
    **fmt: Any,
) -> str:
    phrase = _localized_reason_phrase(reason, lang, reason_code=reason_code, **fmt)
    human = esc(phrase)
    if reason_code and reason_code.strip() and reason_code.strip() != reason:
        human = f"{human} <i>({esc(reason_code.strip())})</i>"
    return human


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
    lang: str = "en",
) -> str:
    lines = [
        _header("🚀", _tg("tg_entry_filled", lang), symbol, side, lang=lang),
        _line_i18n("tg_lbl_entry", _ltr(fmt_number(entry)), lang),
    ]
    if sl is not None and sl > 0:
        lines.append(_line_i18n("tg_lbl_sl", _ltr(fmt_number(sl)), lang))
    if tp_prices:
        tp_s = " · ".join(_ltr(fmt_number(p)) for p in tp_prices if p and p > 0)
        if tp_s:
            lines.append(_line_i18n("tg_lbl_tp", tp_s, lang))
    if size is not None and size > 0:
        sz = _ltr(fmt_number(size))
        usd = fmt_usd(notional_usd)
        size_val = f"{sz} ({_ltr(usd)})" if usd else sz
        lines.append(_line_i18n("tg_lbl_size", size_val, lang))
    if leverage is not None and float(leverage) > 0:
        lev = int(leverage) if float(leverage).is_integer() else float(leverage)
        lines.append(_line_i18n("tg_lbl_lev", _ltr(f"{lev}x"), lang))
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
    lang: str = "en",
) -> str:
    title = _tg("tg_tp_hit", lang, index=tp_index)
    lines = [
        _header("🎯", title, symbol, side, lang=lang),
        _line_i18n("tg_lbl_closed", _ltr(fmt_number(closed_qty)), lang),
        _line_i18n("tg_lbl_left", _ltr(fmt_number(remaining_qty)), lang),
    ]
    if price is not None and price > 0:
        lines.append(_line_i18n("tg_lbl_price", _ltr(fmt_number(price)), lang))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_sl_hit(
    *,
    signal_id: str,
    symbol: str,
    side: str,
    qty: float,
    price: float | None = None,
    lang: str = "en",
) -> str:
    lines = [
        _header("🛑", _tg("tg_sl_hit", lang), symbol, side, lang=lang),
        _line_i18n("tg_lbl_size", _ltr(fmt_number(qty)), lang),
    ]
    if price is not None and price > 0:
        lines.append(_line_i18n("tg_lbl_price", _ltr(fmt_number(price)), lang))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_sl_moved(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    old_sl: float | None,
    new_sl: float,
    to_breakeven: bool = False,
    lang: str = "en",
) -> str:
    title_key = "tg_sl_moved_be" if to_breakeven else "tg_sl_moved"
    old_s = fmt_number(old_sl) if old_sl is not None else "—"
    new_s = fmt_number(new_sl)
    move = f"{_ltr(old_s)} → {_ltr(new_s)}"
    lines = [
        _header("🛡️", _tg(title_key, lang), symbol, side, lang=lang),
        _line_i18n("tg_lbl_sl", move, lang),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_move_stop_old_cancel_pending(
    *,
    signal_id: str,
    symbol: str,
    lang: str = "en",
) -> str:
    lines = [
        _header(
            "🛡️",
            _tg("tg_move_stop_old_cancel_pending", lang),
            symbol,
            lang=lang,
        ),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_signal_unreachable(
    *,
    signal_id: str,
    symbol: str | None = None,
    side: str | None = None,
    failures: int | None = None,
    lang: str = "en",
) -> str:
    lines = [
        _header("📡", _tg("tg_signal_unreachable", lang), symbol or "—", side, lang=lang),
    ]
    if failures is not None and failures > 0:
        lines.append(_line_i18n("tg_lbl_failures", _ltr(str(failures)), lang))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_position_closed(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    reason: str,
    reason_code: str | None = None,
    pnl_usdt: float | None = None,
    lang: str = "en",
) -> str:
    lines = [
        _header("🏁", _tg("tg_position_closed", lang), symbol, side, lang=lang),
        _line_i18n(
            "tg_lbl_reason",
            _reason_value_html(reason, lang, reason_code=reason_code),
            lang,
        ),
    ]
    if pnl_usdt is not None:
        sign = "+" if pnl_usdt >= 0 else ""
        pnl = _ltr(f"{sign}{fmt_number(pnl_usdt)}")
        suffix = esc(_tg("tg_pnl_usdt", lang))
        lines.append(_line_i18n("tg_lbl_pnl", f"{pnl} {suffix}", lang))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


_LOCAL_RISK_REASONS = frozenset(
    {
        "max_portfolio_risk_pct",
        "max_total_open_risk",
        "BELOW_MIN_RISK",
        "BELOW_MIN_LOT",
        "below_min_amount",
        "unverified_equity",
        "stale_equity",
        "insufficient_free_margin",
        "insufficient_available_margin",
    }
)


def is_local_risk_skip(reason: str | None) -> bool:
    code = (reason or "").strip()
    if code.startswith("create_order:"):
        return False
    return code in _LOCAL_RISK_REASONS


def risk_rejection_dedupe_key(
    *,
    account: str,
    signal_id: str,
    signal_version: object,
    decision: str,
) -> tuple[str, str, str, str]:
    return (str(account), str(signal_id), str(signal_version or ""), str(decision))


def _fmt_usdt(value: object) -> str:
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "—"


def render_risk_rejection(
    snapshot: dict[str, Any],
    *,
    audience: str = "private",
    lang: str = "fa",
    dashboard_base: str = "",
) -> str:
    """Render a local risk skip from an immutable decision snapshot.

    Private chats include USDT amounts. Public/group chats omit balances.
    Never labels a local skip as an exchange rejection.
    """
    symbol = esc(snapshot.get("symbol") or "—")
    side = esc(snapshot.get("side") or "—")
    mode = esc(str(snapshot.get("mode") or "paper").upper())
    if mode == "TESTNET":
        mode = "DEMO"
    elif mode not in {"LIVE", "PAPER", "DEMO", "SHADOW"}:
        mode = esc(mode)
    ts = esc(snapshot.get("created_at") or "")
    corr = esc(snapshot.get("correlation_id") or "")
    policy = esc(snapshot.get("cap_source") or snapshot.get("reason") or "")
    sid = str(snapshot.get("signal_id") or "")
    public = audience != "private"
    title = "ورود انجام نشد" if lang == "fa" else _tg("tg_risk_entry_blocked", lang)
    lines = [f"🟠 {esc(title)} | {symbol} • {side}"]
    if public:
        lines.append(esc(_tg("tg_risk_public_redacted", lang)))
        lines.append(f"{esc(_tg('tg_risk_policy', lang))} {policy}")
    else:
        cap = _fmt_usdt(snapshot.get("budget_usdt"))
        open_r = _fmt_usdt(snapshot.get("open_risk_usdt"))
        pending = _fmt_usdt(snapshot.get("pending_risk_usdt"))
        remaining = _fmt_usdt(snapshot.get("remaining_usdt"))
        requested = _fmt_usdt(snapshot.get("requested_risk_usdt"))
        shortfall = _fmt_usdt(snapshot.get("shortfall_usdt"))
        lines.extend(
            [
                f"سقف ریسک حساب {esc(cap)} USDT",
                f"ریسک باز {esc(open_r)} • رزرو سفارش‌ها {esc(pending)}",
                f"ظرفیت باقی‌مانده {esc(remaining)} • نیاز سفارش {esc(requested)}",
                f"کسری {esc(shortfall)} USDT | {policy}",
            ]
        )
    lines.append(f"{mode} · {ts} · <code>{corr}</code>")
    base = (dashboard_base or "").rstrip("/")
    if sid:
        href = f"{base}/system/signals/{sid}/why"
        if "://" in href and "@" in href.split("://", 1)[-1].split("/", 1)[0]:
            href = f"/system/signals/{sid}/why"
        lines.append(f'<a href="{esc(href)}">{esc(_tg("tg_risk_why_link", lang))}</a>')
    return "\n".join(lines)


def render_entry_skipped(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    reason: str,
    reason_code: str | None = None,
    lang: str = "en",
) -> str:
    title_key = "tg_entry_expired" if reason_code == "entry_expired" else "tg_entry_skipped"
    lines = [
        _header("⚠️", _tg(title_key, lang), symbol, side, lang=lang),
        _line_i18n(
            "tg_lbl_reason",
            _reason_value_html(reason, lang, reason_code=reason_code),
            lang,
        ),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_protective_orphan_cancelled(
    *,
    signal_id: str,
    symbol: str,
    client_order_id: str,
    lang: str = "en",
) -> str:
    lines = [
        _header("🧹", _tg("tg_protective_orphan_cancelled", lang), symbol, lang=lang),
        _ltr(client_order_id),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_missed_signal(
    *,
    signal_id: str,
    symbol: str,
    reason: str,
    reason_code: str | None = None,
    lang: str = "en",
) -> str:
    lines = [
        _header("⚠️", _tg("tg_missed_signal", lang), symbol, lang=lang),
        _line_i18n(
            "tg_lbl_reason",
            _reason_value_html(reason, lang, reason_code=reason_code),
            lang,
        ),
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
    lang: str = "en",
) -> str:
    lines = [_header("🔍", _tg("tg_position_mismatch", lang), symbol, lang=lang)]
    if kind == "venue_flat" and local_qty is not None:
        lines.append(_line_i18n("tg_lbl_local", _ltr(fmt_number(local_qty)), lang))
        lines.append(_line_i18n("tg_lbl_venue", _ltr("0"), lang))
    elif local_qty is not None and venue_qty is not None:
        lines.append(_line_i18n("tg_lbl_local", _ltr(fmt_number(local_qty)), lang))
        lines.append(_line_i18n("tg_lbl_venue", _ltr(fmt_number(venue_qty)), lang))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_circuit_breaker_tripped(
    *,
    failures: int,
    window_s: int,
    lang: str = "en",
) -> str:
    lines = [
        _header("🛑", _tg("tg_circuit_breaker_tripped", lang), lang=lang),
        _line_i18n(
            "tg_lbl_reason",
            esc(
                _tg(
                    "tg_circuit_breaker_tripped_detail",
                    lang,
                    failures=failures,
                    window_s=window_s,
                )
            ),
            lang,
        ),
    ]
    return "\n".join(x for x in lines if x)


def render_circuit_breaker_reset(*, lang: str = "en") -> str:
    return _header("✅", _tg("tg_circuit_breaker_reset", lang), lang=lang)


def render_stop_repaired(*, signal_id: str, symbol: str, lang: str = "en") -> str:
    lines = [
        _header("🛡️", _tg("tg_stop_repaired", lang), symbol, lang=lang),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_stop_repair_failed(*, signal_id: str, symbol: str, lang: str = "en") -> str:
    lines = [
        _header("⚠️", _tg("tg_stop_repair_failed", lang), symbol, lang=lang),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_stop_repair_critical(*, signal_id: str, symbol: str, lang: str = "en") -> str:
    lines = [
        _header("🚨", _tg("tg_stop_repair_critical", lang), symbol, lang=lang),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_unprotected_position(*, signal_id: str, symbol: str, lang: str = "en") -> str:
    lines = [
        _header("🔍", _tg("tg_unprotected_title", lang), symbol, lang=lang),
        _line_i18n("tg_lbl_status", esc(_tg("tg_status_unprotected", lang)), lang),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_venue_closed_site_open(*, signal_id: str, symbol: str, lang: str = "en") -> str:
    lines = [
        _header("🔍", _tg("tg_venue_closed_site_open", lang), symbol, lang=lang),
        _line_i18n("tg_lbl_state", esc(_tg("tg_state_venue_closed", lang)), lang),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_mtb_unreachable(*, failures: int = 0, error: str = "", lang: str = "en") -> str:
    detail = esc(error[:200]) if error else esc(_tg("tg_mtb_walk_failed", lang))
    title = esc(_tg("tg_mtb_unreachable", lang))
    return (
        f"📡 <b>{title}</b>\n"
        f"<b>{esc(_tg('tg_lbl_failures', lang))}</b>  {_ltr(str(failures))}\n"
        f"<b>{esc(_tg('tg_lbl_error', lang))}</b>  {detail}"
    )


def render_mtb_recovered(*, lang: str = "en") -> str:
    title = esc(_tg("tg_mtb_recovered", lang))
    status = esc(_tg("tg_mtb_recovered_status", lang))
    return f"📡 <b>{title}</b>\n<b>{esc(_tg('tg_lbl_status', lang))}</b>  {status}"


def render_trader_heartbeat_missing(*, lang: str = "en") -> str:
    title = esc(_tg("tg_trader_heartbeat", lang))
    status = esc(_tg("tg_heartbeat_missing", lang))
    return f"💔 <b>{title}</b>\n<b>{esc(_tg('tg_lbl_status', lang))}</b>  {status}"


def render_trader_heartbeat_stale(*, age_s: int, lang: str = "en") -> str:
    title = esc(_tg("tg_trader_heartbeat", lang))
    status = esc(_tg("tg_heartbeat_stale", lang, age_s=age_s))
    return f"💔 <b>{title}</b>\n<b>{esc(_tg('tg_lbl_status', lang))}</b>  {status}"


def render_trader_heartbeat_recovered(*, lang: str = "en") -> str:
    title = esc(_tg("tg_trader_heartbeat", lang))
    status = esc(_tg("tg_heartbeat_recovered", lang))
    return f"💚 <b>{title}</b>\n<b>{esc(_tg('tg_lbl_status', lang))}</b>  {status}"


def render_site_close_mirrored(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    detail: str = "",
    lang: str = "en",
) -> str:
    lines = [
        _header("✅", _tg("tg_site_close_mirrored", lang), symbol, side, lang=lang),
        _line_i18n("tg_lbl_action", esc(_tg("tg_action_mirror", lang)), lang),
    ]
    if detail:
        lines.append(_line_i18n("tg_lbl_note", esc(detail[:240]), lang))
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
    lang: str = "en",
) -> str:
    lines = [
        _header("⚠️", _tg("tg_site_close_pending", lang), symbol, side, lang=lang),
        _line_i18n("tg_lbl_attempt", _ltr(str(attempt)), lang),
        _line_i18n("tg_lbl_retry", _ltr(f"{wait_s}s"), lang),
        _line_i18n("tg_lbl_error", esc(error[:200]), lang),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_site_close_dry_run(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    detail: str = "",
    lang: str = "en",
) -> str:
    lines = [
        _header("🧪", _tg("tg_site_close_dry_run", lang), symbol, side, lang=lang),
        _line_i18n("tg_lbl_action", esc(_tg("tg_action_mirror_dry", lang)), lang),
    ]
    if detail:
        lines.append(_line_i18n("tg_lbl_note", esc(detail[:240]), lang))
    lines.append(_footer(signal_id))
    return "\n".join(x for x in lines if x)


def render_site_cancel_or_expire(
    *,
    signal_id: str,
    symbol: str,
    side: str | None,
    status: str,
    kind: str,
    lang: str = "en",
) -> str:
    status_l = (status or "cancelled").lower()
    title_key = "tg_site_expired" if status_l == "expired" else "tg_site_cancelled"
    kind_key = {
        "open_kept": "tg_site_cancel_open_kept",
        "partial_remainder_cancelled": "tg_site_cancel_partial",
        "pending_cancelled": "tg_site_cancel_pending",
    }.get(kind, "tg_site_cancel_pending")
    lines = [
        _header("ℹ️", _tg(title_key, lang), symbol, side, lang=lang),
        _line_i18n("tg_lbl_status", esc(status_l), lang),
        _line_i18n("tg_lbl_action", esc(_tg(kind_key, lang)), lang),
        _footer(signal_id),
    ]
    return "\n".join(x for x in lines if x)


def render_digest_header(*, count: int, lang: str = "en", date_label: str | None = None) -> str:
    title = esc(_tg("tg_digest_title", lang))
    if date_label:
        return f"📋 <b>{title}</b> · {esc(date_label)}"
    events = esc(_tg("tg_digest_events", lang, count=count))
    return f"📋 <b>{title}</b> · {events}"


def render_digest_more_extra(*, extra: int, lang: str = "en") -> str:
    return esc(_tg("tg_digest_more", lang, count=extra))


def strip_html(text: str) -> str:
    return html.unescape(_TAG_RE.sub("", text or ""))


def render_samples(lang: str = "en") -> dict[str, str]:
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
        lang=lang,
    )
    skip_link = render_entry_skipped(
        signal_id="d92f1103-bb44",
        symbol="LINK/USDT",
        side="long",
        reason="Symbol not in allowlist",
        reason_code="symbol_filtered",
        lang=lang,
    )
    skip_avax = render_entry_skipped(
        signal_id="e05a3371-cc55",
        symbol="AVAX/USDT",
        side="long",
        reason="Margin below minimum",
        reason_code="insufficient_margin",
        lang=lang,
    )
    digest_note = "\n".join(
        [
            render_digest_header(count=3, lang=lang, date_label="2025-12-03"),
            f"<b>{esc(_tg('tg_digest_skips', lang))}</b>",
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
            lang=lang,
        ),
        "tp_hit": render_tp_hit(
            signal_id=sid,
            symbol=sym,
            side=side_short,
            tp_index=1,
            closed_qty=71.25,
            remaining_qty=71.25,
            price=1.2687,
            lang=lang,
        ),
        "sl_hit": render_sl_hit(
            signal_id="9a8b7c6d-1111",
            symbol=sym,
            side=side_short,
            qty=142.5,
            price=1.5523,
            lang=lang,
        ),
        "position_closed": render_position_closed(
            signal_id=sid,
            symbol=sym,
            side=side_short,
            reason="TP1 on exchange",
            reason_code="tp1_exchange",
            pnl_usdt=4.02,
            lang=lang,
        ),
        "site_close_mirror": render_site_close_mirrored(
            signal_id="f1e2d3c4-2222",
            symbol="SOL/USDT",
            side="long",
            detail="MyTraderBot marked closed; mirrored flatten on Binance USDT-M",
            lang=lang,
        ),
        "entry_skipped": render_entry_skipped(
            signal_id="c41e8820-aa01",
            symbol=sym,
            side=side_short,
            reason="Duplicate signal within coalesce window",
            reason_code="duplicate_signal",
            lang=lang,
        ),
        "entry_expired": render_entry_skipped(
            signal_id="b9e8f7a6-3333",
            symbol="INJ/USDT",
            side="long",
            reason="Entry order expired after 3600s",
            reason_code="entry_expired",
            lang=lang,
        ),
        "position_mismatch": render_position_mismatch(
            signal_id="a1b2c3d4-4444",
            symbol=sym,
            kind="qty_drift",
            local_qty=142.5,
            venue_qty=140.0,
            lang=lang,
        ),
        "unprotected_position": render_unprotected_position(
            signal_id="5e6f7a8b-5555",
            symbol=sym,
            lang=lang,
        ),
        "venue_closed_site_open": render_venue_closed_site_open(
            signal_id="6f7a8b9c-6666",
            symbol=sym,
            lang=lang,
        ),
        "mtb_unreachable": render_mtb_unreachable(
            failures=3,
            error="GET /api/open-signals: Connection timed out (10s)",
            lang=lang,
        ),
        "mtb_recovered": render_mtb_recovered(lang=lang),
        "heartbeat_down": render_trader_heartbeat_stale(age_s=127, lang=lang),
        "heartbeat_recovered": render_trader_heartbeat_recovered(lang=lang),
        "digest_note": digest_note,
    }
