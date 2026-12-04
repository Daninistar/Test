"""Game / application detection and background-process management."""
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None


@dataclass
class Match:
    rule: dict
    pid: int
    exe: str
    path: str | None


class GameWatcher:
    """Windows: matches the *foreground* process (a minimised game should not
    keep the laptop in max-performance). Linux: matches any running process,
    rescanning at most every ``scan_interval`` seconds (process scans are
    not free on a 12-thread laptop CPU)."""

    def __init__(self, rules: list[dict], scan_interval: float = 3.0):
        self.rules = [r for r in rules if not r.get("background")]
        self.bg_rules = [r for r in rules if r.get("background")]
        self.scan_interval = scan_interval
        self._last = 0.0
        self._cached: Match | None = None
        self._index = {m.lower(): r for r in self.rules for m in r.get("match", [])}

    def _match_name(self, name: str) -> dict | None:
        return self._index.get(name.lower())

    def poll(self, now: float | None = None) -> Match | None:
        now = now or time.monotonic()
        if now - self._last < self.scan_interval:
            return self._cached
        self._last = now
        self._cached = self._scan()
        return self._cached

    def _scan(self) -> Match | None:
        if psutil is None:
            return None
        if sys.platform == "win32":
            from ..platform.windows_os import foreground_pid
            pid = foreground_pid()
            if pid:
                try:
                    p = psutil.Process(pid)
                    rule = self._match_name(p.name())
                    if rule:
                        return Match(rule, pid, p.name(), _exe(p))
                except psutil.Error:
                    pass
            return None
        for p in psutil.process_iter(["name", "pid"]):
            name = p.info.get("name") or ""
            rule = self._match_name(name)
            if rule:
                return Match(rule, p.info["pid"], name, _exe(p))
        return None

    def background_pids(self, exclude: int | None = None) -> list[int]:
        """Processes declared as `background = true` in games.toml (browsers,
        launchers, Discord...) to be put into EcoQoS while gaming."""
        if psutil is None:
            return []
        names = {m.lower() for r in self.bg_rules for m in r.get("match", [])}
        names |= {"steamwebhelper.exe", "epicgameslauncher.exe", "battle.net.exe", "onedrive.exe"}
        out = []
        for p in psutil.process_iter(["name", "pid"]):
            if p.info["pid"] != exclude and (p.info.get("name") or "").lower() in names:
                out.append(p.info["pid"])
        return out


def _exe(p) -> str | None:
    try:
        return p.exe()
    except Exception:
        return None


def throttle_background(pids: list[int], enable: bool) -> int:
    """EcoQoS on Windows, nice +10 on Linux. Returns how many succeeded."""
    n = 0
    if sys.platform == "win32":
        from ..platform.windows_os import set_ecoqos
        for pid in pids:
            n += set_ecoqos(pid, enable)
        return n
    for pid in pids:
        try:
            os.setpriority(os.PRIO_PROCESS, pid, 10 if enable else 0)
            n += 1
        except (OSError, PermissionError):
            pass
    return n


def on_ac_power() -> bool | None:
    if psutil is None:
        return None
    try:
        b = psutil.sensors_battery()
    except Exception:
        return None
    return None if b is None else bool(b.power_plugged)
