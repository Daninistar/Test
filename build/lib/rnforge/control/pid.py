"""PID controller with derivative-on-measurement, conditional-integration
anti-windup and output clamping. Small and dependency free."""
from __future__ import annotations


class PID:
    def __init__(self, kp: float, ki: float, kd: float = 0.0,
                 out_min: float = float("-inf"), out_max: float = float("inf"),
                 setpoint: float = 0.0):
        self.kp, self.ki, self.kd = kp, ki, kd
        self.out_min, self.out_max = out_min, out_max
        self.setpoint = setpoint
        self.integral = 0.0
        self._last_meas: float | None = None
        self.output = 0.0

    def reset(self, integral: float = 0.0) -> None:
        self.integral = integral
        self._last_meas = None

    def update(self, measurement: float, dt: float) -> float:
        if dt <= 0:
            return self.output
        err = self.setpoint - measurement
        d = 0.0
        if self._last_meas is not None and self.kd:
            d = -(measurement - self._last_meas) / dt
        self._last_meas = measurement
        p = self.kp * err
        tentative_i = self.integral + self.ki * err * dt
        out = p + tentative_i + self.kd * d
        # Conditional integration: only integrate if it does not push further
        # into saturation.
        if (out > self.out_max and err > 0) or (out < self.out_min and err < 0):
            out = p + self.integral + self.kd * d
        else:
            self.integral = tentative_i
        self.output = max(self.out_min, min(self.out_max, out))
        return self.output


class SlewLimiter:
    """Limits how fast a value may change (units per second)."""

    def __init__(self, rate_up: float, rate_down: float, value: float):
        self.up, self.down, self.value = rate_up, rate_down, value

    def update(self, target: float, dt: float) -> float:
        delta = target - self.value
        delta = min(delta, self.up * dt) if delta > 0 else max(delta, -self.down * dt)
        self.value += delta
        return self.value


class Ema:
    def __init__(self, tau_s: float, value: float | None = None):
        self.tau, self.value = tau_s, value

    def update(self, x: float, dt: float) -> float:
        if self.value is None:
            self.value = x
        else:
            a = min(1.0, dt / max(self.tau, 1e-6))
            self.value += (x - self.value) * a
        return self.value
