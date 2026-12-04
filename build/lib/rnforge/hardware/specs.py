"""Hardware knowledge base for the two target chips.

Everything the optimizer decides is anchored to these numbers: hard safety
clamps, sensible defaults, and the micro-architectural facts that drive the
non-obvious optimizations (e.g. Navi 24 has *no* video encoder, so streaming
encode must be routed to the iGPU's VCN 3.1).

Sources: AMD product pages, RyzenAdj (FlyGoat/RyzenAdj, lib/api.c),
AMD ADLX SDK headers, TechPowerUp / Notebookcheck spec sheets, Linux amdgpu
driver (beige_goby / yellow_carp IP blocks).
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Range:
    lo: float
    hi: float

    def clamp(self, v: float) -> float:
        return max(self.lo, min(self.hi, v))

    def contains(self, v: float) -> bool:
        return self.lo <= v <= self.hi


# --------------------------------------------------------------------------
# AMD Ryzen 5 7535HS  — "Rembrandt-R", Zen 3+, TSMC N6, FP7 package
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class CpuSpec:
    name: str = "AMD Ryzen 5 7535HS"
    codename: str = "Rembrandt-R"
    ryzenadj_family: str = "FAM_REMBRANDT"      # enum value 7 in ryzenadj.h
    cpuid_family: int = 0x19                    # Zen 3 / Zen 3+
    cpuid_models: tuple[int, ...] = (0x44,)     # Rembrandt / Rembrandt-R
    cores: int = 6
    threads: int = 12
    ccx_count: int = 1                          # single CCX -> no CCD-aware scheduling needed
    l3_mb: int = 16                             # shared by all 6 cores: cross-core latency is uniform
    base_mhz: int = 3300
    boost_mhz: int = 4550
    default_tdp_w: int = 35
    ctdp_w: Range = Range(35, 54)
    tjmax_c: int = 95
    # PM-table versions RyzenAdj knows for Rembrandt
    pm_table_versions: tuple[int, ...] = (0x00450004, 0x00450005)
    igpu_name: str = "Radeon 660M (RDNA2, 6 CU, gfx1035 'yellow_carp')"
    igpu_max_mhz: int = 1900
    # Curve Optimizer: Rembrandt SMU messages 0x4C (all-core) / 0x4B (per-core)
    # and 0xB7 on the PSMU for the iGPU (set_cogfx).
    co_range: Range = Range(-30, 10)
    co_sane_start: int = -10
    co_step: int = 2


# Hard safety clamps for SMU writes. The optimizer *never* goes outside these,
# no matter what a profile asks for.
@dataclass(frozen=True)
class CpuLimits:
    stapm_w: Range = Range(8, 54)          # sustained (STAPM)
    slow_w: Range = Range(8, 60)           # PPT slow (~average)
    fast_w: Range = Range(10, 65)          # PPT fast (short boost)
    tctl_c: Range = Range(60, 95)          # thermal throttle target
    skin_c: Range = Range(35, 55)          # APU skin temperature limit (STT)
    stapm_time_s: Range = Range(1, 300)
    slow_time_s: Range = Range(1, 30)
    vrm_a: Range = Range(20, 90)           # TDC  (only applied if explicitly asked)
    vrmmax_a: Range = Range(30, 120)       # EDC  (only applied if explicitly asked)


# --------------------------------------------------------------------------
# AMD Radeon RX 6550M — Navi 24, RDNA2, TSMC N6
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class GpuSpec:
    name: str = "AMD Radeon RX 6550M"
    codename: str = "Navi 24 (beige_goby, gfx1034)"
    pci_vendor: int = 0x1002
    pci_devices: tuple[int, ...] = (0x743F,)    # Navi 24 family (6400/6500/6500M/6550M/6550S)
    compute_units: int = 16
    stream_processors: int = 1024
    ray_accelerators: int = 16
    rops: int = 32
    vram_gb: int = 4
    vram_bus_bits: int = 64
    vram_gbps: float = 18.0
    vram_bandwidth_gbs: float = 144.0
    infinity_cache_mb: int = 16
    pcie_gen: int = 4
    pcie_lanes: int = 4                          # x4 link: VRAM spill-over is extremely costly
    game_clock_mhz: int = 2560
    tgp_w: Range = Range(50, 80)                 # OEM dependent
    junction_max_c: int = 110
    # Video engine facts that drive routing decisions
    has_hw_encoder: bool = False                 # Navi 24 VCN is decode-only
    has_av1_decode: bool = False
    decodes: tuple[str, ...] = ("H.264", "HEVC", "VP9")


@dataclass(frozen=True)
class GpuLimits:
    sclk_mhz: Range = Range(500, 2900)
    mclk_max_mhz: Range = Range(900, 1250)       # sysfs MCLK reported as half/quarter rate
    vddgfx_offset_mv: Range = Range(-150, 0)     # undervolt only, never overvolt
    power_w: Range = Range(25, 90)
    junction_target_c: Range = Range(70, 105)


@dataclass(frozen=True)
class Platform:
    cpu: CpuSpec = field(default_factory=CpuSpec)
    cpu_limits: CpuLimits = field(default_factory=CpuLimits)
    gpu: GpuSpec = field(default_factory=GpuSpec)
    gpu_limits: GpuLimits = field(default_factory=GpuLimits)
    # The iGPU (VCN 3.1) can encode H.264/HEVC and decode AV1; the dGPU cannot.
    igpu_has_encoder: bool = True
    igpu_has_av1_decode: bool = True


PLATFORM = Platform()


def core_of_logical_cpu(cpu: int) -> int:
    """Linux and Windows both enumerate SMT siblings adjacently on Zen 3+:
    logical 0,1 -> core 0; 2,3 -> core 1; ... 10,11 -> core 5."""
    return cpu // 2


def logical_cpus_of_core(core: int) -> tuple[int, int]:
    return (2 * core, 2 * core + 1)
