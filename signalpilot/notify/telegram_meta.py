"""Small persisted Telegram operator metadata (last report / digest)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass
class TelegramOperatorMeta:
    last_report_at: str | None = None
    last_digest_date: str | None = None  # YYYY-MM-DD Europe/Berlin


def meta_path(data_dir: Path) -> Path:
    return Path(data_dir) / "telegram_operator_meta.json"


def load_meta(data_dir: Path) -> TelegramOperatorMeta:
    path = meta_path(data_dir)
    if not path.is_file():
        return TelegramOperatorMeta()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return TelegramOperatorMeta()
    if not isinstance(raw, dict):
        return TelegramOperatorMeta()
    return TelegramOperatorMeta(
        last_report_at=raw.get("last_report_at"),
        last_digest_date=raw.get("last_digest_date"),
    )


def save_meta(data_dir: Path, meta: TelegramOperatorMeta) -> None:
    path = meta_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "last_report_at": meta.last_report_at,
                "last_digest_date": meta.last_digest_date,
            },
            indent=0,
        ),
        encoding="utf-8",
    )
