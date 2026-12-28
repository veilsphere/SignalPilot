"""Committed paper presets for the Simple dashboard."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from signalpilot.config import AppConfig, ConfigError, Mode, load_yaml_dict

_REPO_ROOT = Path(__file__).resolve().parents[2]
PRESETS_DIR = _REPO_ROOT / "configs" / "presets"

_SECRET_HINTS = (
    "api_key",
    "api_secret",
    "secret",
    "passphrase",
    "password",
    "token",
    "private_key",
)


def presets_dir() -> Path:
    return PRESETS_DIR


_PRESET_ORDER = (
    "paper_practice",
    "paper_cautious",
    "paper_balanced",
    "paper_active",
)


def list_preset_ids() -> list[str]:
    if not PRESETS_DIR.is_dir():
        return []
    found = {path.stem for path in PRESETS_DIR.glob("*.yaml")}
    ordered = [name for name in _PRESET_ORDER if name in found]
    return ordered + sorted(found - set(ordered))


def _preset_path(preset_id: str) -> Path:
    safe = preset_id.replace("/", "").replace("\\", "").strip()
    if safe != preset_id or not safe:
        raise ConfigError(f"Unknown preset: {preset_id}")
    path = PRESETS_DIR / f"{safe}.yaml"
    if not path.is_file():
        raise ConfigError(f"Unknown preset: {preset_id}")
    return path


def load_preset_raw(preset_id: str) -> dict:
    raw = load_yaml_dict(_preset_path(preset_id))
    for key in raw:
        if any(h in key.lower() for h in _SECRET_HINTS):
            raise ConfigError(f"Preset {preset_id} must not contain secrets")
    mode = raw.get("mode")
    if mode not in (Mode.paper.value, "paper"):
        raise ConfigError(f"Preset {preset_id} must be paper-only (got {mode!r})")
    if raw.get("exchange") is not None:
        raise ConfigError(f"Preset {preset_id} must not define exchange")
    return raw


def apply_preset(
    cfg: AppConfig,
    preset_id: str,
    *,
    mode: Literal["paper", "live"] = "paper",
) -> AppConfig:
    """Merge preset trading fields; preserve venue, paths, and ui (updates preset id)."""
    preset_raw = load_preset_raw(preset_id)
    current = cfg.model_dump(mode="json")
    ui = {**current.get("ui", {}), "preset": preset_id, "view": cfg.ui.view}

    merged = {**current}
    for key, value in preset_raw.items():
        if key in ("exchange", "data_dir", "db_path", "mtb_base_url", "ui"):
            continue
        merged[key] = value

    merged["exchange"] = current["exchange"]
    merged["data_dir"] = current["data_dir"]
    merged["db_path"] = current.get("db_path")
    merged["mtb_base_url"] = current.get("mtb_base_url", cfg.mtb_base_url)
    merged["ui"] = ui
    merged["mode"] = mode
    merged["process_state"] = "stopped"

    try:
        return AppConfig.model_validate(merged)
    except Exception as exc:
        raise ConfigError(str(exc)) from exc
