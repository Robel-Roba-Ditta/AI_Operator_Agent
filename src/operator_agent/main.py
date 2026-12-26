"""CLI entrypoint for the Operator Agent (relay worker, HTTP server, doc rendering)."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

import uvicorn

from operator_agent.config import OperatorConfig
from operator_agent.operator_service import OperatorService
from operator_agent.registry import load_registries, render_offer_md, render_rules_md, verify_week2_evidence_paths
from operator_agent.relay import OperatorRelayWorker
from operator_agent.server import create_app


def _setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    # Never leak provider URL query-string API keys (?key=...) into console logs
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def cmd_render_docs(cfg: OperatorConfig) -> int:
    bundle = load_registries(cfg.registries_dir, cfg.skills_dir)
    missing = verify_week2_evidence_paths(bundle, cfg.week2_repo_path)
    if missing:
        print(f"ERROR: Missing Week 2 evidence files: {missing}", file=sys.stderr)
        return 1
    (cfg.repo_root / "OFFER.md").write_text(render_offer_md(bundle), encoding="utf-8", newline="\n")
    (cfg.repo_root / "RULES.md").write_text(render_rules_md(bundle), encoding="utf-8", newline="\n")
    print(f"Rendered OFFER.md and RULES.md ({len(bundle.products)} products, {len(bundle.owner.rules)} rules, 0 missing Week 2 evidence files).")
    return 0


def cmd_check_registries(cfg: OperatorConfig) -> int:
    bundle = load_registries(cfg.registries_dir, cfg.skills_dir)
    missing = verify_week2_evidence_paths(bundle, cfg.week2_repo_path)
    print(f"Owner: {bundle.owner.id} v{bundle.owner.version} ({len(bundle.owner.rules)} rules)")
    print(f"Products ({len(bundle.products)}): {list(bundle.products.keys())}")
    print(f"Agents ({len(bundle.agents)}): {list(bundle.agents.keys())}")
    print(f"Skills ({len(bundle.skills)}): {list(bundle.skills.keys())}")
    print(f"Missing Week 2 evidence paths: {missing}")
    return 1 if missing else 0


async def cmd_relay(cfg: OperatorConfig, concurrency: int) -> None:
    svc = OperatorService(config=cfg)
    worker = OperatorRelayWorker(config=cfg, service=svc, concurrency=concurrency)
    try:
        await worker.run()
    finally:
        await svc.aclose()


def cmd_http(cfg: OperatorConfig) -> None:
    svc = OperatorService(config=cfg)
    app = create_app(svc, webhook_secret=cfg.simhours_webhook_secret)
    uvicorn.run(app, host=cfg.host, port=cfg.port)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Northstar Operator Agent CLI")
    parser.add_argument("command", choices=["relay", "http", "render-docs", "check-registries"])
    parser.add_argument("--inherit-keys", action="store_true", help="Load LLM keys from sibling Week 1/2 .env files without printing them.")
    parser.add_argument("--concurrency", type=int, default=2, help="Relay poller concurrency.")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    _setup_logging(args.verbose)
    cfg = OperatorConfig.from_env(inherit_week2_keys=args.inherit_keys)

    if args.command == "render-docs":
        return cmd_render_docs(cfg)
    if args.command == "check-registries":
        return cmd_check_registries(cfg)
    if args.command == "relay":
        try:
            asyncio.run(cmd_relay(cfg, args.concurrency))
        except KeyboardInterrupt:
            print("Relay stopped cleanly.")
        return 0
    if args.command == "http":
        cmd_http(cfg)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
