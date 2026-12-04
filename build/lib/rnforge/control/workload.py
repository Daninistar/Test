"""Bottleneck classifier.

Decides, from live telemetry, whether the current workload is GPU-bound,
CPU-bound, balanced, a light desktop load or idle. Uses EMAs plus a minimum
dwell time so the arbiter doesn't oscillate between states.

Why "max thread" and not average CPU usage: games are limited by their main /
render thread. On a 6C/12T part a fully saturated main thread shows as only
~8% average utilisation, which naive optimizers misread as "CPU idle".
"""
from __future__ import annotations

import enum
from dataclasses import dataclass

from .pid import Ema
from ..platform.base import CpuTelemetry, GpuTelemetry


class Bottleneck(str, enum.Enum):
    IDLE = "idle"
    LIGHT = "light"
    CPU = "cpu_bound"
    GPU = "gpu_bound"
    BALANCED = "balanced"
    CPU_ONLY = "cpu_heavy"        # rendering/compiling: all cores busy, dGPU idle
    CAPPED = "fps_capped"         # neither device saturated while gaming


@dataclass
class ClassifierConfig:
    gpu_bound_util: float = 92.0
    gpu_low_util: float = 80.0
    cpu_thread_bound: float = 88.0
    all_core_heavy: float = 70.0
    idle_util: float = 6.0
    dwell_s: float = 4.0
    tau_s: float = 2.5


class WorkloadClassifier:
    def __init__(self, cfg: ClassifierConfig | None = None):
        self.cfg = cfg or ClassifierConfig()
        self.gpu = Ema(self.cfg.tau_s)
        self.thread = Ema(self.cfg.tau_s)
        self.avg = Ema(self.cfg.tau_s)
        self.state = Bottleneck.IDLE
        self._candidate = Bottleneck.IDLE
        self._since = 0.0
        self.vram_pressure = Ema(5.0)

    def _raw(self, gpu_active: bool, g: float, t: float, a: float) -> Bottleneck:
        c = self.cfg
        if not gpu_active or g < 10:
            if a >= c.all_core_heavy:
                return Bottleneck.CPU_ONLY
            if t < c.idle_util * 3 and a < c.idle_util:
                return Bottleneck.IDLE
            return Bottleneck.LIGHT
        if g >= c.gpu_bound_util:
            return Bottleneck.GPU
        if t >= c.cpu_thread_bound and g < c.gpu_low_util:
            return Bottleneck.CPU
        if g < c.gpu_low_util and t < c.cpu_thread_bound * 0.8:
            return Bottleneck.CAPPED
        return Bottleneck.BALANCED

    def update(self, cpu: CpuTelemetry, gpu: GpuTelemetry, dt: float) -> Bottleneck:
        g = self.gpu.update((gpu.util_pct or 0.0) if gpu.active else 0.0, dt)
        # SMT: the main thread's sibling is mostly idle; take the max over threads
        t = self.thread.update(cpu.max_thread_util, dt)
        a = self.avg.update(cpu.avg_util, dt)
        if gpu.vram_pressure is not None:
            self.vram_pressure.update(gpu.vram_pressure, dt)
        raw = self._raw(gpu.active, g, t, a)
        if raw != self._candidate:
            self._candidate, self._since = raw, 0.0
        else:
            self._since += dt
        if raw != self.state and self._since >= self.cfg.dwell_s:
            self.state = raw
        return self.state

    @property
    def vram_spilling(self) -> bool:
        """4 GB card on a PCIe x4 link: >95% VRAM means textures are about to
        stream over PCIe and frame times will spike. Worth warning about."""
        return (self.vram_pressure.value or 0) > 0.95
