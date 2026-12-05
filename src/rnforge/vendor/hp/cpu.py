"""CPU power limits through HP's own BIOS WMI interface (no WinRing0).

When RyzenAdj cannot reach the SMU (on Windows it needs the WinRing0 driver,
which Defender / the vulnerable-driver blocklist reject), the Victus EC can
still be asked for PL1/PL2 the same way OMEN Gaming Hub does. Telemetry comes
from the read-only backend; the chip's real STAPM cannot be read back, so
`verificar` reports these as *sent*, not *confirmed*.
"""
from __future__ import annotations

import time

from ...hardware.specs import PLATFORM
from ...platform.base import CpuBackend, CpuPowerSetpoint, CpuTelemetry
from .bios import HpBiosError

MIN_INTERVAL_S = 5.0      # EC writes go through PowerShell/WMI: don't spam them
MIN_STEP_W = 2
REFRESH_S = 60.0


class HpBiosCpu(CpuBackend):
    name = "hp-bios"

    def __init__(self, inner: CpuBackend, dev, clock=time.monotonic):
        self.inner, self.dev, self.clock = inner, dev, clock
        self.sent: tuple[int, int] | None = None
        self.last_ok: bool | None = None
        self.last_error: str | None = None
        self._t = -1e9

    def read(self) -> CpuTelemetry:
        return self.inner.read()

    def apply_power(self, sp: CpuPowerSetpoint) -> dict[str, int]:
        lim = PLATFORM.cpu_limits
        pl1 = int(round(lim.stapm_w.clamp(sp.stapm_w)))
        pl2 = max(pl1, int(round(lim.fast_w.clamp(sp.fast_w))))
        now = self.clock()
        if self.sent is not None:
            same = (pl1, pl2) == self.sent
            small = max(abs(pl1 - self.sent[0]), abs(pl2 - self.sent[1])) < MIN_STEP_W
            if (same and now - self._t < REFRESH_S) or (small and now - self._t < MIN_INTERVAL_S):
                return {"pl": 0}
        try:
            self.dev.set_cpu_power_limits(pl1, pl2)
            self.sent, self.last_ok, self.last_error = (pl1, pl2), True, None
            self._t = now
            return {"pl": 0}
        except (HpBiosError, ValueError, OSError) as e:
            self.last_ok, self.last_error = False, str(e)
            self._t = now
            return {"pl": -1}

    def restore(self) -> None:
        """Back to the EC's own table, only if this process changed it."""
        if self.sent is not None:
            try:
                self.dev.reset_cpu_power_limits()
            except (HpBiosError, OSError):
                pass
            self.sent = None

    def close(self) -> None:
        self.inner.close()
