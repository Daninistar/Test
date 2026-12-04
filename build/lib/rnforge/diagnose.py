"""`rnforge diagnose`: checks that matter specifically for 7535HS + RX 6550M."""
from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .hardware.detect import DetectedHardware


@dataclass
class Finding:
    level: str      # ok | warn | fail | info
    title: str
    detail: str = ""


def _read(p) -> str | None:
    try:
        return Path(p).read_text().strip()
    except OSError:
        return None


def linux_checks(hw: DetectedHardware) -> list[Finding]:
    out: list[Finding] = []
    cmdline = _read("/proc/cmdline") or ""
    m = re.search(r"amdgpu\.ppfeaturemask=(0x[0-9a-fA-F]+)", cmdline)
    if m and int(m.group(1), 16) & (1 << 14):
        out.append(Finding("ok", "Overdrive de amdgpu habilitado", m.group(0)))
    else:
        out.append(Finding("warn", "Overdrive de amdgpu deshabilitado",
                           "Añade amdgpu.ppfeaturemask=0xffffffff al kernel para undervolt/OC de la RX 6550M"))
    st = _read("/sys/devices/system/cpu/amd_pstate/status")
    if st == "active":
        out.append(Finding("ok", "amd-pstate en modo active (EPP/CPPC)"))
    else:
        out.append(Finding("warn", f"amd-pstate: {st or 'no cargado'}",
                           "Rembrandt soporta CPPC: usa amd_pstate=active para EPP por hardware"))
    if Path("/sys/kernel/ryzen_smu_drv").exists():
        out.append(Finding("ok", "módulo ryzen_smu cargado (acceso SMU sin /dev/mem)"))
    elif "iomem=relaxed" in cmdline:
        out.append(Finding("info", "RyzenAdj usará /dev/mem (iomem=relaxed)"))
    else:
        out.append(Finding("warn", "Sin acceso al SMU",
                           "Instala el módulo ryzen_smu (DKMS) o arranca con iomem=relaxed"))
    pp = _read("/sys/firmware/acpi/platform_profile_choices")
    if pp:
        out.append(Finding("ok", "ACPI platform_profile disponible", pp))
    if hw.dgpu and hw.dgpu.drm_card:
        dev = Path(hw.dgpu.drm_card)
        rs = _read(dev / "power" / "runtime_status")
        out.append(Finding("ok" if rs in ("suspended", "active") else "warn",
                           f"PM en tiempo de ejecución de la dGPU: {rs}",
                           "'suspended' en reposo = la RX 6550M duerme (D3cold) y ahorra batería"))
        sp, wd = _read(dev / "max_link_speed"), _read(dev / "max_link_width")
        out.append(Finding("info", f"PCIe máximo: {sp} x{wd}", "Esperado: 16.0 GT/s (Gen4) x4"))
        bar = _bar_size(dev)
        if bar:
            ok = bar >= 4 * 2**30
            out.append(Finding("ok" if ok else "warn",
                               f"BAR0 = {bar / 2**20:.0f} MB " + ("(Resizable BAR activo)" if ok else "(sin ReBAR)"),
                               "" if ok else "Activa Re-Size BAR / SAM en la BIOS si existe la opción"))
    return out


def _bar_size(dev: Path) -> int | None:
    txt = _read(dev / "resource")
    if not txt:
        return None
    best = 0
    for line in txt.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            s, e = int(parts[0], 16), int(parts[1], 16)
            if e > s:
                best = max(best, e - s + 1)
    return best or None


def windows_checks(hw: DetectedHardware) -> list[Finding]:
    out: list[Finding] = []
    from .platform.ryzenadj import is_admin
    out.append(Finding("ok" if is_admin() else "fail", "Privilegios de administrador",
                       "" if is_admin() else "RyzenAdj y powercfg requieren ejecutar como administrador"))
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers") as k:
            v, _ = winreg.QueryValueEx(k, "HwSchMode")
        out.append(Finding("ok" if v == 2 else "info", f"HAGS (programación GPU por hardware): {'on' if v == 2 else 'off'}"))
    except OSError:
        out.append(Finding("info", "HAGS: valor por defecto"))
    try:
        txt = subprocess.run(["powercfg", "/getactivescheme"], capture_output=True, text=True).stdout.strip()
        out.append(Finding("info", "Plan de energía activo", txt))
    except OSError:
        pass
    from .platform.windows_gpu import find_bridge
    out.append(Finding("ok" if find_bridge() else "warn", "adlxbridge.exe",
                       "" if find_bridge() else "Compila native/adlxbridge para control de la RX 6550M"))
    return out


def run() -> list[Finding]:
    from .hardware.detect import detect
    hw = detect()
    f = [Finding("ok" if hw.cpu_match else "fail", f"CPU: {hw.cpu_name}",
                 "" if hw.cpu_match else "No es un Ryzen 5 7535HS: límites de seguridad no validados"),
         Finding("ok" if hw.gpu_match else "warn", "RX 6550M (Navi 24) detectada" if hw.gpu_match
                 else "RX 6550M no detectada (¿dGPU dormida en Windows o modo iGPU-only?)")]
    f += windows_checks(hw) if sys.platform == "win32" else linux_checks(hw)
    f += hp_checks()
    f.append(Finding("info", "Consejo Navi 24",
                     "Sin codificador de vídeo ni AV1: graba/streamea con la 660M (AMF/VCN 3.1). "
                     "4 GB VRAM + PCIe x4: texturas en 'medio/alto', nunca 'ultra'."))
    return f


def hp_checks() -> list[Finding]:
    from .vendor.hp.victus import KNOWN_BOARDS, HpVictus, dmi, is_hp_gaming
    d = dmi()
    if not is_hp_gaming(d):
        return [Finding("info", f"Portátil: {d.get('vendor') or '?'} {d.get('product') or ''}".strip())]
    out = [Finding("ok", f"HP {d['product']} (placa {d['board'] or '?'})",
                   KNOWN_BOARDS.get(d["board"].upper(), "placa no catalogada: se detecta por BIOS WMI"))]
    v = HpVictus.detect()
    if v is None:
        out.append(Finding("warn", "Interfaz de ventiladores/modo térmico de HP no accesible",
                           "Windows: ejecuta como administrador. Linux: tu kernel debe incluir tu placa en hp-wmi."))
        return out
    try:
        info = v.info()
    finally:
        v.close(restore=False)
    out.append(Finding("ok", "Modos térmicos HP: " + ", ".join(info.get("thermal_modes", []))))
    fc = info.get("fan_control", info.get("fan_table"))
    out.append(Finding("ok" if fc and not isinstance(fc, str) else "warn",
                       f"Control de ventiladores: {'sí' if fc and not isinstance(fc, str) else 'no'}",
                       f"rpm actuales {info.get('fan_rpm')}"))
    if info.get("mux") is True:
        out.append(Finding("info", "MUX gráfico disponible (modo solo-dGPU en la BIOS)"))
    return out
