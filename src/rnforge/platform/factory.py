"""Pick the right backends for this machine (or the simulator)."""
from __future__ import annotations

import logging
import sys
from dataclasses import dataclass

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

    def close(self) -> None:
        self.cpu.close()
        self.gpu.close()

    def describe(self) -> dict:
        return {"cpu": self.cpu.name, "gpu": self.gpu.name, "os": self.os.name,
                "simulated": self.machine is not None}


def make_backends(sim: bool = False, scenario: str = "aaa_gpu_bound", readonly: bool = False) -> Backends:
    if sim:
        from .sim import WORKLOADS, SimCpu, SimGpu, SimMachine
        m = SimMachine()
        m.workload = WORKLOADS[scenario]
        return Backends(SimCpu(m), SimGpu(m), NullOs(), m)

    cpu: CpuBackend
    gpu: GpuBackend = NullGpu()
    try:
        from .ryzenadj import RyzenAdj
        cpu = RyzenAdj()
    except (BackendError, OSError) as e:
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
            log.warning("ADLX no disponible (%s)", e)
        from .windows_os import WindowsOsTuner
        os_t: OsTuner = WindowsOsTuner() if not readonly else NullOs()
    else:
        try:
            from .linux_gpu import AmdgpuSysfs
            gpu = AmdgpuSysfs(writable=not readonly)
        except (FileNotFoundError, OSError) as e:
            log.warning("amdgpu sysfs no disponible (%s)", e)
        from .linux_os import LinuxOsTuner
        os_t = LinuxOsTuner() if not readonly else NullOs()
    return Backends(cpu, gpu, os_t)
