"""HP gaming BIOS WMI interface (OMEN / Victus), as used by OMEN Gaming Hub.

WMI: namespace ``root\\wmi``, method class ``hpqBIntM`` (instance
``ACPI\\PNP0C14\\0_0``), input class ``hpqBDataIn``
{Sign="SECU", Command, CommandType, Size, hpqBData}. The method name encodes
the output size: hpqBIOSInt0 / 4 / 128 / 1024 / 4096. Output has
``rwReturnCode`` and ``Data``.

Command/CommandType values come from the Linux ``hp-wmi`` driver
(drivers/platform/x86/hp/hp-wmi.c) and OmenMon (GeographicCone/OmenMon):

  Command 0x20008 ("GM", gaming):
    0x10 fan count (also re-arms the 120 s user-defined fan timeout)
    0x1A set thermal/performance mode  [0xFF, mode]
    0x21/0x22 GPU power modes [cTGP, PPAB, D-state, slowdown temp]  (NVIDIA-only in practice)
    0x26/0x27 max-fan get/set
    0x28 system design data (byte 3 = thermal policy version)
    0x29 CPU power limits [PL1, PL2, PL4, concurrent]  (0xFF = no change, 0x00 = default)
    0x2D/0x2E fan level get/set (Victus S style, level*100 = rpm, 0 = automatic)
    0x2F fan table [num_fans, ?, (cpu, gpu, dB)...]
  Command 0x00001 legacy, 0x52 = graphics MUX mode query.

IMPORTANT firmware behaviour: after 120 s without a GM fan command the EC
returns the fans to automatic. We re-arm every <=90 s while a custom curve is
active; it also means a crashed rnforge can never leave the fans stuck.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

SIGN = b"SECU"
CMD_GM = 0x20008
CMD_LEGACY = 0x00001

Q_FAN_COUNT = 0x10
Q_FAN_SPEED_LEGACY = 0x11
Q_SET_PERF_MODE = 0x1A
Q_GPU_MODES_GET = 0x21
Q_GPU_MODES_SET = 0x22
Q_MAX_FAN_GET = 0x26
Q_MAX_FAN_SET = 0x27
Q_SYSTEM_DESIGN = 0x28
Q_POWER_LIMITS = 0x29
Q_FAN_LEVEL_GET = 0x2D
Q_FAN_LEVEL_SET = 0x2E
Q_FAN_TABLE = 0x2F
Q_GPU_MUX = 0x52

RC_OK = 0
RC_NAMES = {0: "ok", 2: "firma incorrecta", 3: "comando desconocido", 4: "tipo de comando desconocido",
            5: "parámetros inválidos", 6: "no soportado", -1: "error del transporte"}

KEEPALIVE_S = 90.0            # firmware reverts after 120 s

# Thermal policy versions (system design data byte 3)
THERMAL_MODES = {
    0: {"default": 0x00, "performance": 0x01, "cool": 0x02, "quiet": 0x03},   # V0 / Victus / Victus S
    1: {"default": 0x30, "performance": 0x31, "cool": 0x50},                   # V1 (OMEN 2022+)
}


class HpBiosError(RuntimeError):
    def __init__(self, query: int, rc: int):
        super().__init__(f"BIOS HP 0x{query:02X}: {RC_NAMES.get(rc, rc)}")
        self.rc = rc


# --------------------------------------------------------------------- transports
class Transport:
    def call(self, command: int, ctype: int, data: bytes | None, out_size: int) -> tuple[int, bytes]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class PowerShellCimTransport(Transport):
    """One long-lived PowerShell process doing CIM calls (no pywin32 needed)."""

    SCRIPT = Path(__file__).with_name("hpwmi_server.ps1")

    def __init__(self):
        if sys.platform != "win32":
            raise OSError("solo Windows")
        exe = shutil.which("powershell") or "powershell"
        self.p = subprocess.Popen(
            [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(self.SCRIPT)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.lock = threading.Lock()
        hello = json.loads(self.p.stdout.readline() or "{}")
        if not hello.get("ok"):
            self.close()
            raise OSError(f"interfaz WMI de HP no disponible: {hello.get('error')}")

    def call(self, command, ctype, data, out_size):
        hexin = data.hex() if data else "-"
        with self.lock:
            self.p.stdin.write(f"{command} {ctype} {hexin} {out_size}\n")
            self.p.stdin.flush()
            line = self.p.stdout.readline()
        try:
            r = json.loads(line)
        except ValueError:
            return -1, b""
        return int(r.get("rc", -1)), bytes.fromhex(r.get("data") or "")

    def close(self):
        try:
            self.p.stdin.write("quit\n")
            self.p.stdin.flush()
        except Exception:
            pass
        self.p.terminate()


@dataclass
class FakeEc(Transport):
    """In-memory emulation of a Victus EC, for tests and --sim.

    Emulates the 120 s auto-revert of manual fan levels, the fan table, and
    optionally attaches to a SimMachine so fan speed changes its cooling."""

    fan_table: list[tuple[int, int]] = field(default_factory=lambda: [(20, 22), (30, 33), (40, 44), (48, 52), (55, 57)])
    thermal_policy: int = 0
    machine: object | None = None
    clock: object = time.monotonic
    mode: int = 0x00
    max_fan: bool = False
    levels: list[int] = field(default_factory=lambda: [0, 0])     # 0 = auto
    last_gm: float = 0.0
    pl: list[int] = field(default_factory=lambda: [0, 0, 0, 0])
    calls: list[tuple[int, int, bytes]] = field(default_factory=list)

    def _expire(self) -> None:
        if self.levels != [0, 0] and self.clock() - self.last_gm > 120.0:
            self.levels = [0, 0]

    def auto_level(self) -> list[int]:
        """Stock EC curve (rough): ramps with die temperature."""
        t = 50.0
        if self.machine is not None:
            t = max(self.machine.t_cpu, self.machine.t_gpu)
        frac = min(1.0, max(0.25, (t - 45) / 45))     # same curve as SimMachine._fan_r
        top = self.fan_table[-1]
        return [max(self.fan_table[0][0], int(top[0] * frac)), max(self.fan_table[0][1], int(top[1] * frac))]

    def effective_levels(self) -> list[int]:
        self._expire()
        top = self.fan_table[-1]
        if self.max_fan:
            return [top[0] + 3, top[1] + 3]
        auto = self.auto_level()
        return [lv if lv else auto[i] for i, lv in enumerate(self.levels)]

    def call(self, command, ctype, data, out_size):
        data = data or b""
        self.calls.append((command, ctype, data))
        self._expire()
        if command == CMD_GM:
            self.last_gm = self.clock()
        out = bytearray(out_size)
        if command == CMD_LEGACY and ctype == Q_GPU_MUX:
            return 4, b""                                  # no MUX on Victus 15
        if command != CMD_GM:
            return 3, b""
        if ctype == Q_FAN_COUNT:
            out[0] = 2
        elif ctype == Q_SET_PERF_MODE:
            self.mode = data[1]
            # Like the real EC: a mode switch re-imposes the OEM power table.
            if self.machine is not None:
                oem = {0x01: (45, 50, 60), 0x00: (35, 42, 50), 0x03: (25, 30, 35)}.get(self.mode, (35, 42, 50))
                self.machine.stapm_w, self.machine.slow_w, self.machine.fast_w = oem
        elif ctype == Q_MAX_FAN_GET:
            out[0] = int(self.max_fan)
        elif ctype == Q_MAX_FAN_SET:
            self.max_fan = bool(data[0])
        elif ctype == Q_SYSTEM_DESIGN:
            out[3] = self.thermal_policy
        elif ctype == Q_POWER_LIMITS:
            for i in range(4):
                if data[i] != 0xFF:
                    self.pl[i] = data[i]
        elif ctype == Q_FAN_LEVEL_GET:
            out[0:2] = bytes(self.effective_levels())
        elif ctype == Q_FAN_LEVEL_SET:
            self.levels = [data[0], data[1]]
        elif ctype == Q_FAN_TABLE:
            out[0], out[1] = 2, 0
            for i, (c, g) in enumerate(self.fan_table):
                out[2 + 3 * i: 5 + 3 * i] = bytes([c, g, 30 + 4 * i])
        elif ctype in (Q_GPU_MODES_GET, Q_GPU_MODES_SET):
            return 6, b""                                  # NVIDIA-only feature
        else:
            return 4, b""
        if self.machine is not None:
            self._push_to_machine()
        return 0, bytes(out[:out_size])

    def _push_to_machine(self) -> None:
        if not self.max_fan and self.levels == [0, 0]:
            self.machine.fan_frac = None              # machine's own auto curve
            return
        lv = self.effective_levels()
        top = max(self.fan_table[-1])
        self.machine.fan_frac = min(1.1, max(lv) / top) if top else None


# --------------------------------------------------------------------- client
@dataclass
class FanTable:
    num_fans: int
    entries: list[tuple[int, int, int]]          # (cpu level, gpu level, dB)

    @property
    def max_levels(self) -> tuple[int, int]:
        if not self.entries:
            return (55, 57)
        return (max(e[0] for e in self.entries), max(e[1] for e in self.entries))

    @property
    def min_levels(self) -> tuple[int, int]:
        nz = [e for e in self.entries if e[0] and e[1]]
        if not nz:
            return (20, 20)
        return (min(e[0] for e in nz), min(e[1] for e in nz))


class HpBios:
    def __init__(self, transport: Transport):
        self.t = transport
        self._policy: int | None = None

    def _q(self, ctype: int, data: bytes | None = None, out_size: int = 0, command: int = CMD_GM,
           check: bool = True) -> bytes:
        rc, out = self.t.call(command, ctype, data, out_size)
        if rc != RC_OK and check:
            raise HpBiosError(ctype, rc)
        return out

    # ------------------------------------------------------------- queries
    def system_design(self) -> bytes:
        return self._q(Q_SYSTEM_DESIGN, None, 128)

    def thermal_policy(self) -> int:
        if self._policy is None:
            try:
                self._policy = self.system_design()[3]
            except HpBiosError:
                self._policy = 0
        return self._policy

    def thermal_modes(self) -> dict[str, int]:
        return THERMAL_MODES.get(self.thermal_policy(), THERMAL_MODES[0])

    def set_thermal_mode(self, name: str) -> int:
        modes = self.thermal_modes()
        if name not in modes:
            raise ValueError(f"modo '{name}' no soportado (disponibles: {', '.join(modes)})")
        self.fan_count()                         # what OMEN Hub does first
        self._q(Q_SET_PERF_MODE, bytes([0xFF, modes[name], 0, 0]))
        return modes[name]

    def fan_count(self) -> int:
        """Also re-arms the firmware's 120 s timeout for user-defined fan states."""
        return self._q(Q_FAN_COUNT, bytes(4), 4)[0]

    def fan_table(self) -> FanTable:
        raw = self._q(Q_FAN_TABLE, bytes(4), 128)
        n = raw[0] or 2
        entries = []
        for i in range(2, len(raw) - 2, 3):
            c, g, db = raw[i], raw[i + 1], raw[i + 2]
            if c == 0 and g == 0 and db == 0:
                break
            entries.append((c, g, db))
        return FanTable(n, entries)

    def fan_levels(self) -> tuple[int, int]:
        raw = self._q(Q_FAN_LEVEL_GET, bytes(4), 128)
        return raw[0], raw[1]

    def fan_rpm(self) -> tuple[int, int]:
        c, g = self.fan_levels()
        return c * 100, g * 100

    def set_fan_levels(self, cpu: int, gpu: int) -> None:
        """Levels in units of 100 rpm. 0 = automatic (EC curve)."""
        self.fan_count()
        self.set_max_fan(False)                   # max mode must be cleared explicitly
        self._q(Q_FAN_LEVEL_SET, bytes([cpu & 0xFF, gpu & 0xFF, 0, 0]))

    def set_fans_auto(self) -> None:
        self.set_max_fan(False)
        self._q(Q_FAN_LEVEL_SET, bytes([0, 0, 0, 0]), check=False)

    def max_fan(self) -> bool:
        return bool(self._q(Q_MAX_FAN_GET, bytes(4), 4)[0])

    def set_max_fan(self, on: bool) -> None:
        self._q(Q_MAX_FAN_SET, bytes([1 if on else 0, 0, 0, 0]))

    def set_cpu_power_limits(self, pl1_w: int | None, pl2_w: int | None) -> None:
        """EC/BIOS-side PL1/PL2. On Victus these are the limits the EC keeps
        re-imposing on the SMU; aligning them with rnforge stops the fight."""
        p1 = 0xFF if pl1_w is None else max(0, min(0xFE, int(pl1_w)))
        p2 = 0xFF if pl2_w is None else max(0, min(0xFE, int(pl2_w)))
        if p1 != 0xFF and p2 != 0xFF and p2 < p1:
            raise ValueError("PL2 no puede ser menor que PL1")
        self._q(Q_POWER_LIMITS, bytes([p1, p2, 0xFF, 0xFF]))

    def reset_cpu_power_limits(self) -> None:
        self._q(Q_POWER_LIMITS, bytes([0x00, 0x00, 0xFF, 0xFF]))

    def gpu_mux_supported(self) -> bool:
        rc, _ = self.t.call(CMD_LEGACY, Q_GPU_MUX, None, 4)
        return rc == RC_OK

    def probe(self) -> dict:
        info: dict = {}
        for key, fn in (("thermal_policy", self.thermal_policy), ("fan_count", self.fan_count),
                        ("fan_rpm", self.fan_rpm), ("max_fan", self.max_fan),
                        ("mux", self.gpu_mux_supported)):
            try:
                info[key] = fn()
            except (HpBiosError, ValueError) as e:
                info[key] = f"no soportado ({e})"
        try:
            ft = self.fan_table()
            info["fan_table"] = ft.entries
            info["fan_max_rpm"] = [x * 100 for x in ft.max_levels]
        except HpBiosError as e:
            info["fan_table"] = f"no soportado ({e})"
        info["thermal_modes"] = list(self.thermal_modes())
        return info

    def close(self) -> None:
        self.t.close()
