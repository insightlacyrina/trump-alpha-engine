from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

LABEL = "local.trump-alpha.engine"


def main() -> None:
    args_parser = argparse.ArgumentParser()
    args_parser.add_argument("--port", type=int, default=8792)
    args_parser.add_argument("--root", type=Path)
    args_parser.add_argument("--data-dir", type=Path)
    modes = args_parser.add_mutually_exclusive_group()
    modes.add_argument("--standalone", action="store_true")
    modes.add_argument("--managed-colima", action="store_true")
    args_parser.add_argument("--print", action="store_true", dest="print_only")
    args = args_parser.parse_args()
    root = args.root.resolve() if args.root else Path(__file__).resolve().parents[1]
    data_dir = args.data_dir.resolve() if args.data_dir else root / ".data"
    logs = data_dir / "logs"
    interpreter = root / ".venv" / "bin" / "python"
    if not interpreter.is_file():
        raise FileNotFoundError(interpreter)
    launcher = [str(root / "deploy" / "serve.py")] if args.managed_colima else ["-m", "app.cli", "serve"]
    command = [str(interpreter), *launcher, "--port", str(args.port), "--data-dir", str(data_dir),
               "--log-file", str(logs / "engine.log")]
    if args.standalone:
        command.append("--standalone")
    configuration = {
        "Label": LABEL, "ProgramArguments": command, "WorkingDirectory": str(root),
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "ProcessType": "Background", "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 15,
        "ExitTimeOut": 25,
        "StandardErrorPath": str(logs / "launchd-errors.log"), "StandardOutPath": "/dev/null",
    }
    data = plistlib.dumps(configuration)
    if args.print_only:
        sys.stdout.buffer.write(data)
        return
    logs.mkdir(parents=True, exist_ok=True)
    directory = Path.home() / "Library" / "LaunchAgents"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{LABEL}.plist"
    folder = f"gui/{os.getuid()}"
    target = f"{folder}/{LABEL}"
    exists = subprocess.run(["launchctl", "print", target], capture_output=True, check=False).returncode == 0
    if exists:
        subprocess.run(["launchctl", "bootout", target], check=True)
    errors = logs / "launchd-errors.log"
    if errors.exists() and errors.stat().st_size > 5_000_000:
        errors.replace(logs / "launchd-errors.log.1")
    path.write_bytes(data)
    subprocess.run(["plutil", "-lint", str(path)], check=True)
    for attempt in range(30):
        result = subprocess.run(["launchctl", "bootstrap", folder, str(path)], capture_output=True, check=False)
        if result.returncode == 0:
            break
        if attempt == 29 or result.returncode != 5:
            raise RuntimeError(result.stderr.decode(errors="replace").strip())
        time.sleep(1)
    print(path)


if __name__ == "__main__":
    main()
