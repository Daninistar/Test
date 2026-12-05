"""The rnforge daemon: profile switching + adaptive control loop.

Per tick (default 1 s):
  read telemetry -> detect resume-from-sleep -> AC/DC + game detection ->
  (profile change? apply static settings) -> classifier -> arbiter ->
  apply limits (deadband) -> drift enforcement -> safety -> log
"""
from __future__ import annotations

import json
import logging
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..control.arbiter import ArbiterOutput, PowerArbiter
from ..control.workload import Bottleneck, WorkloadClassifier
from ..hardware.specs import PLATFORM
from ..platform.base import CpuPowerSetpoint, CpuTelemetry, GpuTelemetry
from ..platform.factory import Backends
from ..profiles import profiles as P
from ..state import Sentinel, Store, Tuned
from .process_watch import GameWatcher, Match, on_ac_power, throttle_background

log = logging.getLogger("rnforge")

EMERGENCY_TCTL_C = 97.0
EMERGENCY_JUNCTION_C = 108.0
EMERGENCY_HOLD_S = 30.0
STABILITY_CONFIRM_S = 900.0      # 15 min without errors -> risky settings confirmed
DRIFT_TOLERANCE_W = 0.75
REFRESH_EVERY_S = 30.0           # re-assert limits even if unchanged
HEARTBEAT_S = 2.0                # live.json for `rnforge verificar`


@dataclass
class DaemonConfig:
    profile_ac: str = "adaptativo"
    profile_dc: str = "bateria"
    interval_s: float = 1.0
    log_path: Path | None = None
    manage_background: bool = True
    set_gpu_preferences: bool = True


@dataclass
class Status:
    profile: str = ""
    game: str | None = None
    state: str = Bottleneck.IDLE.value
    on_ac: bool | None = None
    safe_mode: str | None = None
    drift_reverts: int = 0
    emergencies: int = 0
    fan_rpm: tuple[int, int] | None = None
    events: list[str] = field(default_factory=list)
    last: ArbiterOutput | None = None
    cpu: CpuTelemetry | None = None
    gpu: GpuTelemetry | None = None

    def event(self, msg: str, now: float) -> None:
        log.info(msg)
        self.events.append(f"[{now:8.1f}] {msg}")
        del self.events[:-50]


class Daemon:
    def __init__(self, backends: Backends, cfg: DaemonConfig | None = None, *,
                 clock=time.monotonic, wall=time.time, sleeper=time.sleep,
                 tuned: Tuned | None = None, sentinel: Sentinel | None = None,
                 games: list[dict] | None = None, ac_probe=on_ac_power, live: Store | None = None):
        self.b = backends
        self.cfg = cfg or DaemonConfig()
        self.clock, self.wall, self.sleeper = clock, wall, sleeper
        self.tuned = tuned or Tuned()
        self.sentinel = sentinel or Sentinel()
        self.watcher = GameWatcher(games if games is not None else P.load_games())
        self.ac_probe = ac_probe
        self.classifier = WorkloadClassifier()
        self.arbiter: PowerArbiter | None = None
        self.profile: dict = {}
        self.static_sp: CpuPowerSetpoint | None = None
        self.status = Status()
        self._match: Match | None = None
        self._last_apply = -1e9
        self._last_wall: float | None = None
        self._emergency_until = -1.0
        self._risky_armed_at: float | None = None
        self._bg_throttled: list[int] = []
        self._warned: set[str] = set()
        self._log_fh = open(self.cfg.log_path, "a", encoding="utf-8") if self.cfg.log_path else None
        self.live = live
        self._last_beat = -1e9

        crashed = self.sentinel.crashed_last_time()
        if crashed:
            self.status.safe_mode = crashed
            self.status.event(f"MODO SEGURO: el sistema se reinició mientras se probaba '{crashed}'. "
                              "Curve Optimizer y undervolt de GPU desactivados hasta `rnforge safe-mode --clear`.",
                              0.0)

    # ------------------------------------------------------------ profiles
    def _wanted_profile(self, on_ac: bool | None) -> tuple[str, dict | None]:
        if self._match and self._match.rule.get("profile") and on_ac is not False:
            return self._match.rule["profile"], self._match.rule
        return (self.cfg.profile_dc if on_ac is False else self.cfg.profile_ac), None

    def apply_profile(self, name: str, rule: dict | None = None, now: float = 0.0) -> None:
        prof, warns = P.resolve(name)
        for w in warns:
            self.status.event(f"aviso perfil {name}: {w}", now)
        self.profile = prof
        self.status.profile = name
        b = self.b
        cpu = prof.get("cpu", {})
        gpu = prof.get("gpu", {})
        risky = []

        # --- Curve Optimizer (volatile; reset by reboot and by S3/S0ix resume)
        if not self.status.safe_mode:
            co = cpu.get("curve_optimizer")
            if co == "tuned":
                co = self.tuned.co
            if isinstance(co, int) and co != 0:
                risky.append("co")
                self._try(lambda: b.cpu.set_co_all(co))
            elif isinstance(co, list):
                risky.append("co")
                for core, v in enumerate(co):
                    self._try(lambda c=core, v=v: b.cpu.set_co_core(c, v))
            igco = cpu.get("igpu_co")
            if igco == "tuned":
                igco = self.tuned.igpu_co
            if isinstance(igco, int) and igco != 0:
                risky.append("igpu_co"); self._try(lambda: b.cpu.set_co_igpu(igco))

        # --- dGPU static settings
        vo = gpu.get("vddgfx_offset_mv")
        if vo == "tuned":
            vo = self.tuned.gpu_vo
        if isinstance(vo, (int, float)) and vo and not self.status.safe_mode:
            risky.append("gpu_vo"); self._try(lambda: b.gpu.set_vddgfx_offset(int(vo)))
        if "sclk_max_mhz" in gpu:
            self._try(lambda: b.gpu.set_sclk_range(None, int(gpu["sclk_max_mhz"])))
        if gpu.get("profile_mode"):
            self._try(lambda: b.gpu.set_profile(gpu["profile_mode"]))
        feats = dict(gpu.get("features", {}))
        if rule and rule.get("features"):
            feats.update(rule["features"])
        if feats:
            self._try(lambda: b.gpu.set_3d_features(feats))

        # --- OS layer
        os_key = "windows" if sys.platform == "win32" else "linux"
        os_prof = prof.get("os", {}).get(os_key, {})
        if os_prof:
            self._try(lambda: b.os.apply(os_prof))

        # --- laptop vendor layer (HP Victus): thermal mode goes BEFORE the SMU
        # limits, because switching the EC mode makes it rewrite STAPM/PPT.
        if b.vendor is not None:
            vsp = P.cpu_setpoint(prof)
            for e in self._try(lambda: b.vendor.apply(prof.get("hp", {}), vsp)) or []:
                self.status.event(e, now)

        # --- power: adaptive or static
        acfg = P.arbiter_config(prof)
        if acfg:
            if rule and rule.get("fps_target"):
                acfg.fps_target = float(rule["fps_target"])
            if self.arbiter is None:
                self.arbiter = PowerArbiter(acfg)
            else:
                self.arbiter.reconfigure(acfg)
            self.static_sp = None
            # static extras still applied once (tctl, time constants)
            sp = P.cpu_setpoint(prof)
            if sp:
                self._try(lambda: b.cpu.apply_power(sp))
        else:
            self.arbiter = None
            self.static_sp = P.cpu_setpoint(prof)
            if self.static_sp:
                self._try(lambda: b.cpu.apply_power(self.static_sp))
            if "power_w" in gpu:
                self._try(lambda: b.gpu.set_power_limit_w(float(gpu["power_w"])))
        self._last_apply = now

        if risky:
            self.sentinel.arm(",".join(risky))
            self._risky_armed_at = now
        self.status.event(f"perfil aplicado: {name}" + (f" (juego: {rule['match'][0]})" if rule else ""), now)

    def _try(self, fn):
        try:
            return fn()
        except Exception as e:  # a single failing knob must never kill the daemon
            log.warning("ajuste fallido: %s", e)
            return None

    # ------------------------------------------------------------ main tick
    def tick(self, dt: float) -> None:
        now = self.clock()
        wall = self.wall()
        b = self.b
        if b.machine is not None:
            b.machine.step(dt)

        cpu = b.cpu.read()
        gpu = b.gpu.read()
        self.status.cpu, self.status.gpu = cpu, gpu

        # resume from sleep: SMU forgets CO + limits after S3/S0ix
        resumed = self._last_wall is not None and wall - self._last_wall > max(10.0, 5 * self.cfg.interval_s)
        self._last_wall = wall

        on_ac = self.ac_probe()
        self.status.on_ac = on_ac
        match = self.watcher.poll(now)
        game_changed = (match.exe if match else None) != (self._match.exe if self._match else None)
        self._match = match
        self.status.game = match.exe if match else None
        want, rule = self._wanted_profile(on_ac)

        if resumed:
            self.status.event("reanudación tras suspensión detectada: reaplicando todo", now)
            if b.vendor is not None:
                self._try(b.vendor.reapply_mode)
        applied_now = False
        if want != self.status.profile or game_changed or resumed:
            self.apply_profile(want, rule, now)
            applied_now = True
            if match and game_changed:
                self._on_game_start(match, now)
            elif not match and game_changed:
                self._on_game_stop(now)

        # adaptive control
        state = self.classifier.update(cpu, gpu, dt)
        self.status.state = state.value
        if now < self._emergency_until:
            pass
        elif self._emergency_until > 0 and self._last_apply < self._emergency_until:
            # emergency hold just ended: restore the profile's limits
            self.status.last = None          # arbiter re-applies on the next tick
            if self.static_sp:
                self._try(lambda: b.cpu.apply_power(self.static_sp))
            gpw = self.profile.get("gpu", {}).get("power_w")
            if not self.arbiter and gpw:
                self._try(lambda: b.gpu.set_power_limit_w(float(gpw)))
            self._last_apply = now
            self.status.event("fin de emergencia térmica: límites restaurados", now)
        elif self.arbiter:
            out = self.arbiter.update(cpu, gpu, state, dt)
            if (self.arbiter.changed_enough(self.status.last, out)
                    or now - self._last_apply >= REFRESH_EVERY_S):
                self._try(lambda: b.cpu.apply_power(out.cpu))
                self._try(lambda: b.gpu.set_power_limit_w(out.gpu_w))
                self._last_apply = now
                self.status.last = out
        elif not applied_now:      # telemetry of this tick predates the new limits
            self._enforce_static(cpu, now)

        self._safety(cpu, gpu, now)
        self._diagnostics(cpu, gpu, state, now)
        if b.vendor is not None:
            for e in self._try(lambda: b.vendor.tick(cpu.tctl_c, gpu.junction_c if gpu.active else None,
                                                     now, dt)) or []:
                self.status.event(e, now)
            self.status.fan_rpm = b.vendor.fan_rpm

        if self._risky_armed_at is not None and now - self._risky_armed_at >= STABILITY_CONFIRM_S:
            self.sentinel.disarm()
            self._risky_armed_at = None
            self.status.event("ajustes de undervolt confirmados estables (15 min)", now)

        if self.live is not None and now - self._last_beat >= HEARTBEAT_S:
            self._last_beat = now
            self._try(lambda: self.live.save(self.snapshot(running=True)))

        if self._log_fh:
            rec = {"t": round(now, 2), "profile": self.status.profile, "state": state.value,
                   "cpu": {k: v for k, v in cpu.to_dict().items() if k not in ("core_v", "core_w")},
                   "gpu": gpu.to_dict(), "fan_rpm": self.status.fan_rpm}
            if self.status.last:
                rec["setpoint"] = {"cpu_w": self.status.last.cpu.stapm_w, "gpu_w": self.status.last.gpu_w,
                                   "budget": self.status.last.budget_w, "notes": self.status.last.notes}
            self._log_fh.write(json.dumps(rec) + "\n")

    def targets(self) -> dict:
        """What the daemon is currently asking the hardware for."""
        if now_emerg := (self._emergency_until > 0 and self.clock() < self._emergency_until):
            return {"cpu_stapm_w": 20.0, "gpu_w": 40.0, "emergency": True}
        if self.arbiter and self.status.last:
            return {"cpu_stapm_w": self.status.last.cpu.stapm_w, "gpu_w": self.status.last.gpu_w,
                    "adaptive": True, "emergency": now_emerg}
        sp = self.static_sp
        return {"cpu_stapm_w": PLATFORM.cpu_limits.stapm_w.clamp(sp.stapm_w) if sp else None,
                "gpu_w": self.profile.get("gpu", {}).get("power_w"), "adaptive": bool(self.arbiter),
                "emergency": now_emerg}

    def snapshot(self, running: bool) -> dict:
        import os
        c, g = self.status.cpu, self.status.gpu
        return {
            "running": running, "pid": os.getpid(), "wall": self.wall(),
            "backends": self.b.describe(), "backend_errors": dict(getattr(self.b, "errors", {}) or {}),
            "cpu_bios": ({"sent": list(self.b.cpu.sent) if self.b.cpu.sent else None,
                          "ok": self.b.cpu.last_ok, "error": self.b.cpu.last_error}
                         if getattr(self.b.cpu, "name", "") == "hp-bios" else None),
            "profile": self.status.profile, "game": self.status.game, "state": self.status.state,
            "on_ac": self.status.on_ac, "safe_mode": self.status.safe_mode,
            "drift_reverts": self.status.drift_reverts, "emergencies": self.status.emergencies,
            "wanted_hp": self.profile.get("hp", {}),
            "target": self.targets(),
            "cpu": {"stapm_limit_w": c.stapm_limit_w, "fast_limit_w": c.fast_limit_w,
                    "slow_limit_w": c.slow_limit_w, "tctl_c": c.tctl_c, "socket_w": c.socket_w} if c else None,
            "gpu": {"active": g.active, "power_w": g.power_w, "junction_c": g.junction_c,
                    "fps": g.fps} if g else None,
            "hp": self.b.vendor.live() if self.b.vendor is not None and hasattr(self.b.vendor, "live") else None,
            "events": self.status.events[-10:],
        }

    def _enforce_static(self, cpu: CpuTelemetry, now: float) -> None:
        """OEM firmware (HP Omen/Victus, Lenovo, ASUS) periodically rewrites
        STAPM/PPT from its own tables. Read back and re-assert."""
        sp = self.static_sp
        if not sp or cpu.stapm_limit_w is None:
            return
        if abs(cpu.stapm_limit_w - PLATFORM.cpu_limits.stapm_w.clamp(sp.stapm_w)) > DRIFT_TOLERANCE_W:
            self.status.drift_reverts += 1
            self.status.event(f"firmware revirtió STAPM a {cpu.stapm_limit_w:.1f} W -> reaplicando "
                              f"{sp.stapm_w} W (#{self.status.drift_reverts})", now)
            self._try(lambda: self.b.cpu.apply_power(sp))
            self._last_apply = now
            if (self.status.drift_reverts == 5 and self.b.vendor is not None
                    and not self.profile.get("hp", {}).get("sync_bios_power_limits")):
                self.status.event("consejo: el EC de HP sigue imponiendo sus límites; prueba "
                                  "`sync_bios_power_limits = true` en la sección [hp] del perfil", now)
        elif now - self._last_apply >= REFRESH_EVERY_S:
            self._try(lambda: self.b.cpu.apply_power(sp))
            self._last_apply = now

    def _safety(self, cpu: CpuTelemetry, gpu: GpuTelemetry, now: float) -> None:
        hot_cpu = cpu.tctl_c is not None and cpu.tctl_c >= EMERGENCY_TCTL_C
        hot_gpu = gpu.active and gpu.junction_c is not None and gpu.junction_c >= EMERGENCY_JUNCTION_C
        if (hot_cpu or hot_gpu) and now >= self._emergency_until:
            self.status.emergencies += 1
            self._emergency_until = now + EMERGENCY_HOLD_S
            self.status.event(f"EMERGENCIA TÉRMICA (Tctl={cpu.tctl_c} Tj={gpu.junction_c}) -> "
                              f"límites mínimos durante {EMERGENCY_HOLD_S:.0f}s", now)
            self._try(lambda: self.b.cpu.apply_power(CpuPowerSetpoint(20, 25, 30, tctl_c=85)))
            self._try(lambda: self.b.gpu.set_power_limit_w(40))
            if self.b.vendor is not None:
                self._try(self.b.vendor.emergency)
            if self.arbiter:
                self.arbiter.thermal.reset(integral=-0.3)

    def _diagnostics(self, cpu, gpu: GpuTelemetry, state, now: float) -> None:
        if self.classifier.vram_spilling and "vram" not in self._warned:
            self._warned.add("vram")
            self.status.event("VRAM >95% de 4 GB: las texturas se desbordarán por PCIe 4.0 x4 "
                              "(solo ~8 GB/s) -> baja 'calidad de texturas' un nivel", now)
        if (gpu.active and (gpu.util_pct or 0) > 50 and gpu.pcie_gen and gpu.pcie_width
                and (gpu.pcie_gen < 4 or gpu.pcie_width < 4) and "pcie" not in self._warned):
            self._warned.add("pcie")
            self.status.event(f"enlace PCIe en Gen{gpu.pcie_gen} x{gpu.pcie_width} bajo carga "
                              "(esperado Gen4 x4): revisa BIOS/ASPM", now)

    # ------------------------------------------------------------ game hooks
    def _on_game_start(self, m: Match, now: float) -> None:
        pref = m.rule.get("gpu")
        if pref and m.path and self.cfg.set_gpu_preferences:
            self._try(lambda: self.b.os.set_gpu_preference(m.path, pref))
        if self.cfg.manage_background:
            pids = self.watcher.background_pids(exclude=m.pid)
            n = throttle_background(pids, True)
            self._bg_throttled = pids
            if n:
                self.status.event(f"{n} procesos en segundo plano -> EcoQoS/baja prioridad", now)

    def _on_game_stop(self, now: float) -> None:
        if self._bg_throttled:
            throttle_background(self._bg_throttled, False)
            self._bg_throttled = []

    # ------------------------------------------------------------ run loop
    def run(self, duration_s: float | None = None, on_tick=None) -> None:
        start = self.clock()
        last = start
        try:
            while duration_s is None or self.clock() - start < duration_s:
                t0 = self.clock()
                dt = max(1e-3, t0 - last) if t0 != last else self.cfg.interval_s
                last = t0
                self.tick(dt)
                if on_tick:
                    on_tick(self)
                spent = self.clock() - t0
                self.sleeper(max(0.0, self.cfg.interval_s - spent))
        finally:
            self._on_game_stop(self.clock())
            if self._log_fh:
                self._log_fh.flush()

    def shutdown(self) -> None:
        """Hand control back to the firmware (fans auto, BIOS limits default)."""
        self._on_game_stop(self.clock())
        if self.b.vendor is not None:
            self._try(self.b.vendor.restore)
        if self.live is not None:
            self._try(lambda: self.live.save(self.snapshot(running=False)))
        if self._log_fh:
            self._log_fh.close()
            self._log_fh = None
