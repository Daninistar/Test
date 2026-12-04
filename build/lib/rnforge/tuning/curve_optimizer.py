"""Automatic per-core Curve Optimizer search for the 7535HS (6 cores).

Crash-resilient by design. Before each test the journal records
``{"testing": {"core": c, "value": v}}`` and fsyncs it. If the laptop hangs
or reboots during the test (SMU values are volatile: it boots back at stock),
the next ``rnforge tune-co`` run finds the pending entry, records that value
as FAILED for that core and continues from where it left off.

Algorithm
  0. CO=0 on all cores, compute stress references at stock.
  1. Per core (others at 0): walk from the start value towards co_range.lo in
     ``step`` increments. Each value must pass `light` (single-thread boost,
     transitions) and `heavy` (both SMT threads) stress with zero mismatches
     and zero new WHEA/MCE errors. First failure -> last pass is the limit.
     Cores with better CPPC ranking start less aggressive (they already run
     at the top of the V/F curve).
  2. Validation: all cores at their limits simultaneously ('mixed' load).
     On failure, every core backs off one step and validation repeats.
  3. Safety margin (+2 counts, i.e. less negative) is applied to the result,
     because Zen 3+ silicon degrades with time and temperature varies.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from ..hardware.specs import PLATFORM
from ..platform.base import CpuBackend
from ..state import Store, Tuned
from .errors import ErrorMonitor
from .stress import CpuStress, StressResult

log = logging.getLogger("rnforge")


class StressLike(Protocol):
    def calibrate(self) -> None: ...
    def run(self, cores: list[int], seconds: float, mode: str = "light") -> StressResult: ...


class ErrorsLike(Protocol):
    def mark(self) -> None: ...
    def collect(self) -> list: ...


@dataclass
class CoTuneConfig:
    start: int = PLATFORM.cpu.co_sane_start
    floor: int = int(PLATFORM.cpu.co_range.lo)       # -30
    step: int = PLATFORM.cpu.co_step                  # 2
    seconds_per_test: float = 120.0
    validate_seconds: float = 600.0
    margin: int = 2
    max_validation_rounds: int = 6
    cores: list[int] = field(default_factory=lambda: list(range(PLATFORM.cpu.cores)))
    prefcore: dict[int, int] = field(default_factory=dict)   # logical cpu -> CPPC ranking


class CoTuner:
    def __init__(self, cpu: CpuBackend, cfg: CoTuneConfig | None = None, *,
                 stress: StressLike | None = None, errors: ErrorsLike | None = None,
                 journal: Store | None = None, tuned: Tuned | None = None,
                 progress: Callable[[str], None] = print):
        self.cpu = cpu
        self.cfg = cfg or CoTuneConfig()
        self.stress = stress or CpuStress()
        self.errors = errors or ErrorMonitor()
        self.journal = journal or Store("co_tune")
        self.tuned = tuned or Tuned()
        self.say = progress

    # ---------------------------------------------------------------- journal
    def _j(self) -> dict:
        j = self.journal.load()
        j.setdefault("cores", {})
        return j

    def recover(self) -> dict:
        """Convert an unfinished test (= crash/hang) into a recorded failure."""
        j = self._j()
        t = j.get("testing")
        if t:
            c = j["cores"].setdefault(str(t["core"]), {})
            if t.get("phase") == "validate":
                j["validation_failures"] = j.get("validation_failures", 0) + 1
                self.say(f"recuperación: el sistema se colgó durante la validación -> retrocediendo un paso")
            else:
                c["failed"] = t["value"]
                self.say(f"recuperación: el núcleo {t['core']} se colgó con CO {t['value']} -> marcado inestable")
            j["testing"] = None
            self.journal.save(j)
        return j

    def _begin(self, core: int | str, value: int | list, phase: str) -> None:
        j = self._j()
        j["testing"] = {"core": core, "value": value, "phase": phase, "t": time.time()}
        self.journal.save(j)                         # atomic + fsync

    def _end(self) -> dict:
        j = self._j()
        j["testing"] = None
        self.journal.save(j)
        return j

    # ---------------------------------------------------------------- testing
    def _apply(self, values: dict[int, int]) -> None:
        for core in range(PLATFORM.cpu.cores):
            self.cpu.set_co_core(core, values.get(core, 0))

    def _test(self, cores: list[int], seconds: float, modes: tuple[str, ...]) -> tuple[bool, str]:
        self.errors.mark()
        for mode in modes:
            r = self.stress.run(cores, seconds / len(modes), mode)
            if not r.ok:
                return False, f"{mode}: {r.mismatches} errores de cálculo, {r.dead_workers} workers muertos"
            errs = self.errors.collect()
            if errs:
                return False, f"{mode}: {len(errs)} errores HW ({errs[0].source}: {errs[0].text[:80]})"
        return True, "ok"

    def _start_for(self, core: int) -> int:
        start = self.cfg.start
        if self.cfg.prefcore:
            ranks = {c: max(self.cfg.prefcore.get(2 * c, 0), self.cfg.prefcore.get(2 * c + 1, 0))
                     for c in range(PLATFORM.cpu.cores)}
            best = max(ranks.values()) if ranks else 0
            if ranks.get(core) == best and best > 0:
                start = min(0, start + 4)            # best core: start gentler
        return start

    def tune_core(self, core: int) -> int:
        j = self._j()
        rec = j["cores"].setdefault(str(core), {})
        if rec.get("done"):
            return rec["stable"]
        stable = rec.get("stable", 0)
        failed = rec.get("failed")
        v = min(stable - self.cfg.step, self._start_for(core)) if stable else self._start_for(core)
        while v >= self.cfg.floor and (failed is None or v > failed):
            self.say(f"núcleo {core}: probando CO {v} ...")
            self._begin(core, v, "core")
            self._apply({core: v})
            ok, why = self._test([core], self.cfg.seconds_per_test, ("light", "heavy"))
            self._apply({})
            j = self._end()
            rec = j["cores"].setdefault(str(core), {})
            if ok:
                rec["stable"] = stable = v
                self.journal.save(j)
                v -= self.cfg.step
            else:
                rec["failed"] = failed = v
                self.say(f"núcleo {core}: CO {v} INESTABLE ({why})")
                self.journal.save(j)
                break
        # Failed already at the start value: search upwards towards 0.
        if not stable and failed is not None and failed < -self.cfg.step:
            v = failed + self.cfg.step
            while v < 0:
                self.say(f"núcleo {core}: probando CO {v} (búsqueda ascendente) ...")
                self._begin(core, v, "core")
                self._apply({core: v})
                ok, why = self._test([core], self.cfg.seconds_per_test, ("light", "heavy"))
                self._apply({})
                j = self._end()
                rec = j["cores"].setdefault(str(core), {})
                if ok:
                    rec["stable"] = stable = v
                    break
                rec["failed"] = v
                self.journal.save(j)
                v += self.cfg.step
        rec["done"] = True
        rec["stable"] = stable
        self.journal.save(j)
        self.say(f"núcleo {core}: límite estable {stable}")
        return stable

    def validate(self, values: dict[int, int]) -> dict[int, int]:
        j = self._j()
        rounds = j.get("validation_failures", 0)
        values = {c: min(0, v + self.cfg.step * rounds) for c, v in values.items()}
        while rounds <= self.cfg.max_validation_rounds:
            self.say(f"validación conjunta: {values}")
            self._begin("all", [values[c] for c in sorted(values)], "validate")
            self._apply(values)
            ok, why = self._test(sorted(values), self.cfg.validate_seconds, ("mixed", "light"))
            self._apply({})
            j = self._end()
            if ok:
                return values
            rounds += 1
            j["validation_failures"] = rounds
            self.journal.save(j)
            self.say(f"validación falló ({why}) -> todos los núcleos +{self.cfg.step}")
            values = {c: min(0, v + self.cfg.step) for c, v in values.items()}
        return {c: 0 for c in values}

    def run(self) -> list[int]:
        self.recover()
        self._apply({})
        self.say("calculando referencias a stock (CO=0)...")
        self.stress.calibrate()
        limits = {c: self.tune_core(c) for c in self.cfg.cores}
        validated = self.validate(limits)
        final = [min(0, validated.get(c, 0) + self.cfg.margin) for c in range(PLATFORM.cpu.cores)]
        self.tuned.update(co_per_core=final, co_tuned_at=time.time(),
                          co_raw_limits=[limits.get(c, 0) for c in range(PLATFORM.cpu.cores)])
        j = self._j()
        j["finished"] = True
        self.journal.save(j)
        self._apply({c: v for c, v in enumerate(final)})
        self.say(f"Curve Optimizer final (con margen +{self.cfg.margin}): {final}")
        return final


# ----------------------------------------------------------------- simulator
class SimCrash(RuntimeError):
    pass


class SimStress:
    """Drives the SimMachine instead of real silicon (for tests / --sim)."""

    def __init__(self, machine):
        self.m = machine

    def calibrate(self) -> None:
        pass

    def run(self, cores, seconds, mode="light") -> StressResult:
        from ..platform.sim import WORKLOADS
        self.m.workload = WORKLOADS["stress_light" if mode in ("light", "mixed") else "cpu_render"]
        before = self.m.whea_errors
        t = 0.0
        while t < seconds:
            self.m.step(1.0)
            t += 1.0
            if self.m.crashed:
                raise SimCrash("simulated hard hang")
        return StressResult(iterations=int(seconds), mismatches=self.m.whea_errors - before)


class SimErrors:
    def mark(self) -> None:
        pass

    def collect(self) -> list:
        return []
