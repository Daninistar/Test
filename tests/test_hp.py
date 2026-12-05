import pytest

from rnforge.daemon.service import Daemon, DaemonConfig
from rnforge.platform.factory import make_backends
from rnforge.profiles import profiles as P
from rnforge.vendor.hp.bios import (CMD_GM, FakeEc, HpBios, HpBiosError, Q_FAN_COUNT, Q_FAN_LEVEL_SET,
                                    Q_MAX_FAN_SET, Q_SET_PERF_MODE)
from rnforge.vendor.hp.fans import FanController, FanCurve, load_curves
from rnforge.vendor.hp.linux import HpWmiSysfs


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


# ---------------------------------------------------------------- BIOS protocol
def test_thermal_mode_bytes_v0_and_v1():
    ec = FakeEc()
    bios = HpBios(ec)
    bios.set_thermal_mode("performance")
    assert ec.calls[-1] == (CMD_GM, Q_SET_PERF_MODE, bytes([0xFF, 0x01, 0, 0]))
    assert ec.calls[-2][1] == Q_FAN_COUNT          # re-arm first, like OMEN Gaming Hub
    ec1 = FakeEc(thermal_policy=1)
    HpBios(ec1).set_thermal_mode("performance")
    assert ec1.mode == 0x31
    with pytest.raises(ValueError):
        HpBios(ec1).set_thermal_mode("quiet")      # V1 has no quiet


def test_fan_table_and_levels():
    ec = FakeEc()
    bios = HpBios(ec)
    t = bios.fan_table()
    assert t.max_levels == (55, 57)
    assert t.min_levels == (20, 22)
    bios.set_fan_levels(40, 44)
    kinds = [c[1] for c in ec.calls[-3:]]
    assert kinds == [Q_FAN_COUNT, Q_MAX_FAN_SET, Q_FAN_LEVEL_SET]
    assert bios.fan_rpm() == (4000, 4400)


def test_fans_revert_after_120s_without_keepalive():
    clk = Clock()
    ec = FakeEc(clock=clk)
    bios = HpBios(ec)
    bios.set_fan_levels(50, 50)
    clk.t = 121
    assert ec.levels == [50, 50]
    ec._expire()
    assert ec.levels == [0, 0]


def test_power_limits_validation_and_gpu_modes():
    ec = FakeEc()
    bios = HpBios(ec)
    bios.set_cpu_power_limits(45, 54)
    assert ec.pl[:2] == [45, 54] and ec.pl[2] == 0
    with pytest.raises(ValueError):
        bios.set_cpu_power_limits(54, 45)
    with pytest.raises(HpBiosError):
        bios._q(0x21, bytes(4), 4)                  # cTGP/PPAB: NVIDIA-only


# ---------------------------------------------------------------- fan controller
def test_curve_interp():
    pts = [(50, 0), (70, 50), (90, 100)]
    assert FanCurve.interp(pts, 40) == 0
    assert FanCurve.interp(pts, 60) == 25
    assert FanCurve.interp(pts, 95) == 100


def test_builtin_curves_are_monotonic():
    for c in load_curves().values():
        for pts in (c.cpu, c.gpu):
            temps = [p[0] for p in pts]
            pct = [p[1] for p in pts]
            assert temps == sorted(temps) and pct == sorted(pct) and pct[-1] == 100


def _ctl():
    ec = FakeEc()
    bios = HpBios(ec)
    fc = FanController(bios, bios.fan_table())
    curve = FanCurve("t", cpu=[(50, 0), (90, 100)], gpu=[(50, 0), (90, 100)],
                     hysteresis_c=4, slew_up_pct_s=1000, slew_down_pct_s=1000)
    fc.set_mode("curve", curve)
    return ec, fc


def test_hysteresis_and_slew():
    ec, fc = _ctl()
    fc.tick(80, 70, now=0, dt=1)
    high = fc.s.pct[0]
    fc.tick(78, 70, now=5, dt=1)                     # small drop: inside hysteresis
    assert fc.s.pct[0] == high
    fc.tick(70, 60, now=10, dt=1)                    # real drop
    assert fc.s.pct[0] < high


def test_keepalive_resends_before_firmware_timeout():
    ec, fc = _ctl()
    sends = []
    for t in range(0, 400):
        n = len(ec.calls)
        fc.tick(70, 70, now=t, dt=1)
        if any(c[1] == Q_FAN_LEVEL_SET for c in ec.calls[n:]):
            sends.append(t)
    gaps = [b - a for a, b in zip(sends, sends[1:])]
    assert gaps and max(gaps) <= 90


def test_emergency_max_fan():
    ec, fc = _ctl()
    fc.tick(96, 80, now=0, dt=1)
    assert ec.max_fan and fc.s.emergency
    fc.tick(90, 80, now=5, dt=1)                     # still hot-ish: stays at max
    assert ec.max_fan
    fc.tick(80, 80, now=10, dt=1)                    # 10 C below -> back to curve
    assert not ec.max_fan and not fc.s.emergency


# ---------------------------------------------------------------- daemon integration
def _daemon(profile, scenario="aaa_gpu_bound"):
    b = make_backends(sim=True, scenario=scenario)
    c = Clock()
    d = Daemon(b, DaemonConfig(profile_ac=profile), clock=c, wall=c, sleeper=c.sleep,
               games=[], ac_probe=lambda: True)
    return b, d, c


def test_thermal_mode_applied_before_smu_limits():
    d_ = P.config_dir() / "profiles"
    d_.mkdir(parents=True)
    (d_ / "t.toml").write_text('[profile]\ninherits="base"\n[cpu]\nstapm_w=30\nslow_w=36\nfast_w=44\n'
                               '[hp]\nthermal_mode="performance"\nfan_curve="juego"\n')
    b, d, c = _daemon("t")
    d.run(duration_s=3)
    ec = b.vendor.dev.t
    assert ec.mode == 0x01                    # EC in performance...
    assert b.machine.stapm_w == 30            # ...but our STAPM wins (EC table would say 45)
    assert d.status.drift_reverts == 0


def test_profiles_drive_fans_and_shutdown_restores():
    b, d, c = _daemon("adaptativo")
    d.run(duration_s=120)
    ec = b.vendor.dev.t
    assert b.vendor.fans.s.mode == "curve" and ec.levels != [0, 0]
    assert d.status.fan_rpm and max(d.status.fan_rpm) > 0
    d.shutdown()
    assert ec.levels == [0, 0] and not ec.max_fan


def test_thermal_emergency_sets_max_fan():
    b, d, c = _daemon("extremo")
    b.machine.t_hs, b.machine.t_cpu = 105, 99
    d.run(duration_s=2)
    assert b.vendor.dev.t.max_fan


def test_battery_profile_uses_quiet_mode():
    b, d, c = _daemon("bateria", "idle")
    d.run(duration_s=2)
    assert b.vendor.dev.t.mode == 0x03


# ---------------------------------------------------------------- Linux hp-wmi
def test_linux_hwmon(tmp_path):
    hw = tmp_path / "hwmon5"
    hw.mkdir()
    for f, v in (("name", "hp"), ("pwm1_enable", "2"), ("pwm1", "0"), ("fan1_input", "3100"), ("fan2_input", "3300")):
        (hw / f).write_text(v)
    dev = HpWmiSysfs(hw)
    assert dev.has_fans and dev.fan_rpm() == (3100, 3300)
    dev.set_fan_levels(55, 55)
    assert (hw / "pwm1_enable").read_text().strip() == "1"
    assert int((hw / "pwm1").read_text()) == 255
    dev.set_max_fan(True)
    assert (hw / "pwm1_enable").read_text().strip() == "0"
    dev.set_fans_auto()
    assert (hw / "pwm1_enable").read_text().strip() == "2"


# ---------------------------------------------------------------- verificar / live.json
def test_short_command_does_not_undo_daemon_fans():
    ec = FakeEc()
    bios = HpBios(ec)
    fc = FanController(bios, bios.fan_table())
    fc.restore()                                   # never took control -> touches nothing
    assert not any(c[1] == Q_FAN_LEVEL_SET for c in ec.calls)


def test_heartbeat_and_verify(tmp_path):
    from rnforge.state import Store
    from rnforge.verify import check
    b, d, c = _daemon("adaptativo")
    d.live = Store("live", root=tmp_path)
    d.run(duration_s=30)
    snap = d.live.load()
    assert snap["running"] and snap["profile"] == "adaptativo" and snap["hp"]["fan_curve"] == "juego"
    items = check(snap, age_s=1.0)
    assert all(lvl != "fail" for lvl, *_ in items)
    assert any("Modo térmico HP: Rendimiento" in t for _, t, _ in items)
    # stale heartbeat / stopped daemon / no RyzenAdj are reported as failures
    assert check(snap, age_s=60)[0][0] == "fail"
    d.shutdown()
    assert d.live.load()["running"] is False
    ro = dict(snap, backends=dict(snap["backends"], cpu="linux-readonly"))
    assert any(lvl == "fail" and "CPU" in t for lvl, t, _ in check(ro, 1.0))
    assert check({}, None)[0][0] == "fail"


# ---------------------------------------------------------------- no RyzenAdj on Windows
def test_fans_never_run_blind_without_cpu_temperature():
    ec, fc = _ctl()
    fc.tick(70, 60, now=0, dt=1)
    assert ec.levels != [0, 0]
    fc.tick(None, 60, now=5, dt=1)                   # CPU sensor lost
    assert ec.levels == [0, 0] and fc.s.blind        # firmware back in charge
    fc.tick(None, 60, now=200, dt=1)                 # no keepalive while blind
    assert ec.levels == [0, 0]
    fc.tick(70, 60, now=205, dt=1)
    assert not fc.s.blind and ec.levels != [0, 0]


def test_hp_bios_cpu_fallback():
    from rnforge.platform.base import CpuPowerSetpoint
    from rnforge.platform.linux_os import LinuxReadOnlyCpu
    from rnforge.vendor.hp.cpu import HpBiosCpu
    from rnforge.verify import check
    clk = Clock()
    ec = FakeEc(clock=clk)
    cpu = HpBiosCpu(LinuxReadOnlyCpu(), HpBios(ec), clock=clk)
    cpu.apply_power(CpuPowerSetpoint(30, 36, 44))
    assert ec.pl[:2] == [30, 44] and cpu.sent == (30, 44)
    n = len(ec.calls)
    clk.t = 1
    cpu.apply_power(CpuPowerSetpoint(31, 36, 44))    # tiny change, too soon: skipped
    assert len(ec.calls) == n
    cpu.apply_power(CpuPowerSetpoint(20, 25, 30))    # emergency-sized drop: immediate
    assert ec.pl[:2] == [20, 30]
    cpu.restore()
    assert ec.pl[:2] == [0, 0]
    snap = {"running": True, "pid": 1, "profile": "adaptativo",
            "backends": {"cpu": "hp-bios", "gpu": "none", "vendor": "hp-victus"},
            "backend_errors": {"cpu": "libryzenadj not found", "gpu": "adlxbridge.exe not found"},
            "cpu_bios": {"sent": [30, 44], "ok": True, "error": None}}
    items = check(snap, 1.0)
    assert any(l == "ok" and "BIOS de HP" in t for l, t, _ in items)
    assert any(l == "fail" and "install_windows" in d for l, t, d in items if "RX 6550M" in t)
