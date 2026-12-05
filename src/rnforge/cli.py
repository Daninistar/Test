"""rnforge command line."""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time

from . import __version__

WARN_TUNE = """\
ADVERTENCIA: la búsqueda de undervolt lleva el silicio al límite de estabilidad
a propósito. Es normal que el equipo se cuelgue o reinicie durante el proceso:
los valores del SMU son volátiles (al reiniciar vuelve a stock) y rnforge
reanuda la búsqueda donde se quedó. Guarda tu trabajo, enchufa el cargador y
no uses el equipo mientras tanto. Usa --yes para continuar."""


class SimClock:
    """Fast-forward clock for --sim runs."""

    def __init__(self, realtime: bool):
        self.t = 0.0
        self.realtime = realtime

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s
        if self.realtime:
            time.sleep(min(s, 0.05))


def _backends(args):
    from .platform.factory import make_backends
    return make_backends(sim=bool(getattr(args, "sim", None)),
                         scenario=getattr(args, "sim", None) or "aaa_gpu_bound",
                         readonly=getattr(args, "dry_run", False))


def _daemon(args, b, games=None):
    from .daemon.service import Daemon, DaemonConfig
    cfg = DaemonConfig(profile_ac=getattr(args, "ac", "adaptativo"), profile_dc=getattr(args, "dc", "bateria"),
                       interval_s=getattr(args, "interval", 1.0), log_path=getattr(args, "log", None))
    kw = {}
    if b.machine is not None:
        clk = SimClock(realtime=getattr(args, "realtime", False))
        kw = dict(clock=clk, wall=clk, sleeper=clk.sleep, ac_probe=lambda: True)
        games = [] if games is None else games
    return Daemon(b, cfg, games=games, **kw)


# ------------------------------------------------------------------ commands
def cmd_detect(args) -> int:
    from .hardware.detect import detect
    print(json.dumps(detect().summary(), indent=2, ensure_ascii=False))
    return 0


def cmd_diagnose(args) -> int:
    from .diagnose import run
    icons = {"ok": "✔", "warn": "!", "fail": "✘", "info": "·"}
    for f in run():
        print(f" {icons[f.level]} {f.title}" + (f"\n     {f.detail}" if f.detail else ""))
    return 0


def cmd_status(args) -> int:
    b = _backends(args)
    try:
        if b.machine is not None:
            for _ in range(30):
                b.machine.step(1.0)
        else:
            b.cpu.read()                 # prime psutil's cpu_percent
            time.sleep(1.0)
        out = {"backends": b.describe(), "cpu": b.cpu.read().to_dict(), "gpu": b.gpu.read().to_dict(),
               "gpu_caps": b.gpu.caps().__dict__}
        print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    finally:
        b.close()
    return 0


def cmd_verify(args) -> int:
    """Is everything applied? Reads the running daemon's live.json (never
    touches the hardware, so it is safe to run while the daemon works)."""
    from .verify import check, render
    if getattr(args, "sim", None):
        from .daemon.service import Daemon, DaemonConfig
        b = _backends(args)
        clk = [0.0]
        d = Daemon(b, DaemonConfig(), clock=lambda: clk[0], wall=lambda: 1e9 + clk[0],
                   sleeper=lambda s: clk.__setitem__(0, clk[0] + s), games=[], ac_probe=lambda: True)
        d.run(duration_s=60)
        snap, age = d.snapshot(running=True), 0.0
        b.close()
    else:
        from .state import Store
        snap = Store("live").load()
        age = (time.time() - snap["wall"]) if snap.get("wall") else None
    items = check(snap, age)
    print(render(items))
    return 0 if all(i[0] != "fail" for i in items) else 1


def cmd_profiles(args) -> int:
    from .profiles.profiles import list_profiles
    for name, desc in list_profiles().items():
        if name != "base":
            print(f"  {name:12s} {desc}")
    return 0


def cmd_show(args) -> int:
    from .profiles.profiles import resolve
    p, warns = resolve(args.profile)
    print(json.dumps(p, indent=2, ensure_ascii=False))
    for w in warns:
        print("aviso:", w, file=sys.stderr)
    return 0


def cmd_apply(args) -> int:
    b = _backends(args)
    d = _daemon(args, b, games=[])
    try:
        d.apply_profile(args.profile)
        for e in d.status.events:
            print(e)
        if b.vendor is not None:
            print("nota: el modo térmico de HP queda aplicado; las curvas de ventilador y el control "
                  "adaptativo necesitan `rnforge daemon`")
    finally:
        b.close(restore_vendor=False)
    return 0


def cmd_daemon(args) -> int:
    b = _backends(args)
    d = _daemon(args, b)
    if b.machine is None:                      # the real daemon publishes live.json
        from .state import Store
        d.live = Store("live")
    on_tick = None
    if args.tui:
        try:
            from rich.live import Live
            from .telemetry.tui import make_rich_renderable
            live = Live(refresh_per_second=4, screen=False)
            live.start()

            def on_tick(dd):
                live.update(make_rich_renderable(dd))
        except ImportError:
            from .telemetry.tui import render_plain

            def on_tick(dd):
                print("\033[2J\033[H" + render_plain(dd))
    elif b.machine is not None:
        last = [-1e9]

        def on_tick(dd):
            if dd.clock() - last[0] >= 30:
                last[0] = dd.clock()
                from .telemetry.tui import render_plain
                print(render_plain(dd), "\n")
    try:
        d.run(duration_s=args.duration, on_tick=on_tick)
    except KeyboardInterrupt:
        pass
    finally:
        d.shutdown()
        b.close()
    for e in d.status.events[-15:]:
        print(e)
    return 0


def cmd_monitor(args) -> int:
    args.tui = True
    args.ac = args.dc = args.profile
    return cmd_daemon(args)


def cmd_tune_co(args) -> int:
    if not args.yes and not args.sim:
        print(WARN_TUNE)
        return 2
    from .tuning.curve_optimizer import CoTuneConfig, CoTuner, SimCrash, SimErrors, SimStress
    cfg = CoTuneConfig(seconds_per_test=args.seconds, validate_seconds=args.validate,
                       start=args.start, floor=args.floor, step=args.step, margin=args.margin)
    if sys.platform.startswith("linux"):
        from .platform.linux_os import prefcore_ranking
        cfg.prefcore = prefcore_ranking()
    if args.sim:
        from .platform.sim import SimCpu, SimMachine
        for boot in range(20):
            m = SimMachine()
            try:
                CoTuner(SimCpu(m), cfg, stress=SimStress(m), errors=SimErrors()).run()
                print("límites ocultos del simulador:", m.co_floor)
                return 0
            except SimCrash:
                print("** cuelgue simulado -> 'reinicio' y reanudación **")
        return 1
    b = _backends(args)
    try:
        CoTuner(b.cpu, cfg).run()
    finally:
        b.close()
    return 0


def cmd_tune_gpu(args) -> int:
    if not args.yes and not args.sim:
        print(WARN_TUNE)
        return 2
    from .tuning.gpu_undervolt import CommandStress, GpuUndervoltTuner, GpuUvConfig, OpenClStress
    cfg = GpuUvConfig(seconds=args.seconds, floor_mv=args.floor)
    b = _backends(args)
    try:
        if args.sim:
            from .tuning.curve_optimizer import SimErrors

            class _S:
                def calibrate(self): pass

                def run(self, s):
                    return 1 if b.machine.gpu_vo_mv < -90 else 0
            GpuUndervoltTuner(b.gpu, _S(), cfg, errors=SimErrors()).run()
            return 0
        if args.adlx_auto and hasattr(b.gpu, "cmd"):
            print(b.gpu.cmd("autotune mode=undervolt"))
            return 0
        stress = CommandStress(args.cmd) if args.cmd else OpenClStress()
        GpuUndervoltTuner(b.gpu, stress, cfg).run()
    finally:
        b.close()
    return 0


def cmd_calibrate(args) -> int:
    from .tuning.calibrate import run_sim_calibration
    if not args.sim:
        print("La calibración real ejecuta carga CPU+GPU ~1 h. Ejecuta `rnforge daemon --log cal.jsonl` "
              "con una carga sostenida a varios niveles y luego `rnforge calibrate --from-log cal.jsonl`.")
        if not args.from_log:
            return 2
        from .tuning.calibrate import CalPoint, fit_budget
        pts, cur = [], {}
        with open(args.from_log, encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                w = round(((r["cpu"].get("socket_w") or 0) + (r["gpu"].get("power_w") or 0)) / 5) * 5
                cur.setdefault(w, []).append((r["cpu"].get("tctl_c") or 0, r["gpu"].get("junction_c") or 0))
        for w, vals in sorted(cur.items()):
            if len(vals) >= 120:
                tail = vals[-60:]
                pts.append(CalPoint(w, sum(v[0] for v in tail) / 60, sum(v[1] for v in tail) / 60))
        print(json.dumps(fit_budget(pts), indent=2))
        return 0
    print(json.dumps(run_sim_calibration(), indent=2))
    return 0


def cmd_simbench(args) -> int:
    """Compare profiles on simulated workloads: FPS, watts, FPS/W, temps."""
    from .daemon.service import Daemon, DaemonConfig
    from .platform.factory import make_backends
    print(f"{'escenario':20s} {'perfil':12s} {'FPS':>7s} {'W':>6s} {'FPS/W':>6s} {'Tcpu':>5s} {'Tgpu':>5s}")
    for wl in args.scenarios:
        for prof in args.profiles:
            b = make_backends(sim=True, scenario=wl)
            clk = SimClock(False)
            d = Daemon(b, DaemonConfig(profile_ac=prof), clock=clk, wall=clk, sleeper=clk.sleep,
                       games=[], ac_probe=lambda: True)
            acc = {"fps": 0.0, "w": 0.0, "n": 0}

            def cb(dd, b=b, acc=acc, clk=clk):
                if clk.t > args.warmup:
                    acc["fps"] += b.machine.fps
                    acc["w"] += b.machine.cpu_w + b.machine.gpu_w
                    acc["n"] += 1
            d.run(duration_s=args.seconds, on_tick=cb)
            n = max(1, acc["n"])
            fps, w = acc["fps"] / n, acc["w"] / n
            print(f"{wl:20s} {prof:12s} {fps:7.1f} {w:6.1f} {fps / w if w else 0:6.2f} "
                  f"{b.machine.t_cpu:5.1f} {b.machine.t_gpu:5.1f}")
    return 0


def cmd_hp(args) -> int:
    from .vendor.hp.victus import HpVictus
    if args.sim:
        from .platform.sim import SimMachine
        m = SimMachine()
        v = HpVictus.simulated(m, clock=lambda: m.sim_time)
    else:
        v = HpVictus.detect()
    if v is None:
        print("No se detectó un HP Victus/OMEN con interfaz BIOS WMI accesible "
              "(¿ejecutas como administrador/root?).")
        return 1
    keep = False
    try:
        if args.action == "info":
            print(json.dumps(v.info(), indent=2, ensure_ascii=False, default=str))
        elif args.action == "mode":
            print("modo aplicado:", v.dev.set_thermal_mode(args.value[0]))
            keep = True
        elif args.action == "fans":
            what = args.value[0]
            if what == "max":
                v.dev.set_max_fan(True)
            else:
                v.dev.set_fans_auto()
            print(f"ventiladores: {what} (el firmware vuelve a automático a los 120 s sin el daemon)")
            keep = True
        elif args.action == "fanset":
            cpu_rpm, gpu_rpm = int(args.value[0]), int(args.value[1])
            table = v.dev.fan_table()
            lo, hi = table.min_levels, table.max_levels
            lv = (max(lo[0], min(hi[0], cpu_rpm // 100)), max(lo[1], min(hi[1], gpu_rpm // 100)))
            end = time.monotonic() + args.hold
            while True:
                v.dev.set_fan_levels(*lv)          # re-arms the 120 s firmware timeout
                print(f"ventiladores fijados a {lv[0] * 100}/{lv[1] * 100} rpm; leído: {v.dev.fan_rpm()}")
                if time.monotonic() + 60 > end:
                    break
                time.sleep(60)
            keep = args.hold == 0
        elif args.action == "pl":
            if args.value[0] == "reset":
                v.dev.reset_cpu_power_limits()
            else:
                v.dev.set_cpu_power_limits(int(args.value[0]), int(args.value[1]))
            print("PL1/PL2 del EC actualizados")
            keep = True
    finally:
        v.close(restore=not keep)
    return 0


def cmd_gpu_pref(args) -> int:
    b = _backends(args)
    ok = b.os.set_gpu_preference(args.exe, args.pref)
    print("ok" if ok else "no soportado en este sistema")
    return 0 if ok else 1


def cmd_safe_mode(args) -> int:
    from .state import Sentinel
    s = Sentinel()
    if args.clear:
        s.disarm()
        print("modo seguro desactivado")
    else:
        print(json.dumps(s.load(), indent=2))
    return 0


def cmd_reset(args) -> int:
    b = _backends(args)
    try:
        for c in range(6):
            try:
                b.cpu.set_co_core(c, 0)
            except Exception:
                pass
        b.gpu.reset()
        print("Curve Optimizer = 0 y GPU a valores de fábrica. Los límites STAPM/PPT vuelven a stock al reiniciar.")
    finally:
        b.close()
    return 0


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    from .platform.sim import WORKLOADS
    p = argparse.ArgumentParser(prog="rnforge", description="Optimizador avanzado para Ryzen 5 7535HS + RX 6550M")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    def sim_arg(sp):
        sp.add_argument("--sim", nargs="?", const="aaa_gpu_bound", choices=sorted(WORKLOADS),
                        help="usar el simulador (escenario)")

    sp = sub.add_parser("detect", help="detecta el hardware"); sp.set_defaults(fn=cmd_detect)
    sp = sub.add_parser("diagnose", help="comprobaciones específicas 7535HS/6550M"); sp.set_defaults(fn=cmd_diagnose)
    sp = sub.add_parser("status", help="telemetría puntual"); sim_arg(sp); sp.set_defaults(fn=cmd_status)
    sp = sub.add_parser("verificar", aliases=["check"], help="¿está todo aplicado? (lee el daemon en marcha)")
    sim_arg(sp); sp.set_defaults(fn=cmd_verify)
    sp = sub.add_parser("profiles", help="lista perfiles"); sp.set_defaults(fn=cmd_profiles)
    sp = sub.add_parser("show", help="muestra un perfil resuelto"); sp.add_argument("profile"); sp.set_defaults(fn=cmd_show)

    sp = sub.add_parser("apply", help="aplica un perfil una vez")
    sp.add_argument("profile"); sp.add_argument("--dry-run", action="store_true"); sim_arg(sp)
    sp.set_defaults(fn=cmd_apply)

    for name, fn, hlp in (("daemon", cmd_daemon, "servicio adaptativo"), ("monitor", cmd_monitor, "panel en vivo")):
        sp = sub.add_parser(name, help=hlp)
        if name == "daemon":
            sp.add_argument("--ac", default="adaptativo")
            sp.add_argument("--dc", default="bateria")
            sp.add_argument("--tui", action="store_true")
        else:
            sp.add_argument("--profile", default="adaptativo")
        sp.add_argument("--interval", type=float, default=1.0)
        sp.add_argument("--duration", type=float, default=None)
        sp.add_argument("--log", default=None, help="registro JSONL de telemetría")
        sp.add_argument("--realtime", action="store_true", help="(sim) a velocidad real")
        sp.add_argument("--dry-run", action="store_true")
        sim_arg(sp)
        sp.set_defaults(fn=fn)

    sp = sub.add_parser("tune-co", help="búsqueda automática de Curve Optimizer por núcleo")
    sp.add_argument("--seconds", type=float, default=120); sp.add_argument("--validate", type=float, default=600)
    sp.add_argument("--start", type=int, default=-10); sp.add_argument("--floor", type=int, default=-30)
    sp.add_argument("--step", type=int, default=2); sp.add_argument("--margin", type=int, default=2)
    sp.add_argument("--yes", action="store_true"); sim_arg(sp); sp.set_defaults(fn=cmd_tune_co)

    sp = sub.add_parser("tune-gpu", help="búsqueda automática de undervolt de la RX 6550M")
    sp.add_argument("--cmd", help="comando de estrés externo (FurMark, vkmark, benchmark de juego)")
    sp.add_argument("--adlx-auto", action="store_true", help="usar el auto-undervolt de AMD (Windows)")
    sp.add_argument("--seconds", type=float, default=180); sp.add_argument("--floor", type=int, default=-150)
    sp.add_argument("--yes", action="store_true"); sim_arg(sp); sp.set_defaults(fn=cmd_tune_gpu)

    sp = sub.add_parser("calibrate", help="mide el presupuesto térmico real del chasis")
    sp.add_argument("--from-log"); sim_arg(sp); sp.set_defaults(fn=cmd_calibrate)

    sp = sub.add_parser("simbench", help="compara perfiles en el simulador")
    sp.add_argument("--profiles", nargs="+", default=["equilibrado", "rendimiento", "extremo", "adaptativo"])
    sp.add_argument("--scenarios", nargs="+", default=["aaa_gpu_bound", "esports_cpu_bound", "capped_60"])
    sp.add_argument("--seconds", type=float, default=900); sp.add_argument("--warmup", type=float, default=300)
    sp.set_defaults(fn=cmd_simbench)

    sp = sub.add_parser("hp", help="HP Victus: modo térmico, ventiladores, límites del EC")
    sp.add_argument("action", choices=["info", "mode", "fans", "fanset", "pl"])
    sp.add_argument("value", nargs="*", help="mode: performance|default|quiet · fans: auto|max · "
                                              "fanset: RPM_CPU RPM_GPU · pl: PL1 PL2 | reset")
    sp.add_argument("--hold", type=float, default=0, help="fanset: mantener N segundos (keep-alive)")
    sim_arg(sp); sp.set_defaults(fn=cmd_hp)

    sp = sub.add_parser("gpu-pref", help="asigna GPU a un ejecutable (Windows)")
    sp.add_argument("exe"); sp.add_argument("pref", choices=["auto", "power_saving", "high_performance"])
    sp.set_defaults(fn=cmd_gpu_pref)

    sp = sub.add_parser("safe-mode", help="estado / desactivar modo seguro")
    sp.add_argument("--clear", action="store_true"); sp.set_defaults(fn=cmd_safe_mode)
    sp = sub.add_parser("reset", help="vuelve CO y GPU a stock"); sim_arg(sp); sp.set_defaults(fn=cmd_reset)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s %(message)s")
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
