"""Automatic .env loading at startup + risk-override startup log."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from signalpilot.cli import app
from signalpilot.envfile import load_env_file, parse_env_text

runner = CliRunner()
OVR = "132:0.5,148:0.5,157:0.5,138:1.5,145:1.5,149:1.5,151:1.5,153:1.5"
SECRET = "mtb_live_SUPERSECRETVALUE123"


@pytest.fixture(autouse=True)
def _clean_sizing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("RISK_OVERRIDES", "DEFAULT_RISK_PCT", "MAX_TOTAL_OPEN_RISK_PCT", "MTB_API_KEY"):
        monkeypatch.delenv(f"SIGNALPILOT_{name}", raising=False)


def _write_env(tmp_path: Path, body: str) -> Path:
    path = tmp_path / ".env"
    path.write_text(body, encoding="utf-8")
    return path


# --- parser -----------------------------------------------------------------------


def test_parse_handles_comments_quotes_export_and_inline_comments() -> None:
    parsed = parse_env_text(
        "\n".join(
            [
                "# a comment",
                "",
                "SIGNALPILOT_A=1",
                "export SIGNALPILOT_B=two",
                'SIGNALPILOT_C="quoted # not a comment"',
                "SIGNALPILOT_D='single'",
                "SIGNALPILOT_E=value # trailing comment",
                "not a valid line",
                "9BAD=1",
                "SIGNALPILOT_F=a=b",
            ]
        )
    )
    assert parsed == {
        "SIGNALPILOT_A": "1",
        "SIGNALPILOT_B": "two",
        "SIGNALPILOT_C": "quoted # not a comment",
        "SIGNALPILOT_D": "single",
        "SIGNALPILOT_E": "value",
        "SIGNALPILOT_F": "a=b",
    }


# --- loader -----------------------------------------------------------------------


def test_loads_signalpilot_vars_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("UNRELATED_VAR", raising=False)
    path = _write_env(tmp_path, f"SIGNALPILOT_RISK_OVERRIDES={OVR}\nUNRELATED_VAR=nope\n")
    res = load_env_file(path)
    assert res.loaded == ["SIGNALPILOT_RISK_OVERRIDES"]
    assert os.environ["SIGNALPILOT_RISK_OVERRIDES"] == OVR
    assert "UNRELATED_VAR" not in os.environ


def test_never_overrides_existing_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIGNALPILOT_RISK_OVERRIDES", "1:0.9")
    body = f"SIGNALPILOT_RISK_OVERRIDES={OVR}\nSIGNALPILOT_DEFAULT_RISK_PCT=0.7\n"
    path = _write_env(tmp_path, body)
    res = load_env_file(path)
    assert os.environ["SIGNALPILOT_RISK_OVERRIDES"] == "1:0.9"  # env wins
    assert os.environ["SIGNALPILOT_DEFAULT_RISK_PCT"] == "0.7"  # unset -> loaded
    assert res.kept_existing == ["SIGNALPILOT_RISK_OVERRIDES"]
    assert res.loaded == ["SIGNALPILOT_DEFAULT_RISK_PCT"]


def test_existing_empty_variable_is_also_not_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIGNALPILOT_RISK_OVERRIDES", "")
    load_env_file(_write_env(tmp_path, f"SIGNALPILOT_RISK_OVERRIDES={OVR}\n"))
    assert os.environ["SIGNALPILOT_RISK_OVERRIDES"] == ""


def test_empty_values_are_skipped_and_missing_file_is_noop(tmp_path: Path) -> None:
    res = load_env_file(_write_env(tmp_path, "SIGNALPILOT_RISK_OVERRIDES=\n"))
    assert res.loaded == [] and "SIGNALPILOT_RISK_OVERRIDES" not in os.environ
    assert load_env_file(tmp_path / "missing.env").path is None


def test_env_file_var_selects_path_and_empty_disables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_env(tmp_path, f"SIGNALPILOT_RISK_OVERRIDES={OVR}\n")
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", "")
    assert load_env_file().path is None
    monkeypatch.setenv("SIGNALPILOT_ENV_FILE", str(path))
    assert load_env_file().loaded == ["SIGNALPILOT_RISK_OVERRIDES"]


def test_default_path_is_dot_env_in_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_env(tmp_path, f"SIGNALPILOT_RISK_OVERRIDES={OVR}\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SIGNALPILOT_ENV_FILE", raising=False)
    assert load_env_file().loaded == ["SIGNALPILOT_RISK_OVERRIDES"]


# --- CLI startup ---------------------------------------------------------------------


def test_cli_startup_loads_env_logs_overrides_and_no_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_env(
        tmp_path,
        f"SIGNALPILOT_MTB_API_KEY={SECRET}\nSIGNALPILOT_RISK_OVERRIDES={OVR}\n",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SIGNALPILOT_ENV_FILE", raising=False)
    with caplog.at_level(logging.INFO):
        result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    assert "mode: paper" in result.output  # paper stays the default
    log = caplog.text
    assert "overrides=132:0.5,148:0.5,157:0.5,138:1.5,145:1.5,149:1.5,151:1.5,153:1.5" in log
    assert "loaded 2 var(s)" in log
    assert SECRET not in log and SECRET not in result.output
    assert os.environ["SIGNALPILOT_RISK_OVERRIDES"] == OVR


def test_cli_real_environment_beats_env_file_in_startup_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_env(tmp_path, f"SIGNALPILOT_RISK_OVERRIDES={OVR}\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SIGNALPILOT_ENV_FILE", raising=False)
    monkeypatch.setenv("SIGNALPILOT_RISK_OVERRIDES", "7:0.3")
    with caplog.at_level(logging.INFO):
        result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    assert "overrides=7:0.3 " in caplog.text and "132:0.5" not in caplog.text
    assert "1 already set in environment" in caplog.text


def test_cli_logs_none_when_no_overrides(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    assert "overrides=none" in caplog.text


def test_cli_malformed_overrides_in_env_file_fail_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env(tmp_path, "SIGNALPILOT_RISK_OVERRIDES=132:abc\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SIGNALPILOT_ENV_FILE", raising=False)
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 1
    assert "Config error" in result.output


def test_live_mode_still_needs_explicit_flag_with_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env(tmp_path, f"SIGNALPILOT_RISK_OVERRIDES={OVR}\n")
    cfg = tmp_path / "live.yaml"
    cfg.write_text("mode: live\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SIGNALPILOT_ENV_FILE", raising=False)
    result = runner.invoke(app, ["start", "--config", str(cfg)])
    assert result.exit_code == 2 and "i-understand-the-risks" in result.output
