"""Display-only number formatting for the dashboard (never used for trading math)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

_SIG_DIGITS = 12
_MAX_FIXED_EXP = 18
_MIN_FIXED_EXP = -12


def _sci_fallback(dec: Decimal, sig: int) -> str:
    precision = max(1, min(sig - 1, 6))
    with localcontext() as ctx:
        ctx.prec = max(28, sig + 16)
        return format(dec, f".{precision}e")


def fmt_num(value: Any, sig: int = _SIG_DIGITS, *, group: bool = False) -> str:
    """Human-friendly number: no float noise, no trailing zeros, never raises.

    Extreme exponents (e.g. 1e100 or 1e-30) fall back to bounded scientific
    notation instead of raising decimal.InvalidOperation. Non-numeric or
    non-finite values are returned unchanged so templates can pipe safely.
    """
    if value is None or isinstance(value, bool):
        return "" if value is None else str(value)
    text = str(value).strip()
    if not text:
        return ""
    sig = max(1, int(sig))
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        return text
    if not dec.is_finite():
        return text
    if dec == 0:
        return "0"
    adj = dec.adjusted()
    if adj >= _MAX_FIXED_EXP or adj < _MIN_FIXED_EXP:
        return _sci_fallback(dec, sig)
    try:
        with localcontext() as ctx:
            ctx.prec = max(34, sig + abs(adj) + 16)
            exp = adj - (sig - 1)
            quant = Decimal(1).scaleb(exp) if exp < 0 else Decimal(1)
            rounded = dec.quantize(quant)
            out = format(rounded, ",f" if group else "f")
    except (InvalidOperation, ValueError, OverflowError):
        return _sci_fallback(dec, sig)
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    if out in ("", "-0", "+0"):
        return "0"
    return out


def fmt_signed(value: Any, sig: int = _SIG_DIGITS) -> str:
    """Like fmt_num but always shows the sign (+1.5 / -0.2)."""
    out = fmt_num(value, sig)
    if out and out[0] not in "+-" and out != "0":
        try:
            d = Decimal(out.replace(",", ""))
        except (InvalidOperation, ValueError):
            return out
        if not d.is_finite() or d == 0:
            return out
        return "+" + out
    return out
