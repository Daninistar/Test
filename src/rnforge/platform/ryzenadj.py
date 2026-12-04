"""Direct ctypes binding to libryzenadj (FlyGoat/RyzenAdj).

We bind the shared library instead of shelling out to ``ryzenadj.exe`` so the
daemon can (a) read the PM table every second without process-spawn overhead
and (b) read limits back to detect when the OEM firmware/EC silently reverts
them (very common on HP/Lenovo/ASUS laptops).

Units (from RyzenAdj main.c / lib/api.c):
  * power limits:   milliwatts
  * tctl / skin:    degrees C
  * stapm/slow time: seconds
  * VRM currents:   milliamps
  * Curve Optimizer: signed value, two's complement in the low 20 bits.
    Per-core: core index in bits [20..], for a single-CCD/CCX APU like
    Rembrandt that is simply ``(core << 20) | (value & 0xFFFFF)``.
    Rembrandt routes these to SMU messages 0x4C (all) / 0x4B (per core) and
    the iGPU CO to PSMU 0xB7.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import math
import os
import platform
import sys
from pathlib import Path

from .base import BackendError, CpuBackend, CpuPowerSetpoint, CpuTelemetry
from ..hardware.specs import PLATFORM

FAMILIES = ["FAM_RAVEN", "FAM_PICASSO", "FAM_RENOIR", "FAM_CEZANNE", "FAM_DALI",
            "FAM_LUCIENNE", "FAM_VANGOGH", "FAM_REMBRANDT", "FAM_MENDOCINO",
            "FAM_PHOENIX", "FAM_HAWKPOINT", "FAM_DRAGONRANGE", "FAM_KRACKANPOINT",
            "FAM_STRIXPOINT", "FAM_STRIXHALO", "FAM_FIRERANGE"]

ERRORS = {
    0: "ok",
    -1: "family unsupported",
    -2: "SMU timeout",
    -3: "SMU message unsupported",
    -4: "SMU rejected value",
    -5: "memory access error",
}

CO_MASK = 0xFFFFF


def encode_co(value: int) -> int:
    """Encode a signed Curve Optimizer magnitude (e.g. -15) for the SMU."""
    if not -0x80000 <= value <= 0x7FFFF:
        raise ValueError(f"CO value out of encodable range: {value}")
    return value & CO_MASK


def encode_co_core(core: int, value: int) -> int:
    """Per-core encoding for single-CCD APUs (Rembrandt): core in bits 20+."""
    if not 0 <= core < 16:
        raise ValueError(f"invalid core index {core}")
    # Generic form used by UXTU/G-Helper: ((ccd<<4 | ccx<<4 | core%8) << 20).
    # ccd=ccx=0 on Rembrandt, so it collapses to core << 20.
    return ((core & 0xF) << 20) | encode_co(value)


def decode_co(raw: int) -> int:
    v = raw & CO_MASK
    return v - 0x100000 if v & 0x80000 else v


def _candidate_paths() -> list[Path]:
    here = Path(__file__).resolve().parents[3]
    env = os.environ.get("RNFORGE_RYZENADJ")
    names = ["libryzenadj.dll"] if sys.platform == "win32" else ["libryzenadj.so"]
    dirs = [Path(env).parent] if env else []
    dirs += [here / "vendor" / "ryzenadj", Path.cwd(), Path("/usr/local/lib"),
             Path("/usr/lib"), Path("/usr/lib64"),
             Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "rnforge" / "ryzenadj"]
    paths = [Path(env)] if env else []
    vend = here / "vendor" / "ryzenadj"
    if vend.is_dir():                       # release zips unpack into a sub-folder
        dirs += sorted({p.parent for n in names for p in vend.rglob(n)})
    for d in dirs:
        for n in names:
            paths.append(d / n)
    return paths


class RyzenAdj(CpuBackend):
    """Real hardware backend. Needs root (Linux, ryzen_smu or /dev/mem) or
    Administrator + WinRing0/inpoutx64 driver next to the DLL (Windows)."""

    name = "ryzenadj"

    def __init__(self, lib_path: str | None = None):
        path = lib_path
        if path is None:
            for p in _candidate_paths():
                if p.exists():
                    path = str(p)
                    break
        if path is None:
            path = ctypes.util.find_library("ryzenadj")
        if path is None:
            raise BackendError("libryzenadj not found. Run scripts/install_* or set RNFORGE_RYZENADJ")
        if sys.platform == "win32":
            os.add_dll_directory(str(Path(path).parent))   # WinRing0x64.dll/.sys live here
        self.lib = ctypes.CDLL(path)
        self._declare()
        self.ry = self.lib.init_ryzenadj()
        if not self.ry:
            raise BackendError("init_ryzenadj() failed: need admin/root and the SMU driver")
        fam = self.lib.get_cpu_family(self.ry)
        self.family = FAMILIES[fam] if 0 <= fam < len(FAMILIES) else "FAM_UNKNOWN"
        if self.family != PLATFORM.cpu.ryzenadj_family and not os.environ.get("RNFORGE_FORCE"):
            self.close()
            raise BackendError(f"CPU family {self.family} is not Rembrandt; refusing (set RNFORGE_FORCE=1)")
        self.table_ok = self.lib.init_table(self.ry) == 0
        self.table_ver = self.lib.get_table_ver(self.ry) if self.table_ok else 0

    # ------------------------------------------------------------------ ctypes
    def _declare(self) -> None:
        L = self.lib
        vp, u32, f32, i32 = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_float, ctypes.c_int
        L.init_ryzenadj.restype = vp
        L.cleanup_ryzenadj.argtypes = [vp]
        L.get_cpu_family.argtypes = [vp]; L.get_cpu_family.restype = i32
        L.init_table.argtypes = [vp]; L.init_table.restype = i32
        L.refresh_table.argtypes = [vp]; L.refresh_table.restype = i32
        L.get_table_ver.argtypes = [vp]; L.get_table_ver.restype = u32
        for fn in ("set_stapm_limit", "set_fast_limit", "set_slow_limit", "set_slow_time",
                   "set_stapm_time", "set_tctl_temp", "set_vrm_current", "set_vrmmax_current",
                   "set_vrmsoc_current", "set_vrmsocmax_current", "set_apu_skin_temp_limit",
                   "set_coall", "set_coper", "set_cogfx", "set_max_gfxclk_freq",
                   "set_min_gfxclk_freq"):
            f = getattr(L, fn); f.argtypes = [vp, u32]; f.restype = i32
        for fn in ("set_power_saving", "set_max_performance"):
            f = getattr(L, fn); f.argtypes = [vp]; f.restype = i32
        for fn in ("get_stapm_limit", "get_stapm_value", "get_fast_limit", "get_fast_value",
                   "get_slow_limit", "get_slow_value", "get_tctl_temp", "get_tctl_temp_value",
                   "get_socket_power", "get_gfx_clk", "get_apu_skin_temp_value"):
            f = getattr(L, fn); f.argtypes = [vp]; f.restype = f32
        for fn in ("get_core_clk", "get_core_temp", "get_core_power", "get_core_volt"):
            f = getattr(L, fn); f.argtypes = [vp, u32]; f.restype = f32

    def _call(self, fn: str, value: int | None = None) -> int:
        f = getattr(self.lib, fn)
        return f(self.ry) if value is None else f(self.ry, ctypes.c_uint32(value & 0xFFFFFFFF))

    @staticmethod
    def _f(x: float) -> float | None:
        return None if x is None or math.isnan(x) else round(float(x), 3)

    # --------------------------------------------------------------- reading
    def read(self) -> CpuTelemetry:
        t = CpuTelemetry()
        try:
            import psutil
            t.thread_util = psutil.cpu_percent(percpu=True)
        except ImportError:
            pass
        if not self.table_ok or self.lib.refresh_table(self.ry) != 0:
            return t
        g = lambda fn: self._f(getattr(self.lib, fn)(self.ry))
        t.tctl_c = g("get_tctl_temp_value")
        t.tctl_limit_c = g("get_tctl_temp")
        t.socket_w = g("get_socket_power")
        t.stapm_value_w = g("get_stapm_value")
        t.stapm_limit_w = g("get_stapm_limit")
        t.fast_limit_w = g("get_fast_limit")
        t.fast_value_w = g("get_fast_value")
        t.slow_limit_w = g("get_slow_limit")
        t.slow_value_w = g("get_slow_value")
        t.igpu_mhz = g("get_gfx_clk")
        for c in range(PLATFORM.cpu.cores):
            t.core_mhz.append(self._f(self.lib.get_core_clk(self.ry, c)) or 0.0)
            t.core_temp_c.append(self._f(self.lib.get_core_temp(self.ry, c)) or 0.0)
            t.core_w.append(self._f(self.lib.get_core_power(self.ry, c)) or 0.0)
            t.core_v.append(self._f(self.lib.get_core_volt(self.ry, c)) or 0.0)
        return t

    # --------------------------------------------------------------- writing
    def apply_power(self, sp: CpuPowerSetpoint) -> dict[str, int]:
        lim = PLATFORM.cpu_limits
        res: dict[str, int] = {}
        stapm = lim.stapm_w.clamp(sp.stapm_w)
        slow = max(stapm, lim.slow_w.clamp(sp.slow_w))
        fast = max(slow, lim.fast_w.clamp(sp.fast_w))
        # Order matters: SMU rejects stapm > slow on some firmware.
        res["fast"] = self._call("set_fast_limit", int(fast * 1000))
        res["slow"] = self._call("set_slow_limit", int(slow * 1000))
        res["stapm"] = self._call("set_stapm_limit", int(stapm * 1000))
        if sp.tctl_c is not None:
            res["tctl"] = self._call("set_tctl_temp", int(lim.tctl_c.clamp(sp.tctl_c)))
        if sp.skin_c is not None:
            res["skin"] = self._call("set_apu_skin_temp_limit", int(lim.skin_c.clamp(sp.skin_c)))
        if sp.stapm_time_s is not None:
            res["stapm_time"] = self._call("set_stapm_time", int(lim.stapm_time_s.clamp(sp.stapm_time_s)))
        if sp.slow_time_s is not None:
            res["slow_time"] = self._call("set_slow_time", int(lim.slow_time_s.clamp(sp.slow_time_s)))
        if sp.vrm_a is not None:
            res["vrm"] = self._call("set_vrm_current", int(lim.vrm_a.clamp(sp.vrm_a) * 1000))
        if sp.vrmmax_a is not None:
            res["vrmmax"] = self._call("set_vrmmax_current", int(lim.vrmmax_a.clamp(sp.vrmmax_a) * 1000))
        if sp.power_mode == "max-performance":
            res["mode"] = self._call("set_max_performance")
        elif sp.power_mode == "power-saving":
            res["mode"] = self._call("set_power_saving")
        return res

    def set_co_all(self, value: int) -> int:
        v = int(PLATFORM.cpu.co_range.clamp(value))
        return self._call("set_coall", encode_co(v))

    def set_co_core(self, core: int, value: int) -> int:
        v = int(PLATFORM.cpu.co_range.clamp(value))
        return self._call("set_coper", encode_co_core(core, v))

    def set_co_igpu(self, value: int) -> int:
        v = int(max(-30, min(0, value)))
        return self._call("set_cogfx", encode_co(v))

    def set_igpu_clk(self, lo: int | None, hi: int | None) -> dict[str, int]:
        res = {}
        if hi is not None:
            res["max_gfxclk"] = self._call("set_max_gfxclk_freq", int(hi))
        if lo is not None:
            res["min_gfxclk"] = self._call("set_min_gfxclk_freq", int(lo))
        return res

    def close(self) -> None:
        if getattr(self, "ry", None):
            self.lib.cleanup_ryzenadj(self.ry)
            self.ry = None


def describe_error(code: int) -> str:
    return ERRORS.get(code, f"error {code}")


def is_admin() -> bool:
    if platform.system() == "Windows":
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return os.geteuid() == 0
