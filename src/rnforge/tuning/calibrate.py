"""Chassis calibration: measure how many combined watts THIS laptop can
dissipate in steady state, so the adaptive profile's `total_budget_w` is
grounded in reality rather than a spec-sheet guess.

Method: ramp combined CPU+GPU load, holding each power level until
temperatures settle (dT/dt < 0.5 C/min), record steady-state temperature per
level, and fit T_ss = T_amb + R_th * P. The sustainable budget is the power at
which the hottest die reaches its target temperature.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class CalPoint:
    watts: float
    t_cpu: float
    t_gpu: float


def fit_budget(points: list[CalPoint], cpu_target: float = 88.0, gpu_target: float = 95.0) -> dict:
    """Least-squares fit of T = a + r*P for each die; returns the sustainable
    total power at which the first die hits its target."""
    if len(points) < 2:
        raise ValueError("se necesitan al menos 2 puntos")
    n = len(points)
    xs = [p.watts for p in points]
    mx = sum(xs) / n
    sxx = sum((x - mx) ** 2 for x in xs) or 1e-9
    out = {}
    for name, ys, tgt in (("cpu", [p.t_cpu for p in points], cpu_target),
                          ("gpu", [p.t_gpu for p in points], gpu_target)):
        my = sum(ys) / n
        r = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
        a = my - r * mx
        out[name] = {"r_k_per_w": round(r, 4), "t0_c": round(a, 1),
                     "budget_w": round((tgt - a) / r, 1) if r > 0 else None}
    budgets = [v["budget_w"] for v in out.values() if v["budget_w"]]
    out["total_budget_w"] = round(min(budgets), 1) if budgets else None
    return out


def run_sim_calibration(levels=(50, 70, 90, 110), settle_s: int = 900) -> dict:
    """Calibration against the simulator (the real-hardware variant drives the
    same loop with the stress runners; see `rnforge calibrate`)."""
    from ..platform.sim import SimMachine, Workload
    pts = []
    for w in levels:
        m = SimMachine()
        m.workload = Workload("cal", cpu_ms=0, gpu_ms=20, bg_threads=1.0, vram_mb=1000)
        m.gpu_power_limit_w = max(30.0, w - 35)
        m.stapm_w = m.slow_w = m.fast_w = min(54.0, w - m.gpu_power_limit_w)
        for _ in range(settle_s):
            m.step(1.0)
        pts.append(CalPoint(m.cpu_w + m.gpu_w, m.t_cpu, m.t_gpu))
    return fit_budget(pts)
