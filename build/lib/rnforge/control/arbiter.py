"""Adaptive CPU<->GPU power arbiter (a software "SmartShift").

In a thin laptop the 7535HS and the RX 6550M share heat-pipes, so watts spent
on the side that is *not* the bottleneck only heat up the side that is. Every
tick the arbiter:

1. Thermal loop  - a PID on the worst normalised temperature margin scales the
   combined chassis budget (keeps Tctl / GPU hotspot at target instead of
   bouncing off the 95 C / 110 C throttle points).
2. Bottleneck    - shifts budget to the limiting device. The non-limiting
   device gets "what it is using + headroom", never less than its floor.
3. FPS efficiency (optional) - with an FPS target, a second PID lowers the
   total budget while FPS stays above target: same frames, fewer watts, less
   fan noise.
4. Slew limiting - limits move at most N W/s, avoiding SMU churn and audible
   fan steps.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .pid import PID, SlewLimiter
from .workload import Bottleneck
from ..platform.base import CpuPowerSetpoint, CpuTelemetry, GpuTelemetry


@dataclass
class ArbiterConfig:
    total_budget_w: float = 110.0          # sustained CPU+GPU the chassis can cool
    cpu_min_w: float = 15.0
    cpu_max_w: float = 54.0
    gpu_min_w: float = 35.0
    gpu_max_w: float = 80.0
    cpu_temp_target_c: float = 88.0
    gpu_temp_target_c: float = 95.0        # junction/hotspot
    fps_target: float | None = None
    fps_band: float = 0.04                 # +-4% dead band around the target
    slow_ratio: float = 1.15
    fast_ratio: float = 1.35
    headroom_w: float = 4.0
    idle_cpu_w: float = 15.0
    light_cpu_w: float = 25.0
    slew_up_w_s: float = 4.0
    slew_down_w_s: float = 8.0
    min_change_w: float = 1.0              # deadband before re-applying


@dataclass
class ArbiterOutput:
    cpu: CpuPowerSetpoint
    gpu_w: float
    budget_w: float
    thermal_scale: float
    fps_scale: float
    state: str
    notes: list[str] = field(default_factory=list)


class PowerArbiter:
    def __init__(self, cfg: ArbiterConfig):
        self.cfg = cfg
        # output = scale on the total budget (0.5 .. 1.0)
        self.thermal = PID(kp=0.03, ki=0.004, out_min=-0.5, out_max=0.0, setpoint=0.0)
        self.fps = PID(kp=0.010, ki=0.004, out_min=-0.55, out_max=0.0, setpoint=0.0)
        self.cpu_slew = SlewLimiter(cfg.slew_up_w_s, cfg.slew_down_w_s, cfg.cpu_max_w * 0.7)
        self.gpu_slew = SlewLimiter(cfg.slew_up_w_s, cfg.slew_down_w_s, cfg.gpu_max_w)
        self.last: ArbiterOutput | None = None

    def reconfigure(self, cfg: ArbiterConfig) -> None:
        self.cfg = cfg
        self.cpu_slew.up, self.cpu_slew.down = cfg.slew_up_w_s, cfg.slew_down_w_s
        self.gpu_slew.up, self.gpu_slew.down = cfg.slew_up_w_s, cfg.slew_down_w_s
        self.fps.reset()

    def _thermal_error(self, cpu: CpuTelemetry, gpu: GpuTelemetry) -> float:
        c = self.cfg
        errs = []
        if cpu.tctl_c is not None:
            errs.append(cpu.tctl_c - c.cpu_temp_target_c)
        if gpu.active and gpu.junction_c is not None:
            errs.append(gpu.junction_c - c.gpu_temp_target_c)
        # positive = too hot. Negative error -> PID integrates back up to 0.
        return max(errs) if errs else -10.0

    def update(self, cpu: CpuTelemetry, gpu: GpuTelemetry, state: Bottleneck,
               dt: float) -> ArbiterOutput:
        c = self.cfg
        notes: list[str] = []
        t_scale = 1.0 + self.thermal.update(self._thermal_error(cpu, gpu), dt)

        f_scale = 1.0
        if c.fps_target and gpu.fps:
            # error in relative units, with a dead band so we don't hunt
            rel = (gpu.fps - c.fps_target) / c.fps_target
            if abs(rel) < c.fps_band:
                rel = 0.0
            # measurement > 0 (FPS above target) drives the output negative,
            # i.e. shrinks the budget; below target it integrates back to 0.
            f_scale = 1.0 + self.fps.update(rel * 100, dt)
        else:
            self.fps.reset()

        budget = c.total_budget_w * t_scale * f_scale
        cpu_used = cpu.socket_w or cpu.stapm_value_w or c.cpu_min_w
        gpu_used = gpu.power_w or c.gpu_min_w

        if state == Bottleneck.IDLE:
            cpu_t, gpu_t = c.idle_cpu_w, c.gpu_min_w
        elif state == Bottleneck.LIGHT:
            cpu_t, gpu_t = c.light_cpu_w, c.gpu_min_w
        elif state == Bottleneck.CPU_ONLY:
            cpu_t, gpu_t = c.cpu_max_w, c.gpu_min_w
        elif state == Bottleneck.GPU:
            cpu_t = cpu_used + c.headroom_w * 2      # CPU only needs to keep feeding frames
            gpu_t = budget - cpu_t
        elif state == Bottleneck.CPU:
            gpu_t = gpu_used + c.headroom_w * 2
            cpu_t = budget - gpu_t
        elif state == Bottleneck.CAPPED:
            # frame cap reached: give each side what it uses + headroom only
            cpu_t, gpu_t = cpu_used + c.headroom_w, gpu_used + c.headroom_w
        else:  # BALANCED: split proportionally to measured demand
            total_used = max(1.0, cpu_used + gpu_used)
            cpu_t = budget * cpu_used / total_used
            gpu_t = budget - cpu_t

        cpu_t = min(max(cpu_t, c.cpu_min_w), c.cpu_max_w)
        gpu_t = min(max(gpu_t, c.gpu_min_w), c.gpu_max_w)
        # never exceed the (thermally scaled) budget combined
        over = cpu_t + gpu_t - budget
        if over > 0 and state not in (Bottleneck.IDLE, Bottleneck.LIGHT):
            if state == Bottleneck.CPU:
                gpu_t = max(c.gpu_min_w, gpu_t - over)
            else:
                cpu_t = max(c.cpu_min_w, cpu_t - over)
            notes.append(f"budget-capped by {over:.1f} W")
        if t_scale < 0.97:
            notes.append(f"thermal limiting x{t_scale:.2f}")
        if f_scale < 0.97:
            notes.append(f"fps-efficiency x{f_scale:.2f}")

        cpu_w = self.cpu_slew.update(cpu_t, dt)
        gpu_w = self.gpu_slew.update(gpu_t, dt)
        sp = CpuPowerSetpoint(stapm_w=round(cpu_w, 1),
                              slow_w=round(min(c.cpu_max_w * c.slow_ratio, cpu_w * c.slow_ratio), 1),
                              fast_w=round(min(c.cpu_max_w * c.fast_ratio, cpu_w * c.fast_ratio), 1))
        out = ArbiterOutput(sp, round(gpu_w, 1), round(budget, 1), round(t_scale, 3),
                            round(f_scale, 3), state.value, notes)
        self.last = out
        return out

    def changed_enough(self, prev: ArbiterOutput | None, new: ArbiterOutput) -> bool:
        if prev is None:
            return True
        d = self.cfg.min_change_w
        return (abs(prev.cpu.stapm_w - new.cpu.stapm_w) >= d
                or abs(prev.gpu_w - new.gpu_w) >= d)
