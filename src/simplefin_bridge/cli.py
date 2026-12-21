from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from decimal import Decimal, InvalidOperation

from simplefin_bridge.auth import (
    active_credential_count,
    create_setup_token,
    revoke_all_credentials,
)
from simplefin_bridge.config import KNOWN_SOURCES, Config
from simplefin_bridge.models import CURRENCY
from simplefin_bridge.storage import build_store, read_source_state


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="simplefin-bridge",
        description="CLI for SimpleFIN bridge sync worker and token management.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Run guarded source balance sync.")
    p_sync.add_argument("--source", choices=KNOWN_SOURCES, help="Sync only this source.")

    p_token = sub.add_parser(
        "create-token", help="Generate a one-time SimpleFIN Setup Token (valid 15 minutes)."
    )
    p_token.add_argument("--base-url", required=True, help="Public Bridge API base URL.")

    sub.add_parser("revoke-tokens", help="Revoke all active SimpleFIN access credentials.")

    p_reset = sub.add_parser(
        "reset-circuit",
        help="Reset an open source circuit breaker so the next run syncs.",
    )
    p_reset.add_argument("--source", required=True, choices=KNOWN_SOURCES, help="Source to reset.")

    p_baseline = sub.add_parser(
        "set-baseline",
        help="Seed a source's baseline SEK balance so the next sync emits a delta from it.",
    )
    p_baseline.add_argument(
        "--source", required=True, choices=KNOWN_SOURCES, help="Source to seed."
    )
    p_baseline.add_argument(
        "--balance",
        required=True,
        help="Current balance in your budgeting app (SEK, e.g. 12345.67 or 0).",
    )

    sub.add_parser("status", help="Show cached source health and active credential count.")
    sub.add_parser("list-sources", help="Print registered source IDs as a comma-separated list.")

    p_secret = sub.add_parser(
        "prompt-secret",
        help="Interactively prompt for and validate a source's secret JSON (printed to stdout).",
    )
    p_secret.add_argument(
        "--source", required=True, choices=KNOWN_SOURCES, help="Source to configure."
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    # Pure metadata/interactive commands do not depend on runtime state or ENABLED_SOURCES.
    if args.command == "list-sources":
        print(",".join(KNOWN_SOURCES))
        return 0

    if args.command == "prompt-secret":
        from simplefin_bridge.sources import prompt_source_secret
        from simplefin_bridge.sources.base import SourceError

        try:
            payload = prompt_source_secret(args.source)
        except SourceError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        sys.stdout.write(json.dumps(payload))
        return 0

    config = Config.from_env()
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    store = build_store(config)

    if args.command == "sync":
        # Deferred imports keep sync-only dependencies out of CLI subcommands run outside the job.
        from simplefin_bridge.sources import build_sources
        from simplefin_bridge.sync import sync_source

        # Per-source outcomes are logged by sync_source; the exit code flags failures.
        sources = build_sources(config, only_source=args.source)
        statuses = [sync_source(store, source) for source in sources]
        return 1 if any(s.startswith("failed") for s in statuses) else 0

    if args.command == "create-token":
        # Cloud Run stdout goes to Cloud Logging, where the token would be claimable by
        # anyone with log access until it expires. Mint tokens from a local terminal only.
        if os.getenv("CLOUD_RUN_JOB"):
            print(
                "Error: create-token is disabled in Cloud Run (the token would land in Cloud "
                "Logging). Run it locally with STATE_BACKEND=gcs GCS_BUCKET=<bucket>; see README.",
                file=sys.stderr,
            )
            return 1
        print(create_setup_token(store, args.base_url))
        return 0

    if args.command == "revoke-tokens":
        print(f"Revoked {revoke_all_credentials(store)} credential(s).")
        return 0

    if args.command == "reset-circuit":
        # Deferred import keeps sync-only dependencies out of the API/lightweight CLI path.
        from simplefin_bridge.sync import reset_circuit

        reset_circuit(store, args.source)
        print(f"Reset circuit breaker for '{args.source}'.")
        return 0

    if args.command == "set-baseline":
        from simplefin_bridge.sync import set_baseline

        try:
            amount = Decimal(args.balance)
            formatted = set_baseline(store, args.source, amount)
        except (InvalidOperation, ValueError) as exc:
            print(f"Error: invalid balance {args.balance!r}: {exc}", file=sys.stderr)
            return 1
        print(f"Set baseline for '{args.source}' to {formatted} {CURRENCY}.")
        return 0

    # args.command == "status"
    source_summary = {}
    for source_id in config.enabled_sources:
        state = read_source_state(store, source_id)
        if state is None:
            continue
        source_summary[source_id] = {
            "balance": state.balance,
            "currency": CURRENCY,
            "last_success_at": state.last_success_at,
            "circuit_open": state.circuit_open,
            "last_error": state.last_error,
        }

    print(
        json.dumps(
            {
                "sources": source_summary,
                "active_credentials": active_credential_count(store),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
