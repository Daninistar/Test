"""Linux OS-level tuning for Rembrandt: amd-pstate (EPP/CPPC), boost,
ACPI platform_profile (drives the OEM EC fan/power tables), PCIe ASPM and the
iGPU DPM level. Plus a read-only CPU telemetry fallback via k10temp/cpufreq
when libryzenadj is not available.
"""
from __future__ import annotations

import glob
from pathlib import Path

from .base import CpuBackend, CpuPowerSetpoint, CpuTelemetry, OsTuner
from ..hardware.specs import PLATFORM

CPU = Path("/sys/devices/system/cpu")
EPP_VALUES = ("default", "performance", "balance_performance", "balance_power", "power")


def _read(p: Path | str) -> str | None:
    try:
        return Path(p).read_text().strip()
    except OSError:
        return None


def _write(p: Path | str, v: str) -> bool:
    try:
        Path(p).write_text(v + "\n")
        return True
    except OSError:
        return False


def pstate_status() -> str | None:
    """'active' (EPP, recommended on Rembrandt), 'guided', 'passive' or None."""
    return _read(CPU / "amd_pstate" / "status")


def prefcore_ranking() -> dict[int, int]:
    """CPPC preferred-core ranking (kernel >= 6.9). Higher = better silicon.
    Used by the Curve Optimizer tuner as a prior: best-ranked cores already
    boost highest and tolerate *less* negative CO."""
    out = {}
    for f in glob.glob(str(CPU / "cpu[0-9]*" / "cpufreq" / "amd_pstate_prefcore_ranking")):
        cpu = int(Path(f).parts[-3][3:])
        v = _read(f)
        if v and v.isdigit():
            out[cpu] = int(v)
    return out


class LinuxOsTuner(OsTuner):
    name = "linux-sysfs"

    def snapshot(self) -> dict:
        snap = {"epp": {}, "gov": {}}
        for pol in sorted(CPU.glob("cpufreq/policy*")):
            snap["epp"][str(pol)] = _read(pol / "energy_performance_preference")
            snap["gov"][str(pol)] = _read(pol / "scaling_governor")
        snap["boost"] = _read(CPU / "cpufreq" / "boost")
        snap["platform_profile"] = _read("/sys/firmware/acpi/platform_profile")
        snap["aspm"] = self._aspm_current()
        return snap

    @staticmethod
    def _aspm_current() -> str | None:
        txt = _read("/sys/module/pcie_aspm/parameters/policy")
        if not txt:
            return None
        for tok in txt.split():
            if tok.startswith("["):
                return tok.strip("[]")
        return None

    def restore(self, snap: dict) -> None:
        for pol, v in snap.get("gov", {}).items():
            if v:
                _write(Path(pol) / "scaling_governor", v)
        for pol, v in snap.get("epp", {}).items():
            if v:
                _write(Path(pol) / "energy_performance_preference", v)
        if snap.get("boost") is not None:
            _write(CPU / "cpufreq" / "boost", snap["boost"])
        if snap.get("platform_profile"):
            _write("/sys/firmware/acpi/platform_profile", snap["platform_profile"])
        if snap.get("aspm"):
            _write("/sys/module/pcie_aspm/parameters/policy", snap["aspm"])

    def apply(self, os_profile: dict) -> dict:
        res = {}
        epp = os_profile.get("epp")
        gov = os_profile.get("governor")
        for pol in sorted(CPU.glob("cpufreq/policy*")):
            if gov:
                res.setdefault("governor", []).append(_write(pol / "scaling_governor", gov))
            # EPP is only writable with governor 'powersave' under amd-pstate active
            if epp in EPP_VALUES:
                res.setdefault("epp", []).append(_write(pol / "energy_performance_preference", epp))
            if (b := os_profile.get("boost")) is not None and (pol / "boost").exists():
                _write(pol / "boost", "1" if b else "0")
        if (b := os_profile.get("boost")) is not None and (CPU / "cpufreq" / "boost").exists():
            res["boost"] = _write(CPU / "cpufreq" / "boost", "1" if b else "0")
        if pp := os_profile.get("platform_profile"):
            choices = _read("/sys/firmware/acpi/platform_profile_choices") or ""
            if pp in choices.split():
                res["platform_profile"] = _write("/sys/firmware/acpi/platform_profile", pp)
        if aspm := os_profile.get("pcie_aspm"):
            res["pcie_aspm"] = _write("/sys/module/pcie_aspm/parameters/policy", aspm)
        if lvl := os_profile.get("igpu_dpm"):
            for card in glob.glob("/sys/class/drm/card[0-9]/device"):
                if _read(Path(card) / "device") == "0x1681":     # Rembrandt iGPU
                    res["igpu_dpm"] = _write(Path(card) / "power_dpm_force_performance_level", lvl)
        return {k: (all(v) if isinstance(v, list) else v) for k, v in res.items()}


class LinuxReadOnlyCpu(CpuBackend):
    """Telemetry without SMU access: k10temp Tctl + cpufreq. Cannot set limits."""

    name = "linux-readonly"

    def __init__(self):
        self.k10 = None
        for hw in Path("/sys/class/hwmon").glob("hwmon*"):
            if _read(hw / "name") == "k10temp":
                self.k10 = hw

    def read(self) -> CpuTelemetry:
        t = CpuTelemetry()
        try:
            import psutil
            t.thread_util = psutil.cpu_percent(percpu=True)
        except ImportError:
            pass
        if self.k10:
            v = _read(self.k10 / "temp1_input")
            t.tctl_c = int(v) / 1000 if v else None
        for c in range(PLATFORM.cpu.cores):
            v = _read(CPU / f"cpu{2 * c}" / "cpufreq" / "scaling_cur_freq")
            t.core_mhz.append(int(v) / 1000 if v else 0.0)
        return t

    def apply_power(self, sp: CpuPowerSetpoint) -> dict[str, int]:
        return {"stapm": -3}
