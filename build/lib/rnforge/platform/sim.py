"""A physics-flavoured simulator of a 7535HS + RX 6550M laptop.

Used for `--sim` dry runs, CI tests and to evaluate control policies without
touching hardware. It models:

* a *shared* heatsink (CPU and GPU share heat-pipes in most thin gaming
  laptops) with thermal mass, plus per-die thermal resistance;
* STAPM as an exponentially-averaged power budget (time constant
  ``stapm_time``), PPT slow/fast limits and Tctl throttling;
* DVFS: P ≈ k·f·V², V rising linearly with f; Curve Optimizer lowers V by
  ~3-5 mV per count, and each core has a hidden stability floor;
* a game workload: per-frame CPU (main-thread) and GPU cost -> FPS, with an
  optional frame cap so the efficiency controller can be tested;
* VRAM pressure: above 4 GB, textures spill over the PCIe 4.0 x4 link and
  GPU frame time inflates.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

from .base import CpuBackend, CpuPowerSetpoint, CpuTelemetry, GpuBackend, GpuCaps, GpuTelemetry
from ..hardware.specs import PLATFORM


@dataclass
class Workload:
    name: str = "idle"
    cpu_ms: float = 0.0          # main-thread ms per frame at 4.0 GHz
    gpu_ms: float = 0.0          # GPU ms per frame at 2.4 GHz
    bg_threads: float = 0.05     # background load on other threads, 0..1
    fps_cap: float | None = None
    vram_mb: float = 300.0
    light_boost_load: bool = False   # bursty single-thread load (where CO instability shows)


WORKLOADS = {
    "idle": Workload("idle", 0, 0, 0.03),
    "aaa_gpu_bound": Workload("aaa_gpu_bound", cpu_ms=7.0, gpu_ms=16.0, bg_threads=0.35, vram_mb=3600),
    "esports_cpu_bound": Workload("esports_cpu_bound", cpu_ms=4.2, gpu_ms=2.6, bg_threads=0.25, vram_mb=1800),
    "capped_60": Workload("capped_60", cpu_ms=6.0, gpu_ms=9.0, bg_threads=0.3, fps_cap=60, vram_mb=2500),
    "vram_overflow": Workload("vram_overflow", cpu_ms=7.0, gpu_ms=14.0, bg_threads=0.35, vram_mb=4700),
    "cpu_render": Workload("cpu_render", cpu_ms=0, gpu_ms=0, bg_threads=1.0),
    "stress_light": Workload("stress_light", cpu_ms=0, gpu_ms=0, bg_threads=0.1, light_boost_load=True),
}


@dataclass
class SimMachine:
    ambient_c: float = 26.0
    t_hs: float = 40.0                     # shared heatsink
    t_cpu: float = 45.0
    t_gpu: float = 45.0
    c_hs: float = 900.0                    # J/K  (heat-pipes + fins)
    r_hs_fan_max: float = 0.42             # K/W heatsink->air at full fan
    r_cpu: float = 0.55                    # K/W die->heatsink
    r_gpu: float = 0.30
    # limits (watts / C)
    stapm_w: float = 35.0
    slow_w: float = 42.0
    fast_w: float = 50.0
    stapm_time_s: float = 200.0
    tctl_c: float = 95.0
    stapm_avg: float = 10.0
    gpu_power_limit_w: float = 80.0
    gpu_sclk_max: float = 2700.0
    gpu_vo_mv: float = 0.0
    co: list[int] = field(default_factory=lambda: [0] * 6)
    co_floor: list[int] = field(default_factory=lambda: [-22, -18, -26, -14, -20, -24])
    co_gfx: int = 0
    workload: Workload = field(default_factory=lambda: WORKLOADS["idle"])
    crashed: bool = False
    whea_errors: int = 0
    # outputs
    cpu_w: float = 5.0
    gpu_w: float = 3.0
    core_mhz: list[float] = field(default_factory=lambda: [1400.0] * 6)
    gpu_mhz: float = 500.0
    fps: float = 0.0
    thread_util: list[float] = field(default_factory=lambda: [3.0] * 12)
    gpu_util: float = 0.0
    sim_time: float = 0.0
    rng: random.Random = field(default_factory=lambda: random.Random(7))
    oem_revert_every_s: float | None = None    # emulate OEM firmware resetting limits
    _last_revert: float = 0.0

    # -------------------------------------------------------------- physics
    @staticmethod
    def _cpu_core_power(mhz: float, co: int) -> float:
        v = 0.70 + 0.13 * (mhz / 1000.0) + co * 0.004            # volts
        v = max(0.6, v)
        return 0.95 * (mhz / 1000.0) * v * v                      # W at 100% util

    @staticmethod
    def _gpu_power(mhz: float, vo_mv: float, util: float) -> float:
        v = 0.70 + 0.16 * (mhz / 1000.0) + vo_mv / 1000.0
        v = max(0.65, v)
        return 4.0 + util * 19.0 * (mhz / 1000.0) * v * v

    fan_frac: float | None = None              # set by the (fake) HP EC when fans are overridden

    def _fan_r(self) -> float:
        if self.fan_frac is not None:
            k = min(1.1, max(0.2, self.fan_frac))
        else:
            # stock EC curve: same formula as FakeEc.auto_level (die temp 45..90 C)
            k = min(1.0, max(0.25, (max(self.t_cpu, self.t_gpu) - 45) / 45))
        return self.r_hs_fan_max / k

    def step(self, dt: float) -> None:
        if self.crashed:
            return
        self.sim_time += dt
        if self.oem_revert_every_s and self.sim_time - self._last_revert >= self.oem_revert_every_s:
            self._last_revert = self.sim_time
            self.stapm_w, self.slow_w, self.fast_w = 35.0, 42.0, 50.0

        w = self.workload
        # ---- CPU power budget (STAPM is an EMA of package power)
        budget = min(self.fast_w, self.slow_w if self.stapm_avg < self.stapm_w else self.stapm_w)
        if self.t_cpu > self.tctl_c:
            budget *= max(0.4, 1 - (self.t_cpu - self.tctl_c) * 0.08)

        # demand per core: core 0 runs the game main thread, others bg
        main = 0.0
        if w.cpu_ms > 0:
            main = 1.0
        loads = [main or w.bg_threads] + [w.bg_threads] * 5
        if w.light_boost_load:
            loads = [0.3 + 0.7 * self.rng.random() for _ in range(6)]
        # find the highest common clock that fits in the budget
        f = PLATFORM.cpu.boost_mhz
        while f > 400:
            p = 4.0 + sum(self._cpu_core_power(f, self.co[i]) * loads[i] for i in range(6))
            if p <= budget:
                break
            f -= 25
        self.core_mhz = [f if loads[i] > 0.02 else 1400.0 for i in range(6)]
        cpu_p = 4.0 + sum(self._cpu_core_power(self.core_mhz[i], self.co[i]) * loads[i] for i in range(6))

        # ---- GPU
        gfx_f = self.gpu_sclk_max
        util_guess = 1.0 if w.gpu_ms > 0 else 0.0
        while gfx_f > 500 and self._gpu_power(gfx_f, self.gpu_vo_mv, util_guess) > self.gpu_power_limit_w:
            gfx_f -= 10
        # RDNA2 firmware sheds clock as hotspot approaches its limit (~100-110 C)
        if self.t_gpu > 95:
            gfx_f *= max(0.6, 1 - (self.t_gpu - 95) * 0.03)
        self.gpu_mhz = gfx_f if w.gpu_ms > 0 else 500.0

        # ---- frame model
        if w.cpu_ms > 0 or w.gpu_ms > 0:
            cpu_t = w.cpu_ms * 4000.0 / max(f, 400)
            spill = max(0.0, w.vram_mb - 4096 * 0.95) / 1024.0
            gpu_t = w.gpu_ms * 2400.0 / max(gfx_f, 300) * (1 + 0.9 * spill)
            frame = max(cpu_t, gpu_t)
            if w.fps_cap:
                frame = max(frame, 1000.0 / w.fps_cap)
            self.fps = 1000.0 / frame
            cpu_u, self.gpu_util = cpu_t / frame, gpu_t / frame
        else:
            self.fps, cpu_u, self.gpu_util = 0.0, 0.0, 0.0
        loads[0] = cpu_u if w.cpu_ms > 0 else loads[0]
        cpu_p = 4.0 + sum(self._cpu_core_power(self.core_mhz[i], self.co[i]) * loads[i] for i in range(6))
        gpu_p = self._gpu_power(self.gpu_mhz, self.gpu_vo_mv, self.gpu_util) if w.gpu_ms > 0 else 3.0
        self.cpu_w, self.gpu_w = cpu_p, min(gpu_p, self.gpu_power_limit_w)
        self.thread_util = []
        for i in range(6):
            self.thread_util += [100 * loads[i], 100 * loads[i] * 0.3]

        # ---- STAPM EMA and thermals
        a = 1 - math.exp(-dt / self.stapm_time_s)
        self.stapm_avg += (cpu_p - self.stapm_avg) * a
        q_in = self.cpu_w + self.gpu_w
        q_out = (self.t_hs - self.ambient_c) / self._fan_r()
        self.t_hs += (q_in - q_out) * dt / self.c_hs
        tau = 1 - math.exp(-dt / 2.0)
        self.t_cpu += (self.t_hs + self.r_cpu * self.cpu_w - self.t_cpu) * tau
        self.t_gpu += (self.t_hs + self.r_gpu * self.gpu_w - self.t_gpu) * tau

        # ---- Curve Optimizer stability: beyond the floor, errors appear
        for i in range(6):
            margin = self.co_floor[i] - self.co[i]       # >0 means too negative
            if margin > 0 and loads[i] > 0.05:
                p = min(1.0, 0.02 * margin * dt * (3 if w.light_boost_load else 1))
                if self.rng.random() < p:
                    if margin > 4:
                        self.crashed = True
                        return
                    self.whea_errors += 1


class SimCpu(CpuBackend):
    name = "sim"

    def __init__(self, m: SimMachine):
        self.m = m

    def read(self) -> CpuTelemetry:
        m = self.m
        return CpuTelemetry(
            ts=m.sim_time, tctl_c=round(m.t_cpu, 1), socket_w=round(m.cpu_w, 2),
            stapm_value_w=round(m.stapm_avg, 2), stapm_limit_w=m.stapm_w,
            fast_limit_w=m.fast_w, slow_limit_w=m.slow_w, tctl_limit_c=m.tctl_c,
            core_mhz=list(m.core_mhz), core_temp_c=[round(m.t_cpu - 2, 1)] * 6,
            thread_util=[round(u, 1) for u in m.thread_util])

    def apply_power(self, sp: CpuPowerSetpoint) -> dict[str, int]:
        lim = PLATFORM.cpu_limits
        self.m.stapm_w = lim.stapm_w.clamp(sp.stapm_w)
        self.m.slow_w = max(self.m.stapm_w, lim.slow_w.clamp(sp.slow_w))
        self.m.fast_w = max(self.m.slow_w, lim.fast_w.clamp(sp.fast_w))
        if sp.tctl_c is not None:
            self.m.tctl_c = lim.tctl_c.clamp(sp.tctl_c)
        if sp.stapm_time_s is not None:
            self.m.stapm_time_s = lim.stapm_time_s.clamp(sp.stapm_time_s)
        return {"stapm": 0, "slow": 0, "fast": 0}

    def set_co_all(self, value: int) -> int:
        self.m.co = [int(PLATFORM.cpu.co_range.clamp(value))] * 6
        return 0

    def set_co_core(self, core: int, value: int) -> int:
        self.m.co[core] = int(PLATFORM.cpu.co_range.clamp(value))
        return 0

    def set_co_igpu(self, value: int) -> int:
        self.m.co_gfx = value
        return 0


class SimGpu(GpuBackend):
    name = "sim"

    def __init__(self, m: SimMachine):
        self.m = m

    def read(self) -> GpuTelemetry:
        m = self.m
        active = m.workload.gpu_ms > 0
        return GpuTelemetry(
            ts=m.sim_time, util_pct=round(100 * m.gpu_util, 1), power_w=round(m.gpu_w, 2),
            edge_c=round(m.t_gpu - 6, 1), junction_c=round(m.t_gpu, 1),
            sclk_mhz=m.gpu_mhz, mclk_mhz=2250, vram_used_mb=m.workload.vram_mb if active else 200,
            vram_total_mb=4096, fps=round(m.fps, 1) if active else None, pcie_gen=4, pcie_width=4,
            active=active)

    def caps(self) -> GpuCaps:
        return GpuCaps(power_limit_w=(30.0, 90.0), sclk_mhz=(500, 2900), mclk_mhz=(900, 1250),
                       vddgfx_offset_mv=(-200, 0), profiles=["BOOTUP_DEFAULT", "3D_FULL_SCREEN",
                                                              "POWER_SAVING", "COMPUTE"])

    def set_power_limit_w(self, watts: float) -> bool:
        self.m.gpu_power_limit_w = PLATFORM.gpu_limits.power_w.clamp(watts)
        return True

    def set_sclk_range(self, lo, hi) -> bool:
        if hi is not None:
            self.m.gpu_sclk_max = PLATFORM.gpu_limits.sclk_mhz.clamp(hi)
        return True

    def set_vddgfx_offset(self, mv: int) -> bool:
        self.m.gpu_vo_mv = min(0, PLATFORM.gpu_limits.vddgfx_offset_mv.clamp(mv))
        return True

    def set_profile(self, profile: str) -> bool:
        return True

    def reset(self) -> bool:
        self.m.gpu_power_limit_w, self.m.gpu_sclk_max, self.m.gpu_vo_mv = 80.0, 2700.0, 0.0
        return True
