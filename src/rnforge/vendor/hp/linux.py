"""Linux side of the HP Victus support, through the mainline ``hp-wmi`` driver.

* ``/sys/firmware/acpi/platform_profile`` -> HP thermal mode
  (performance / balanced / low-power on Victus S boards).
* hwmon "hp": ``pwm1_enable`` (0 = max, 1 = manual, 2 = auto), ``pwm1``
  (0-255; ``pwm2`` on kernels with dual-channel support), ``fan1_input``...
  The kernel driver already sends the 90 s keep-alive itself.

Board support is per DMI board name; the Victus 15-fb0xxx (8A3D) and several
Victus S boards are in mainline. If your 15-fb1xxx board is not, the fan
nodes will simply be missing and rnforge reports it in `rnforge hp info`.
"""
from __future__ import annotations

from pathlib import Path

from .bios import FanTable

PP = Path("/sys/firmware/acpi/platform_profile")
PP_CHOICES = Path("/sys/firmware/acpi/platform_profile_choices")
MODE_TO_PP = {"performance": "performance", "default": "balanced", "quiet": "quiet", "cool": "cool"}


def _r(p: Path) -> str | None:
    try:
        return p.read_text().strip()
    except OSError:
        return None


def _w(p: Path, v: str) -> bool:
    try:
        p.write_text(v + "\n")
        return True
    except OSError:
        return False


def find_hp_hwmon() -> Path | None:
    for hw in Path("/sys/class/hwmon").glob("hwmon*"):
        if _r(hw / "name") == "hp":
            return hw
    return None


class HpWmiSysfs:
    def __init__(self, hwmon: Path | None = None):
        self.hw = hwmon or find_hp_hwmon()
        self._assumed_max_rpm = 5500

    @property
    def has_fans(self) -> bool:
        return self.hw is not None and (self.hw / "pwm1_enable").exists()

    # -- same surface as HpBios -------------------------------------------
    def thermal_modes(self) -> dict[str, int]:
        choices = (_r(PP_CHOICES) or "").split()
        rev = {v: k for k, v in MODE_TO_PP.items()}
        return {rev[c]: i for i, c in enumerate(choices) if c in rev}

    def set_thermal_mode(self, name: str) -> int:
        pp = MODE_TO_PP.get(name)
        choices = (_r(PP_CHOICES) or "").split()
        if pp == "quiet" and "quiet" not in choices and "low-power" in choices:
            pp = "low-power"
        if pp not in choices or not _w(PP, pp):
            raise ValueError(f"platform_profile '{pp}' no disponible ({' '.join(choices)})")
        return 0

    def fan_count(self) -> int:
        return 2 if self.hw and (self.hw / "fan2_input").exists() else 1

    def fan_table(self) -> FanTable:
        lv = self._assumed_max_rpm // 100
        return FanTable(2, [(20, 20, 30), (lv, lv, 50)])

    def fan_rpm(self) -> tuple[int, int]:
        if not self.hw:
            return (0, 0)
        f1 = _r(self.hw / "fan1_input")
        f2 = _r(self.hw / "fan2_input")
        return (int(f1) if f1 and f1.isdigit() else 0, int(f2) if f2 and f2.isdigit() else 0)

    def set_fan_levels(self, cpu: int, gpu: int) -> None:
        if not self.has_fans:
            raise OSError("hp-wmi no expone pwm1 en esta placa")
        top = self._assumed_max_rpm / 100
        _w(self.hw / "pwm1_enable", "1")
        _w(self.hw / "pwm1", str(int(min(255, cpu / top * 255))))
        if (self.hw / "pwm2").exists():
            _w(self.hw / "pwm2", str(int(min(255, gpu / top * 255))))

    def set_fans_auto(self) -> None:
        if self.has_fans:
            _w(self.hw / "pwm1_enable", "2")

    def set_max_fan(self, on: bool) -> None:
        if self.has_fans:
            _w(self.hw / "pwm1_enable", "0" if on else "2")

    def max_fan(self) -> bool:
        return self.has_fans and _r(self.hw / "pwm1_enable") == "0"

    def set_cpu_power_limits(self, pl1_w, pl2_w) -> None:
        raise OSError("en Linux hp-wmi no expone PL1/PL2: se usa platform_profile + RyzenAdj")

    def reset_cpu_power_limits(self) -> None:
        pass

    def probe(self) -> dict:
        return {"platform_profile": _r(PP), "choices": _r(PP_CHOICES), "hwmon": str(self.hw) if self.hw else None,
                "fan_control": self.has_fans, "fan_rpm": self.fan_rpm(),
                "pwm2": bool(self.hw and (self.hw / "pwm2").exists())}

    def close(self) -> None:
        pass
