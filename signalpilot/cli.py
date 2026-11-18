"""SignalPilot CLI (typer)."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Optional

import typer

from signalpilot import __version__
from signalpilot.config import ConfigError, Mode, ProcessState, load_config
from signalpilot.logging_setup import setup_logging
from signalpilot.secrets import SecretsError, load_secrets
from signalpilot.signals.client import MtbAuthError, MtbClient, MtbClientError
from signalpilot.signals.poller import SignalPoller, format_signal_line
from signalpilot.signals.webhook import serve_webhook
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

app = typer.Typer(
    name="signalpilot",
    help=(
        "SignalPilot — execution-only MyTraderBot follower. "
        "Pulls site signals and manages exchange orders. No strategy/indicator engine."
    ),
    no_args_is_help=True,
    add_completion=False,
)

signals_app = typer.Typer(help="Signal polling / listing.")
paper_app = typer.Typer(help="Paper-mode utilities.")
app.add_typer(signals_app, name="signals")
app.add_typer(paper_app, name="paper")


def _refuse_live_without_flag(mode: Mode, i_understand_the_risks: bool) -> None:
    if mode == Mode.live and not i_understand_the_risks:
        typer.echo(
            "Refusing to run in live mode without --i-understand-the-risks. "
            "Paper first. You can lose money. See DISCLAIMER.md.",
            err=True,
        )
        raise typer.Exit(code=2)


def _load_cfg(config: Path | None):
    try:
        return load_config(config) if config else load_config()
    except ConfigError as exc:
        typer.echo(f"Config error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _mtb_client(cfg, *, require_key: bool) -> MtbClient:
    try:
        secrets = load_secrets(require_mtb=require_key)
    except SecretsError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    return MtbClient(
        base_url=cfg.mtb_base_url,
        api_key=secrets.mtb_api_key,
        rate_limit_per_minute=cfg.signals.rate_limit_per_minute,
        user_agent=f"signalpilot/{__version__}",
    )


def _redact_me_summary(payload: dict) -> dict:
    """Copy account summary without secret-looking fields."""
    blocked = ("api_key", "key", "secret", "token", "password", "passphrase")
    out: dict = {}
    for key, value in payload.items():
        key_l = str(key).lower()
        if any(b in key_l for b in blocked):
            continue
        if isinstance(value, dict):
            out[key] = _redact_me_summary(value)
        else:
            out[key] = value
    return out


@app.callback()
def main(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version", help="Show version and exit."),
) -> None:
    """SignalPilot CLI root."""
    if version:
        typer.echo(f"signalpilot {__version__}")
        raise typer.Exit(0)
    setup_logging()
    ctx.ensure_object(dict)


@app.command("doctor")
def doctor(
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="Path to YAML config."),
    exchange: bool = typer.Option(False, "--exchange", help="Probe exchange capabilities (Phase 2)."),
) -> None:
    """Check config, lock path, and MTB connectivity (if key present)."""
    cfg = _load_cfg(config)

    typer.echo(f"signalpilot {__version__}")
    typer.echo(f"mode: {cfg.mode.value}")
    typer.echo(f"process_state: {cfg.process_state.value}")
    typer.echo(f"db_path: {cfg.db_path}")
    typer.echo(f"mtb_base_url: {cfg.mtb_base_url}")
    typer.echo(f"exchange: {cfg.exchange.name} ({cfg.exchange.market_type})")
    typer.echo(f"sizing: {cfg.sizing.mode} risk_pct={cfg.sizing.risk_pct}")
    typer.echo(f"dca.enabled: {cfg.dca.enabled}")
    typer.echo(
        f"signals.poll_interval_seconds: {cfg.signals.poll_interval_seconds} "
        f"rate_limit_per_minute: {cfg.signals.rate_limit_per_minute}"
    )

    secrets = load_secrets(require_mtb=False)
    if not secrets.mtb_api_key:
        typer.echo("MTB: no SIGNALPILOT_MTB_API_KEY (set env or keyring to probe /ext/me).")
    else:
        client = _mtb_client(cfg, require_key=True)
        try:
            me = client.get_me()
            summary = _redact_me_summary(me)
            typer.echo("MTB /ext/me:")
            typer.echo(json.dumps(summary, indent=2, default=str))
        except MtbAuthError as exc:
            typer.echo(f"MTB auth error HTTP {exc.status_code}: {exc.body}", err=True)
            raise typer.Exit(code=1) from exc
        except MtbClientError as exc:
            typer.echo(f"MTB error: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        finally:
            client.close()

    if exchange:
        typer.echo("Exchange probe: not implemented until Phase 2.")


@app.command("start")
def start(
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
    i_understand_the_risks: bool = typer.Option(
        False,
        "--i-understand-the-risks",
        help="Required for mode=live. Confirms you accept DISCLAIMER.md risks.",
    ),
) -> None:
    """Start the bot loop (Phase 4/5). Validates live gate now."""
    cfg = _load_cfg(config)
    _refuse_live_without_flag(cfg.mode, i_understand_the_risks)

    if cfg.process_state == ProcessState.stopped:
        typer.echo(
            "Process comes up stopped by default. "
            "Full start loop arrives in Phase 4/5; gates passed for this mode."
        )
    typer.echo(f"mode={cfg.mode.value} — start stub OK (execution loop in Phase 4).")


@app.command("status")
def status(
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
) -> None:
    """Show mode and process state (expanded in Phase 5)."""
    cfg = _load_cfg(config)
    typer.echo(f"mode: {cfg.mode.value}")
    typer.echo(f"process_state: {cfg.process_state.value}")
    typer.echo(f"kill_switch: n/a until Phase 3")


@app.command("init")
def init_cmd() -> None:
    """Interactive config wizard — Phase 5."""
    typer.echo("init wizard not implemented until Phase 5.")
    raise typer.Exit(code=0)


@app.command("pause")
def pause_cmd() -> None:
    """Pause new entries — Phase 4/5."""
    typer.echo("pause: stub (Phase 4).")


@app.command("resume")
def resume_cmd() -> None:
    """Resume from paused — Phase 4/5."""
    typer.echo("resume: stub (Phase 4).")


@app.command("stop")
def stop_cmd() -> None:
    """Stop the process — Phase 4/5."""
    typer.echo("stop: stub (Phase 4).")


@signals_app.command("list")
def signals_list(
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
    open_only: bool = typer.Option(False, "--open", help="List open signals only."),
    limit: int = typer.Option(50, "--limit", min=1, max=200),
    symbol: Optional[str] = typer.Option(None, "--symbol"),
) -> None:
    """Pretty-print normalized signals (no secret redaction needed for prices)."""
    cfg = _load_cfg(config)
    client = _mtb_client(cfg, require_key=True)
    try:
        signals = client.list_signals(only_open=open_only, symbol=symbol, limit=limit)
    except MtbAuthError as exc:
        typer.echo(f"MTB auth error HTTP {exc.status_code}: {exc.body}", err=True)
        raise typer.Exit(code=1) from exc
    except MtbClientError as exc:
        typer.echo(f"MTB error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        client.close()

    if not signals:
        typer.echo("(no signals)")
        return
    # #region agent log
    try:
        import time as _time

        _dbg_path = Path("/home/admin/Documents/SignalPilot/.cursor/debug-7dcde0.log")
        _dbg_path.parent.mkdir(parents=True, exist_ok=True)
        _summary = [
            {
                "id": s.id,
                "side": s.side,
                "status": s.status,
                "symbol": s.symbol,
                "entry": s.entry,
                "sl": s.sl,
                "raw_key_count": len(s.raw),
            }
            for s in signals[:10]
        ]
        with _dbg_path.open("a", encoding="utf-8") as _fh:
            _fh.write(
                json.dumps(
                    {
                        "sessionId": "7dcde0",
                        "runId": "post-fix",
                        "hypothesisId": "H-B/H-C",
                        "location": "signalpilot/cli.py:signals_list",
                        "message": "signals list normalized summary",
                        "data": {"count": len(signals), "first_n": _summary},
                        "timestamp": int(_time.time() * 1000),
                    },
                    default=str,
                )
                + "\n"
            )
    except Exception:
        pass
    # #endregion
    for signal in signals:
        typer.echo(format_signal_line(signal))


@signals_app.command("poll")
def signals_poll(
    config: Optional[Path] = typer.Option(None, "--config", "-c"),
    once: bool = typer.Option(False, "--once", help="Single poll cycle then exit."),
    watch: bool = typer.Option(False, "--watch", help="Poll until Ctrl+C."),
    limit: int = typer.Option(50, "--limit", min=1, max=200),
    symbol: Optional[str] = typer.Option(None, "--symbol"),
) -> None:
    """Poll MyTraderBot for signals; dedupe in sqlite; print events."""
    if not once and not watch:
        typer.echo("Specify --once or --watch.", err=True)
        raise typer.Exit(code=2)
    if once and watch:
        typer.echo("Use only one of --once / --watch.", err=True)
        raise typer.Exit(code=2)

    cfg = _load_cfg(config)
    client = _mtb_client(cfg, require_key=True)
    assert cfg.db_path is not None
    conn = storage.connect(cfg.db_path)
    storage.init_schema(conn)

    def _on_event(event) -> None:
        inferred = " inferred" if event.inferred else ""
        reason = f" reason={event.reason}" if event.reason else ""
        typer.echo(f"[{event.kind}]{inferred}{reason} {format_signal_line(event.signal)}")

    poller = SignalPoller(client, conn, cfg, on_event=_on_event)
    try:
        poller.watch(once=once, symbol=symbol, limit=limit)
    except MtbAuthError as exc:
        typer.echo(f"MTB auth error HTTP {exc.status_code}: {exc.body}", err=True)
        raise typer.Exit(code=1) from exc
    except MtbClientError as exc:
        typer.echo(f"MTB error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except KeyboardInterrupt:
        typer.echo("Stopped.")
    finally:
        client.close()
        conn.close()


@app.command("webhook")
def webhook(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8787, "--port"),
) -> None:
    """Optional local webhook receiver (unused until site push events exist)."""
    secrets = load_secrets(require_mtb=False)
    typer.echo(
        "Webhook receiver is optional and unused until MyTraderBot adds push events. "
        "Polling remains the MVP path. See docs/RESEARCH.md."
    )

    def _on_event(event) -> None:
        typer.echo(f"[{event.kind}] {format_signal_line(event.signal)}")

    try:
        serve_webhook(
            host=host,
            port=port,
            signing_secret=secrets.signing_secret,
            on_event=_on_event,
        )
    except KeyboardInterrupt:
        typer.echo("Webhook stopped.")


@paper_app.command("reset")
def paper_reset() -> None:
    """Reset paper account — Phase 2/5."""
    typer.echo("paper reset: stub (Phase 2).")


def run(argv: list[str] | None = None) -> None:
    """Entry used by tests."""
    try:
        app(args=argv, standalone_mode=True)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        if code:
            sys.exit(code)


if __name__ == "__main__":
    app()
