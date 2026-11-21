"""Read-only connection probes for MTB + exchange (never place orders)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from signalpilot import __version__
from signalpilot.config import AppConfig, Mode
from signalpilot.exchange.capabilities import get_capabilities
from signalpilot.exchange.factory import create_adapter
from signalpilot.secrets import Secrets, load_secrets
from signalpilot.signals.client import MtbAuthError, MtbClient, MtbClientError

logger = logging.getLogger(__name__)


@dataclass
class ProbeResult:
    ok: bool
    checks: list[dict[str, Any]] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str) -> None:
        # Never include raw secrets in detail.
        self.checks.append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            self.ok = False


def probe_connections(cfg: AppConfig, secrets: Secrets | None = None) -> ProbeResult:
    """Run read-only checks: MTB /ext/me and exchange markets/balance."""
    result = ProbeResult(ok=True)
    secrets = secrets if secrets is not None else load_secrets(require_mtb=False)

    caps = get_capabilities(cfg.exchange.name)
    result.add(
        "capabilities",
        True,
        (
            f"{caps.venue}: spot={caps.spot} usdt_swap={caps.usdt_swap} "
            f"sandbox={caps.sandbox_supported}. {caps.notes}"
        ),
    )

    # --- MyTraderBot ---
    if not secrets.mtb_api_key:
        result.add("mtb", False, "SIGNALPILOT_MTB_API_KEY not set")
    else:
        client = MtbClient(
            base_url=cfg.mtb_base_url,
            api_key=secrets.mtb_api_key,
            rate_limit_per_minute=cfg.signals.rate_limit_per_minute,
            user_agent=f"signalpilot/{__version__}",
        )
        try:
            me = client.get_me()
            plan = me.get("plan") or me.get("tier") or me.get("account") or "ok"
            result.add("mtb", True, f"/ext/me ok ({plan})")
        except MtbAuthError as exc:
            result.add("mtb", False, f"auth HTTP {exc.status_code}")
        except MtbClientError as exc:
            result.add("mtb", False, f"client error: {exc}")
        finally:
            client.close()

    # --- Exchange (read-only) ---
    if cfg.mode == Mode.paper and not (
        secrets.exchange_api_key and secrets.exchange_api_secret
    ):
        result.add(
            "exchange",
            True,
            "paper mode without exchange keys — local paper broker only (no private API)",
        )
        return result

    if not (secrets.exchange_api_key and secrets.exchange_api_secret):
        result.add("exchange", False, "exchange API key/secret not set")
        return result

    # Prefer the configured mode; for paper-with-keys, probe live read-only.
    probe_cfg = cfg
    if cfg.mode == Mode.paper:
        # Build a shallow copy in live for credential check only.
        data = cfg.model_dump(mode="json")
        # If venue has no sandbox and user asked testnet elsewhere, live is the only option.
        data["mode"] = "live"
        probe_cfg = AppConfig.model_validate(data)

    if probe_cfg.mode == Mode.testnet and not caps.sandbox_supported:
        result.add(
            "exchange",
            False,
            f"{caps.venue} has no distinct testnet — refuse sandbox probe",
        )
        return result

    adapter: Any = None
    try:
        adapter = create_adapter(probe_cfg, secrets)
        adapter.connect()
        markets = adapter.load_markets()
        n_markets = len(markets) if isinstance(markets, dict) else 0
        balance = adapter.fetch_balance_quote("USDT")
        result.add(
            "exchange",
            True,
            f"markets={n_markets} USDT_balance={balance!s} (read-only; no orders)",
        )
    except Exception as exc:  # noqa: BLE001 — surface any probe failure to UI
        logger.info("exchange probe failed: %s", type(exc).__name__)
        result.add("exchange", False, f"{type(exc).__name__}: {exc}")
    finally:
        if adapter is not None:
            try:
                adapter.close()
            except Exception:  # noqa: BLE001
                pass
    return result
