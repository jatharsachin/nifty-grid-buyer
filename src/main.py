"""Command-line entry point for nifty-grid-buyer."""

from __future__ import annotations

import argparse
import json
import signal
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Sequence

from .app import AppError, NiftyGridBuyerApp
from .config import AppConfig, RunMode, load_config, now_ist, safe_config_summary
from .execution import ExecutionEngine
from .feed import FeedManager, MarketData
from .journal import Journal
from .oa_client import OpenAlgoClient, OpenAlgoError
from .safety import (
    SafetyError,
    resolve_run_mode,
    validate_live_ack,
    verify_analyzer_for_mode,
)
from .state_store import StateStore
from .system_utils import JsonlLogger

VERSION = "1.0.0"
MODE_SUFFIX = {
    RunMode.DRY_RUN: "dryrun",
    RunMode.ANALYZER: "analyzer",
    RunMode.LIVE: "live",
}


@dataclass(frozen=True)
class RuntimePaths:
    database: Path
    journal: Path
    log: Path


def runtime_paths(config: AppConfig, mode: RunMode) -> RuntimePaths:
    """Keep paper, analyzer and live state in separate files."""

    suffix = MODE_SUFFIX[mode]
    runtime = config.env.project_root / "runtime"
    return RuntimePaths(
        database=runtime / f"state_{suffix}.db",
        journal=runtime / f"journal_{suffix}.csv",
        log=runtime / "logs" / f"strategy_{suffix}.jsonl",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nifty-grid-buyer",
        description=(
            "NIFTY 50 intraday directional option buyer. "
            "Dry-run is the default; orders need an explicit mode flag."
        ),
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dry-run",
        action="store_true",
        help="simulate all fills locally; never sends an order (default)",
    )
    group.add_argument(
        "--analyzer-confirmed",
        action="store_true",
        help="send orders to OpenAlgo Analyzer (requires Analyzer Mode ON)",
    )
    group.add_argument(
        "--live-confirm",
        action="store_true",
        help=(
            "send real broker orders (requires Analyzer Mode OFF and a valid "
            "LIVE_TRADING_ACK.txt for today)"
        ),
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="path to an .env file (default: project .env)",
    )
    parser.add_argument(
        "--health",
        action="store_true",
        help="check OpenAlgo connectivity, Analyzer mode and funds, then exit",
    )
    parser.add_argument(
        "--show-config",
        action="store_true",
        help="print the effective configuration (never the API key) and exit",
    )
    parser.add_argument(
        "--log-echo",
        action="store_true",
        help="also print log events to the console",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {VERSION}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        config = load_config(args.env_file)
        mode = resolve_run_mode(
            dry_run=args.dry_run or not (args.analyzer_confirmed or args.live_confirm),
            analyzer_confirmed=args.analyzer_confirmed,
            live_confirm=args.live_confirm,
        )
    except (ValueError, FileNotFoundError, SafetyError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.show_config:
        print(json.dumps(safe_config_summary(config), indent=2, default=str))
        return 0

    paths = runtime_paths(config, mode)
    logger = JsonlLogger(
        paths.log,
        secrets=(config.env.api_key,),
        echo=args.log_echo,
        clock=now_ist,
    )
    client = OpenAlgoClient(
        api_key=config.env.api_key,
        host=config.env.host,
        ws_url=config.env.ws_url,
        strategy_name=config.env.strategy_name,
        logger=logger,
    )

    if args.health:
        return run_health(config=config, mode=mode, client=client, logger=logger)

    store: StateStore | None = None
    try:
        client.connect()
        logger.info(
            "APP",
            "Starting nifty-grid-buyer",
            version=VERSION,
            mode=mode.value,
            database=str(paths.database),
            journal=str(paths.journal),
        )
        _verify_startup_environment(
            config=config,
            mode=mode,
            client=client,
            today=now_ist().date(),
        )
        store = StateStore(paths.database, logger=logger)
        journal = Journal(
            paths.journal,
            mode=mode.value,
            secrets=(config.env.api_key,),
            clock=now_ist,
        )
        run_id = store.begin_run(mode.value, safe_config_summary(config))

        feed = FeedManager(
            client,
            logger,
            stale_seconds=config.strategy.stale_tick_seconds,
            clock=now_ist,
        )
        market_data = MarketData(
            feed,
            client,
            logger,
            stale_seconds=config.strategy.stale_tick_seconds,
            rest_quote_max_latency_seconds=config.strategy.rest_quote_max_latency_seconds,
            clock=now_ist,
        )
        pre_order_check = build_pre_order_check(
            config=config,
            mode=mode,
            client=client,
        )
        execution = ExecutionEngine(
            broker=client,
            store=store,
            journal=journal,
            logger=logger,
            mode=mode,
            strategy_name=config.env.strategy_name,
            entry_buffer_pct=config.strategy.limit_buffer_pct,
            max_modify_attempts=config.strategy.max_modify_attempts,
            product="MIS",
            pre_order_check=pre_order_check,
            clock=now_ist,
        )
        app = NiftyGridBuyerApp(
            config=config,
            mode=mode,
            logger=logger,
            client=client,
            store=store,
            journal=journal,
            feed=feed,
            market_data=market_data,
            execution=execution,
            run_id=run_id,
        )
        _install_signal_handlers(app, logger)
        print(
            f"nifty-grid-buyer {VERSION} | mode={mode.value} | "
            f"state={paths.database} | journal={paths.journal}"
        )
        if mode is RunMode.DRY_RUN:
            print("DRY-RUN: no orders will be sent. Press Ctrl+C to stop.")
        elif mode is RunMode.ANALYZER:
            print("ANALYZER: orders go to OpenAlgo Analyzer only. Press Ctrl+C to stop.")
        else:
            print(
                "LIVE: real orders are enabled for today's acknowledged strategy. "
                "Press Ctrl+C to stop."
            )
        return app.run()
    except SafetyError as exc:
        logger.critical("APP", "Safety check failed", error=str(exc))
        print(f"Safety error: {exc}", file=sys.stderr)
        return 2
    except (AppError, OpenAlgoError, ValueError, OSError) as exc:
        logger.critical("APP", "Startup failed", error=str(exc))
        print(f"Startup error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI must never leak a traceback by default.
        logger.critical("APP", "Unexpected startup error", error=str(exc))
        print(f"Unexpected error: {exc}", file=sys.stderr)
        return 1
    finally:
        if store is not None:
            store.close()
        try:
            client.close()
        except Exception:
            pass


def run_health(
    *,
    config: AppConfig,
    mode: RunMode,
    client: OpenAlgoClient,
    logger: JsonlLogger,
) -> int:
    """Read-only connectivity / mode / funds check.  Never places an order."""

    try:
        client.connect()
        analyzer = client.analyzer_status()
        verify_analyzer_for_mode(analyzer, mode)
        funds = client.funds()
        payload: dict[str, Any] = {
            "ok": True,
            "mode": mode.value,
            "analyzer_mode": analyzer.mode,
            "analyze_mode": analyzer.analyze_mode,
            "available_funds": funds,
            "host": config.env.host,
            "strategy_name": config.env.strategy_name,
        }
        if mode is RunMode.LIVE:
            ack = validate_live_ack(
                config.env.live_ack_path,
                today=now_ist().date(),
                strategy_name=config.env.strategy_name,
            )
            payload["live_ack"] = {
                "ok": ack.ok,
                "reason": ack.reason,
                "date": ack.ack_date.isoformat() if ack.ack_date else None,
                "strategy": ack.strategy,
                "capital": ack.capital,
            }
            if not ack.ok:
                raise SafetyError(ack.reason)
        logger.info("HEALTH", "Health check passed", mode=mode.value)
        print(json.dumps(payload, indent=2, default=str))
        return 0
    except SafetyError as exc:
        logger.critical("HEALTH", "Health check failed", error=str(exc))
        print(f"Health check failed: {exc}", file=sys.stderr)
        return 2
    except (OpenAlgoError, OSError) as exc:
        logger.critical("HEALTH", "OpenAlgo health check failed", error=str(exc))
        print(f"OpenAlgo health check failed: {exc}", file=sys.stderr)
        return 1


def build_pre_order_check(
    *,
    config: AppConfig,
    mode: RunMode,
    client: OpenAlgoClient,
):
    """Re-verify the safety envelope immediately before every order send."""

    def check(intent: Any) -> None:
        status = client.analyzer_status()
        verify_analyzer_for_mode(status, mode)
        if mode is RunMode.LIVE and str(getattr(intent, "purpose", "")).upper() == "ENTRY":
            ack = validate_live_ack(
                config.env.live_ack_path,
                today=now_ist().date(),
                strategy_name=config.env.strategy_name,
            )
            if not ack.ok:
                raise SafetyError(ack.reason)

    return check


def _verify_startup_environment(
    *,
    config: AppConfig,
    mode: RunMode,
    client: OpenAlgoClient,
    today: date,
) -> None:
    analyzer = client.analyzer_status()
    verify_analyzer_for_mode(analyzer, mode)
    if mode is RunMode.LIVE:
        ack = validate_live_ack(
            config.env.live_ack_path,
            today=today,
            strategy_name=config.env.strategy_name,
        )
        if not ack.ok:
            raise SafetyError(ack.reason)


def _install_signal_handlers(app: NiftyGridBuyerApp, logger: JsonlLogger) -> None:
    def handler(signum: int, frame: Any) -> None:  # noqa: ARG001
        logger.warning("APP", "Stop signal received; requesting graceful shutdown", signal=signum)
        app.stop()

    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handler)
        except (OSError, ValueError):
            continue


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
