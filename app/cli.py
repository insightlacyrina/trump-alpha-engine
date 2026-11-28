from __future__ import annotations

import argparse
import asyncio
import json
import shutil
from pathlib import Path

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
    serve.add_argument("--standalone", action="store_true", help="Use SQLite broker and embedded Qdrant")
    sub.add_parser("dry-run", help="Replay a public executive order with synthetic prices")
    sub.add_parser("doctor", help="Report the host hardware and configured local components")
    args = parser.parse_args()
    settings = Settings()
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
    if args.data_dir:
        settings.data_dir = args.data_dir
    if args.standalone:
        settings.bus_backend = "sqlite"
        settings.qdrant_location = "embedded"
    from app.web import create_app

    uvicorn.run(create_app(settings), host=args.host, port=args.port, workers=1)


if __name__ == "__main__":
    main()
