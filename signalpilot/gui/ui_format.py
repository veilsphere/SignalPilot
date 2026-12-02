"""Display-only number formatting for the dashboard (never used for trading math)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

_SIG_DIGITS = 12


def fmt_num(value: Any, sig: int = _SIG_DIGITS, *, group: bool = False) -> str:
    """Human-friendly number: no scientific notation, no float noise, no trailing zeros.

    ``3.4710000000000003e-06`` -> ``0.000003471``; ``520000.0`` -> ``520000``
    (``520,000`` with ``group=True``). Non-numeric values are returned unchanged
    so templates can pipe anything through it safely.
    """
    if value is None or isinstance(value, bool):
        return "" if value is None else str(value)
    text = str(value).strip()
    if not text:
        return ""
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        return text
    if not dec.is_finite():
        return text
    if dec == 0:
        return "0"
    # Round to `sig` significant digits (kills float noise like ...0000003).
    exp = dec.adjusted() - (sig - 1)
    dec = dec.quantize(Decimal(1).scaleb(exp)) if exp < 0 else dec.quantize(Decimal(1))
    out = format(dec, ",f" if group else "f")
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return out or "0"


def fmt_signed(value: Any, sig: int = _SIG_DIGITS) -> str:
    """Like :func:`fmt_num` but always shows the sign (``+1.5`` / ``-0.2``)."""
    out = fmt_num(value, sig)
    if out and out[0] not in "+-" and out != "0":
        try:
            Decimal(out.replace(",", ""))
        except (InvalidOperation, ValueError):
            return out
        return "+" + out
    return out
