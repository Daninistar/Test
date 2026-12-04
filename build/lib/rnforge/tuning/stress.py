"""Self-verifying CPU stress workloads, pinned per core.

Each kernel is deterministic: results are compared against references
computed at stock settings, so *silent* computation errors (the typical
symptom of a too-aggressive Curve Optimizer) are caught, not only crashes.

Modes:
  light  - short bursts + random idle gaps on ONE thread of the core. Lets the
           core reach its top single-core boost (4.55 GHz) and exercises the
           V/F transitions: where Zen 3+ CO instability usually hides.
  heavy  - continuous load on both SMT threads (numpy FMA/AVX2 if available).
  mixed  - alternates both.
"""
from __future__ import annotations

import hashlib
import math
import multiprocessing as mp
import os
import random
import time
from dataclasses import dataclass

from ..hardware.specs import logical_cpus_of_core

N_SEEDS = 8


def k_hash(seed: int) -> str:
    h = seed.to_bytes(8, "little")
    for _ in range(15000):
        h = hashlib.sha256(h).digest()
    return h.hex()


def k_float(seed: int) -> float:
    x = 1.0 + seed * 1e-3
    acc = 0.0
    for i in range(60000):
        x = math.fma(x, 1.0000001, 1e-7) if hasattr(math, "fma") else x * 1.0000001 + 1e-7
        acc += math.sin(x) * math.sqrt(x + i)
    return acc


def k_numpy(seed: int):
    try:
        import numpy as np
    except ImportError:
        return None
    rng = np.random.default_rng(seed)
    a = rng.standard_normal((192, 192))
    b = rng.standard_normal((192, 192))
    c = a
    for _ in range(4):
        c = (c @ b) * 0.05
    return float(np.round(c.sum(), 6))


KERNELS = {"hash": k_hash, "float": k_float, "numpy": k_numpy}


def references() -> dict:
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    ref = {}
    for name, fn in KERNELS.items():
        for s in range(N_SEEDS):
            ref[(name, s)] = fn(s)
    return ref


def _worker(cpus: list[int], seconds: float, mode: str, ref: dict, q, wid: int) -> None:
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    try:
        import psutil
        psutil.Process().cpu_affinity(cpus)
    except Exception:
        if hasattr(os, "sched_setaffinity"):
            os.sched_setaffinity(0, cpus)
    rnd = random.Random(wid)
    deadline = time.monotonic() + seconds
    it = errors = 0
    names = [n for n in KERNELS if ref.get((n, 0)) is not None]
    if mode == "heavy" and "numpy" in names:
        names = ["numpy", "hash"]
    while time.monotonic() < deadline:
        name = names[it % len(names)]
        seed = it % N_SEEDS
        if KERNELS[name](seed) != ref[(name, seed)]:
            errors += 1
        it += 1
        if mode == "light" or (mode == "mixed" and (it // 20) % 2 == 0):
            time.sleep(rnd.uniform(0.0, 0.15))
    q.put((wid, it, errors))


@dataclass
class StressResult:
    iterations: int = 0
    mismatches: int = 0
    dead_workers: int = 0

    @property
    def ok(self) -> bool:
        return self.mismatches == 0 and self.dead_workers == 0


class CpuStress:
    def __init__(self):
        self.ref: dict | None = None

    def calibrate(self) -> None:
        """Must be called with Curve Optimizer at 0 (stock)."""
        self.ref = references()

    def run(self, cores: list[int], seconds: float, mode: str = "light") -> StressResult:
        if self.ref is None:
            self.calibrate()
        ctx = mp.get_context("spawn")
        q = ctx.Queue()
        procs = []
        wid = 0
        for core in cores:
            threads = logical_cpus_of_core(core)
            targets = [threads[0]] if mode == "light" else list(threads)
            for cpu in targets:
                p = ctx.Process(target=_worker, args=([cpu], seconds, mode, self.ref, q, wid), daemon=True)
                p.start()
                procs.append(p)
                wid += 1
        res = StressResult()
        got = 0
        deadline = time.monotonic() + seconds + 60
        while got < len(procs) and time.monotonic() < deadline:
            try:
                _, it, err = q.get(timeout=max(0.1, deadline - time.monotonic()))
            except Exception:
                break
            res.iterations += it
            res.mismatches += err
            got += 1
        for p in procs:
            p.join(timeout=5)
            if p.is_alive():
                p.terminate()
        res.dead_workers = len(procs) - got
        return res
