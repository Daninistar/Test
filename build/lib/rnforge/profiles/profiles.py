"""Profiles: TOML files with inheritance, validated against the hardware
safety clamps in hardware/specs.py.

Search order: user dir (RNFORGE_CONFIG or ~/.config/rnforge / %APPDATA%\\rnforge)
then the built-in profiles shipped in this package.
"""
from __future__ import annotations

import copy
import os
import sys
import tomllib
from dataclasses import fields
from pathlib import Path

from ..control.arbiter import ArbiterConfig
from ..hardware.specs import PLATFORM
from ..platform.base import CpuPowerSetpoint

BUILTIN = Path(__file__).parent / "builtin"


def config_dir() -> Path:
    if env := os.environ.get("RNFORGE_CONFIG"):
        return Path(env)
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home())) / "rnforge"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "rnforge"


def _search_dirs() -> list[Path]:
    return [config_dir() / "profiles", BUILTIN]


def list_profiles() -> dict[str, str]:
    out: dict[str, str] = {}
    for d in reversed(_search_dirs()):
        for f in sorted(d.glob("*.toml")):
            if f.stem in ("games", "fan_curves"):
                continue
            try:
                data = tomllib.loads(f.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            out[f.stem] = data.get("profile", {}).get("description", "")
    return out


def _find(name: str) -> Path:
    for d in _search_dirs():
        p = d / f"{name}.toml"
        if p.exists():
            return p
    raise KeyError(f"profile '{name}' not found")


def deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load(name: str, _seen: tuple[str, ...] = ()) -> dict:
    if name in _seen:
        raise ValueError(f"profile inheritance cycle: {' -> '.join(_seen + (name,))}")
    data = tomllib.loads(_find(name).read_text(encoding="utf-8"))
    parent = data.get("profile", {}).get("inherits")
    if parent:
        data = deep_merge(load(parent, _seen + (name,)), data)
    data.setdefault("profile", {})["name"] = name
    return data


def validate(p: dict) -> list[str]:
    """Clamp everything to safe ranges in place; return human warnings."""
    warn: list[str] = []
    lim, glim = PLATFORM.cpu_limits, PLATFORM.gpu_limits

    def clamp(section: dict, key: str, rng, label: str):
        v = section.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and not rng.contains(v):
            section[key] = rng.clamp(v)
            warn.append(f"{label}: {v} fuera de rango seguro -> {section[key]}")

    cpu = p.setdefault("cpu", {})
    for k, r in (("stapm_w", lim.stapm_w), ("slow_w", lim.slow_w), ("fast_w", lim.fast_w),
                 ("tctl_c", lim.tctl_c), ("skin_c", lim.skin_c), ("stapm_time_s", lim.stapm_time_s),
                 ("slow_time_s", lim.slow_time_s), ("vrm_a", lim.vrm_a), ("vrmmax_a", lim.vrmmax_a)):
        clamp(cpu, k, r, f"cpu.{k}")
    if all(isinstance(cpu.get(k), (int, float)) for k in ("stapm_w", "slow_w", "fast_w")):
        if not cpu["stapm_w"] <= cpu["slow_w"] <= cpu["fast_w"]:
            # keep the user's sustained target; raise PPT slow/fast to fit it
            cpu["slow_w"] = lim.slow_w.clamp(max(cpu["slow_w"], cpu["stapm_w"]))
            cpu["fast_w"] = lim.fast_w.clamp(max(cpu["fast_w"], cpu["slow_w"]))
            warn.append(f"cpu: se requiere stapm <= slow <= fast; slow={cpu['slow_w']} fast={cpu['fast_w']}")
    co = cpu.get("curve_optimizer")
    if isinstance(co, int):
        clamp(cpu, "curve_optimizer", PLATFORM.cpu.co_range, "cpu.curve_optimizer")
    elif isinstance(co, list):
        if len(co) != PLATFORM.cpu.cores:
            warn.append("cpu.curve_optimizer: se esperan 6 valores (uno por núcleo); ignorado")
            cpu.pop("curve_optimizer")
        else:
            cpu["curve_optimizer"] = [int(PLATFORM.cpu.co_range.clamp(v)) for v in co]

    gpu = p.setdefault("gpu", {})
    clamp(gpu, "power_w", glim.power_w, "gpu.power_w")
    clamp(gpu, "sclk_max_mhz", glim.sclk_mhz, "gpu.sclk_max_mhz")
    clamp(gpu, "vddgfx_offset_mv", glim.vddgfx_offset_mv, "gpu.vddgfx_offset_mv")

    hp = p.get("hp", {})
    if hp.get("thermal_mode") not in (None, "default", "performance", "quiet", "cool"):
        warn.append(f"hp.thermal_mode '{hp['thermal_mode']}' inválido -> default")
        hp["thermal_mode"] = "default"

    ad = p.setdefault("adaptive", {})
    if ad.get("enabled"):
        clamp(ad, "cpu_max_w", lim.stapm_w, "adaptive.cpu_max_w")
        clamp(ad, "gpu_max_w", glim.power_w, "adaptive.gpu_max_w")
        clamp(ad, "cpu_temp_target_c", lim.tctl_c, "adaptive.cpu_temp_target_c")
        clamp(ad, "gpu_temp_target_c", glim.junction_target_c, "adaptive.gpu_temp_target_c")
    return warn


def resolve(name: str) -> tuple[dict, list[str]]:
    p = load(name)
    return p, validate(p)


def cpu_setpoint(p: dict) -> CpuPowerSetpoint | None:
    c = p.get("cpu", {})
    if "stapm_w" not in c:
        return None
    return CpuPowerSetpoint(
        stapm_w=c["stapm_w"], slow_w=c.get("slow_w", c["stapm_w"]), fast_w=c.get("fast_w", c["stapm_w"]),
        tctl_c=c.get("tctl_c"), skin_c=c.get("skin_c"), stapm_time_s=c.get("stapm_time_s"),
        slow_time_s=c.get("slow_time_s"), vrm_a=c.get("vrm_a"), vrmmax_a=c.get("vrmmax_a"),
        power_mode=c.get("power_mode"))


def arbiter_config(p: dict) -> ArbiterConfig | None:
    ad = p.get("adaptive", {})
    if not ad.get("enabled"):
        return None
    names = {f.name for f in fields(ArbiterConfig)}
    kwargs = {k: v for k, v in ad.items() if k in names}
    if kwargs.get("fps_target") == 0:
        kwargs["fps_target"] = None
    return ArbiterConfig(**kwargs)


def load_games() -> list[dict]:
    rules: list[dict] = []
    for d in _search_dirs():
        f = d / "games.toml"
        if f.exists():
            rules += tomllib.loads(f.read_text(encoding="utf-8")).get("game", [])
    return rules
