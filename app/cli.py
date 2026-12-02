from __future__ import annotations

import argparse
import asyncio
import json
import shutil
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import httpx
import uvicorn

from app.dry_run import run_dry_run
from common.config import Settings
from common.hardware import detect


def main() -> None:
    parser = argparse.ArgumentParser(prog="trump-alpha-engine")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Run sources, pipeline and dashboard")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8792)
    serve.add_argument("--data-dir", type=Path)
    serve.add_argument("--log-file", type=Path)
    serve.add_argument("--portfolio-only", action="store_true", help="Run trading and portfolio web only")
    serve.add_argument("--research-only", action="store_true", help="Run the research pipeline only")
    serve.add_argument("--standalone", action="store_true", help="Use SQLite broker and embedded Qdrant")
    sub.add_parser("dry-run", help="Replay a public executive order with synthetic prices")
    sub.add_parser("portfolio-replay", help="Run the offline policy-to-execution fixture with restart")
    control = sub.add_parser("portfolio", help="Portfolio controls and status")
    control.add_argument("action", choices=("status", "pause", "resume", "cancel", "flatten"))
    control.add_argument("--port", type=int, default=8792)
    forward = sub.add_parser("walk-forward", help="Evaluate chronological realized-trade JSONL")
    forward.add_argument("records", type=Path)
    forward.add_argument("--train-days", type=int, default=30)
    forward.add_argument("--test-days", type=int, default=7)
    study = sub.add_parser("research", help="Run independent quantitative research")
    study.add_argument("action", choices=("replay", "seal", "validate", "event-study", "export-quotes"))
    study.add_argument("input", type=Path)
    study.add_argument("--output", type=Path)
    study.add_argument("--test-report", type=Path, help="Write the locked test result once")
    study.add_argument("--validation-at")
    study.add_argument("--test-at")
    study.add_argument("--start")
    study.add_argument("--end")
    study.add_argument("--as-of")
    study.add_argument("--slippage-bps", type=Decimal)
    study.add_argument("--latency-ms", type=int)
    study.add_argument("--allow-chase", action="store_true", default=None, help="Replay with the chase filter turned off")
    sub.add_parser("doctor", help="Report the host hardware and configured local components")
    from app.adaptive_cli import register_adaptive_commands
    from app.registry_cli import register_registry_commands

    register_adaptive_commands(sub)
    register_registry_commands(sub)
    args = parser.parse_args()
    if handler := getattr(args, 'adaptive_handler', None):
        handler(args)
        return
    settings = Settings()
    if args.command == "research":
        from app.research_cli import research_command

        result = research_command(args)
        output = json.dumps(result, indent=2, ensure_ascii=False, default=str)
        if args.output and args.action in {"replay", "event-study"}:
            with args.output.open("x", encoding="utf-8") as writer:
                writer.write(output + "\n")
        else:
            print(output)
        return
    if args.command == "portfolio":
        url = f"http://127.0.0.1:{args.port}/api/portfolio"
        token = settings.portfolio_control_token.get_secret_value()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if args.action == "status":
            reply = httpx.get(url, headers=headers, timeout=10, trust_env=False)
        else:
            reply = httpx.post(
                f"{url}/control/{args.action}", headers=headers,
                timeout=10, trust_env=False,
            )
        reply.raise_for_status()
        report = reply.json()
        if args.action == "status":
            report = {key: report[key] for key in ("version", "controls", "feed", "fx", "health", "accounts")}
            report["accounts"] = [
                {key: account[key] for key in ("account_id", "nav_cny", "nav_usd", "return_cny", "fills")}
                for account in report["accounts"]
            ]
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return
    if args.command == "portfolio-replay":
        from portfolio.replay import replay_portfolio

        result = asyncio.run(replay_portfolio())
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return
    if args.command == "walk-forward":
        from portfolio.performance import walk_forward

        with args.records.open(encoding="utf-8") as handle:
            records = [json.loads(line) for line in handle if line.strip()]
        print(json.dumps(walk_forward(records, args.train_days, args.test_days), indent=2, default=str))
        return
    if args.command == "dry-run":
        print(json.dumps(asyncio.run(run_dry_run()), ensure_ascii=False, indent=2))
        return
    if args.command == "doctor":
        report = detect()
        report.update({
            "llama_cpp": bool(shutil.which(settings.llama_bin)), "gguf": settings.llama_model.is_file(),
            "finbert": (settings.finbert_path / "model.onnx").is_file(),
            "bge": (settings.bge_path / "model.onnx").is_file(), "cloud_configured": settings.cloud_enabled,
            "docker": bool(shutil.which("docker")),
        })
        print(json.dumps(report, indent=2))
        return
    if args.portfolio_only and args.research_only:
        parser.error("Choose only one of --portfolio-only and --research-only")
    if args.research_only:
        settings.portfolio_enabled = False
    if args.data_dir:
        settings.data_dir = args.data_dir
    if args.standalone:
        settings.bus_backend = "sqlite"
        settings.qdrant_location = "embedded"
    from app.web import create_app

    options = {}
    if args.log_file:
        args.log_file.parent.mkdir(parents=True, exist_ok=True)
        config = deepcopy(uvicorn.config.LOGGING_CONFIG)
        for name in ("default", "access"):
            config["handlers"][name].update(
                {"class": "logging.handlers.RotatingFileHandler", "filename": str(args.log_file),
                 "maxBytes": 5_000_000, "backupCount": 3, "encoding": "utf-8"}
            )
            config["handlers"][name].pop("stream", None)
        config["root"] = {"handlers": ["default"], "level": "WARNING"}
        options["log_config"] = config
        options["access_log"] = False
    uvicorn.run(
        create_app(settings, portfolio_only=args.portfolio_only), host=args.host, port=args.port, workers=1,
        timeout_graceful_shutdown=8, **options,
    )


if __name__ == "__main__":
    main()
