"""Persistent state: tuning results, OS snapshots and the crash sentinel.

Crash sentinel ("last known good"): before applying anything risky (Curve
Optimizer, GPU undervolt) we write ``risky_apply_pending``. If the machine
hangs/reboots before the daemon confirms stability (N minutes later), the next
start finds the flag still set, enters SAFE MODE and skips the risky values.
SMU settings are volatile, so a reboot always returns to stock: this sentinel
just prevents a crash loop on boot.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path


def state_dir() -> Path:
    if env := os.environ.get("RNFORGE_STATE"):
        p = Path(env)
    elif sys.platform == "win32":
        p = Path(os.environ.get("ProgramData", "C:/ProgramData")) / "rnforge"
    elif hasattr(os, "geteuid") and os.geteuid() == 0:
        p = Path("/var/lib/rnforge")
    else:
        p = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "rnforge"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _atomic_write(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Store:
    def __init__(self, name: str, root: Path | None = None):
        self.path = (root or state_dir()) / f"{name}.json"

    def load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save(self, data: dict) -> None:
        _atomic_write(self.path, data)

    def update(self, **kw) -> dict:
        d = self.load()
        d.update(kw)
        self.save(d)
        return d


class Tuned(Store):
    """Results of the auto-tuners: per-core CO, iGPU CO, dGPU voltage offset."""

    def __init__(self, root: Path | None = None):
        super().__init__("tuned", root)

    @property
    def co(self) -> list[int] | None:
        return self.load().get("co_per_core")

    @property
    def igpu_co(self) -> int | None:
        return self.load().get("igpu_co")

    @property
    def gpu_vo(self) -> int | None:
        return self.load().get("gpu_vddgfx_offset_mv")


class Sentinel(Store):
    def __init__(self, root: Path | None = None):
        super().__init__("sentinel", root)

    def arm(self, what: str) -> None:
        self.save({"risky_apply_pending": what, "since": time.time(), "boot": _boot_id()})

    def disarm(self) -> None:
        self.save({"risky_apply_pending": None, "confirmed": time.time()})

    def crashed_last_time(self) -> str | None:
        d = self.load()
        what = d.get("risky_apply_pending")
        if not what:
            return None
        # Same boot -> daemon was only restarted, not a crash.
        return what if d.get("boot") != _boot_id() else None


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    try:
        import psutil
        return str(int(psutil.boot_time()))
    except Exception:
        return "unknown"
