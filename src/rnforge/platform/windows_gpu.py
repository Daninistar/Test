"""Windows GPU backend: talks to native/adlxbridge (AMD ADLX) over a pipe.

ADLX on RDNA2 exposes the GPU *voltage target* (absolute mV, not an offset),
min/max GFX clock, max VRAM clock and a *percentage* power-limit offset. To
let the power arbiter think in watts, we convert using the stock TGP learned
from telemetry (default 80 W for the 6550M, overridable in the config).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .base import BackendError, GpuBackend, GpuCaps, GpuTelemetry
from ..hardware.specs import PLATFORM


def find_bridge() -> str | None:
    env = os.environ.get("RNFORGE_ADLXBRIDGE")
    if env and Path(env).exists():
        return env
    root = Path(__file__).resolve().parents[3]
    for p in (root / "native" / "adlxbridge" / "build" / "Release" / "adlxbridge.exe",
              root / "vendor" / "adlxbridge.exe",
              Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "rnforge" / "adlxbridge.exe"):
        if p.exists():
            return str(p)
    return shutil.which("adlxbridge")


class AdlxBridge(GpuBackend):
    name = "adlx"

    def __init__(self, exe: str | None = None, stock_tgp_w: float = 80.0):
        exe = exe or find_bridge()
        if not exe:
            raise BackendError("adlxbridge.exe not found (build native/adlxbridge)")
        self.proc = subprocess.Popen([exe, "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     text=True, bufsize=1,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.lock = threading.Lock()
        self.stock_tgp_w = stock_tgp_w
        self._info = self.cmd("info")
        if not self._info.get("ok"):
            raise BackendError(f"ADLX: {self._info.get('error')}")

    def cmd(self, line: str) -> dict:
        with self.lock:
            if self.proc.poll() is not None:
                raise BackendError("adlxbridge exited")
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
            out = self.proc.stdout.readline()
        if not out:
            time.sleep(0.2)
            raise BackendError(f"adlxbridge exited (código {self.proc.poll()})")
        try:
            return json.loads(out)
        except ValueError:
            return {"ok": False, "error": out.strip()}

    def read(self) -> GpuTelemetry:
        m = self.cmd("metrics")
        t = GpuTelemetry()
        for k in ("util_pct", "edge_c", "junction_c", "sclk_mhz", "mclk_mhz", "vram_used_mb",
                  "vram_total_mb", "fps"):
            if k in m:
                setattr(t, k, float(m[k]))
        t.power_w = float(m.get("board_power_w") or m.get("power_w") or 0) or None
        if t.power_w and t.util_pct and t.util_pct > 90 and t.power_w > self.stock_tgp_w:
            self.stock_tgp_w = t.power_w        # learn real TGP of this laptop
        return t

    def caps(self) -> GpuCaps:
        i = self._info
        c = GpuCaps()
        if r := i.get("gfx_max_range"):
            c.sclk_mhz = tuple(r)
        if r := i.get("vram_max_range"):
            c.mclk_mhz = tuple(r)
        if r := i.get("voltage_range"):
            c.voltage_mv = tuple(r)
        if r := i.get("power_pct_range"):
            c.power_limit_pct = tuple(r)
            c.power_limit_w = (self.stock_tgp_w * (1 + r[0] / 100), self.stock_tgp_w * (1 + r[1] / 100))
        c.features_3d = ["rsr", "afmf", "antilag", "chill", "boost", "ris", "frtc"]
        if i.get("presets"):
            c.presets = ["powersaver", "quiet", "balanced", "turbo", "rage"]
        return c

    def set_power_limit_w(self, watts: float) -> bool:
        r = self._info.get("power_pct_range")
        if not r:
            return False
        pct = round((PLATFORM.gpu_limits.power_w.clamp(watts) / self.stock_tgp_w - 1) * 100)
        pct = max(r[0], min(r[1], pct))
        return bool(self.cmd(f"power pct={pct}").get("ok"))

    def set_sclk_range(self, lo: int | None, hi: int | None) -> bool:
        parts = []
        if lo is not None:
            parts.append(f"min={int(lo)}")
        if hi is not None:
            parts.append(f"max={int(PLATFORM.gpu_limits.sclk_mhz.clamp(hi))}")
        return bool(parts) and self.cmd("gfx " + " ".join(parts)).get("ok", False)

    def set_vddgfx_offset(self, mv: int) -> bool:
        """Emulate an offset on top of the default ADLX voltage target."""
        base = self._info.get("voltage_default") or self._info.get("voltage")
        rng = self._info.get("voltage_range")
        if not base or not rng:
            return False
        mv = int(PLATFORM.gpu_limits.vddgfx_offset_mv.clamp(mv))
        target = max(rng[0], min(rng[1], base + mv))
        return bool(self.cmd(f"gfx mv={target}").get("ok"))

    def set_mclk_max(self, mhz: int) -> bool:
        return bool(self.cmd(f"vram max={int(mhz)}").get("ok"))

    def set_profile(self, profile: str) -> bool:
        return bool(self.cmd(f"preset name={profile.lower()}").get("ok"))

    def set_3d_features(self, features: dict) -> dict:
        toks = []
        for k, v in features.items():
            toks.append(f"{k}={int(v) if isinstance(v, bool) else v}")
        return self.cmd("3d " + " ".join(toks)) if toks else {}

    def reset(self) -> bool:
        return bool(self.cmd("reset").get("ok"))

    def close(self) -> None:
        try:
            self.cmd("quit")
        except Exception:
            pass
        self.proc.terminate()
