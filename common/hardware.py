from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

GIB = 1024**3


def output(*args: str) -> str:
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=25).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def choose_tier(apple_silicon: bool, ram_gib: float, vram_gib: float) -> str:
    if vram_gib >= 16 or (apple_silicon and ram_gib >= 32):
        return "A"
    if 6 <= vram_gib <= 12 or (apple_silicon and ram_gib >= 16):
        return "B"
    return "C"


def detect(path: Path = Path(".")) -> dict:
    mac = platform.system() == "Darwin"
    arm_mac = mac and platform.machine() == "arm64"
    physical, logical = None, os.cpu_count()
    ram, gpu, vram = 0.0, "", 0.0
    if mac:
        ram_bytes = output("/usr/sbin/sysctl", "-n", "hw.memsize")
        physical_count = output("/usr/sbin/sysctl", "-n", "hw.physicalcpu")
        ram = int(ram_bytes) / GIB if ram_bytes.isdecimal() else 0.0
        physical = int(physical_count) if physical_count.isdecimal() else None
        display = json.loads(output("/usr/sbin/system_profiler", "SPDisplaysDataType", "-json") or "{}")
        gpu = ", ".join(x.get("sppci_model", "") for x in display.get("SPDisplaysDataType", []))
        if not ram:
            hardware = json.loads(output("/usr/sbin/system_profiler", "SPHardwareDataType", "-json") or "{}")
            info = next(iter(hardware.get("SPHardwareDataType", [])), {})
            ram = float(info.get("physical_memory", "0 GB").split()[0])
    else:
        if hasattr(os, "sysconf") and "SC_PHYS_PAGES" in os.sysconf_names:
            ram = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / GIB
        nvidia = output("nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits")
        devices = [line.rsplit(",", 1) for line in nvidia.splitlines() if "," in line]
        vram = max((float(memory.strip()) / 1024 for _, memory in devices), default=0)
        gpu = ", ".join(name for name, _ in devices)
    return {
        "tier": choose_tier(arm_mac, ram, vram),
        "arch": platform.machine(),
        "physical_cpu": physical,
        "logical_cpu": logical,
        "ram_gib": round(ram, 2),
        "gpu": gpu,
        "dedicated_vram_gib": round(vram, 2),
        "apple_unified": arm_mac,
        "disk_available_gib": round(shutil.disk_usage(path).free / GIB, 2),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", type=Path, default=Path("."))
    print(json.dumps(detect(parser.parse_args().path), indent=2))
