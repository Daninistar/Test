"""Windows OS-level tuning.

* powercfg: CPPC2 Energy Performance Preference, boost mode, core parking,
  min/max processor state, PCIe ASPM, and AMD "Switchable Dynamic Graphics".
  Values are written to the *active* scheme for AC and DC separately.
* Per-app GPU preference (registry ``UserGpuPreferences``): games -> RX 6550M,
  video/streaming/browser -> Radeon 660M. Navi 24 has NO hardware encoder and
  no AV1 decode, so OBS/Discord/browsers are strictly better on the iGPU's
  VCN 3.1 and it keeps the dGPU free (and asleep when not gaming).
* EcoQoS ("Efficiency mode") for background processes while a game runs: on a
  power-limited 35-54 W APU every watt a launcher/browser burns is a watt the
  game's main thread does not get.
"""
from __future__ import annotations

import ctypes
import re
import subprocess
import sys

from .base import OsTuner

SUB_PROCESSOR = "54533251-82be-4824-96c1-47b60b740d00"
SUB_PCIEXPRESS = "501a4d13-42af-4429-9fd1-a8218c268e20"
SUB_SWITCHABLE = "e276e160-7cb0-43c6-b20b-73f5dce39954"

SETTINGS = {
    # name: (subgroup, setting guid)
    "boost_mode": (SUB_PROCESSOR, "be337238-0d82-4146-a960-4f3749d470c7"),
    "epp": (SUB_PROCESSOR, "36687f9e-e3a5-4dbf-b1dc-15eb381c6863"),
    "core_parking_min": (SUB_PROCESSOR, "0cc5b647-c1df-4637-891a-dec35c318583"),
    "proc_max": (SUB_PROCESSOR, "bc5038f7-23e0-4960-96da-33abaf5935ec"),
    "proc_min": (SUB_PROCESSOR, "893dee8e-2bef-41e0-89c6-b55d0929964c"),
    "autonomous": (SUB_PROCESSOR, "8baa4a8a-14c6-4451-8e8b-14bdbd197537"),
    "pcie_aspm": (SUB_PCIEXPRESS, "ee12f906-d277-404b-b6da-e5fa1a576df5"),
    "switchable_gfx": (SUB_SWITCHABLE, "a1662ab2-9d34-4e53-ba8b-2639b9e20857"),
}

BOOST_MODES = {
    "disabled": 0, "enabled": 1, "aggressive": 2, "efficient": 3,
    "efficient_aggressive": 4, "aggressive_at_guaranteed": 5,
    "efficient_aggressive_at_guaranteed": 6,
}
ASPM = {"off": 0, "moderate": 1, "max": 2}
SWITCHABLE = {"force_power_saving": 0, "optimize_power": 1, "optimize_performance": 2,
              "max_performance": 3}

GPU_PREF = {"auto": 0, "power_saving": 1, "high_performance": 2}
GPU_PREF_KEY = r"Software\Microsoft\DirectX\UserGpuPreferences"


def _run(args: list[str]) -> str:
    return subprocess.run(args, capture_output=True, text=True, check=False,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout


def _query(sub: str, guid: str) -> tuple[int, int] | None:
    out = _run(["powercfg", "/query", "SCHEME_CURRENT", sub, guid])
    # Locale independent: the last two hex numbers are AC then DC indices.
    vals = re.findall(r":\s*(0x[0-9a-fA-F]+)\s*$", out, re.M)
    if len(vals) < 2:
        return None
    return int(vals[-2], 16), int(vals[-1], 16)


def _set(sub: str, guid: str, ac: int | None, dc: int | None) -> bool:
    ok = True
    if ac is not None:
        ok &= subprocess.call(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", sub, guid, str(ac)]) == 0
    if dc is not None:
        ok &= subprocess.call(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", sub, guid, str(dc)]) == 0
    return ok


def _translate(name: str, v):
    if isinstance(v, int):
        return v
    table = {"boost_mode": BOOST_MODES, "pcie_aspm": ASPM, "switchable_gfx": SWITCHABLE}.get(name, {})
    if v in table:
        return table[v]
    if isinstance(v, bool):
        return int(v)
    raise ValueError(f"invalid value {v!r} for {name}")


class WindowsOsTuner(OsTuner):
    name = "windows-powercfg"

    def snapshot(self) -> dict:
        snap = {}
        for name, (sub, guid) in SETTINGS.items():
            if (q := _query(sub, guid)) is not None:
                snap[name] = list(q)
        return snap

    def restore(self, snap: dict) -> None:
        for name, (ac, dc) in snap.items():
            if name in SETTINGS:
                _set(*SETTINGS[name], ac, dc)
        subprocess.call(["powercfg", "/setactive", "SCHEME_CURRENT"])

    def apply(self, os_profile: dict) -> dict:
        """os_profile keys: <setting> or <setting>_ac / <setting>_dc."""
        res = {}
        for name, (sub, guid) in SETTINGS.items():
            both = os_profile.get(name)
            ac = os_profile.get(f"{name}_ac", both)
            dc = os_profile.get(f"{name}_dc", both)
            if ac is None and dc is None:
                continue
            res[name] = _set(sub, guid,
                             _translate(name, ac) if ac is not None else None,
                             _translate(name, dc) if dc is not None else None)
        if res:
            subprocess.call(["powercfg", "/setactive", "SCHEME_CURRENT"])
        if os_profile.get("game_mode") is not None:
            res["game_mode"] = self._reg_dword(r"Software\Microsoft\GameBar", "AutoGameModeEnabled",
                                               int(bool(os_profile["game_mode"])), hkcu=True)
        if os_profile.get("hags") is not None:   # needs reboot
            res["hags"] = self._reg_dword(r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers",
                                          "HwSchMode", 2 if os_profile["hags"] else 1, hkcu=False)
        return res

    @staticmethod
    def _reg_dword(path: str, name: str, value: int, hkcu: bool) -> bool:
        import winreg
        root = winreg.HKEY_CURRENT_USER if hkcu else winreg.HKEY_LOCAL_MACHINE
        try:
            with winreg.CreateKeyEx(root, path, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, value)
            return True
        except OSError:
            return False

    def set_gpu_preference(self, exe_path: str, pref: str) -> bool:
        import winreg
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, GPU_PREF_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, exe_path, 0, winreg.REG_SZ, f"GpuPreference={GPU_PREF[pref]};")
            return True
        except OSError:
            return False


# ----------------------------------------------------------------- EcoQoS
class _PowerThrottlingState(ctypes.Structure):
    _fields_ = [("Version", ctypes.c_ulong), ("ControlMask", ctypes.c_ulong),
                ("StateMask", ctypes.c_ulong)]


PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
ProcessPowerThrottling = 4
PROCESS_SET_INFORMATION = 0x0200
BELOW_NORMAL_PRIORITY_CLASS = 0x4000
NORMAL_PRIORITY_CLASS = 0x20


def set_ecoqos(pid: int, enable: bool) -> bool:
    """Put a process into (or out of) Windows 11 EcoQoS 'Efficiency mode'."""
    if sys.platform != "win32":
        return False
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(PROCESS_SET_INFORMATION, False, pid)
    if not h:
        return False
    try:
        st = _PowerThrottlingState(1, PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
                                   PROCESS_POWER_THROTTLING_EXECUTION_SPEED if enable else 0)
        ok = k32.SetProcessInformation(h, ProcessPowerThrottling, ctypes.byref(st), ctypes.sizeof(st))
        k32.SetPriorityClass(h, BELOW_NORMAL_PRIORITY_CLASS if enable else NORMAL_PRIORITY_CLASS)
        return bool(ok)
    finally:
        k32.CloseHandle(h)


def foreground_pid() -> int | None:
    if sys.platform != "win32":
        return None
    u32 = ctypes.windll.user32
    hwnd = u32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = ctypes.c_ulong()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value or None
