"""HP Victus 15 (15-fb1xxx: Ryzen 5 7535HS + RX 6550M) integration.

What this adds on top of the generic optimizer:
  * HP thermal mode (the same switch as OMEN Gaming Hub's Eco/Balanced/
    Performance): it changes the EC fan curve *and* the power envelope the EC
    enforces. Applied BEFORE the RyzenAdj limits so the EC does not overwrite
    them right after.
  * Custom fan curves with hysteresis, keep-alive and emergency max-fan.
  * Optional: align the BIOS/EC PL1/PL2 with rnforge's STAPM/PPT
    (`sync_bios_power_limits`) - removes the cause of the limit "drift"
    instead of fighting it every few seconds.
  * Fan RPM telemetry.
"""
from __future__ import annotations

import logging
import platform
import subprocess
import sys
from pathlib import Path

from .bios import FakeEc, HpBios, HpBiosError, PowerShellCimTransport
from .fans import FanController, load_curves

log = logging.getLogger("rnforge")

# Known DMI board names (from the Linux hp-wmi driver + public reports).
KNOWN_BOARDS = {
    "8A3D": "Victus 15-fb0xxx (AMD) - soportado en hp-wmi mainline",
    "8C30": "Victus 15-fb1xxx (AMD, 7535HS) - ID visto en un informe público, sin confirmar; hp-wmi mainline no la lista",
}


def dmi() -> dict:
    info = {"vendor": "", "product": "", "board": ""}
    if sys.platform.startswith("linux"):
        base = Path("/sys/class/dmi/id")
        for k, f in (("vendor", "sys_vendor"), ("product", "product_name"), ("board", "board_name")):
            try:
                info[k] = (base / f).read_text().strip()
            except OSError:
                pass
    elif sys.platform == "win32":
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "$c=Get-CimInstance Win32_ComputerSystem; $b=Get-CimInstance Win32_BaseBoard; "
                 "\"$($c.Manufacturer)|$($c.Model)|$($b.Product)\""],
                capture_output=True, text=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
            info["vendor"], info["product"], info["board"] = (out.split("|") + ["", "", ""])[:3]
        except (OSError, subprocess.SubprocessError):
            pass
    return info


def is_hp_gaming(d: dict) -> bool:
    v = d.get("vendor", "").upper()
    p = d.get("product", "").upper()
    return ("HP" in v or "HEWLETT" in v) and ("VICTUS" in p or "OMEN" in p)


class HpVictus:
    name = "hp-victus"

    def __init__(self, dev, board: str = "", product: str = ""):
        self.dev = dev                    # HpBios (Windows / fake) or HpWmiSysfs (Linux)
        self.board, self.product = board, product
        try:
            table = dev.fan_table()
        except Exception:
            table = None
        self.fans = FanController(dev, table)
        self.curves = load_curves()
        self.fan_rpm: tuple[int, int] = (0, 0)
        self.events: list[str] = []
        self._last_rpm = -1e9
        self._mode: str | None = None
        self._bios_pl_synced = False

    # ------------------------------------------------------------ factory
    @classmethod
    def detect(cls) -> "HpVictus | None":
        d = dmi()
        if not is_hp_gaming(d):
            return None
        try:
            if sys.platform == "win32":
                dev = HpBios(PowerShellCimTransport())
            else:
                from .linux import HpWmiSysfs
                dev = HpWmiSysfs()
        except OSError as e:
            log.warning("HP Victus detectado pero sin acceso a la BIOS WMI: %s", e)
            return None
        return cls(dev, d["board"], d["product"])

    @classmethod
    def simulated(cls, machine, clock) -> "HpVictus":
        return cls(HpBios(FakeEc(machine=machine, clock=clock)), "SIM", "Victus 15-fb1xxx (simulado)")

    # ------------------------------------------------------------ profile
    def apply(self, hp: dict, cpu_setpoint=None) -> list[str]:
        ev: list[str] = []
        mode = hp.get("thermal_mode")
        if mode and mode != self._mode:
            for candidate in (mode, "default"):
                try:
                    self.dev.set_thermal_mode(candidate)
                    self._mode = candidate
                    ev.append(f"HP modo térmico: {candidate}" + ("" if candidate == mode else f" ('{mode}' no soportado)"))
                    break
                except (HpBiosError, ValueError, OSError) as e:
                    log.info("modo %s: %s", candidate, e)

        fan = hp.get("fan_curve", "auto")
        try:
            if fan in ("auto", "max"):
                self.fans.set_mode(fan)
            elif fan in self.curves:
                self.fans.set_mode("curve", self.curves[fan])
            else:
                ev.append(f"curva de ventilador '{fan}' desconocida; se deja en automático")
                self.fans.set_mode("auto")
            ev.append(f"HP ventiladores: {fan}")
        except (HpBiosError, OSError) as e:
            ev.append(f"control de ventiladores no disponible: {e}")

        if hp.get("sync_bios_power_limits") and cpu_setpoint is not None:
            try:
                self.dev.set_cpu_power_limits(int(cpu_setpoint.stapm_w), int(cpu_setpoint.fast_w))
                self._bios_pl_synced = True
                ev.append(f"HP BIOS PL1/PL2 = {int(cpu_setpoint.stapm_w)}/{int(cpu_setpoint.fast_w)} W")
            except (HpBiosError, ValueError, OSError) as e:
                ev.append(f"PL1/PL2 de la BIOS no aplicables: {e}")
        elif self._bios_pl_synced and not hp.get("sync_bios_power_limits"):
            try:
                self.dev.reset_cpu_power_limits()
            except (HpBiosError, OSError):
                pass
            self._bios_pl_synced = False
        return ev

    def reapply_mode(self) -> None:
        """After resume from sleep the EC may come back in its default mode."""
        mode, self._mode = self._mode, None
        if mode:
            try:
                self.dev.set_thermal_mode(mode)
                self._mode = mode
            except (HpBiosError, ValueError, OSError):
                pass
        self.fans.s.last_sent = -1e9

    # ------------------------------------------------------------ loop
    def tick(self, t_cpu, t_gpu, now: float, dt: float) -> list[str]:
        try:
            self.fans.tick(t_cpu, t_gpu, now, dt)
        except (HpBiosError, OSError) as e:
            self.fans.events.append(f"error de ventiladores: {e}")
        if now - self._last_rpm >= 2.0:
            self._last_rpm = now
            try:
                self.fan_rpm = tuple(self.dev.fan_rpm())
            except (HpBiosError, OSError):
                pass
        ev, self.fans.events = self.fans.events, []
        return ev

    def live(self) -> dict:
        c = self.fans.curve
        return {"thermal_mode": self._mode, "fan_mode": self.fans.s.mode,
                "fan_curve": c.name if (c and self.fans.s.mode == "curve") else self.fans.s.mode,
                "fan_rpm": list(self.fan_rpm), "fan_emergency": self.fans.s.emergency,
                "fan_blind": self.fans.s.blind,
                "bios_pl_synced": self._bios_pl_synced}

    def emergency(self) -> None:
        try:
            self.dev.set_max_fan(True)
            self.fans.s.emergency = True
        except (HpBiosError, OSError):
            pass

    def restore(self) -> None:
        try:
            self.fans.restore()
            if self._bios_pl_synced:
                self.dev.reset_cpu_power_limits()
        except (HpBiosError, OSError):
            pass

    def info(self) -> dict:
        d = {"product": self.product, "board": self.board,
             "board_note": KNOWN_BOARDS.get(self.board.upper(), "placa no catalogada (se detecta por BIOS WMI)"),
             "platform": platform.system()}
        try:
            d.update(self.dev.probe())
        except Exception as e:
            d["probe_error"] = str(e)
        d["curves"] = list(self.curves)
        return d

    def close(self, restore: bool = True) -> None:
        if restore:
            self.restore()
        self.dev.close()
