"""Backend-neutral data model and interfaces."""
from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field, asdict


@dataclass
class CpuTelemetry:
    ts: float = field(default_factory=time.time)
    tctl_c: float | None = None
    socket_w: float | None = None
    stapm_value_w: float | None = None
    stapm_limit_w: float | None = None
    fast_limit_w: float | None = None
    slow_limit_w: float | None = None
    fast_value_w: float | None = None
    slow_value_w: float | None = None
    tctl_limit_c: float | None = None
    core_mhz: list[float] = field(default_factory=list)
    core_temp_c: list[float] = field(default_factory=list)
    core_w: list[float] = field(default_factory=list)
    core_v: list[float] = field(default_factory=list)
    thread_util: list[float] = field(default_factory=list)    # 12 logical CPUs, %
    igpu_mhz: float | None = None

    @property
    def max_thread_util(self) -> float:
        return max(self.thread_util) if self.thread_util else 0.0

    @property
    def avg_util(self) -> float:
        return sum(self.thread_util) / len(self.thread_util) if self.thread_util else 0.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class GpuTelemetry:
    ts: float = field(default_factory=time.time)
    util_pct: float | None = None
    power_w: float | None = None
    edge_c: float | None = None
    junction_c: float | None = None
    mem_c: float | None = None
    sclk_mhz: float | None = None
    mclk_mhz: float | None = None
    vram_used_mb: float | None = None
    vram_total_mb: float | None = None
    fps: float | None = None
    pcie_gen: int | None = None
    pcie_width: int | None = None
    active: bool = True          # False when the dGPU is runtime-suspended (BOCO/D3cold)

    @property
    def vram_pressure(self) -> float | None:
        if self.vram_used_mb is None or not self.vram_total_mb:
            return None
        return self.vram_used_mb / self.vram_total_mb

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class CpuPowerSetpoint:
    stapm_w: float
    slow_w: float
    fast_w: float
    tctl_c: float | None = None
    skin_c: float | None = None
    stapm_time_s: float | None = None
    slow_time_s: float | None = None
    vrm_a: float | None = None
    vrmmax_a: float | None = None
    power_mode: str | None = None          # "max-performance" | "power-saving" | None


@dataclass
class GpuCaps:
    power_limit_w: tuple[float, float] | None = None     # absolute watts if driver exposes it
    power_limit_pct: tuple[int, int] | None = None       # ADLX exposes a % offset
    sclk_mhz: tuple[int, int] | None = None
    mclk_mhz: tuple[int, int] | None = None
    vddgfx_offset_mv: tuple[int, int] | None = None
    voltage_mv: tuple[int, int] | None = None            # ADLX absolute target voltage
    profiles: list[str] = field(default_factory=list)
    features_3d: list[str] = field(default_factory=list)
    presets: list[str] = field(default_factory=list)


class BackendError(RuntimeError):
    pass


class CpuBackend(abc.ABC):
    name = "abstract"

    @abc.abstractmethod
    def read(self) -> CpuTelemetry: ...

    @abc.abstractmethod
    def apply_power(self, sp: CpuPowerSetpoint) -> dict[str, int]: ...

    def set_co_all(self, value: int) -> int:
        raise BackendError("Curve Optimizer not supported by this backend")

    def set_co_core(self, core: int, value: int) -> int:
        raise BackendError("Curve Optimizer not supported by this backend")

    def set_co_igpu(self, value: int) -> int:
        raise BackendError("iGPU Curve Optimizer not supported by this backend")

    def close(self) -> None:
        pass


class GpuBackend(abc.ABC):
    name = "abstract"

    @abc.abstractmethod
    def read(self) -> GpuTelemetry: ...

    @abc.abstractmethod
    def caps(self) -> GpuCaps: ...

    def set_power_limit_w(self, watts: float) -> bool:
        return False

    def set_sclk_range(self, lo: int | None, hi: int | None) -> bool:
        return False

    def set_mclk_max(self, mhz: int) -> bool:
        return False

    def set_vddgfx_offset(self, mv: int) -> bool:
        return False

    def set_profile(self, profile: str) -> bool:
        return False

    def set_3d_features(self, features: dict) -> dict:
        return {}

    def reset(self) -> bool:
        return False

    def close(self) -> None:
        pass


class OsTuner(abc.ABC):
    name = "abstract"

    @abc.abstractmethod
    def apply(self, os_profile: dict) -> dict: ...

    def set_gpu_preference(self, exe_path: str, pref: str) -> bool:
        return False

    def snapshot(self) -> dict:
        return {}

    def restore(self, snap: dict) -> None:
        pass
