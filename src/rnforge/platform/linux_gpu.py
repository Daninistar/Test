"""amdgpu sysfs backend for the RX 6550M (Navi 24 / beige_goby).

Key details specific to this GPU/laptop combination:
  * The dGPU is usually runtime-suspended (BOCO / D3cold) when idle. Reading
    hwmon sensors *wakes it up* and costs several watts on battery, so we
    check ``power/runtime_status`` first and never poll a sleeping dGPU.
  * Overdrive needs ``amdgpu.ppfeaturemask=0xffffffff`` (bit 14, PP_OVERDRIVE_MASK).
    The sections exposed in ``pp_od_clk_voltage`` are parsed dynamically, so
    ``OD_VDDGFX_OFFSET`` (undervolt) is only offered when the kernel has it.
  * The x4 PCIe link is verified (``current_link_speed/width``): firmware bugs
    leaving the link at Gen1/Gen3 cost real FPS on a 4 GB card that streams
    textures over PCIe.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .base import GpuBackend, GpuCaps, GpuTelemetry
from ..hardware.specs import PLATFORM


@dataclass
class OdTable:
    sclk: dict[int, int] = field(default_factory=dict)          # index -> MHz
    mclk: dict[int, int] = field(default_factory=dict)
    vddgfx_offset_mv: int | None = None
    ranges: dict[str, tuple[int, int]] = field(default_factory=dict)


_SECTION = re.compile(r"^(OD_[A-Z_]+):\s*$")
_IDX = re.compile(r"^\s*(\d+):\s*(-?\d+)\s*mhz", re.I)
_MV = re.compile(r"^\s*(-?\d+)\s*mv", re.I)
_RANGE = re.compile(r"^\s*([A-Z_]+):\s*(-?\d+)\s*(?:mhz|mv)\s+(-?\d+)\s*(?:mhz|mv)", re.I)


def parse_od(text: str) -> OdTable:
    od = OdTable()
    section = None
    for line in text.splitlines():
        if m := _SECTION.match(line.strip()):
            section = m.group(1)
            continue
        if section == "OD_SCLK" and (m := _IDX.match(line)):
            od.sclk[int(m.group(1))] = int(m.group(2))
        elif section == "OD_MCLK" and (m := _IDX.match(line)):
            od.mclk[int(m.group(1))] = int(m.group(2))
        elif section == "OD_VDDGFX_OFFSET" and (m := _MV.match(line)):
            od.vddgfx_offset_mv = int(m.group(1))
        elif section == "OD_RANGE" and (m := _RANGE.match(line)):
            od.ranges[m.group(1).upper()] = (int(m.group(2)), int(m.group(3)))
    return od


_PROFILE = re.compile(r"^\s*(\d+)\s+([A-Z0-9_]+)\s*(\*)?\s*:?")


def parse_profiles(text: str) -> tuple[dict[str, int], str | None]:
    profiles, active = {}, None
    for line in text.splitlines():
        m = _PROFILE.match(line)
        if m and not line.strip().startswith(("PROFILE_INDEX", "NUM")):
            profiles[m.group(2)] = int(m.group(1))
            if m.group(3):
                active = m.group(2)
    return profiles, active


def find_dgpu_device() -> Path | None:
    spec = PLATFORM.gpu
    for card in sorted(Path("/sys/class/drm").glob("card[0-9]*")):
        if "-" in card.name:
            continue
        dev = card / "device"
        try:
            vendor = int((dev / "vendor").read_text(), 16)
            device = int((dev / "device").read_text(), 16)
        except (OSError, ValueError):
            continue
        if vendor == spec.pci_vendor and device in spec.pci_devices:
            return dev
    return None


class AmdgpuSysfs(GpuBackend):
    name = "amdgpu-sysfs"

    def __init__(self, device: Path | str | None = None, writable: bool = True):
        dev = Path(device) if device else find_dgpu_device()
        if dev is None:
            raise FileNotFoundError("RX 6550M (Navi 24) not found under /sys/class/drm")
        self.dev = dev
        self.writable = writable
        hw = sorted((dev / "hwmon").glob("hwmon*"))
        self.hwmon = hw[0] if hw else None
        self._temp_files = self._map_temps()

    # ------------------------------------------------------------- helpers
    def _r(self, rel: str, base: Path | None = None) -> str | None:
        try:
            return ((base or self.dev) / rel).read_text().strip()
        except OSError:
            return None

    def _ri(self, rel: str, base: Path | None = None) -> int | None:
        v = self._r(rel, base)
        try:
            return int(v) if v is not None else None
        except ValueError:
            return None

    def _w(self, rel: str, value: str) -> bool:
        if not self.writable:
            return False
        try:
            (self.dev / rel).write_text(value + "\n")
            return True
        except OSError:
            return False

    def _map_temps(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if not self.hwmon:
            return out
        for lab in self.hwmon.glob("temp*_label"):
            name = lab.read_text().strip().lower()
            out[name] = lab.name.replace("_label", "_input")
        return out

    def is_suspended(self) -> bool:
        return self._r("power/runtime_status") == "suspended"

    # ------------------------------------------------------------- reading
    def read(self) -> GpuTelemetry:
        t = GpuTelemetry()
        if self.is_suspended():
            t.active = False          # do NOT touch sensors -> keeps dGPU in D3cold
            return t
        t.util_pct = self._ri("gpu_busy_percent")
        used, total = self._ri("mem_info_vram_used"), self._ri("mem_info_vram_total")
        if used is not None:
            t.vram_used_mb = used / 2**20
        if total:
            t.vram_total_mb = total / 2**20
        if self.hwmon:
            pw = self._ri("power1_average", self.hwmon) or self._ri("power1_input", self.hwmon)
            t.power_w = pw / 1e6 if pw is not None else None
            for label, attr in (("edge", "edge_c"), ("junction", "junction_c"), ("mem", "mem_c")):
                f = self._temp_files.get(label)
                v = self._ri(f, self.hwmon) if f else None
                setattr(t, attr, v / 1000 if v is not None else None)
            s, m = self._ri("freq1_input", self.hwmon), self._ri("freq2_input", self.hwmon)
            t.sclk_mhz = s / 1e6 if s else None
            t.mclk_mhz = m / 1e6 if m else None
        if sp := self._r("current_link_speed"):
            gt = re.match(r"([\d.]+)", sp)
            t.pcie_gen = {"2.5": 1, "5.0": 2, "8.0": 3, "16.0": 4, "32.0": 5}.get(gt.group(1)) if gt else None
        t.pcie_width = self._ri("current_link_width")
        return t

    def od(self) -> OdTable | None:
        txt = self._r("pp_od_clk_voltage")
        return parse_od(txt) if txt else None

    def caps(self) -> GpuCaps:
        c = GpuCaps()
        if self.hwmon:
            lo, hi = self._ri("power1_cap_min", self.hwmon), self._ri("power1_cap_max", self.hwmon)
            if lo is not None and hi:
                c.power_limit_w = (lo / 1e6, hi / 1e6)
        od = self.od()
        if od:
            if "SCLK" in od.ranges:
                c.sclk_mhz = od.ranges["SCLK"]
            if "MCLK" in od.ranges:
                c.mclk_mhz = od.ranges["MCLK"]
            if "VDDGFX_OFFSET" in od.ranges:
                c.vddgfx_offset_mv = od.ranges["VDDGFX_OFFSET"]
        txt = self._r("pp_power_profile_mode")
        if txt:
            c.profiles = list(parse_profiles(txt)[0])
        return c

    # ------------------------------------------------------------- writing
    def _manual(self) -> None:
        if self._r("power_dpm_force_performance_level") != "manual":
            self._w("power_dpm_force_performance_level", "manual")

    def set_power_limit_w(self, watts: float) -> bool:
        if not self.hwmon or not self.writable:
            return False
        c = self.caps().power_limit_w
        w = PLATFORM.gpu_limits.power_w.clamp(watts)
        if c:
            w = max(c[0], min(c[1], w))
        try:
            (self.hwmon / "power1_cap").write_text(f"{int(w * 1e6)}\n")
            return True
        except OSError:
            return False

    def _commit(self, cmds: list[str]) -> bool:
        self._manual()
        ok = all(self._w("pp_od_clk_voltage", c) for c in cmds)
        return ok and self._w("pp_od_clk_voltage", "c")

    def set_sclk_range(self, lo: int | None, hi: int | None) -> bool:
        lim = PLATFORM.gpu_limits.sclk_mhz
        rng = self.caps().sclk_mhz or (int(lim.lo), int(lim.hi))
        cmds = []
        if lo is not None:
            cmds.append(f"s 0 {int(max(rng[0], lim.clamp(lo)))}")
        if hi is not None:
            cmds.append(f"s 1 {int(min(rng[1], lim.clamp(hi)))}")
        return bool(cmds) and self._commit(cmds)

    def set_mclk_max(self, mhz: int) -> bool:
        rng = self.caps().mclk_mhz
        if not rng:
            return False
        return self._commit([f"m 1 {int(max(rng[0], min(rng[1], mhz)))}"])

    def set_vddgfx_offset(self, mv: int) -> bool:
        rng = self.caps().vddgfx_offset_mv
        if not rng:
            return False
        lim = PLATFORM.gpu_limits.vddgfx_offset_mv
        v = int(max(rng[0], lim.clamp(mv)))
        v = min(v, 0)                                  # never overvolt
        return self._commit([f"vo {v}"])

    def set_profile(self, profile: str) -> bool:
        txt = self._r("pp_power_profile_mode")
        if not txt:
            return False
        profiles, _ = parse_profiles(txt)
        idx = profiles.get(profile.upper())
        if idx is None:
            return False
        self._manual()
        return self._w("pp_power_profile_mode", str(idx))

    def reset(self) -> bool:
        ok = self._w("pp_od_clk_voltage", "r") and self._w("pp_od_clk_voltage", "c")
        if self.hwmon and self.writable:
            d = self._ri("power1_cap_default", self.hwmon)
            if d:
                try:
                    (self.hwmon / "power1_cap").write_text(f"{d}\n")
                except OSError:
                    ok = False
        self._w("power_dpm_force_performance_level", "auto")
        return ok
