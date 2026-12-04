"""RX 6550M undervolt search (Linux: OD_VDDGFX_OFFSET, Windows: ADLX voltage).

Navi 24 at stock runs a conservative V/F curve; a -50..-100 mV offset is
typical and, in a power-limited laptop (TGP fixed by the OEM), that turns
directly into *higher sustained clocks at the same watts*.

Stress options (best first):
  * --gpu-stress-cmd "<command>"   any external load (FurMark 2 CLI, vkmark,
    glmark2, a game benchmark). Pass/fail = exit code + driver reset/TDR.
  * built-in OpenCL kernel (pip install rnforge[gpu-stress]): FMA-heavy
    deterministic kernel whose output is checked against the stock result,
    catching silent ALU errors before they become crashes.
Same crash-resilient journal as the CPU tuner.
"""
from __future__ import annotations

import shlex
import subprocess
import time
from dataclasses import dataclass

from ..platform.base import GpuBackend
from ..state import Store, Tuned
from .errors import ErrorMonitor

KERNEL = r"""
__kernel void burn(__global float *out, const int iters) {
    int gid = get_global_id(0);
    float a = 1.0f + gid * 1e-6f, b = 0.999999f, c = 1e-7f;
    for (int i = 0; i < iters; ++i) {
        a = fma(a, b, c); b = fma(b, a, -c); c = fma(c, 0.5f, a * 1e-9f);
    }
    out[gid] = a + b + c;
}
"""


class OpenClStress:
    def __init__(self, items: int = 16 * 64 * 256, iters: int = 4000):
        import numpy as np
        import pyopencl as cl
        self.np, self.cl = np, cl
        plats = [d for p in cl.get_platforms() for d in p.get_devices(cl.device_type.GPU)]
        dev = next((d for d in plats if "gfx1034" in d.name.lower() or "6550" in d.name
                    or d.max_compute_units == 16), plats[0] if plats else None)
        if dev is None:
            raise RuntimeError("no OpenCL GPU device")
        self.ctx = cl.Context([dev])
        self.q = cl.CommandQueue(self.ctx)
        self.prg = cl.Program(self.ctx, KERNEL).build()
        self.items, self.iters = items, iters
        self.ref = None

    def _once(self):
        np, cl = self.np, self.cl
        out = np.empty(self.items, dtype=np.float32)
        buf = cl.Buffer(self.ctx, cl.mem_flags.WRITE_ONLY, out.nbytes)
        self.prg.burn(self.q, (self.items,), None, buf, np.int32(self.iters))
        cl.enqueue_copy(self.q, out, buf).wait()
        return out

    def calibrate(self) -> None:
        self.ref = self._once()

    def run(self, seconds: float) -> int:
        bad = 0
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            bad += int((self._once() != self.ref).sum())
        return bad


class CommandStress:
    def __init__(self, cmd: str):
        self.cmd = cmd

    def calibrate(self) -> None:
        pass

    def run(self, seconds: float) -> int:
        try:
            p = subprocess.run(shlex.split(self.cmd), timeout=seconds + 120, check=False)
            return 0 if p.returncode == 0 else 1
        except subprocess.TimeoutExpired:
            return 1


@dataclass
class GpuUvConfig:
    start_mv: int = -30
    floor_mv: int = -150
    step_mv: int = 10
    seconds: float = 180.0
    margin_mv: int = 15


class GpuUndervoltTuner:
    def __init__(self, gpu: GpuBackend, stress, cfg: GpuUvConfig | None = None, *,
                 errors=None, journal: Store | None = None, tuned: Tuned | None = None, progress=print):
        self.gpu, self.stress = gpu, stress
        self.cfg = cfg or GpuUvConfig()
        self.errors = errors or ErrorMonitor()
        self.journal = journal or Store("gpu_uv_tune")
        self.tuned = tuned or Tuned()
        self.say = progress

    def run(self) -> int:
        caps = self.gpu.caps()
        if not caps.vddgfx_offset_mv and not caps.voltage_mv:
            raise RuntimeError("el driver no expone control de voltaje (¿amdgpu.ppfeaturemask=0xffffffff?)")
        j = self.journal.load()
        if (t := j.get("testing")) is not None:
            j["failed"] = t
            j["testing"] = None
            self.say(f"recuperación: la GPU se colgó con {t} mV -> inestable")
        stable = j.get("stable", 0)
        failed = j.get("failed")
        self.gpu.set_vddgfx_offset(0)
        self.stress.calibrate()
        v = min(stable - self.cfg.step_mv, self.cfg.start_mv) if stable else self.cfg.start_mv
        while v >= self.cfg.floor_mv and (failed is None or v > failed):
            self.say(f"GPU: probando {v} mV ...")
            j["testing"] = v
            self.journal.save(j)
            self.gpu.set_vddgfx_offset(v)
            self.errors.mark()
            bad = self.stress.run(self.cfg.seconds)
            errs = self.errors.collect()
            j["testing"] = None
            if bad or errs:
                j["failed"] = v
                self.journal.save(j)
                self.say(f"GPU: {v} mV INESTABLE ({bad} errores de cálculo, {len(errs)} resets/TDR)")
                break
            j["stable"] = stable = v
            self.journal.save(j)
            v -= self.cfg.step_mv
        final = min(0, stable + self.cfg.margin_mv)
        self.gpu.set_vddgfx_offset(final)
        self.tuned.update(gpu_vddgfx_offset_mv=final, gpu_tuned_at=time.time())
        self.say(f"GPU: offset final {final} mV (límite {stable}, margen +{self.cfg.margin_mv})")
        return final
