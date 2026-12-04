"""Hardware error detection used to judge undervolt stability.

A system that 'does not crash' is not necessarily stable: Zen 3+ cores with
too much negative Curve Optimizer often log *corrected* machine-check errors
(WHEA 18/19 on Windows, MCE in the Linux kernel log) long before they hang.
Same for the GPU: a driver timeout/reset (TDR) is the first symptom.
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
from dataclasses import dataclass


@dataclass
class HwError:
    source: str        # "cpu" | "gpu"
    text: str


LINUX_PATTERNS = [
    ("cpu", re.compile(r"mce:|machine check|hardware error|\[Hardware Error\]", re.I)),
    ("gpu", re.compile(r"amdgpu.*(ring \S+ timeout|GPU reset|gpu fault|page fault|"
                       r"\*ERROR\* .*(fence|timeout))", re.I)),
]

WINDOWS_QUERIES = [
    # WHEA-Logger: 17/18/19/47 corrected/fatal hardware errors (CPU cache, bus, internal)
    ("cpu", "*[System[Provider[@Name='Microsoft-Windows-WHEA-Logger'] and TimeCreated[timediff(@SystemTime) <= {ms}]]]"),
    # Display 4101: "Display driver amdkmdag stopped responding and has successfully recovered" (TDR)
    ("gpu", "*[System[Provider[@Name='Display'] and (EventID=4101) and TimeCreated[timediff(@SystemTime) <= {ms}]]]"),
]


class ErrorMonitor:
    def __init__(self):
        self.t0 = time.time()

    def mark(self) -> None:
        self.t0 = time.time()

    def collect(self) -> list[HwError]:
        if sys.platform == "win32":
            return self._windows()
        if sys.platform.startswith("linux"):
            return self._linux()
        return []

    def _linux(self) -> list[HwError]:
        try:
            out = subprocess.run(["journalctl", "-k", "-o", "cat", "--no-pager",
                                  f"--since=@{int(self.t0)}"],
                                 capture_output=True, text=True, timeout=15, check=False).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        errs = []
        for line in out.splitlines():
            for src, pat in LINUX_PATTERNS:
                if pat.search(line):
                    errs.append(HwError(src, line.strip()))
        return errs

    def _windows(self) -> list[HwError]:
        ms = int((time.time() - self.t0) * 1000) + 1000
        errs = []
        for src, q in WINDOWS_QUERIES:
            try:
                out = subprocess.run(["wevtutil", "qe", "System", f"/q:{q.format(ms=ms)}", "/f:text", "/c:20"],
                                     capture_output=True, text=True, timeout=15, check=False,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            except (OSError, subprocess.SubprocessError):
                continue
            for block in out.split("Event[")[1:]:
                errs.append(HwError(src, " ".join(block.split())[:300]))
        return errs
