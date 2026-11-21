"""Minimal FA/EN UI strings. Default language is Persian (RTL)."""

from __future__ import annotations

from typing import Literal

Lang = Literal["fa", "en"]

STRINGS: dict[str, dict[Lang, str]] = {
    "app_title": {"fa": "سیگنال‌پایلوت", "en": "SignalPilot"},
    "nav_status": {"fa": "وضعیت", "en": "Status"},
    "nav_setup": {"fa": "راه‌اندازی", "en": "Setup"},
    "nav_mode": {"fa": "حالت", "en": "Mode"},
    "nav_risk": {"fa": "ریسک", "en": "Risk"},
    "nav_filters": {"fa": "فیلترها", "en": "Filters"},
    "nav_logs": {"fa": "گزارش‌ها", "en": "Logs"},
    "nav_login": {"fa": "ورود", "en": "Login"},
    "nav_logout": {"fa": "خروج", "en": "Logout"},
    "btn_save": {"fa": "ذخیره", "en": "Save"},
    "btn_start": {"fa": "شروع", "en": "Start"},
    "btn_stop": {"fa": "توقف", "en": "Stop"},
    "btn_kill": {"fa": "قطع اضطراری", "en": "Kill switch"},
    "btn_test": {"fa": "تست اتصال", "en": "Test connection"},
    "btn_login": {"fa": "ورود", "en": "Sign in"},
    "label_exchange": {"fa": "صرافی", "en": "Exchange"},
    "label_market": {"fa": "بازار", "en": "Market"},
    "label_mtb_key": {"fa": "کلید MyTraderBot", "en": "MyTraderBot API key"},
    "label_ex_key": {"fa": "کلید API صرافی", "en": "Exchange API key"},
    "label_ex_secret": {"fa": "رمز API صرافی", "en": "Exchange API secret"},
    "label_passphrase": {"fa": "عبارت عبور (در صورت نیاز)", "en": "Passphrase (if required)"},
    "label_uid": {"fa": "UID (در صورت نیاز)", "en": "UID (if required)"},
    "label_mode": {"fa": "حالت اجرا", "en": "Run mode"},
    "label_password": {"fa": "رمز عبور داشبورد", "en": "Dashboard password"},
    "label_confirm_live": {
        "fa": "برای زنده تایپ کنید: I UNDERSTAND THE RISKS",
        "en": "Type exactly: I UNDERSTAND THE RISKS",
    },
    "hint_secrets": {
        "fa": "کلیدها فقط یک‌بار وارد می‌شوند؛ بعداً فقط به‌صورت ماسک نمایش داده می‌شوند.",
        "en": "Secrets are saved once; later screens only show a masked form.",
    },
    "hint_bind": {
        "fa": "برای دسترسی از راه دور از تونل SSH استفاده کنید. روی ۰.۰.۰.۰ ورود اجباری است.",
        "en": "Prefer an SSH tunnel for remote access. Binding 0.0.0.0 requires login.",
    },
    "mode_paper": {"fa": "کاغذی (پیش‌فرض امن)", "en": "Paper (safe default)"},
    "mode_testnet": {"fa": "تست‌نت", "en": "Testnet"},
    "mode_live": {"fa": "زنده (پول واقعی)", "en": "Live (real money)"},
    "market_spot": {"fa": "اسپات", "en": "Spot"},
    "market_swap": {"fa": "فیوچرز USDT", "en": "USDT futures"},
    "saved": {"fa": "ذخیره شد.", "en": "Saved."},
    "started": {"fa": "ربات شروع شد.", "en": "Bot started."},
    "stopped": {"fa": "ربات متوقف شد.", "en": "Bot stopped."},
    "killed": {"fa": "قطع اضطراری فعال شد.", "en": "Kill switch engaged."},
    "csrf_fail": {"fa": "توکن امنیتی نامعتبر است. دوباره تلاش کنید.", "en": "Invalid CSRF token."},
    "auth_required": {"fa": "ورود لازم است.", "en": "Login required."},
    "wrong_password": {"fa": "رمز عبور اشتباه است.", "en": "Wrong password."},
    "set_password_first": {
        "fa": "برای بایند عمومی ابتدا رمز داشبورد را تنظیم کنید.",
        "en": "Set a dashboard password before binding publicly.",
    },
    "no_withdrawal": {
        "fa": "تأیید می‌کنم کلید فقط معامله است و برداشت ندارد.",
        "en": "I confirm trade-only keys (no withdrawal permission).",
    },
    "warnings": {"fa": "هشدارهای صرافی", "en": "Exchange warnings"},
    "status_heading": {"fa": "وضعیت زنده", "en": "Live status"},
    "positions": {"fa": "پوزیشن‌های باز", "en": "Open positions"},
    "orders": {"fa": "سفارش‌ها", "en": "Orders"},
    "signals": {"fa": "سیگنال‌های اخیر", "en": "Recent signals"},
    "pnl": {"fa": "سود/زیان نشست", "en": "Session PnL"},
    "bot_running": {"fa": "در حال اجرا", "en": "Running"},
    "bot_stopped": {"fa": "متوقف", "en": "Stopped"},
    "lang_toggle": {"fa": "English", "en": "فارسی"},
    "disclaimer": {
        "fa": "مشاوره مالی نیست. ممکن است پول از دست بدهید.",
        "en": "Not financial advice. You can lose money.",
    },
}


def t(key: str, lang: Lang) -> str:
    entry = STRINGS.get(key)
    if not entry:
        return key
    return entry.get(lang) or entry["en"]


def dir_for(lang: Lang) -> str:
    return "rtl" if lang == "fa" else "ltr"
