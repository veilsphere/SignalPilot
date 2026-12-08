"""Phase 0: safest defaults and YAML validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from signalpilot.config import (
    ConfigError,
    Mode,
    ProcessState,
    default_config,
    load_config,
    refuse_inline_secrets,
)


def test_defaults_are_paper_safe() -> None:
    cfg = default_config()
    assert cfg.ui.view == "simple"
    assert cfg.ui.preset is None
    assert cfg.mode == Mode.paper
    assert cfg.process_state == ProcessState.stopped
    assert cfg.dca.enabled is False
    assert cfg.sizing.mode == "risk_pct"
    assert cfg.sizing.risk_pct == 1.0
    assert cfg.sizing.kelly_cap == 0.25
    assert cfg.leverage == 1
    assert cfg.risk.daily_loss_limit_pct == 3.0
    assert cfg.risk.max_drawdown_pct == 10.0
    assert cfg.risk.max_concurrent_positions == 5
    assert cfg.risk.max_positions_per_strategy == 2
    assert cfg.risk.max_entries_per_hour == 2
    assert cfg.risk.max_stop_distance_pct == 6.0
    assert cfg.risk.max_stop_distance_pct_usdt_swap == 15.0
    assert cfg.safety.stop_distance_max_pct == 6.0
    assert cfg.safety.stop_distance_max_pct_usdt_swap == 15.0
    assert cfg.signals.strategy_deny == ["154"]
    assert cfg.notifications.enabled is False
    assert cfg.entry.type == "limit"
    assert cfg.sl.trailing.enabled is False
    assert cfg.time_stop_hours == 0.0
    assert cfg.signals.follow_api is False


def test_example_yaml_loads(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[1] / "configs" / "example.yaml"
    cfg = load_config(example, persist_migration=False)
    assert cfg.mode == Mode.paper
    assert cfg.dca.enabled is False
    assert cfg.sizing.risk_pct == 1.0


def test_unknown_key_forbidden() -> None:
    with pytest.raises(ConfigError):
        load_config(overrides={"not_a_real_key": True})


def test_yaml_with_inline_api_key_rejected() -> None:
    raw = {
        "mode": "paper",
        "exchange": {"name": "binance", "api_key": "real-looking-secret"},
    }
    with pytest.raises(ConfigError, match="secret-looking"):
        refuse_inline_secrets(raw)


def test_yaml_mtb_key_field_rejected() -> None:
    raw = {"mtb_api_key": "mtb_live_abc123"}
    with pytest.raises(ConfigError, match="secret-looking"):
        refuse_inline_secrets(raw)


def test_load_config_rejects_inline_secret(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("mode: paper\napi_key: should-not-be-here\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="secret-looking"):
        load_config(path)
