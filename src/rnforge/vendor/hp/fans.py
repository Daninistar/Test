"""Custom fan curves for the Victus 15 (two fans: CPU side and GPU side,
one shared heat-pipe assembly).

* Each fan follows max(own die temp, other die temp - coupling): the pipes are
  shared, so a hot GPU also heats the CPU side and vice versa.
* Hysteresis: fans only slow down once the temperature has fallen
  ``hysteresis_c`` below the point that raised them (no pumping/"breathing").
* Slew limits in %/s: ramps that the ear does not notice.
* Level 0 means "automatic" to the HP EC, so the minimum commanded level is the
  lowest non-zero entry of the BIOS fan table.
* Keep-alive every <= 90 s (the EC drops manual fans after 120 s).
* Emergency: Tctl >= 95 C or GPU hotspot >= 105 C -> BIOS max-fan mode until
  10 C below.
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .bios import KEEPALIVE_S, FanTable

CURVES_FILE = Path(__file__).resolve().parents[2] / "profiles" / "builtin" / "fan_curves.toml"


@dataclass
class FanCurve:
    name: str
    cpu: list[tuple[float, float]]
    gpu: list[tuple[float, float]]
    coupling_c: float = 8.0
    hysteresis_c: float = 4.0
    slew_up_pct_s: float = 8.0
    slew_down_pct_s: float = 3.0

    @staticmethod
    def interp(points: list[tuple[float, float]], t: float) -> float:
        pts = sorted(points)
        if t <= pts[0][0]:
            return pts[0][1]
        for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
            if t <= t1:
                return p0 + (p1 - p0) * (t - t0) / (t1 - t0)
        return pts[-1][1]


def load_curves(extra: Path | None = None) -> dict[str, FanCurve]:
    out: dict[str, FanCurve] = {}
    for f in [CURVES_FILE] + ([extra] if extra and extra.exists() else []):
        data = tomllib.loads(f.read_text(encoding="utf-8"))
        for name, c in data.get("curve", {}).items():
            out[name] = FanCurve(name=name, cpu=[tuple(p) for p in c["cpu"]], gpu=[tuple(p) for p in c["gpu"]],
                                 **{k: c[k] for k in ("coupling_c", "hysteresis_c", "slew_up_pct_s",
                                                      "slew_down_pct_s") if k in c})
    return out


@dataclass
class FanState:
    mode: str = "auto"            # auto | max | curve
    pct: list[float] = field(default_factory=lambda: [0.0, 0.0])
    levels: tuple[int, int] = (0, 0)
    last_sent: float = -1e9
    emergency: bool = False
    blind: bool = False           # no CPU temperature: curve suspended, firmware in charge


class FanController:
    EMERGENCY_CPU_C = 95.0
    EMERGENCY_GPU_C = 105.0
    EMERGENCY_EXIT_DELTA = 10.0
    MIN_RESEND_S = 2.0

    def __init__(self, dev, table: FanTable | None = None):
        """dev: HpBios or HpWmiSysfs (same fan methods)."""
        self.dev = dev
        self.table = table or FanTable(2, [])
        self.curve: FanCurve | None = None
        self.s = FanState()
        self.events: list[str] = []

    def set_mode(self, mode: str, curve: FanCurve | None = None) -> None:
        if mode == "curve" and curve is None:
            raise ValueError("falta la curva")
        self.curve = curve
        prev = self.s.mode
        self.s.mode = mode
        if mode == "auto":
            self.dev.set_fans_auto()
            self.s.levels = (0, 0)
        elif mode == "max":
            self.dev.set_max_fan(True)
        elif prev == "max":
            self.dev.set_max_fan(False)
        self.s.last_sent = -1e9          # force a send on next tick

    def _to_level(self, pct: float, fan: int) -> int:
        lo, hi = self.table.min_levels[fan], self.table.max_levels[fan]
        return int(round(lo + max(0.0, min(100.0, pct)) / 100.0 * (hi - lo)))

    def tick(self, t_cpu: float | None, t_gpu: float | None, now: float, dt: float) -> None:
        s = self.s
        # Never drive the fans blind: without the CPU temperature (no RyzenAdj /
        # SMU access) a custom curve could keep them slow while the chip cooks,
        # and our emergency path could not fire. Hand control to the EC, which
        # reads the real sensors, until the temperature comes back.
        if t_cpu is None and s.mode == "curve" and not s.emergency:
            if not s.blind:
                s.blind = True
                self.dev.set_fans_auto()
                s.levels = (0, 0)
                self.events.append("sin temperatura de la CPU: la curva se suspende y los ventiladores "
                                   "quedan en automático de HP")
            return
        if s.blind:
            s.blind = False
            s.last_sent = -1e9
            self.events.append("temperatura de la CPU disponible: curva de ventiladores reactivada")
        tc = t_cpu if t_cpu is not None else 50.0
        tg = t_gpu if t_gpu is not None else tc - 10.0

        # ---- emergency path (works in every mode)
        hot = tc >= self.EMERGENCY_CPU_C or tg >= self.EMERGENCY_GPU_C
        cooled = (tc < self.EMERGENCY_CPU_C - self.EMERGENCY_EXIT_DELTA
                  and tg < self.EMERGENCY_GPU_C - self.EMERGENCY_EXIT_DELTA)
        if hot and not s.emergency:
            s.emergency = True
            self.dev.set_max_fan(True)
            self.events.append(f"ventiladores al MÁXIMO por temperatura (CPU {tc:.0f}°C, GPU {tg:.0f}°C)")
            return
        if s.emergency:
            if not cooled:
                if now - s.last_sent >= KEEPALIVE_S:
                    self.dev.set_max_fan(True)
                    s.last_sent = now
                return
            s.emergency = False
            self.events.append("temperatura normalizada: ventiladores vuelven a su modo")
            if s.mode != "max":
                self.dev.set_max_fan(False)
            s.last_sent = -1e9

        if s.mode == "auto":
            return
        if s.mode == "max":
            if now - s.last_sent >= KEEPALIVE_S:
                self.dev.set_max_fan(True)
                s.last_sent = now
            return

        # ---- curve
        c = self.curve
        temps = (max(tc, tg - c.coupling_c), max(tg, tc - c.coupling_c))
        for i, (pts, t) in enumerate(((c.cpu, temps[0]), (c.gpu, temps[1]))):
            up = c.interp(pts, t)
            down = c.interp(pts, t + c.hysteresis_c)
            cur = s.pct[i]
            if up > cur:
                s.pct[i] = min(up, cur + c.slew_up_pct_s * dt)
            elif down < cur:
                s.pct[i] = max(down, cur - c.slew_down_pct_s * dt)
        levels = (self._to_level(s.pct[0], 0), self._to_level(s.pct[1], 1))
        changed = levels != s.levels and now - s.last_sent >= self.MIN_RESEND_S
        if changed or now - s.last_sent >= KEEPALIVE_S:
            self.dev.set_fan_levels(*levels)
            s.levels = levels
            s.last_sent = now

    def restore(self) -> None:
        """Back to firmware control, but only if *this* process took it: a short
        command (status, hp info) must not undo the fans of a running daemon."""
        if (self.s.mode == "auto" or self.s.blind) and not self.s.emergency:
            self.s = FanState(mode=self.s.mode)
            return
        try:
            self.dev.set_fans_auto()
        finally:
            self.s = FanState()
