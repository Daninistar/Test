"""Pick the right backends for this machine (or the simulator)."""
from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field

from .base import BackendError, CpuBackend, GpuBackend, GpuCaps, GpuTelemetry, OsTuner

log = logging.getLogger("rnforge")


class NullGpu(GpuBackend):
    name = "none"

    def read(self) -> GpuTelemetry:
        return GpuTelemetry(active=False)

    def caps(self) -> GpuCaps:
        return GpuCaps()


class NullOs(OsTuner):
    name = "none"

    def __init__(self):
        self.applied: list[dict] = []
        self.gpu_prefs: dict[str, str] = {}

    def apply(self, os_profile: dict) -> dict:
        self.applied.append(dict(os_profile))
        return {k: True for k in os_profile}

    def set_gpu_preference(self, exe_path: str, pref: str) -> bool:
        self.gpu_prefs[exe_path] = pref
        return True


@dataclass
class Backends:
    cpu: CpuBackend
    gpu: GpuBackend
    os: OsTuner
    machine: object | None = None       # SimMachine when simulating
    vendor: object | None = None        # laptop-specific layer (HpVictus)
    errors: dict = field(default_factory=dict)   # why a backend fell back (shown by `verificar`)

    def close(self, restore_vendor: bool = True) -> None:
        if restore_vendor and hasattr(self.cpu, "restore"):
            self.cpu.restore()
        self.cpu.close()
        self.gpu.close()
        if self.vendor is not None:
            self.vendor.close(restore=restore_vendor)

    def describe(self) -> dict:
        return {"cpu": self.cpu.name, "gpu": self.gpu.name, "os": self.os.name,
                "vendor": getattr(self.vendor, "name", None), "simulated": self.machine is not None}


def _vendor(readonly: bool):
    if readonly:
        return None
    try:
        from ..vendor.hp.victus import HpVictus
        return HpVictus.detect()
    except Exception as e:  # never let vendor detection break the optimizer
        log.warning("detección de fabricante fallida: %s", e)
        return None


def make_backends(sim: bool = False, scenario: str = "aaa_gpu_bound", readonly: bool = False,
                  sim_vendor: bool = True) -> Backends:
    if sim:
        from .sim import WORKLOADS, SimCpu, SimGpu, SimMachine
        m = SimMachine()
        m.workload = WORKLOADS[scenario]
        vendor = None
        if sim_vendor:
            from ..vendor.hp.victus import HpVictus
            vendor = HpVictus.simulated(m, clock=lambda: m.sim_time)
        return Backends(SimCpu(m), SimGpu(m), NullOs(), m, vendor)

    cpu: CpuBackend
    gpu: GpuBackend = NullGpu()
    errors: dict[str, str] = {}
    try:
        from .ryzenadj import RyzenAdj
        cpu = RyzenAdj()
    except (BackendError, OSError) as e:
        errors["cpu"] = str(e)
        log.warning("RyzenAdj no disponible (%s): solo lectura de CPU", e)
        if sys.platform == "linux":
            from .linux_os import LinuxReadOnlyCpu
            cpu = LinuxReadOnlyCpu()
        else:
            from .linux_os import LinuxReadOnlyCpu  # psutil-only telemetry also works on Windows
            cpu = LinuxReadOnlyCpu()

    if sys.platform == "win32":
        try:
            from .windows_gpu import AdlxBridge
            gpu = AdlxBridge()
        except (BackendError, OSError) as e:
            errors["gpu"] = str(e)
            log.warning("ADLX no disponible (%s)", e)
        from .windows_os import WindowsOsTuner
        os_t: OsTuner = WindowsOsTuner() if not readonly else NullOs()
    else:
        try:
            from .linux_gpu import AmdgpuSysfs
            gpu = AmdgpuSysfs(writable=not readonly)
        except (FileNotFoundError, OSError) as e:
            errors["gpu"] = str(e)
            log.warning("amdgpu sysfs no disponible (%s)", e)
        from .linux_os import LinuxOsTuner
        os_t = LinuxOsTuner() if not readonly else NullOs()
    vendor = _vendor(readonly)
    from ..vendor.hp.bios import HpBios
    if "cpu" in errors and vendor is not None and isinstance(vendor.dev, HpBios):
        # no SMU access: steer PL1/PL2 through HP's BIOS instead (what OMEN Gaming Hub does)
        from ..vendor.hp.cpu import HpBiosCpu
        cpu = HpBiosCpu(cpu, vendor.dev)
        log.warning("límites de CPU vía BIOS de HP (sin RyzenAdj)")
    return Backends(cpu, gpu, os_t, vendor=vendor, errors=errors)
