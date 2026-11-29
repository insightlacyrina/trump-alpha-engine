"""Stage a native launchd release outside the protected Documents directory."""
from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

PACKAGES = ("app", "common", "deploy", "docs", "funnel", "ingestion", "llm_router", "parsers",
            "portfolio", "quant", "research", "storage")
FILES = (".env.example", "docker-compose.yml", "README.md", "Makefile", "pyproject.toml", "uv.lock", "MANIFEST.in")


def stage() -> None:
    cli = argparse.ArgumentParser()
    cli.add_argument("--port", type=int, default=8792)
    cli.add_argument("--standalone", action="store_true")
    cli.add_argument("--uv", default="uv")
    args = cli.parse_args()
    source = Path(__file__).resolve().parents[1]
    prefix = Path.home() / "Library" / "Application Support" / "Trump Alpha Engine"
    prefix.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = prefix / "data"
    if not data.exists():
        previous = source / ".data"
        with TemporaryDirectory(dir=prefix, prefix=".migration-") as work:
            staged_data = Path(work) / "data"
            if previous.exists():
                with (previous / ".runtime.lock").open("a") as writer:
                    try:
                        fcntl.flock(writer.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        raise RuntimeError("Stop the workspace service before the first data migration") from None
                    shutil.copytree(previous, staged_data, ignore=shutil.ignore_patterns(
                        "*.pid", "*.log", "*.lock", "*-shm", "standalone-check",
                    ))
            else:
                staged_data.mkdir(mode=0o700)
            staged_data.rename(data)
    assets = prefix / "models"
    if (source / "models").is_dir() and not assets.exists():
        shutil.copytree(source / "models", assets)
    config = prefix / ".env"
    if (source / ".env").is_file() and not config.exists():
        with open(config, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
            handle.write((source / ".env").read_bytes())
    release = prefix / "releases" / datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    release.mkdir(parents=True, exist_ok=False)
    for package in PACKAGES:
        shutil.copytree(source / package, release / package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for filename in FILES:
        shutil.copy2(source / filename, release / filename)
    if assets.exists():
        (release / "models").symlink_to(assets, target_is_directory=True)
    (release / ".env").symlink_to(config)
    uv = shutil.which(args.uv)
    if not uv:
        raise FileNotFoundError("Install uv or pass its executable with --uv")
    subprocess.run([str(Path(uv).resolve()), "sync", "--locked", "--python", "3.13", "--no-editable",
                    "--link-mode", "hardlink", "--extra", "local", "--extra", "media"], cwd=release, check=True)
    subprocess.run([sys.executable, str(source / "deploy" / "macos.py"),
                    "--root", str(release), "--data-dir", str(data), "--port", str(args.port),
                    "--standalone" if args.standalone else "--managed-colima"], check=True)
    print(release)


if __name__ == "__main__":
    stage()
