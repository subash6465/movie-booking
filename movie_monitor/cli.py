"""Command-line boundary for configuration, credentials and process locking."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

from .logging_config import configure_logging
from .notify import Telegram, destinations, load_env


def main(argv=None):
    from .config import load_app
    from .engine import run
    from .lock import SingleInstance

    parser = argparse.ArgumentParser(
        description="Movie alerts: 1-5 JSON watches, silent startup baseline, persistent cross-platform deduplication."
    )
    parser.add_argument(
        "--config", help="JSON preferences (default: config.json or config.beta.json)"
    )
    parser.add_argument(
        "--db", help="SQLite state file; notification and dry-run defaults are separate"
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Run until Ctrl+C or service stop, including after watched dates expire",
    )
    parser.add_argument(
        "--cycles", type=int, default=0, help="Bound a diagnostic loop; zero means indefinitely"
    )
    parser.add_argument("--notify", action="store_true", help="Enable real Telegram alerts")
    parser.add_argument("--beta", action="store_true", help="Run the invite-only Telegram beta")
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Validate JSON without fetching data or changing state",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Read the latest status report without disturbing a running monitor",
    )
    parser.add_argument(
        "--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default="INFO"
    )
    args = parser.parse_args(argv)
    configure_logging(args.log_level)
    if args.cycles < 0:
        parser.error("cycles cannot be negative")
    default_db = "data/watch/state.sqlite3" if args.notify else "data/dry-run/state.sqlite3"
    db = args.db or ("data/beta/state.sqlite3" if args.beta else default_db)
    config = args.config or ("config.beta.json" if args.beta else "config.json")
    if args.status:
        report = Path(db).parent / "latest.json"
        if not report.exists():
            parser.error(f"No status report at {report}")
        try:
            saved = json.loads(report.read_text(encoding="utf-8"))
            if (
                not isinstance(saved, dict)
                or not isinstance(saved.get("providers", []), list)
                or any(not isinstance(provider, dict) for provider in saved.get("providers", []))
            ):
                raise ValueError("Invalid status report structure")
        except (OSError, ValueError) as exc:
            parser.error(f"Cannot read status report: {exc}")
        summary = {
            k: saved.get(k)
            for k in (
                "checked_at",
                "running",
                "coverage",
                "telegram_enabled",
                "config_error",
                "needs_delivery_review",
                "watches",
                "state",
            )
        }
        summary["providers"] = [
            {
                k: provider.get(k)
                for k in ("watch", "provider", "state", "checked_at", "next_poll_seconds")
            }
            for provider in saved.get("providers", [])
        ]
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    try:
        app = load_app(config)
        if args.beta:
            from .beta import catalogue_app

            app = catalogue_app(app)
        if args.validate:
            label = "beta catalogue entries" if args.beta else "watches"
            print(f"Valid configuration: {len(app['watches'])} {label}")
            return 0
        if args.beta and (not args.notify or not args.loop or args.cycles):
            parser.error("Run the beta with --beta --loop --notify")
        load_env()
        sender, targets = None, []
        beta_options = {}
        if args.beta:
            admin = os.environ.get("TELEGRAM_BETA_ADMIN_CHAT_ID", "")
            if not re.fullmatch(r"[1-9]\d{0,18}", admin):
                raise ValueError(
                    "Set TELEGRAM_BETA_ADMIN_CHAT_ID to your private numeric Telegram ID"
                )
            token = os.environ.get("TELEGRAM_BETA_BOT_TOKEN", "")
            if not token or token == os.environ.get("TELEGRAM_BOT_TOKEN"):
                raise ValueError("Set TELEGRAM_BETA_BOT_TOKEN to a separate bot's token")
            sender = Telegram(token)
            beta_options["beta_admin"] = admin
        elif args.notify:
            targets = destinations()
            if not targets:
                raise ValueError("Set TELEGRAM_CHAT_IDS in .env before using --notify")
            sender = Telegram(os.environ.get("TELEGRAM_BOT_TOKEN", ""))
        lock = SingleInstance(str(Path(db).resolve()) + ".lock")
        try:
            report = run(
                config,
                db,
                loop=args.loop,
                cycles=args.cycles,
                sender=sender,
                targets=targets,
                **beta_options,
            )
        finally:
            lock.close()
        return (
            0
            if not report.get("config_error")
            and all(p["state"] != "DEGRADED" for p in report["providers"])
            else 2
        )
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
        parser.error(str(exc))
