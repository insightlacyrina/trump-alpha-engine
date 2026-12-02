from __future__ import annotations

import argparse
import os
import plistlib
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

LABEL = "local.trump-alpha.engine"
_LABEL = re.compile(r"[A-Za-z0-9_.-]+\Z")


@dataclass(frozen=True, slots=True)
class JobState:
    plist: bytes | None
    loaded: bool


def configuration(
    root: Path,
    data_dir: Path,
    port: int,
    *,
    standalone: bool = False,
    managed_colima: bool = False,
    label: str = LABEL,
) -> bytes:
    if not 1 <= port <= 65535 or not _LABEL.fullmatch(label):
        raise ValueError("A valid port and launchd label are required")
    interpreter = root / ".venv" / "bin" / "python"
    if not interpreter.is_file():
        raise FileNotFoundError(interpreter)
    launcher = [str(root / "deploy" / "serve.py")] if managed_colima else ["-m", "app.cli", "serve"]
    logs = data_dir / "logs"
    command = [
        str(interpreter),
        *launcher,
        "--port",
        str(port),
        "--data-dir",
        str(data_dir),
        "--log-file",
        str(logs / "engine.log"),
    ]
    if standalone:
        command.append("--standalone")
    return plistlib.dumps(
        {
            "Label": label,
            "ProgramArguments": command,
            "WorkingDirectory": str(root),
            "EnvironmentVariables": {
                "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            },
            "ProcessType": "Background",
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 15,
            "ExitTimeOut": 25,
            "StandardErrorPath": str(logs / "launchd-errors.log"),
            "StandardOutPath": "/dev/null",
        }
    )


class LaunchAgent:
    def __init__(self, label: str = LABEL, *, directory: Path | None = None) -> None:
        if not _LABEL.fullmatch(label):
            raise ValueError("Invalid launchd label")
        self.path = (directory or Path.home() / "Library" / "LaunchAgents") / f"{label}.plist"
        self.domain = f"gui/{os.getuid()}"
        self.target = f"{self.domain}/{label}"

    def _result(self, command: str, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["launchctl", command, *arguments], capture_output=True, check=False, timeout=40
        )

    def loaded(self) -> bool:
        return self._result("print", self.target).returncode == 0

    def snapshot(self) -> JobState:
        data = self.path.read_bytes() if self.path.is_file() else None
        loaded = self.loaded()
        if loaded and data is None:
            raise RuntimeError("Cannot safely replace a loaded job without its original plist")
        return JobState(data, loaded)

    def validate(self, data: bytes) -> None:
        parsed = plistlib.loads(data)
        if parsed["Label"] != self.path.stem:
            raise ValueError("Plist label differs from the selected launchd job")
        with TemporaryDirectory(prefix="alpha-plist-") as temporary:
            path = Path(temporary) / self.path.name
            path.write_bytes(data)
            subprocess.run(["plutil", "-lint", str(path)], check=True, capture_output=True, timeout=10)

    def stop(self) -> None:
        if self.loaded():
            result = self._result("bootout", self.target)
            if result.returncode:
                raise RuntimeError(result.stderr.decode(errors="replace").strip() or "launchd bootout failed")

    def put(self, data: bytes) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        logs = Path(plistlib.loads(data)["StandardErrorPath"]).parent
        logs.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.path.parent, prefix=".alpha-plist-") as temporary:
            pending = Path(temporary) / self.path.name
            pending.write_bytes(data)
            pending.chmod(0o600)
            with pending.open("rb") as handle:
                os.fsync(handle.fileno())
            pending.replace(self.path)

    def start(self) -> None:
        for attempt in range(30):
            result = self._result("bootstrap", self.domain, str(self.path))
            if result.returncode == 0:
                return
            if attempt == 29 or result.returncode != 5:
                raise RuntimeError(
                    result.stderr.decode(errors="replace").strip() or "launchd bootstrap failed"
                )
            time.sleep(1)

    def restore(self, old: JobState) -> None:
        self.stop()
        if old.plist is None:
            self.path.unlink(missing_ok=True)
            return
        self.put(old.plist)
        if old.loaded:
            self.start()


def main() -> None:
    args_parser = argparse.ArgumentParser()
    args_parser.add_argument("--port", type=int, default=8792)
    args_parser.add_argument("--root", type=Path)
    args_parser.add_argument("--data-dir", type=Path)
    args_parser.add_argument("--label", default=LABEL)
    modes = args_parser.add_mutually_exclusive_group()
    modes.add_argument("--standalone", action="store_true")
    modes.add_argument("--managed-colima", action="store_true")
    args_parser.add_argument("--print", action="store_true", dest="print_only")
    args = args_parser.parse_args()
    root = args.root.resolve() if args.root else Path(__file__).resolve().parents[1]
    data_dir = args.data_dir.resolve() if args.data_dir else root / ".data"
    data = configuration(
        root,
        data_dir,
        args.port,
        standalone=args.standalone,
        managed_colima=args.managed_colima,
        label=args.label,
    )
    if args.print_only:
        sys.stdout.buffer.write(data)
        return
    agent = LaunchAgent(args.label)
    agent.validate(data)
    old = agent.snapshot()
    if old.plist is not None:
        agent.validate(old.plist)
    try:
        agent.stop()
        agent.put(data)
        agent.start()
    except (Exception, KeyboardInterrupt):
        agent.restore(old)
        raise
    print(agent.path)


if __name__ == "__main__":
    main()
