"""Stage a native launchd release, verifying it before replacing the current job."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import plistlib
import shutil
import socket
import subprocess
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

if __package__:
    from .macos import LABEL, JobState, LaunchAgent, configuration
else:
    from macos import LABEL, JobState, LaunchAgent, configuration

PACKAGES = (
    "app",
    "common",
    "deploy",
    "docs",
    "funnel",
    "ingestion",
    "llm_router",
    "parsers",
    "portfolio",
    "quant",
    "research",
    "storage",
)
FILES = (
    ".env.example",
    "docker-compose.yml",
    "README.md",
    "Makefile",
    "pyproject.toml",
    "uv.lock",
    "MANIFEST.in",
)
WRITER_LOCKS = (".runtime.lock", ".portfolio.lock")


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")


@contextmanager
def _exclusive_files(paths: list[Path], timeout: float):
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        for path in paths:
            handle = stack.enter_context(path.open("a"))
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"Active writer holds {path}") from None
                    time.sleep(0.15)
        yield


def _writer_paths(*roots: Path) -> list[Path]:
    return [root / name for root in sorted(set(roots)) if root.is_dir() for name in WRITER_LOCKS]


def _active_data(old: JobState, default: Path, legacy: Path) -> Path:
    if old.plist and (old.loaded or default.exists()):
        args = plistlib.loads(old.plist)["ProgramArguments"]
        if "--data-dir" in args:
            value = Path(args[args.index("--data-dir") + 1])
            if not value.is_absolute():
                raise RuntimeError("The previous launchd job must have an absolute data directory")
            if old.loaded and not value.is_dir():
                raise FileNotFoundError(f"The loaded launchd job's data directory is missing: {value}")
            if value.is_dir():
                return value.resolve()
        elif old.loaded:
            raise RuntimeError("Cannot identify the loaded job's data directory")
    return default if default.is_dir() else legacy


def _copy_data(source: Path, destination: Path) -> None:
    if not source.exists():
        destination.mkdir(mode=0o700)
        return
    ignored = shutil.ignore_patterns("*.pid", "*-shm", *WRITER_LOCKS, "logs", "standalone-check")

    def ignore(directory: str, names: list[str]) -> set[str]:
        skip = ignored(directory, names)
        for name in set(names) - skip:
            if (Path(directory) / name).is_symlink():
                raise RuntimeError(f"Cannot independently migrate linked data: {name}")
        return skip

    shutil.copytree(source, destination, ignore=ignore)
    destination.chmod(0o700)


def _preflight(release: Path, clone: Path | None = None) -> str:
    command = [
        str(release / ".venv" / "bin" / "python"),
        str(release / "deploy" / "preflight.py"),
        str(release),
    ]
    if clone is not None:
        command.extend(["--migration-copy", str(clone)])
    result = subprocess.run(command, cwd=release, capture_output=True, text=True, check=False, timeout=120)
    if result.returncode:
        raise RuntimeError(f"Release preflight failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _port_closed(port: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass
        except ConnectionRefusedError:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Port {port} remains in use after stopping the previous job")
        time.sleep(0.25)


def _ready(port: int, expected: str, timeout: float) -> None:
    opener = build_opener(ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + timeout
    while True:
        try:
            with opener.open(base + "/api/health", timeout=2) as response:
                health = json.load(response)
            if health.get("status") == "ready":
                with opener.open(base + "/openapi.json", timeout=2) as response:
                    metadata = json.load(response)
                if metadata.get("info", {}).get("version") == expected:
                    return
        except (URLError, OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Release {expected} did not become ready on port {port} in {timeout:g}s")
        time.sleep(0.5)


def _archive_job(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=path.parent, prefix=".job-") as temporary:
        pending = Path(temporary) / path.name
        pending.write_bytes(data)
        pending.chmod(0o600)
        with pending.open("rb") as handle:
            os.fsync(handle.fileno())
        pending.rename(path)


def activate(
    agent: LaunchAgent,
    plist: bytes,
    default: Path,
    legacy: Path,
    release: Path,
    version: str,
    port: int,
    startup_timeout: float,
    *,
    lock_timeout: float = 25,
) -> None:
    """Replace a stopped job after completing migration on a private data copy."""
    old = agent.snapshot()
    if old.plist:
        agent.validate(old.plist)
    source = _active_data(old, default, legacy)
    old_data = default.parent / "rollback" / release.name
    old_plist = old_data.with_name(release.name + ".plist")
    failed_data = default.parent / "failed" / release.name
    if old_data.exists() or old_plist.exists() or failed_data.exists():
        raise FileExistsError("A previous deployment attempt already used this release identifier")
    if source.resolve() != default and (default.is_relative_to(source) or source.is_relative_to(default)):
        raise RuntimeError("The active and target data directories must not be nested")
    activated = False
    original_moved = False
    installed = False
    if old.plist:
        _archive_job(old_plist, old.plist)
    with TemporaryDirectory(dir=default.parent, prefix=".migration-") as temporary:
        clone = Path(temporary) / "data"
        try:
            agent.stop()
            _port_closed(port, lock_timeout)
            with _exclusive_files(_writer_paths(source, default), lock_timeout):
                _copy_data(source, clone)
                _preflight(release, clone)
                with _exclusive_files(_writer_paths(clone), lock_timeout):
                    if default.exists():
                        old_data.parent.mkdir(mode=0o700, exist_ok=True)
                        default.rename(old_data)
                        original_moved = True
                    clone.rename(default)
                    activated = True
            installed = True
            agent.put(plist)
            agent.start()
            _ready(port, version, startup_timeout)
        except (Exception, KeyboardInterrupt) as original:
            try:
                if installed:
                    agent.stop()
                if activated:
                    with _exclusive_files(_writer_paths(default), lock_timeout):
                        failed_data.parent.mkdir(mode=0o700, exist_ok=True)
                        default.rename(failed_data)
                if original_moved:
                    old_data.rename(default)
                agent.restore(old)
            except (Exception, KeyboardInterrupt) as rollback_error:
                raise RuntimeError(
                    f"Deployment and rollback failed for {release.name}; previous data path: {old_data}; "
                    f"failed data path: {failed_data}; deployment error: {original}"
                ) from rollback_error
            raise


def _build(source: Path, prefix: Path, uv: str) -> Path:
    release = prefix / "releases" / _stamp()
    release.mkdir(parents=True, exist_ok=False, mode=0o700)
    for package in PACKAGES:
        shutil.copytree(
            source / package, release / package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
        )
    for file in FILES:
        shutil.copy2(source / file, release / file)
    subprocess.run(
        [
            uv,
            "sync",
            "--locked",
            "--python",
            "3.13",
            "--no-editable",
            "--link-mode",
            "hardlink",
            "--extra",
            "local",
            "--extra",
            "media",
        ],
        cwd=release,
        check=True,
    )
    return release


def _link_local_assets(source: Path, prefix: Path, release: Path) -> None:
    assets = prefix / "models"
    if (source / "models").is_dir() and not assets.exists():
        with TemporaryDirectory(dir=prefix, prefix=".models-") as temporary:
            pending = Path(temporary) / "models"
            shutil.copytree(source / "models", pending)
            pending.rename(assets)
    if assets.is_dir():
        (release / "models").symlink_to(assets, target_is_directory=True)
    config = prefix / ".env"
    if (source / ".env").is_file() and not config.exists():
        with TemporaryDirectory(dir=prefix, prefix=".config-") as temporary:
            pending = Path(temporary) / ".env"
            descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write((source / ".env").read_bytes())
            pending.rename(config)
    (release / ".env").symlink_to(config)


def stage() -> None:
    cli = argparse.ArgumentParser()
    cli.add_argument("--port", type=int, default=8792)
    cli.add_argument("--standalone", action="store_true")
    cli.add_argument("--uv", default="uv")
    cli.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    cli.add_argument(
        "--prefix", type=Path, default=Path.home() / "Library" / "Application Support" / "Trump Alpha Engine"
    )
    cli.add_argument("--label", default=LABEL)
    cli.add_argument("--timeout", type=float, default=240)
    cli.add_argument("--preflight-only", action="store_true")
    args = cli.parse_args()
    uv = shutil.which(args.uv)
    if uv is None:
        raise FileNotFoundError("Install uv or pass its executable with --uv")
    if not 1 <= args.port <= 65535 or not 0 < args.timeout <= 900:
        cli.error("Choose a valid port and a readiness timeout of at most 900 seconds")
    source, prefix = args.source.resolve(strict=True), args.prefix.resolve()
    prefix.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = prefix / "data"
    if data.is_symlink():
        raise RuntimeError("The managed data directory must not be a symlink")
    agent = LaunchAgent(args.label)
    with _exclusive_files([prefix / ".deploy.lock"], 0):
        release = _build(source, prefix, str(Path(uv).resolve()))
        version = _preflight(release)
        plist = configuration(
            release,
            data,
            args.port,
            standalone=args.standalone,
            managed_colima=not args.standalone,
            label=args.label,
        )
        agent.validate(plist)
        if not args.preflight_only:
            _link_local_assets(source, prefix, release)
            activate(agent, plist, data, source / ".data", release, version, args.port, args.timeout)
    print(release)


if __name__ == "__main__":
    stage()
