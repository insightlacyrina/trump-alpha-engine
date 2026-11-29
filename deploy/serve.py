"""Prepare the existing Colima profile, then replace the launcher with the service."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def main() -> None:
    profile = os.environ.get("ALPHA_COLIMA_PROFILE", "trump-alpha")
    socket = Path.home() / ".colima" / profile / "docker.sock"
    environment = {**os.environ, "DOCKER_HOST": f"unix://{socket}"}
    status = subprocess.run(["colima", "status", "--profile", profile], capture_output=True, check=False, timeout=20)
    if status.returncode:
        subprocess.run(["colima", "start", "--profile", profile], check=True, timeout=240)
    compose = ["docker", "compose"]
    if subprocess.run([*compose, "version"], env=environment, capture_output=True, check=False).returncode:
        standalone = shutil.which("docker-compose")
        if standalone is None:
            raise RuntimeError("Docker Compose is unavailable")
        compose = [standalone]
    subprocess.run([*compose, "up", "-d", "--wait", "redpanda", "redis", "qdrant"],
                   env=environment, check=True, timeout=180)
    subprocess.run([*compose, "run", "--rm", "topics"], env=environment, check=True, timeout=90)
    os.execv(sys.executable, [sys.executable, "-m", "app.cli", "serve", *sys.argv[1:]])


if __name__ == "__main__":
    main()
