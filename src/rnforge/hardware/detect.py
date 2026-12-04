"""Detect whether we are actually running on a 7535HS + RX 6550M machine.

The optimizer refuses to write SMU/GPU settings on unknown hardware unless
``--force`` is given: the safety clamps in specs.py are only meaningful for
these two chips.
"""
from __future__ import annotations

import os
import platform
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .specs import PLATFORM


@dataclass
class PciGpu:
    vendor: int
    device: int
    name: str = ""
    sysfs: str | None = None          # Linux: /sys/bus/pci/devices/0000:03:00.0
    drm_card: str | None = None       # Linux: /sys/class/drm/card1/device
    discrete: bool = True


@dataclass
class DetectedHardware:
    os: str
    cpu_name: str = "unknown"
    cpu_family: int | None = None
    cpu_model: int | None = None
    logical_cpus: int = os.cpu_count() or 0
    gpus: list[PciGpu] = field(default_factory=list)

    @property
    def cpu_match(self) -> bool:
        if "7535HS" in self.cpu_name.upper():
            return True
        return (self.cpu_family == PLATFORM.cpu.cpuid_family
                and self.cpu_model in PLATFORM.cpu.cpuid_models
                and self.logical_cpus == PLATFORM.cpu.threads)

    @property
    def dgpu(self) -> PciGpu | None:
        for g in self.gpus:
            if g.vendor == PLATFORM.gpu.pci_vendor and g.device in PLATFORM.gpu.pci_devices:
                return g
        return None

    @property
    def igpu(self) -> PciGpu | None:
        for g in self.gpus:
            if g.vendor == 0x1002 and not g.discrete:
                return g
        return None

    @property
    def gpu_match(self) -> bool:
        return self.dgpu is not None

    def summary(self) -> dict:
        return {
            "os": self.os,
            "cpu": self.cpu_name,
            "cpu_family": hex(self.cpu_family) if self.cpu_family is not None else None,
            "cpu_model": hex(self.cpu_model) if self.cpu_model is not None else None,
            "logical_cpus": self.logical_cpus,
            "cpu_match_7535hs": self.cpu_match,
            "gpus": [
                {"vendor": hex(g.vendor), "device": hex(g.device), "name": g.name,
                 "discrete": g.discrete, "drm": g.drm_card}
                for g in self.gpus
            ],
            "gpu_match_6550m": self.gpu_match,
        }


# Rembrandt iGPU (660M/680M) PCI ids
_REMBRANDT_IGPU_IDS = {0x1681}


def _detect_linux() -> DetectedHardware:
    hw = DetectedHardware(os="linux")
    try:
        txt = Path("/proc/cpuinfo").read_text()
        if m := re.search(r"^model name\s*:\s*(.+)$", txt, re.M):
            hw.cpu_name = m.group(1).strip()
        if m := re.search(r"^cpu family\s*:\s*(\d+)$", txt, re.M):
            hw.cpu_family = int(m.group(1))
        if m := re.search(r"^model\s*:\s*(\d+)$", txt, re.M):
            hw.cpu_model = int(m.group(1))
    except OSError:
        pass

    pci_root = Path("/sys/bus/pci/devices")
    drm_map: dict[str, str] = {}
    for card in sorted(Path("/sys/class/drm").glob("card[0-9]*")):
        if "-" in card.name:
            continue
        try:
            drm_map[os.path.realpath(card / "device")] = str(card / "device")
        except OSError:
            pass
    if pci_root.is_dir():
        for dev in pci_root.iterdir():
            try:
                cls = int((dev / "class").read_text(), 16)
                if (cls >> 16) != 0x03:          # display controller
                    continue
                vendor = int((dev / "vendor").read_text(), 16)
                device = int((dev / "device").read_text(), 16)
            except (OSError, ValueError):
                continue
            discrete = device not in _REMBRANDT_IGPU_IDS
            hw.gpus.append(PciGpu(vendor, device, sysfs=str(dev),
                                  drm_card=drm_map.get(os.path.realpath(dev)),
                                  discrete=discrete))
    return hw


def _powershell_json(cmd: str):
    import json
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             cmd + " | ConvertTo-Json -Compress"],
            capture_output=True, text=True, timeout=20, check=False).stdout
        data = json.loads(out) if out.strip() else []
        return data if isinstance(data, list) else [data]
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def _detect_windows() -> DetectedHardware:
    hw = DetectedHardware(os="windows")
    for p in _powershell_json("Get-CimInstance Win32_Processor | Select-Object Name,Description"):
        hw.cpu_name = (p.get("Name") or "").strip()
        if m := re.search(r"Family (\d+) Model (\d+)", p.get("Description") or ""):
            hw.cpu_family, hw.cpu_model = int(m.group(1)), int(m.group(2))
    for v in _powershell_json("Get-CimInstance Win32_VideoController | Select-Object Name,PNPDeviceID"):
        pnp = v.get("PNPDeviceID") or ""
        m = re.search(r"VEN_([0-9A-F]{4})&DEV_([0-9A-F]{4})", pnp, re.I)
        if not m:
            continue
        dev = int(m.group(2), 16)
        hw.gpus.append(PciGpu(int(m.group(1), 16), dev, name=v.get("Name") or "",
                              discrete=dev not in _REMBRANDT_IGPU_IDS))
    return hw


def detect() -> DetectedHardware:
    system = platform.system().lower()
    if system == "windows":
        return _detect_windows()
    if system == "linux":
        return _detect_linux()
    return DetectedHardware(os=system)
