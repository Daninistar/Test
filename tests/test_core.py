import pytest

from rnforge.control.arbiter import ArbiterConfig, PowerArbiter
from rnforge.control.pid import PID, SlewLimiter
from rnforge.control.workload import Bottleneck, WorkloadClassifier
from rnforge.hardware.specs import PLATFORM, core_of_logical_cpu, logical_cpus_of_core
from rnforge.platform.base import CpuTelemetry, GpuTelemetry
from rnforge.platform.linux_gpu import parse_od, parse_profiles
from rnforge.platform.ryzenadj import decode_co, encode_co, encode_co_core


# ---------------------------------------------------------------- CO encoding
@pytest.mark.parametrize("v,raw", [(0, 0), (-1, 0xFFFFF), (-15, 0xFFFF1), (-30, 0xFFFE2), (5, 5)])
def test_encode_co(v, raw):
    assert encode_co(v) == raw
    assert decode_co(raw) == v


def test_encode_co_core_packs_core_index():
    assert encode_co_core(0, -10) == 0xFFFF6
    assert encode_co_core(5, -10) == (5 << 20) | 0xFFFF6
    with pytest.raises(ValueError):
        encode_co_core(16, 0)


def test_smt_mapping():
    assert [core_of_logical_cpu(i) for i in range(12)] == [0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5]
    assert logical_cpus_of_core(3) == (6, 7)


def test_spec_clamps():
    lim = PLATFORM.cpu_limits
    assert lim.stapm_w.clamp(200) == 54
    assert lim.tctl_c.clamp(110) == 95
    assert PLATFORM.gpu_limits.vddgfx_offset_mv.clamp(50) == 0       # never overvolt
    assert PLATFORM.gpu.has_hw_encoder is False


# ---------------------------------------------------------------- amdgpu parsing
OD_TEXT = """OD_SCLK:
0: 500Mhz
1: 2635Mhz
OD_MCLK:
0: 97Mhz
1: 1125MHz
OD_VDDGFX_OFFSET:
0mV
OD_RANGE:
SCLK:     500Mhz       3150Mhz
MCLK:     674Mhz       1200Mhz
VDDGFX_OFFSET:    -200mv          0mv
"""

PROFILE_TEXT = """PROFILE_INDEX(NAME) CLOCK_TYPE(NAME) FPS MinActiveFreqType MinActiveFreq BoosterFreqType BoosterFreq
 0 BOOTUP_DEFAULT*:
                     0(       GFXCLK)       0       5       0       4       0
 1 3D_FULL_SCREEN :
                     0(       GFXCLK)       0       5    1800       5    2000
 2 POWER_SAVING :
 3 VIDEO :
 4 VR :
 5 COMPUTE :
 6 CUSTOM :
"""


def test_parse_od():
    od = parse_od(OD_TEXT)
    assert od.sclk == {0: 500, 1: 2635}
    assert od.mclk[1] == 1125
    assert od.vddgfx_offset_mv == 0
    assert od.ranges["SCLK"] == (500, 3150)
    assert od.ranges["VDDGFX_OFFSET"] == (-200, 0)


def test_parse_profiles():
    profiles, active = parse_profiles(PROFILE_TEXT)
    assert profiles["3D_FULL_SCREEN"] == 1
    assert profiles["COMPUTE"] == 5
    assert active == "BOOTUP_DEFAULT"


# ---------------------------------------------------------------- control
def test_pid_antiwindup():
    pid = PID(kp=1, ki=1, out_min=-1, out_max=0)
    for _ in range(100):
        pid.update(10, 1.0)          # way above setpoint -> saturate at -1
    assert pid.output == -1
    for _ in range(3):
        pid.update(-1, 1.0)          # recover quickly (no wind-up)
    assert pid.output == 0


def test_slew():
    s = SlewLimiter(2, 5, 10)
    assert s.update(20, 1) == 12
    assert s.update(0, 1) == 7


def _tel(thread=20.0, gpu=50.0, active=True, fps=None, tctl=70.0, junction=80.0, cpu_w=20.0, gpu_w=60.0):
    c = CpuTelemetry(tctl_c=tctl, socket_w=cpu_w, thread_util=[thread] + [5.0] * 11)
    g = GpuTelemetry(util_pct=gpu, active=active, fps=fps, junction_c=junction, power_w=gpu_w,
                     vram_used_mb=1000, vram_total_mb=4096)
    return c, g


@pytest.mark.parametrize("thread,gpu,active,expected", [
    (40, 99, True, Bottleneck.GPU),
    (98, 60, True, Bottleneck.CPU),
    (30, 40, True, Bottleneck.CAPPED),
    (2, 0, False, Bottleneck.IDLE),
])
def test_classifier(thread, gpu, active, expected):
    wc = WorkloadClassifier()
    c, g = _tel(thread, gpu, active)
    for _ in range(20):
        st = wc.update(c, g, 1.0)
    assert st == expected


def test_classifier_hysteresis():
    wc = WorkloadClassifier()
    c, g = _tel(40, 99)
    for _ in range(20):
        wc.update(c, g, 1.0)
    c2, g2 = _tel(98, 60)
    assert wc.update(c2, g2, 1.0) == Bottleneck.GPU     # one sample is not enough


def test_arbiter_shifts_to_bottleneck():
    cfg = ArbiterConfig(slew_up_w_s=1000, slew_down_w_s=1000)
    arb = PowerArbiter(cfg)
    c, g = _tel(cpu_w=18, gpu_w=75)
    out = arb.update(c, g, Bottleneck.GPU, 1.0)
    assert out.gpu_w == cfg.gpu_max_w
    assert out.cpu.stapm_w < 30
    c, g = _tel(cpu_w=30, gpu_w=40)          # CPU-bound: GPU is waiting, draws less
    out = arb.update(c, g, Bottleneck.CPU, 1.0)
    assert out.cpu.stapm_w == cfg.cpu_max_w
    assert out.gpu_w < cfg.gpu_max_w
    assert out.cpu.stapm_w <= out.cpu.slow_w <= out.cpu.fast_w


def test_arbiter_thermal_backoff():
    cfg = ArbiterConfig(slew_up_w_s=1000, slew_down_w_s=1000)
    arb = PowerArbiter(cfg)
    c, g = _tel(tctl=96, cpu_w=40, gpu_w=40)
    for _ in range(30):
        out = arb.update(c, g, Bottleneck.BALANCED, 1.0)
    assert out.thermal_scale < 0.8
    assert out.budget_w < cfg.total_budget_w * 0.8


def test_arbiter_fps_efficiency():
    cfg = ArbiterConfig(fps_target=60, slew_up_w_s=1000, slew_down_w_s=1000)
    arb = PowerArbiter(cfg)
    c, g = _tel(fps=90)
    for _ in range(20):
        out = arb.update(c, g, Bottleneck.BALANCED, 1.0)
    assert out.fps_scale < 0.8
    g.fps = 60
    for _ in range(200):
        out = arb.update(c, g, Bottleneck.BALANCED, 1.0)
    assert out.fps_scale <= 1.0
