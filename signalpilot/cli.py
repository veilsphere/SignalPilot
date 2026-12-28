"""SignalPilot CLI (typer)."""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any

import typer

from signalpilot import __version__
from signalpilot.config import AppConfig, ConfigError, Mode, load_config
from signalpilot.envfile import load_env_file
from signalpilot.exchange.capabilities import get_capabilities
from signalpilot.exchange.factory import create_adapter
from signalpilot.execution.manager import ExecutionManager
from signalpilot.execution.recovery import reconcile_on_startup
from signalpilot.locking import InstanceLock, InstanceLockError
from signalpilot.logging_setup import setup_logging
from signalpilot.risk.limits import RiskGuard
from signalpilot.risk.settings import (
    describe_binding_risk_caps,
    describe_risk_settings,
    load_risk_settings,
)
from signalpilot.secrets import SecretsError, load_secrets
from signalpilot.signals.client import MtbAuthError, MtbClient, MtbClientError
from signalpilot.signals.events import SignalEvent
from signalpilot.signals.poller import SignalPoller, format_signal_line
from signalpilot.signals.webhook import serve_webhook
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

# start --once is a smoke/one-shot cycle. A real MTB key in env/keyring would
# otherwise start a long poll (and possibly Telegram getUpdates) and appear hung.
ONCE_POLL_TIMEOUT_SECONDS = 60.0
ONCE_MTB_TIMEOUT_SECONDS = 10.0


def _run_poller_once(poller: SignalPoller, *, timeout: float) -> None:
    """Run a single poll cycle and abort if the MTB walk exceeds ``timeout``."""
    done = threading.Event()
    held: dict[str, BaseException | None] = {"exc": None}

    def _target() -> None:
        try:
            poller.watch(once=True)
        except BaseException as exc:  # noqa: BLE001 — propagate after join
            held["exc"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_target, name="signalpilot-once-poll", daemon=True)
    thread.start()
    if not done.wait(timeout):
        typer.echo(
            f"start --once timed out after {timeout:.0f}s waiting for the MTB poll; exiting.",
            err=True,
        )
        raise typer.Exit(code=1)
    exc = held["exc"]
    if exc is not None:
        raise exc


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


def _load_cfg(config: Path | None, *, persist_migration: bool = True) -> AppConfig:
    try:
        if config:
            return load_config(config, persist_migration=persist_migration)
        return load_config(persist_migration=False)
    except ConfigError as exc:
        typer.echo(f"Config error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _mtb_client(cfg: AppConfig, *, require_key: bool) -> MtbClient:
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


def _redact_me_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Copy account summary without secret-looking fields."""
    blocked = ("api_key", "key", "secret", "token", "password", "passphrase")
    out: dict[str, Any] = {}
    for key, value in payload.items():
        key_l = str(key).lower()
        if any(b in key_l for b in blocked):
            continue
        if isinstance(value, dict):
            out[key] = _redact_me_summary(value)
        else:
            out[key] = value
    return out


def _startup_env_and_risk_log() -> None:
    """Load ``.env`` (never overriding the environment), then log active risk settings."""
    result = load_env_file()
    if result.path is not None:
        # Names only - never values.
        logger.info(
            "env file %s: loaded %d var(s), %d already set in environment (kept)",
            result.path,
            len(result.loaded),
            len(result.kept_existing),
        )
    try:
        logger.info(describe_risk_settings(load_risk_settings()))
    except ConfigError as exc:
        typer.echo(f"Config error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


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
    _startup_env_and_risk_log()


@app.command("doctor")
def doctor(
    config: Path | None = typer.Option(None, "--config", "-c", help="Path to YAML config."),
    exchange: bool = typer.Option(
        False, "--exchange", help="Print venue capabilities (no secrets)."
    ),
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
    from signalpilot.config_consistency import collect_config_issues

    issues = collect_config_issues(cfg)
    if issues:
        typer.echo("config issues:")
        for item in issues:
            typer.echo(f"  - {item}")
    else:
        typer.echo("config consistency: OK")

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
        caps = get_capabilities(cfg.exchange.name)
        typer.echo("Exchange capabilities (static table + notes; no keys):")
        typer.echo(
            json.dumps(
                {
                    "venue": caps.venue,
                    "spot": caps.spot,
                    "usdt_swap": caps.usdt_swap,
                    "sandbox_supported": caps.sandbox_supported,
                    "set_leverage": caps.set_leverage,
                    "fetch_positions": caps.fetch_positions,
                    "reduce_only": caps.reduce_only,
                    "attached_sl_tp": caps.attached_sl_tp,
                    "native_oco_or_bracket": caps.native_oco_or_bracket,
                    "client_order_id": caps.client_order_id,
                    "notes": caps.notes,
                },
                indent=2,
            )
        )
        typer.echo(
            "Checklist: trade-only key, no withdrawal, IP whitelist when available, "
            "paper → testnet → live."
        )


@app.command("start")
def start(
    config: Path | None = typer.Option(None, "--config", "-c"),
    i_understand_the_risks: bool = typer.Option(
        False,
        "--i-understand-the-risks",
        help="Required for mode=live. Confirms you accept DISCLAIMER.md risks.",
    ),
    once: bool = typer.Option(
        False,
        "--once",
        help="Run a single poll+execute cycle then exit (useful for paper smoke).",
    ),
) -> None:
    """Start the execution loop (paper default; live requires the risk flag)."""
    cfg = _load_cfg(config)
    try:
        from signalpilot.risk.safe_defaults import describe_risk_guards_active

        for line in describe_risk_guards_active(cfg).splitlines():
            logger.info("%s", line)
            typer.echo(line)
        logger.info(
            describe_binding_risk_caps(
                load_risk_settings(),
                sizing_risk_pct=cfg.sizing.risk_pct,
                max_portfolio_risk_pct=cfg.risk.max_portfolio_risk_pct,
                follow_api=bool(cfg.signals.follow_api),
            )
        )
    except ConfigError as exc:
        typer.echo(f"Config error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    _refuse_live_without_flag(cfg.mode, i_understand_the_risks)

    needs_withdraw_confirm = cfg.mode in (Mode.testnet, Mode.live)
    if needs_withdraw_confirm and not cfg.exchange.i_confirm_no_withdrawal_permission:
        if cfg.mode == Mode.live:
            typer.echo(
                "Set exchange.i_confirm_no_withdrawal_permission: true after verifying "
                "trade-only keys (no withdrawal).",
                err=True,
            )
            raise typer.Exit(code=2)

    assert cfg.db_path is not None
    try:
        lock = InstanceLock(cfg.db_path)
        lock.acquire()
    except InstanceLockError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    # start --once runs the poller on a worker thread (timeout guard). Allow that
    # thread to use the same connection; live/watch keeps default same-thread checks.
    conn = storage.connect(cfg.db_path, check_same_thread=not once)
    storage.init_schema(conn)
    secrets = load_secrets(require_mtb=cfg.mode != Mode.paper, require_exchange=False)
    if cfg.mode != Mode.paper:
        try:
            secrets = load_secrets(require_mtb=True, require_exchange=True)
        except SecretsError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc

    adapter = create_adapter(cfg, secrets)
    try:
        adapter.connect()
        if cfg.mode == Mode.paper:
            # Seed a default market; tickers come from signal prices when unset.
            if hasattr(adapter, "seed_market"):
                adapter.seed_market("BTC/USDT")
        else:
            adapter.load_markets()
            adapter.sync_time()

        report = reconcile_on_startup(conn, adapter, cfg)
        from signalpilot.execution.reconcile_unknown import reconcile_unknown_orders

        resolved = reconcile_unknown_orders(conn, adapter)
        if resolved:
            typer.echo(f"reconcile: resolved {len(resolved)} UNKNOWN order(s)")
        if report.alerts:
            for alert in report.alerts:
                typer.echo(f"reconcile: {alert}")

        guard = RiskGuard(conn, cfg.risk)
        manager = ExecutionManager(cfg, adapter, conn, risk_guard=guard)
        try:
            n_markets = manager.refresh_markets_cache(force=True)
            if n_markets:
                typer.echo(f"markets-cache: stored increments for {n_markets} symbol(s)")
        except Exception as exc:
            typer.echo(
                f"markets-cache: refresh failed ({exc}); orders will fetch per symbol", err=True
            )
        rehydrated = manager.rehydrate_risk_book()
        if rehydrated:
            typer.echo(f"risk-book: restored {rehydrated} open trade(s) from the database")
        manager.mark_reconciled()
        cleaned = manager.run_leftover_hygiene()
        if cleaned:
            typer.echo(f"leftover-hygiene: cancelled {cleaned} local protective row(s)")
        from signalpilot.notify.trade_alerts import TradeAlerts

        notify_trade = None
        trade_outbox = None
        if (not once) and cfg.notifications.enabled and cfg.notifications.trade_alerts:
            from signalpilot.execution.close_mirror import telegram_notifier_from_env

            if cfg.notifications.telegram:
                notify_trade = telegram_notifier_from_env(cfg)
                from signalpilot.notify.telegram_outbox import TelegramOutbox, outbox_db_path

                trade_outbox = TelegramOutbox(outbox_db_path(Path(cfg.data_dir)))
        from signalpilot.notify.telegram_lang import alert_lang_for_config

        manager.trade_alerts = TradeAlerts(
            notify_trade,
            lang=lambda: alert_lang_for_config(cfg),
            outbox=trade_outbox,
        )
        manager.start()
        from signalpilot.operator_audit import append_operator_audit

        append_operator_audit(
            conn,
            action="worker_start",
            category="system",
            actor="cli",
            source="cli",
            detail=f"mode={cfg.mode.value} venue={cfg.exchange.name}",
        )
        typer.echo(f"mode={cfg.mode.value} state=running venue={cfg.exchange.name}")

        tg_stop = threading.Event()
        tg_service = None
        # --once must not start getUpdates: it can collide with the dedicated
        # telegram worker and keep the one-shot process from exiting cleanly.
        if (not once) and cfg.notifications.enabled and cfg.notifications.telegram:
            from signalpilot.notify.telegram import TelegramNotifier
            from signalpilot.notify.telegram_bridge import (
                context_from_db,
                execution_control_for,
            )
            from signalpilot.notify.telegram_poll import (
                TelegramPollService,
                telegram_poll_blocks_cli,
                telegram_token_from_env,
            )

            tg_token = telegram_token_from_env()
            if tg_token and not telegram_poll_blocks_cli():
                ctl = execution_control_for(manager)
                _db_path = cfg.db_path

                def _tg_context() -> dict[str, Any]:
                    tconn = storage.connect(_db_path)
                    try:
                        storage.init_schema(tconn)
                        return context_from_db(
                            tconn, mode=cfg.mode.value, state=manager.state.value
                        )
                    finally:
                        tconn.close()

                notifier = TelegramNotifier(
                    token=tg_token,
                    allowed_chat_ids=cfg.notifications.telegram_chat_ids,
                    context_provider=_tg_context,
                    execution_control=ctl,
                    data_dir=cfg.data_dir,
                    use_outbox=True,
                )
                notifier.start_outbox_sender()
                tg_service = TelegramPollService(token=tg_token, notifier=notifier)
                tg_service.start_background(
                    tg_stop, interval_seconds=cfg.notifications.telegram_poll_seconds
                )
                typer.echo("Telegram control poll enabled (background)")
            elif tg_token and telegram_poll_blocks_cli():
                typer.echo("Telegram poll owned elsewhere (skipping worker poll)")
            else:
                typer.echo(
                    "notifications.telegram set but no bot token "
                    "(set SIGNALPILOT_TELEGRAM_BOT_TOKEN)"
                )

        client: MtbClient | None = None
        if secrets.mtb_api_key:
            client = MtbClient(
                base_url=cfg.mtb_base_url,
                api_key=secrets.mtb_api_key,
                rate_limit_per_minute=cfg.signals.rate_limit_per_minute,
                user_agent=f"signalpilot/{__version__}",
                timeout_seconds=ONCE_MTB_TIMEOUT_SECONDS if once else 30.0,
            )

        from signalpilot.execution.close_mirror import (
            SiteCloseMirror,
            telegram_notifier_from_env,
        )

        close_mirror = SiteCloseMirror(
            manager,
            client=client,
            notify=None if once else telegram_notifier_from_env(cfg),
        )

        event_delivery = None
        if not once:
            from signalpilot.feedback.mtb import (
                ExecutionEventDelivery,
                load_execution_events_api_key,
            )

            delivery_key = load_execution_events_api_key() if cfg.mode == Mode.live else None
            if delivery_key:
                event_delivery = ExecutionEventDelivery(
                    db_path=cfg.db_path,
                    base_url=cfg.mtb_base_url,
                    api_key=delivery_key,
                )
                event_delivery.start()
                typer.echo("MTB execution-event delivery enabled (background)")
            else:
                typer.echo(
                    "MTB execution-event delivery disabled "
                    "(set SIGNALPILOT_MTB_EXECUTION_EVENTS_API_KEY)"
                )

        def _on_event(event: SignalEvent) -> None:
            inferred = " inferred" if event.inferred else ""
            reason = f" reason={event.reason}" if event.reason else ""
            typer.echo(f"[{event.kind}]{inferred}{reason} {format_signal_line(event.signal)}")
            if event.kind == "SignalOpened":
                # Paper: ensure a ticker exists so market/limit fills can proceed.
                if cfg.mode == Mode.paper and event.signal.entry is not None:
                    sym = event.signal.symbol or "BTC/USDT"
                    if "/" not in sym:
                        from signalpilot.execution.manager import signal_to_ccxt_symbol

                        sym = signal_to_ccxt_symbol(sym) or sym
                    if hasattr(adapter, "set_ticker"):
                        adapter.set_ticker(sym, last=float(event.signal.entry))
                result = manager.handle_signal_opened(event.signal)
                typer.echo(f"  execute: {result.get('ok')} reason={result.get('reason')}")
            elif event.kind == "SignalDisappearedFromOpenList":
                # Missing from the open list is NOT a close: verify via the API first.
                result = close_mirror.observe_missing(event.signal.id)
                typer.echo(f"  close-mirror: {result}")
            elif event.kind == "SignalClosed" or (
                event.kind in ("SignalUpdated", "SignalTargetHit")
                and event.signal.status == "closed"
            ):
                # Debounced + persisted; the actual close runs from close_mirror.tick().
                result = close_mirror.observe(event.signal)
                typer.echo(f"  close-mirror: {result}")
            elif event.kind == "SignalCancelled" or (
                event.kind in ("SignalUpdated", "SignalTargetHit")
                and event.signal.status in ("cancelled", "expired")
            ):
                result = manager.handle_site_cancel_or_expire(event.signal)
                typer.echo(f"  cancel/expire: {result}")
            elif event.kind in ("SignalUpdated", "SignalTargetHit") and event.signal.status in (
                "open",
                "partial",
            ):
                # Keep watching-state in sync, but never re-place TPs on revision.
                close_mirror.observe(event.signal)
                result = manager.handle_signal_update(event.signal)
                typer.echo(f"  update: {result}")

        try:
            if client is None:
                typer.echo(
                    "No MTB API key — idle loop only "
                    "(set SIGNALPILOT_MTB_API_KEY to trade signals)."
                )
                if once:
                    return
                while True:
                    time.sleep(max(5, cfg.signals.poll_interval_seconds))
            else:
                poller = SignalPoller(
                    client,
                    conn,
                    cfg,
                    on_event=_on_event,
                    trade_alerts=manager.trade_alerts if cfg.notifications.trade_alerts else None,
                )
                if once:
                    _run_poller_once(poller, timeout=ONCE_POLL_TIMEOUT_SECONDS)
                else:
                    from signalpilot.execution.fill_monitor import FillMonitor

                    fill_monitor = FillMonitor(
                        manager,
                        interval_s=cfg.execution.fill_check_interval_seconds,
                        max_lookups=cfg.execution.fill_check_max_lookups,
                    )
                    from signalpilot.execution.reconciler import LifecycleReconciler
                    from signalpilot.execution.trader_heartbeat import (
                        build_payload,
                        heartbeat_path,
                        write_heartbeat,
                    )

                    reconciler = LifecycleReconciler(
                        manager,
                        client=client,
                        interval_s=cfg.reconciler.interval_seconds,
                    )
                    hb_path = heartbeat_path(cfg.data_dir)

                    def _tick() -> None:
                        try:
                            close_mirror.tick()
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("close_mirror.tick failed: %s", exc)
                        try:
                            fill_monitor.tick()
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("fill_monitor.tick failed: %s", exc)
                        try:
                            reconciler.tick()
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("reconciler.tick failed: %s", exc)
                        try:
                            write_heartbeat(
                                hb_path,
                                build_payload(
                                    mode=cfg.mode.value,
                                    manager=manager,
                                    reconciler=reconciler,
                                ),
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("trader heartbeat write failed: %s", exc)

                    poller.watch(once=False, on_tick=_tick)
        except MtbAuthError as exc:
            typer.echo(f"MTB auth error HTTP {exc.status_code}: {exc.body}", err=True)
            raise typer.Exit(code=1) from exc
        except MtbClientError as exc:
            typer.echo(f"MTB error: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        except KeyboardInterrupt:
            typer.echo("Stopped.")
        finally:
            if event_delivery is not None:
                event_delivery.stop()
            tg_stop.set()
            if tg_service is not None:
                tg_service.close()
            if client is not None:
                client.close()
    finally:
        try:
            adapter.close()
        except Exception:
            pass
        conn.close()
        lock.release()


@app.command("backfill-execution-events")
def backfill_execution_events_cmd(
    config: Path | None = typer.Option(None, "--config", "-c"),
    expired: list[str] | None = typer.Option(
        None,
        "--expired",
        help="Expired signal id to send ENTRY_EXPIRED for (repeatable).",
    ),
    open_positions: bool = typer.Option(
        False,
        "--open-positions",
        help="Send ORDER_FILLED for currently open live positions.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Reconstruct and print; do not POST."),
) -> None:
    """Send named ENTRY_EXPIRED events and/or ORDER_FILLED for open live positions."""
    from signalpilot.feedback.mtb import (
        backfill_execution_events,
        load_execution_events_api_key,
    )

    expired_ids = [str(s) for s in (expired or []) if str(s).strip()]
    if not expired_ids and not open_positions:
        typer.echo("Specify --expired SIGNAL_ID and/or --open-positions.", err=True)
        raise typer.Exit(code=2)
    cfg = _load_cfg(config)
    assert cfg.db_path is not None
    if cfg.mode != Mode.live:
        typer.echo("Execution-event backfill requires live mode.", err=True)
        raise typer.Exit(code=2)
    api_key = None if dry_run else load_execution_events_api_key()
    if not dry_run and not api_key:
        typer.echo(
            "Missing dedicated execution-events key. Set "
            "SIGNALPILOT_MTB_EXECUTION_EVENTS_API_KEY or "
            "SIGNALPILOT_MTB_EXECUTION_EVENTS_API_KEY_FILE.",
            err=True,
        )
        raise typer.Exit(code=1)
    conn = storage.connect(cfg.db_path)
    storage.init_schema(conn)
    try:
        results = backfill_execution_events(
            conn,
            expired_ids=expired_ids,
            open_positions=open_positions,
            dry_run=dry_run,
            base_url=cfg.mtb_base_url,
            api_key=api_key,
        )
    finally:
        conn.close()
    sent_ok = 0
    for item in results:
        status = item.get("http_status")
        status_s = "-" if status is None else str(status)
        typer.echo(
            f"{item.get('event_type')} {item.get('signal_id')} "
            f"HTTP {status_s} ok={item.get('ok')} applied={item.get('applied')} "
            f"reason={item.get('reason')}"
        )
        if item.get("ok"):
            sent_ok += 1
    typer.echo(f"backfill: {sent_ok}/{len(results)} ok dry_run={dry_run}")
    if not dry_run and any(not item.get("ok") for item in results):
        raise typer.Exit(code=1)


@app.command("status")
def status(
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Show mode, process state, and kill switch."""
    cfg = _load_cfg(config)
    typer.echo(f"mode: {cfg.mode.value}")
    typer.echo(f"process_state: {cfg.process_state.value}")
    assert cfg.db_path is not None
    conn = storage.connect(cfg.db_path)
    storage.init_schema(conn)
    try:
        guard = RiskGuard(conn, cfg.risk)
        killed = guard.state.killed
        reason = guard.state.reason.value if guard.state.reason else None
        typer.echo(f"kill_switch: {'ON' if killed else 'off'}" + (f" ({reason})" if reason else ""))
        typer.echo(f"open_positions_local: {len(storage.list_open_positions(conn))}")
    finally:
        conn.close()


@app.command("set-gui-password")
def set_gui_password_cmd(
    config: Path | None = typer.Option(None, "--config", "-c", help="YAML config path."),
    data_dir: Path | None = typer.Option(
        None,
        "--data-dir",
        help="Data directory for gui_auth.json (default: config data_dir or ./data).",
    ),
) -> None:
    """Set or reset the dashboard admin password (prompted; never pass on argv)."""
    import getpass

    from signalpilot.gui.auth import auth_store_path, set_password

    if data_dir is not None:
        resolved_data = data_dir.resolve()
    elif config is not None:
        resolved_data = _load_cfg(config).data_dir.resolve()
    else:
        resolved_data = (Path.cwd() / "data").resolve()
    resolved_data.mkdir(parents=True, exist_ok=True)
    pwd1 = getpass.getpass("New dashboard password (min 8 characters): ")
    pwd2 = getpass.getpass("Confirm password: ")
    if pwd1 != pwd2:
        typer.echo("Passwords do not match.", err=True)
        raise typer.Exit(code=2)
    try:
        set_password(resolved_data, pwd1)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"Dashboard password saved to {auth_store_path(resolved_data)} (mode 600).")


@app.command("telegram-worker")
def telegram_worker_cmd(
    config: Path | None = typer.Option(None, "--config", "-c", help="YAML config path."),
    root: Path | None = typer.Option(None, "--root", help="Project root (default: cwd)."),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override data directory."),
    env_file: Path | None = typer.Option(
        None,
        "--env-file",
        help="Env file path (default: SIGNALPILOT_ENV_FILE or ./.env).",
    ),
) -> None:
    """Dedicated getUpdates owner (use with signalpilot-telegram.service)."""
    import os

    from signalpilot.notify.telegram_worker_app import run_telegram_worker

    cfg = _load_cfg(config)
    root_p = (root or Path.cwd()).resolve()
    data = (data_dir or cfg.data_dir).resolve()
    env_raw = os.environ.get("SIGNALPILOT_ENV_FILE")
    env_p = (env_file or (Path(env_raw) if env_raw else root_p / ".env")).resolve()
    config_path = (config or Path("configs/local.yaml")).resolve()
    run_telegram_worker(
        root=root_p,
        config_path=config_path,
        data_dir=data,
        env_path=env_p,
    )


@app.command("trader-service")
def trader_service_cmd(
    config: Path | None = typer.Option(None, "--config", "-c", help="YAML config path."),
    once: bool = typer.Option(
        False,
        "--once",
        help="Run a single poll+execute cycle then exit (paper smoke).",
    ),
) -> None:
    """Systemd trader unit entry — live only when dashboard armed live_start_armed."""
    from signalpilot.gui.live_arm import is_live_armed

    cfg = _load_cfg(config)
    armed = is_live_armed(cfg.data_dir)
    risks = bool(cfg.mode == Mode.live and armed)
    if cfg.mode == Mode.live and not armed:
        _refuse_live_without_flag(cfg.mode, False)
    start(config=config, i_understand_the_risks=risks, once=once)


@app.command("pnl-sync")
def pnl_sync_cmd(
    config: Path | None = typer.Option(None, "--config", "-c", help="YAML config path."),
) -> None:
    """One-shot exchange realized-PnL sync (KuCoin USDT-M live only)."""
    from signalpilot.analytics.exchange_pnl import realized_summary, sync_exchange_pnl
    from signalpilot.gui.operator_context import db_conn_for_cfg

    setup_logging()
    load_env_file()
    cfg = _load_cfg(config)
    if not (
        cfg.mode == Mode.live
        and cfg.exchange.name == "kucoin"
        and cfg.exchange.market_type == "usdt_swap"
    ):
        typer.echo("pnl-sync requires live mode with KuCoin USDT perpetual futures.", err=True)
        raise typer.Exit(code=1)
    secrets = load_secrets(require_mtb=False)
    adapter: Any = None
    conn = db_conn_for_cfg(cfg, cfg.data_dir)
    try:
        adapter = create_adapter(cfg, secrets)
        adapter.connect()
        result = sync_exchange_pnl(conn, adapter)
    finally:
        if adapter is not None:
            try:
                adapter.close()
            except Exception:  # noqa: BLE001
                pass
        conn.close()
    if not result.get("ok"):
        typer.echo(f"sync failed: {result.get('error')}", err=True)
        raise typer.Exit(code=1)
    conn2 = db_conn_for_cfg(cfg, cfg.data_dir)
    try:
        summary = realized_summary(conn2)
    finally:
        conn2.close()
    typer.echo(
        f"ok rows={result.get('rows')} matched_closes={summary.get('n')} "
        f"total_pnl={summary.get('total_pnl'):.4f}"
    )


@app.command("gui")
def gui_cmd(
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Bind address. Dashboard login is always required.",
    ),
    port: int = typer.Option(8765, "--port", min=1, max=65535),
    open_browser: bool = typer.Option(
        True,
        "--open-browser/--no-open-browser",
        help="Auto-open a browser on desktop loopback binds.",
    ),
    config: Path | None = typer.Option(None, "--config", "-c", help="YAML config path."),
    root: Path | None = typer.Option(
        None, "--root", help="Project root (default: current working directory)."
    ),
) -> None:
    """Local web dashboard (setup, risk, start/stop). Paper default; no heavy frontend build."""
    from signalpilot.gui import run_gui

    run_gui(
        host=host,
        port=port,
        open_browser=open_browser,
        root=root or Path.cwd(),
        config_path=config,
    )


@app.command("init")
def init_cmd() -> None:
    """Interactive config wizard — Phase 5 (CLI). Prefer ``signalpilot gui`` for setup."""
    typer.echo("Use `signalpilot gui` (or ./run.sh) for the setup wizard.")
    raise typer.Exit(code=0)


@app.command("pause")
def pause_cmd(
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Pause new entries (persisted L1). Does not close open positions."""
    from signalpilot.execution.entry_halt import halt_new_entries

    cfg = _load_cfg(config)
    assert cfg.db_path is not None
    conn = storage.connect(cfg.db_path)
    try:
        storage.init_schema(conn)
        ok = halt_new_entries(
            conn, reason="operator_pause_l1", actor="cli", source="cli", detail="pause"
        )
    finally:
        conn.close()
    if not ok:
        typer.echo("Failed to pause new entries.", err=True)
        raise typer.Exit(code=1)
    typer.echo("New entries paused. Resume with: signalpilot resume")


@app.command("resume")
def resume_cmd(
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Resume new entries after a pause or stop-all. Does not clear L2/L3 or the kill switch."""
    from signalpilot.execution.entry_halt import resume_new_entries

    cfg = _load_cfg(config)
    assert cfg.db_path is not None
    conn = storage.connect(cfg.db_path)
    try:
        storage.init_schema(conn)
        result = resume_new_entries(conn, actor="cli", source="cli")
    finally:
        conn.close()
    if not result.get("ok"):
        reason = result.get("reason") or "resume_failed"
        typer.echo(f"Could not resume new entries ({reason}).", err=True)
        raise typer.Exit(code=1)
    typer.echo("New entries resumed.")


@app.command("stop-all")
def stop_all_cmd(
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Close every open position and resting entry, then block new entries until resume."""
    from signalpilot.envfile import load_env_file
    from signalpilot.execution.operator_close import stop_all_open_trades

    cfg = _load_cfg(config)
    load_env_file(Path(".env"))
    assert cfg.db_path is not None
    conn = storage.connect(cfg.db_path)
    try:
        storage.init_schema(conn)
        result = stop_all_open_trades(cfg=cfg, conn=conn, actor="cli", source="cli")
    finally:
        conn.close()
    closed = result.get("closed") or []
    failed = result.get("failed") or []
    typer.echo(f"stop-all: halted={result.get('halted')} closed={len(closed)} failed={len(failed)}")
    if failed:
        for item in failed:
            typer.echo(f"  failed {item.get('signal_id')}: {item.get('reason')}", err=True)
    if not result.get("halted"):
        raise typer.Exit(code=1)
    typer.echo("New entries are blocked until you run: signalpilot resume")
    if failed:
        raise typer.Exit(code=1)


@app.command("stop")
def stop_cmd() -> None:
    """Stop the process — not implemented in the CLI."""
    typer.echo(
        "stop is not implemented in the CLI. Use the dashboard or Telegram "
        "to stop the trading worker. This command does not stop a running service.",
        err=True,
    )
    raise typer.Exit(code=2)


@signals_app.command("list")
def signals_list(
    config: Path | None = typer.Option(None, "--config", "-c"),
    open_only: bool = typer.Option(False, "--open", help="List open signals only."),
    limit: int = typer.Option(50, "--limit", min=1, max=200),
    symbol: str | None = typer.Option(None, "--symbol"),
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
    for signal in signals:
        typer.echo(format_signal_line(signal))


@signals_app.command("poll")
def signals_poll(
    config: Path | None = typer.Option(None, "--config", "-c"),
    once: bool = typer.Option(False, "--once", help="Single poll cycle then exit."),
    watch: bool = typer.Option(False, "--watch", help="Poll until Ctrl+C."),
    limit: int = typer.Option(50, "--limit", min=1, max=200),
    symbol: str | None = typer.Option(None, "--symbol"),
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

    def _on_event(event: SignalEvent) -> None:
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
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Local webhook receiver for MyTraderBot per-key push (X-MTB-Signature)."""
    secrets = load_secrets(require_mtb=False)
    cfg = _load_cfg(config) if config else None
    conn = None
    if cfg is not None and cfg.db_path is not None:
        conn = storage.connect(cfg.db_path)
        storage.init_schema(conn)
    typer.echo(
        "Webhook receiver for MyTraderBot push events "
        "(X-MTB-Signature HMAC). Polling remains the default path."
    )

    def _on_event(event: SignalEvent) -> None:
        typer.echo(f"[{event.kind}] {format_signal_line(event.signal)}")

    def _check_delivery(delivery_id: str) -> bool:
        if conn is None:
            return True
        return storage.record_webhook_delivery(conn, delivery_id)

    try:
        serve_webhook(
            host=host,
            port=port,
            signing_secret=secrets.signing_secret,
            on_event=_on_event,
            check_delivery_id=_check_delivery if conn is not None else None,
        )
    except KeyboardInterrupt:
        typer.echo("Webhook stopped.")
    finally:
        if conn is not None:
            conn.close()


@paper_app.command("reset")
def paper_reset(
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Reset paper account balance/positions in the configured data dir marker file."""
    cfg = _load_cfg(config)
    if cfg.mode != Mode.paper:
        typer.echo("paper reset only applies when mode=paper", err=True)
        raise typer.Exit(code=2)
    typer.echo(
        f"Paper broker starts fresh each process "
        f"(starting_balance_usdt={cfg.paper.starting_balance_usdt}). "
        "Delete local sqlite rows if you also want a clean signal ledger."
    )


@paper_app.command("smoke")
def paper_smoke(
    config: Path | None = typer.Option(None, "--config", "-c"),
) -> None:
    """Offline paper end-to-end: canned signal → size → fill → SL/TP (no network)."""
    base = _load_cfg(config)
    if base.mode != Mode.paper:
        typer.echo("paper smoke requires mode=paper", err=True)
        raise typer.Exit(code=2)
    # Market entry so the smoke does not depend on a limit being crossed.
    cfg = load_config(
        config,
        overrides={"mode": "paper", "entry": {"type": "market", "max_slippage_pct": 1.0}},
    )

    from datetime import UTC, datetime

    from signalpilot.signals.models import NormalizedSignal, TakeProfitLevel

    assert cfg.db_path is not None
    # Use an isolated smoke db beside the real one.
    smoke_db = cfg.data_dir / "paper_smoke.db"
    if smoke_db.exists():
        smoke_db.unlink()
    conn = storage.connect(smoke_db)
    storage.init_schema(conn)
    secrets = load_secrets(require_mtb=False)
    adapter = create_adapter(cfg, secrets)
    adapter.connect()
    adapter.seed_market("BTC/USDT", min_amount=0.0001, min_cost=5.0)
    adapter.set_ticker("BTC/USDT", last=100.0, bid=99.95, ask=100.05)

    signal = NormalizedSignal(
        id="smoke-1",
        strategy_id="1",
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        sl=95.0,
        initial_sl=95.0,
        account_risk_pct=1.0,
        tps=[
            TakeProfitLevel(price=105.0, id="tp1"),
            TakeProfitLevel(price=110.0, id="tp2"),
            TakeProfitLevel(price=120.0, id="tp3"),
        ],
        status="open",
        created_at=datetime.now(UTC),
        raw={"id": "smoke-1", "symbol": "BTCUSDT", "side": "long"},
    )

    manager = ExecutionManager(cfg, adapter, conn)
    manager.start()
    result = manager.handle_signal_opened(signal)
    typer.echo(
        json.dumps(
            {"execute": {"ok": result.get("ok"), "reason": result.get("reason")}},
            default=str,
        )
    )
    if not result.get("ok"):
        raise typer.Exit(code=1)

    # Simulate TP1 fill → breakeven.
    be = manager.handle_tp_fill(signal, 0)
    typer.echo(json.dumps({"breakeven": be}))

    equity = adapter.fetch_balance_quote("USDT")
    pos = adapter.fetch_position("BTC/USDT")
    open_orders = adapter.fetch_open_orders("BTC/USDT")
    typer.echo(
        json.dumps(
            {
                "equity": equity,
                "position": pos,
                "open_orders": len(open_orders),
                "protective_stop": bool((result.get("protective") or {}).get("stop_ok")),
                "tp_legs": len((result.get("protective") or {}).get("tps") or []),
            },
            default=str,
        )
    )
    # Cross SL to flatten remainder for a clean smoke exit.
    adapter.set_ticker("BTC/USDT", last=94.0, bid=93.9, ask=94.1)
    typer.echo("paper smoke OK")
    adapter.close()
    conn.close()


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
