import pytest

from rnforge.daemon.service import Daemon, DaemonConfig
from rnforge.platform.factory import make_backends
from rnforge.platform.sim import SimCpu, SimMachine
from rnforge.profiles import profiles as P
from rnforge.state import Sentinel, Store, Tuned
from rnforge.tuning.calibrate import CalPoint, fit_budget
from rnforge.tuning.curve_optimizer import CoTuneConfig, CoTuner, SimCrash, SimErrors, SimStress


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("RNFORGE_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("RNFORGE_CONFIG", str(tmp_path / "cfg"))


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _daemon(profile, scenario, games=None, **kw):
    b = make_backends(sim=True, scenario=scenario)
    c = Clock()
    d = Daemon(b, DaemonConfig(profile_ac=profile), clock=c, wall=c, sleeper=c.sleep,
               games=games or [], ac_probe=kw.pop("ac", lambda: True), **kw)
    return b, d, c


# ---------------------------------------------------------------- profiles
def test_all_builtin_profiles_resolve_and_are_safe():
    for name in P.list_profiles():
        p, warns = P.resolve(name)
        assert not warns, (name, warns)
        cpu = p["cpu"]
        assert cpu["stapm_w"] <= cpu["slow_w"] <= cpu["fast_w"] <= 65


def test_inheritance_and_validation(tmp_path):
    d = P.config_dir() / "profiles"
    d.mkdir(parents=True)
    (d / "loco.toml").write_text('[profile]\ninherits="rendimiento"\n[cpu]\nstapm_w=120\ncurve_optimizer=-80\n'
                                 '[gpu]\nvddgfx_offset_mv=60\n')
    p, warns = P.resolve("loco")
    assert p["cpu"]["stapm_w"] == 54
    assert p["cpu"]["curve_optimizer"] == -30
    assert p["gpu"]["vddgfx_offset_mv"] == 0
    assert p["os"]["windows"]["boost_mode"] == "aggressive"     # inherited
    assert len(warns) >= 3


def test_inheritance_cycle(tmp_path):
    d = P.config_dir() / "profiles"
    d.mkdir(parents=True)
    (d / "a.toml").write_text('[profile]\ninherits="b"\n')
    (d / "b.toml").write_text('[profile]\ninherits="a"\n')
    with pytest.raises(ValueError):
        P.load("a")


# ---------------------------------------------------------------- daemon
def test_adaptive_beats_static_efficiency_when_capped():
    def run(profile):
        b, d, c = _daemon(profile, "capped_60")
        acc = []
        d.run(duration_s=600, on_tick=lambda dd: acc.append((b.machine.fps, b.machine.cpu_w + b.machine.gpu_w))
              if c.t > 200 else None)
        fps = sum(a[0] for a in acc) / len(acc)
        w = sum(a[1] for a in acc) / len(acc)
        return fps, w
    fps_s, w_s = run("rendimiento")
    fps_a, w_a = run("adaptativo")
    assert fps_a >= fps_s * 0.98
    assert w_a < w_s * 0.95


def test_drift_enforcement_reapplies_oem_revert():
    b, d, c = _daemon("rendimiento", "aaa_gpu_bound")
    b.machine.oem_revert_every_s = 20
    d.run(duration_s=120)
    assert d.status.drift_reverts >= 3
    assert b.machine.stapm_w == 45


def test_resume_from_sleep_reapplies():
    b, d, c = _daemon("rendimiento", "idle")
    d.run(duration_s=5)
    b.machine.co = [0] * 6
    c.t += 3600            # laptop slept for an hour
    d.run(duration_s=3)
    assert any("suspensión" in e for e in d.status.events)


def test_thermal_emergency():
    b, d, c = _daemon("extremo", "aaa_gpu_bound")
    b.machine.t_hs = 105
    b.machine.t_cpu = 99
    d.run(duration_s=3)
    assert d.status.emergencies == 1
    assert b.machine.stapm_w == 20


def test_game_rule_switches_profile(monkeypatch):
    rule = {"match": ["cs2.exe"], "profile": "esports", "fps_target": 144, "gpu": "high_performance"}
    b, d, c = _daemon("equilibrado", "esports_cpu_bound", games=[rule])
    from rnforge.daemon import process_watch as pw
    monkeypatch.setattr(d.watcher, "_scan", lambda: pw.Match(rule, 1234, "cs2.exe", "C:/cs2.exe"))
    monkeypatch.setattr(pw, "throttle_background", lambda pids, en: 0)
    d.run(duration_s=5)
    assert d.status.profile == "esports"
    assert d.arbiter and d.arbiter.cfg.fps_target == 144
    assert b.os.gpu_prefs["C:/cs2.exe"] == "high_performance"


def test_battery_profile_on_dc():
    b, d, c = _daemon("adaptativo", "idle", ac=lambda: False)
    d.run(duration_s=3)
    assert d.status.profile == "bateria"
    assert b.machine.stapm_w == 12


def test_tuned_values_applied_and_sentinel_armed():
    Tuned().update(co_per_core=[-10, -12, -8, -14, -10, -6], gpu_vddgfx_offset_mv=-60)
    b, d, c = _daemon("equilibrado", "idle")
    d.run(duration_s=2)
    assert b.machine.co == [-10, -12, -8, -14, -10, -6]
    assert b.machine.gpu_vo_mv == -60
    assert Sentinel().load()["risky_apply_pending"]


def test_safe_mode_after_crash(monkeypatch):
    Tuned().update(co_per_core=[-20] * 6)
    s = Sentinel()
    s.save({"risky_apply_pending": "co", "boot": "previous-boot"})
    b, d, c = _daemon("equilibrado", "idle")
    d.run(duration_s=2)
    assert d.status.safe_mode == "co"
    assert b.machine.co == [0] * 6


# ---------------------------------------------------------------- tuners
def test_co_tuner_finds_floors_with_margin():
    m = SimMachine()
    t = CoTuner(SimCpu(m), CoTuneConfig(seconds_per_test=60, validate_seconds=120),
                stress=SimStress(m), errors=SimErrors(), progress=lambda s: None)
    final = t.run()
    assert final == [f + 2 for f in m.co_floor]
    assert Tuned().co == final


def test_co_tuner_recovers_from_crash():
    # start far beyond the floor so the sim hard-hangs instead of logging errors
    cfg = CoTuneConfig(seconds_per_test=30, validate_seconds=60, step=6, start=-16)
    crashes = 0
    for _ in range(30):
        m = SimMachine()
        m.co_floor = [-8] * 6
        t = CoTuner(SimCpu(m), cfg, stress=SimStress(m), errors=SimErrors(), progress=lambda s: None)
        try:
            final = t.run()
            break
        except SimCrash:
            crashes += 1
            assert Store("co_tune").load()["testing"] is not None
    assert crashes >= 1
    assert all(v >= -8 for v in final)


def test_fit_budget():
    pts = [CalPoint(50, 60, 55), CalPoint(80, 72, 70), CalPoint(110, 84, 85)]
    r = fit_budget(pts, cpu_target=88, gpu_target=95)
    assert r["cpu"]["r_k_per_w"] == pytest.approx(0.4)
    assert 115 < r["total_budget_w"] < 125
