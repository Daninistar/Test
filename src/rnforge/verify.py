"""`rnforge verificar`: a plain-language checklist of what is actually applied.

Works only from the running daemon's heartbeat (live.json), so it never
touches the SMU / EC / GPU and cannot interfere with the daemon.
"""
from __future__ import annotations

STALE_S = 15.0
TOL_W = 1.5

ICON = {"ok": "[OK]   ", "warn": "[AVISO]", "fail": "[FALLO]", "info": "[INFO] "}

MODE_ES = {"default": "Equilibrado", "performance": "Rendimiento", "quiet": "Silencioso", "cool": "Frío"}


def check(snap: dict, age_s: float | None) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    add = lambda lvl, title, detail="": out.append((lvl, title, detail))  # noqa: E731

    # 1. is the daemon running?
    if not snap:
        add("fail", "El daemon de rnforge no se ha ejecutado nunca",
            "Windows: Start-ScheduledTask rnforge   (o: python -m rnforge daemon --tui)")
        return out
    if not snap.get("running"):
        add("fail", "El daemon está detenido", "Se cerró correctamente; los ajustes ya no se mantienen. "
            "Windows: Start-ScheduledTask rnforge")
        return out
    if age_s is None or age_s > STALE_S:
        add("fail", "El daemon no responde",
            (f"Último latido hace {age_s:.0f} s" if age_s is not None else "Sin latido")
            + ". Puede haberse cerrado de golpe: Start-ScheduledTask rnforge")
        return out
    add("ok", f"Daemon en marcha (PID {snap.get('pid')}, latido hace {age_s:.0f} s)")

    # 2. profile / safe mode
    prof = snap.get("profile") or "?"
    game = snap.get("game")
    add("ok", f"Perfil activo: {prof}" + (f"  (juego detectado: {game})" if game else ""),
        f"Corriente: {'enchufado' if snap.get('on_ac') else 'batería' if snap.get('on_ac') is False else '?'}"
        f" · carga: {snap.get('state')}")
    if snap.get("safe_mode"):
        add("warn", "MODO SEGURO activo: undervolt desactivado",
            f"Se reinició mientras se probaba '{snap['safe_mode']}'. Quitar: python -m rnforge safe-mode --clear")

    be = snap.get("backends", {})
    tgt = snap.get("target", {}) or {}
    cpu = snap.get("cpu") or {}

    errs = snap.get("backend_errors") or {}
    cb = snap.get("cpu_bios") or {}

    # 3. CPU power limits really in the SMU?
    if be.get("cpu") == "hp-bios":
        if cb.get("ok") and cb.get("sent"):
            add("ok", f"Límites de la CPU enviados a la BIOS de HP: PL1 {cb['sent'][0]} W / PL2 {cb['sent'][1]} W",
                "Sin RyzenAdj no se puede leer el valor real del chip ni la temperatura de la CPU. "
                "Motivo: " + _why_cpu(errs.get("cpu")))
        elif cb.get("ok") is False:
            add("fail", "Límites de la CPU: la BIOS de HP los rechazó",
                f"{cb.get('error')}. RyzenAdj tampoco está disponible: {_why_cpu(errs.get('cpu'))}")
        else:
            add("info", "Límites de la CPU vía BIOS de HP: aún no enviados", "Espera unos segundos y repite")
    elif be.get("cpu") not in ("ryzenadj", "sim"):
        add("fail", "Límites de la CPU: NO se pueden aplicar", _why_cpu(errs.get("cpu")))
    else:
        want, got = tgt.get("cpu_stapm_w"), cpu.get("stapm_limit_w")
        if want is None or got is None:
            add("info", "Límites de la CPU: sin dato todavía", "Espera unos segundos y repite")
        elif abs(want - got) <= TOL_W:
            add("ok", f"Límite de la CPU aplicado: {got:.0f} W" + (" (adaptativo)" if tgt.get("adaptive") else ""),
                f"fast {cpu.get('fast_limit_w') or 0:.0f} W · slow {cpu.get('slow_limit_w') or 0:.0f} W · "
                f"Tctl {cpu.get('tctl_c') or 0:.0f} °C · consumo {cpu.get('socket_w') or 0:.0f} W")
        else:
            add("warn", f"Límite de la CPU: pedido {want:.0f} W, el chip tiene {got:.0f} W",
                "El firmware de HP lo está cambiando; rnforge lo reaplica. Si persiste, pon "
                "sync_bios_power_limits = true en [hp] del perfil.")
        if (snap.get("drift_reverts") or 0) >= 5:
            add("warn", f"El firmware ha revertido los límites {snap['drift_reverts']} veces")

    # 4. GPU control
    gpu = snap.get("gpu") or {}
    if be.get("gpu") in ("adlx", "amdgpu-sysfs", "sim"):
        if gpu.get("active"):
            add("ok", f"RX 6550M controlada ({be['gpu']}): {gpu.get('power_w') or 0:.0f} W"
                + (f", objetivo {tgt['gpu_w']:.0f} W" if tgt.get("gpu_w") else "")
                + (f", {gpu['fps']:.0f} FPS" if gpu.get("fps") else ""),
                f"hotspot {gpu.get('junction_c') or 0:.0f} °C")
        else:
            add("ok", f"RX 6550M controlada ({be['gpu']}), ahora dormida",
                "Normal sin juego abierto: se despierta al jugar y entonces se aplican sus límites")
    else:
        add("fail", "RX 6550M: sin control", _why_gpu(errs.get("gpu")))

    # 5. HP Victus
    hp, want_hp = snap.get("hp"), snap.get("wanted_hp") or {}
    if be.get("vendor") and hp:
        m, wm = hp.get("thermal_mode"), want_hp.get("thermal_mode")
        if m and (not wm or m == wm):
            add("ok", f"Modo térmico HP: {MODE_ES.get(m, m)}")
        elif m:
            add("warn", f"Modo térmico HP: {MODE_ES.get(m, m)} (el perfil pide {MODE_ES.get(wm, wm)}, "
                "tu BIOS no lo admite)")
        else:
            add("warn", "Modo térmico HP: no se pudo cambiar")
        rpm = hp.get("fan_rpm") or [0, 0]
        curve, wc = hp.get("fan_curve"), want_hp.get("fan_curve", "auto")
        if hp.get("fan_blind"):
            add("warn", f"Ventiladores: automático de HP (la curva '{wc}' está en pausa)",
                f"rnforge no puede leer la temperatura de la CPU sin RyzenAdj, así que no controla los "
                f"ventiladores a ciegas. CPU {rpm[0]} rpm · GPU {rpm[1]} rpm")
        elif hp.get("fan_emergency"):
            add("warn", f"Ventiladores AL MÁXIMO por temperatura alta ({rpm[0]}/{rpm[1]} rpm)")
        elif curve == wc or (wc == "auto" and curve == "auto"):
            add("ok", f"Ventiladores: curva '{curve}'", f"CPU {rpm[0]} rpm · GPU {rpm[1]} rpm")
        else:
            add("warn", f"Ventiladores: '{curve}' (el perfil pide '{wc}')",
                "La BIOS rechazó el control manual; quedan en automático de HP")
        if hp.get("bios_pl_synced"):
            add("ok", "Límites PL1/PL2 también escritos en la BIOS de HP")
    elif want_hp:
        add("info", "Funciones HP Victus no activas", "No se detectó la BIOS WMI de HP (¿sin administrador?)")

    # 6. emergencies / recent events
    if tgt.get("emergency"):
        add("warn", "Emergencia térmica en curso: potencia al mínimo durante 30 s")
    elif snap.get("emergencies"):
        add("info", f"{snap['emergencies']} emergencias térmicas desde que arrancó")
    ev = snap.get("events") or []
    if ev:
        add("info", "Últimos eventos", "\n".join(ev[-5:]))
    return out


def _why_cpu(e: str | None) -> str:
    e = e or ""
    low = e.lower()
    if "not found" in low or "no se encontr" in low:
        return ("No se encontró libryzenadj.dll. Vuelve a ejecutar scripts\\install_windows.ps1 "
                "(si borraste C:\\rnforge, la carpeta vendor con RyzenAdj se borró con ella).")
    if "winring" in low or "driver" in low or "init" in low:
        return ("RyzenAdj no pudo cargar su driver WinRing0 (Defender / lista de drivers vulnerables lo "
                f"bloquean). Detalle: {e}")
    return f"RyzenAdj no disponible: {e or 'motivo desconocido'}"


def _why_gpu(e: str | None) -> str:
    e = e or ""
    low = e.lower()
    if "not found" in low:
        return ("No se encontró adlxbridge.exe. Vuelve a ejecutar scripts\\install_windows.ps1 "
                "(lo copia a C:\\rnforge\\vendor).")
    if "init failed" in low:
        return "ADLX no arrancó: instala o actualiza AMD Software: Adrenalin Edition. Detalle: " + e
    if "exited" in low or not e:
        return ("adlxbridge.exe se cerró al arrancar. Pruébalo a mano: "
                "C:\\rnforge\\vendor\\adlxbridge.exe info" + (f" (detalle: {e})" if e else ""))
    return "ADLX: " + e


def render(items) -> str:
    lines = []
    for lvl, title, detail in items:
        lines.append(f"{ICON[lvl]} {title}")
        for d in (detail or "").splitlines():
            lines.append(f"         {d}")
    n_fail = sum(1 for i in items if i[0] == "fail")
    n_warn = sum(1 for i in items if i[0] == "warn")
    lines.append("")
    lines.append("Todo aplicado correctamente." if not n_fail and not n_warn else
                 f"{n_fail} fallo(s), {n_warn} aviso(s): mira las líneas marcadas.")
    return "\n".join(lines)
