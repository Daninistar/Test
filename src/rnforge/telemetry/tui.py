"""Live terminal dashboard (rich if installed, plain text otherwise)."""
from __future__ import annotations

from ..daemon.service import Daemon


def _fmt(v, unit="", nd=0):
    if v is None:
        return "—"
    return f"{v:.{nd}f}{unit}"


def render_plain(d: Daemon) -> str:
    s, c, g = d.status, d.status.cpu, d.status.gpu
    lines = [f"perfil={s.profile} juego={s.game or '-'} estado={s.state} AC={s.on_ac}"
             + (f"  MODO SEGURO({s.safe_mode})" if s.safe_mode else "")]
    if c:
        lines.append(f"CPU Tctl={_fmt(c.tctl_c, 'C', 1)} pkg={_fmt(c.socket_w, 'W', 1)} "
                     f"STAPM={_fmt(c.stapm_value_w, 'W', 1)}/{_fmt(c.stapm_limit_w, 'W', 0)} "
                     f"MHz={[int(x) for x in c.core_mhz]} hilo_max={c.max_thread_util:.0f}%")
    if g:
        lines.append(f"GPU {'activa' if g.active else 'D3cold'} util={_fmt(g.util_pct, '%')} "
                     f"P={_fmt(g.power_w, 'W', 1)} Tj={_fmt(g.junction_c, 'C', 1)} "
                     f"sclk={_fmt(g.sclk_mhz)} VRAM={_fmt(g.vram_used_mb)}/{_fmt(g.vram_total_mb)}MB "
                     f"FPS={_fmt(g.fps)}")
    if s.fan_rpm:
        lines.append(f"Ventiladores HP: CPU {s.fan_rpm[0]} rpm  GPU {s.fan_rpm[1]} rpm")
    if s.last:
        lines.append(f"árbitro: CPU {s.last.cpu.stapm_w}W  GPU {s.last.gpu_w}W  presupuesto {s.last.budget_w}W "
                     f"{' '.join(s.last.notes)}")
    return "\n".join(lines)


def make_rich_renderable(d: Daemon):
    from rich.columns import Columns
    from rich.panel import Panel
    from rich.table import Table

    s, c, g = d.status, d.status.cpu, d.status.gpu
    cpu_t = Table.grid(padding=(0, 1))
    cpu_t.add_column(style="cyan"); cpu_t.add_column()
    if c:
        cpu_t.add_row("Tctl", _fmt(c.tctl_c, " °C", 1))
        cpu_t.add_row("Paquete", _fmt(c.socket_w, " W", 1))
        cpu_t.add_row("STAPM", f"{_fmt(c.stapm_value_w, ' W', 1)} / {_fmt(c.stapm_limit_w, ' W')}")
        cpu_t.add_row("PPT fast/slow", f"{_fmt(c.fast_limit_w, ' W')} / {_fmt(c.slow_limit_w, ' W')}")
        for i, mhz in enumerate(c.core_mhz):
            u = max(c.thread_util[2 * i: 2 * i + 2] or [0])
            bar = "█" * int(u / 10)
            cpu_t.add_row(f"Núcleo {i}", f"{int(mhz):4d} MHz {bar:<10} {u:3.0f}%")
        cpu_t.add_row("iGPU 660M", _fmt(c.igpu_mhz, " MHz"))
    gpu_t = Table.grid(padding=(0, 1))
    gpu_t.add_column(style="magenta"); gpu_t.add_column()
    if g:
        gpu_t.add_row("Estado", "activa" if g.active else "dormida (D3cold)")
        gpu_t.add_row("Uso", _fmt(g.util_pct, " %"))
        gpu_t.add_row("Potencia", _fmt(g.power_w, " W", 1))
        gpu_t.add_row("Borde / Hotspot", f"{_fmt(g.edge_c, ' °C')} / {_fmt(g.junction_c, ' °C')}")
        gpu_t.add_row("GFX / VRAM clk", f"{_fmt(g.sclk_mhz, ' MHz')} / {_fmt(g.mclk_mhz, ' MHz')}")
        vp = g.vram_pressure
        gpu_t.add_row("VRAM", f"{_fmt(g.vram_used_mb)} / {_fmt(g.vram_total_mb)} MB"
                      + (f" ({vp * 100:.0f}%)" if vp is not None else ""))
        gpu_t.add_row("PCIe", f"Gen{g.pcie_gen} x{g.pcie_width}" if g.pcie_gen else "—")
        gpu_t.add_row("FPS", _fmt(g.fps))
    ctl = Table.grid(padding=(0, 1))
    ctl.add_column(style="green"); ctl.add_column()
    ctl.add_row("Perfil", s.profile + (f"  [red]MODO SEGURO[/]" if s.safe_mode else ""))
    ctl.add_row("Juego", s.game or "—")
    ctl.add_row("Cuello botella", s.state)
    ctl.add_row("Corriente", {True: "AC", False: "batería", None: "?"}[s.on_ac])
    if s.last:
        ctl.add_row("Límite CPU", f"{s.last.cpu.stapm_w} W (fast {s.last.cpu.fast_w})")
        ctl.add_row("Límite GPU", f"{s.last.gpu_w} W")
        ctl.add_row("Presupuesto", f"{s.last.budget_w} W  térmico x{s.last.thermal_scale} fps x{s.last.fps_scale}")
    ctl.add_row("Reversiones OEM", str(s.drift_reverts))
    if s.fan_rpm:
        ctl.add_row("Ventiladores", f"CPU {s.fan_rpm[0]} rpm · GPU {s.fan_rpm[1]} rpm")
    ev = "\n".join(s.events[-8:]) or "—"
    return Columns([
        Panel(cpu_t, title="Ryzen 5 7535HS"),
        Panel(gpu_t, title="RX 6550M"),
        Panel(ctl, title="Control"),
        Panel(ev, title="Eventos", width=100),
    ])
