# rnforge — optimizador avanzado para Ryzen 5 7535HS + Radeon RX 6550M

Optimizador **adaptativo** hecho a medida para esta combinación concreta:

| | Chip | Lo que importa para optimizar |
|---|---|---|
| CPU | **Ryzen 5 7535HS** (Rembrandt-R, Zen 3+, 6 nm, 6C/12T, 1 CCX, 16 MB L3) | cTDP 35–54 W, Tjmax 95 °C, Curve Optimizer vía SMU (mensajes `0x4C`/`0x4B`), CPPC/EPP |
| iGPU | Radeon 660M (RDNA2, 6 CU, VCN 3.1) | **sí** tiene codificador H.264/HEVC y decodificación AV1 |
| dGPU | **RX 6550M** (Navi 24, RDNA2, 16 CU, 4 GB GDDR6 64-bit, 16 MB Infinity Cache) | **PCIe 4.0 x4**, **sin codificador de vídeo ni AV1**, TGP 50–80 W según fabricante |

No es "otro script de powercfg". Lo que hace:

### 1. Árbitro de potencia CPU↔GPU en tiempo real (un "SmartShift" por software)
CPU y GPU comparten heat-pipes. Cada vatio que gasta el componente que **no** es el cuello de botella solo calienta al que sí lo es. rnforge:
- clasifica la carga cada segundo (`gpu_bound`, `cpu_bound`, `fps_capped`, `cpu_heavy`, `light`, `idle`) usando el **hilo más cargado**, no el uso medio (un hilo principal saturado en 12 hilos = solo un 8 % de uso medio);
- mueve el presupuesto térmico hacia el cuello de botella con un **PID térmico** (mantiene Tctl/hotspot en objetivo en vez de rebotar contra 95/110 °C), limitación de pendiente (W/s) y banda muerta;
- **modo eficiencia por FPS**: con `fps_target`, un segundo PID baja vatios mientras los FPS sigan en objetivo → mismos FPS, menos ruido y calor.

### 2. Curve Optimizer automático por núcleo (6 núcleos)
`rnforge tune-co` busca el undervolt estable de **cada núcleo**:
- carga *light* (un hilo, ráfagas + pausas → boost a 4,55 GHz y transiciones V/F, donde aparece la inestabilidad de Zen 3+) y *heavy* (ambos hilos SMT);
- cálculos **autoverificados** contra referencias a stock: detecta errores silenciosos, no solo cuelgues;
- revisa **WHEA-Logger** (Windows) / **MCE** (Linux) tras cada prueba;
- **resistente a cuelgues**: un diario con `fsync` anota cada prueba; si el portátil se cuelga, al volver se marca ese valor como inestable y la búsqueda continúa;
- usa el ranking CPPC *preferred core* (Linux ≥ 6.9) como punto de partida;
- validación conjunta de los 6 núcleos + margen de seguridad.

### 3. Undervolt automático de la RX 6550M
`rnforge tune-gpu`: offset `OD_VDDGFX_OFFSET` (Linux) o voltaje ADLX (Windows), con kernel OpenCL autoverificado o tu propio benchmark, detección de reset/TDR del driver. En un portátil con TGP fijo, menos voltaje = **más MHz sostenidos con los mismos vatios**. Alternativa: `--adlx-auto` usa el auto-undervolt oficial de AMD.

### 4. Puente nativo C++ a AMD ADLX (Windows)
`native/adlxbridge`: proceso persistente (sin re-inicializar ADLX en cada lectura) que expone ajuste manual RDNA2 (frecuencia mín/máx, voltaje), VRAM, límite de potencia/TDC, presets, auto-tuning, Smart Access Memory, **FPS del juego** y ajustes 3D: **RSR, AFMF (Fluid Motion Frames), Anti-Lag, Chill, Boost, RIS, FRTC** — por juego.

### 5. Conocimiento específico de estos chips
- **Enrutado de GPU por aplicación**: juegos → RX 6550M; OBS/Discord/navegadores/vídeo → 660M (la Navi 24 no puede codificar vídeo ni decodificar AV1; así además la dGPU duerme en D3cold).
- **No despierta la dGPU dormida** para leer sensores (leer hwmon de una dGPU en D3cold gasta varios vatios en batería).
- **Aviso de desbordamiento de VRAM**: con 4 GB y PCIe x4 (~8 GB/s), pasar del 95 % de VRAM hunde los mínimos de FPS.
- **Verificación del enlace PCIe** bajo carga (debe ser Gen4 x4) y de Resizable BAR.
- **Corrección de "drift"**: muchos firmwares OEM (HP Victus/Omen, Lenovo, ASUS) reescriben STAPM/PPT cada pocos segundos; rnforge lee los límites del PM table y los reafirma.
- **Reanudación tras suspensión**: el SMU olvida límites y Curve Optimizer al dormir → se detecta y se reaplica todo.
- **EcoQoS** (modo eficiencia de Windows 11) para launchers/navegadores mientras juegas: en una APU de 35–54 W cada vatio cuenta.

### 6. Seguridad
- Límites duros por chip en `hardware/specs.py` (STAPM ≤ 54 W, fast ≤ 65 W, Tctl ≤ 95 °C, CO ∈ [-30, +10], GPU solo undervolt, nunca sobrevoltaje). Ningún perfil puede saltárselos.
- Se niega a escribir en el SMU si la CPU no es Rembrandt (salvo `RNFORGE_FORCE=1`).
- **Emergencia térmica** (Tctl ≥ 97 °C o hotspot ≥ 108 °C): límites mínimos 30 s.
- **Centinela de último estado bueno**: si el equipo se reinicia con undervolt sin confirmar (15 min estable), el siguiente arranque entra en **modo seguro** sin CO ni undervolt.
- Todo lo del SMU es volátil: un reinicio devuelve el equipo a stock.

## Instalación

**Windows 10/11** (PowerShell como administrador). Requisito: Python 3.11+ (`winget install Python.Python.3.12`). **No hace falta Visual Studio**: `adlxbridge.exe` va precompilado en `native/adlxbridge/prebuilt/` (si prefieres compilarlo tú: `-BuildBridge` con VS Build Tools, o `build_mingw.sh` desde WSL/Linux).
```powershell
# 1. Descargar el proyecto a C:\rnforge (si el repo es privado, descarga el ZIP desde GitHub con el navegador: Code -> Download ZIP)
Invoke-WebRequest https://github.com/Daninistar/Test/archive/refs/heads/main.zip -OutFile $env:TEMP\rnforge.zip
Expand-Archive $env:TEMP\rnforge.zip -DestinationPath $env:TEMP\rnforge-src -Force
Move-Item $env:TEMP\rnforge-src\* C:\rnforge
# 2. Instalar (desde la carpeta del proyecto, no desde C:\Windows\system32)
cd C:\rnforge
Set-ExecutionPolicy -Scope Process Bypass -Force
.\scripts\install_windows.ps1
python -m rnforge diagnose
```
No borres ni muevas `C:\rnforge` después: la instalación apunta a esa carpeta. Para **actualizar** usa `.\scripts\update_windows.ps1` (descarga la última versión, conserva `vendor\` y tus ajustes, reinicia el daemon y ejecuta `verificar`).

**Sin RyzenAdj** (Defender bloquea WinRing0): en una HP Victus rnforge envía los límites de la CPU por la BIOS de HP (como OMEN Gaming Hub), pero no puede leer la temperatura de la CPU, así que deja los ventiladores en el automático de HP en vez de aplicar curvas propias.
Instala las dependencias de Python, descarga RyzenAdj, copia `adlxbridge.exe` y registra una tarea programada al iniciar sesión.

> ⚠️ RyzenAdj en Windows usa el driver WinRing0, que Microsoft Defender marca como `VulnerableDriver:WinNT/Winring0` (CVE-2020-14979). Permitirlo es un riesgo real; sin él, rnforge sigue aplicando los ajustes de Windows y GPU pero no los límites/CO de la CPU.

**Linux**:
```bash
sudo ./scripts/install_linux.sh
# kernel: amd_pstate=active amdgpu.ppfeaturemask=0xffffffff  + módulo ryzen_smu (o iomem=relaxed)
sudo rnforge diagnose
sudo systemctl start rnforge
```

## Uso

```bash
rnforge profiles                      # lista perfiles
rnforge apply rendimiento             # aplica uno una vez
rnforge daemon --ac adaptativo --dc bateria --tui   # servicio adaptativo con panel en vivo
rnforge monitor                       # solo panel
rnforge tune-co --yes                 # Curve Optimizer por núcleo (~30-60 min)
rnforge tune-gpu --yes --cmd "C:\FurMark\furmark.exe --demo furmark-gl --max-time 180"
rnforge gpu-pref "C:\Games\cs2.exe" high_performance
rnforge reset                         # CO=0 y GPU de fábrica
rnforge safe-mode --clear
```

### ¿Cómo sé que está todo aplicado?

```powershell
python -m rnforge verificar
```
Lee el estado que el daemon publica cada 2 s (`%ProgramData%\rnforge\live.json`), sin tocar el hardware, y muestra una lista `[OK] / [AVISO] / [FALLO]`: daemon en marcha, perfil activo, límite de la CPU pedido vs. el que tiene realmente el chip, control de la RX 6550M, modo térmico y curva de ventiladores de HP, modo seguro y emergencias. Termina con «Todo aplicado correctamente» (código de salida 0) o con el número de fallos. Para verlo en vivo: `python -m rnforge daemon --tui` (con la tarea programada parada).

Orden recomendado: `diagnose` → `tune-co` → `tune-gpu` → `daemon` → `verificar`. Los perfiles usan `"tuned"` para tomar automáticamente tus resultados.

### Perfiles incluidos
| Perfil | CPU (STAPM/slow/fast) | GPU | Para qué |
|---|---|---|---|
| `bateria` | 12/15/20 W, sin boost | 30 W, ≤1600 MHz | autonomía |
| `silencio` | 20/25/30 W | 45 W | ventiladores bajos |
| `equilibrado` | 35/42/50 W (stock) | 65 W | diario, con undervolt |
| `rendimiento` | 45/50/58 W | 80 W | enchufado |
| `extremo` | 54/60/65 W | 90 W | base refrigeradora |
| `adaptativo` | dinámico | dinámico | **jugar (recomendado)** |
| `esports` | prioriza CPU, Anti-Lag, sin AFMF | | CS2, Valorant, LoL |
| `aaa` | CPU justa, todo a la GPU, RIS | | juegos limitados por GPU |

Crea los tuyos en `%APPDATA%\rnforge\profiles\` o `~/.config/rnforge/profiles/` con `inherits = "adaptativo"`. Reglas por juego en `games.toml` (perfil, GPU, `fps_target`, RSR/AFMF…).

## HP Victus 15 (fb1xxx / fb0xxx)

rnforge habla directamente con la **BIOS WMI de HP** (la misma interfaz que usan OMEN Gaming Hub, el driver `hp-wmi` de Linux y OmenMon), así que no hace falta tener Gaming Hub abierto:

| Función | Windows | Linux |
|---|---|---|
| Modo térmico del EC (Eco/Equilibrado/Rendimiento) | `root\wmi` → `hpqBIntM`, comando `0x20008` tipo `0x1A` | `platform_profile` |
| Curvas de ventilador propias (CPU+GPU) | niveles `0x2E` + keepalive | `hwmon` "hp" → `pwm1_enable`/`pwm1` (si tu placa está en hp-wmi) |
| Ventilador al máximo | `0x27` | `pwm1_enable=0` |
| PL1/PL2 del EC (opcional) | `0x29` | — |
| rpm de ventiladores | `0x2D` | `fan*_input` |

Cómo encaja con el resto:

1. **Primero el modo térmico, después RyzenAdj.** Al cambiar de modo el EC reescribe su tabla de PL1/PL2; rnforge lo aplica antes y luego impone sus propios límites del SMU, así que no se "pisan".
2. **Curvas de ventilador** en `profiles/builtin/fan_curves.toml` (`silencioso`, `equilibrado`, `rendimiento`, `juego`): puntos `[temperatura, %]` para CPU (Tctl) y GPU (hotspot), con histéresis, rampa limitada y acoplamiento entre ambos (comparten heatpipes). El % se mapea entre el mínimo y el máximo de la tabla de ventiladores que reporta *tu* BIOS.
3. **Keepalive:** el firmware vuelve los ventiladores a automático si pasan **120 s** sin comandos; el daemon reenvía cada ≤90 s. Si rnforge se cierra o se cuelga, el portátil vuelve solo a su control de fábrica (failsafe).
4. **Emergencia:** CPU ≥ 95 °C o GPU ≥ 105 °C → ventilador al máximo hasta bajar 10 °C, además del recorte de potencia.
5. Al salir del daemon se restaura el modo automático de ventiladores.

En cada perfil (sección `[hp]`):

```toml
[hp]
thermal_mode = "performance"     # default | performance | quiet | cool  (V1 no tiene quiet → cae a default)
fan_curve = "juego"              # auto | max | silencioso | equilibrado | rendimiento | juego | <tu curva>
sync_bios_power_limits = false   # true: escribe también PL1/PL2 en el EC (útil si el EC revierte el STAPM)
```

Perfiles: `bateria`/`silencio` → quiet + silencioso, `equilibrado` → default + equilibrado, `rendimiento` → performance + rendimiento, `adaptativo`/`esports`/`aaa` → performance + juego.

```bash
rnforge hp info                  # placa, versión de política térmica, modos, tabla y rpm de ventiladores, MUX
rnforge hp mode performance
rnforge hp fans auto|max
rnforge hp fanset 45 50 --hold   # niveles fijos (x100 rpm); --hold mantiene el keepalive
rnforge hp pl 45 54              # PL1/PL2 del EC;  rnforge hp pl reset
rnforge daemon --sim aaa_gpu_bound   # todo lo anterior funciona también con --sim (EC emulado)
```

Simulación, AAA limitado por GPU (Tctl medio / rpm): `auto` 74.4 °C / 4762 · `juego` 72.7 °C / 4918 · `silencioso` 77.9 °C / 4149 · `max` 66.9 °C / 6000.

Notas sobre placas: la Victus 15-fb0xxx (placa **8A3D**) está en el driver `hp-wmi` del kernel. Para la **fb1xxx** (7535HS + RX 6550M) el ID **8C30** sale de un único informe público y **no está confirmado**: en Windows da igual (se detecta por la propia BIOS WMI), pero en Linux el control manual de ventiladores solo existe si tu kernel incluye tu placa. Ejecuta `rnforge hp info` o `rnforge diagnose` y mira el ID. Los modos GPU de HP (cTGP/PPAB) son exclusivos de NVIDIA y no se usan con la RX 6550M.

En Windows hay que ejecutar como administrador. rnforge **no** usa WinRing0 (driver vulnerable, CVE-2020-14979, bloqueado por Defender).

## Simulador

Todo el sistema de control se puede probar sin tocar hardware: un modelo térmico de portátil con disipador compartido, STAPM como media exponencial, DVFS, Curve Optimizer con límite de estabilidad oculto por núcleo, y desbordamiento de VRAM por PCIe x4.

```bash
rnforge simbench
rnforge daemon --sim esports_cpu_bound --duration 600
rnforge tune-co --sim
```

Resultado de `rnforge simbench` (15 min simulados, media tras 5 min):

| Escenario | Perfil | FPS | W (CPU+GPU) | FPS/W |
|---|---|---|---|---|
| eSports (CPU-bound) | rendimiento | 270.8 | 65.4 | 4.14 |
| eSports (CPU-bound) | **adaptativo** | 270.8 | **59.9** | **4.52** (+9 %) |
| Limitado a 60 FPS | rendimiento | 60.0 | 52.7 | 1.14 |
| Limitado a 60 FPS | **adaptativo** | 60.0 | **44.4** | **1.35** (+18 %) |
| AAA (GPU-bound) | rendimiento / adaptativo | 70.3 | 89.5 | 0.79 |

Son cifras del **modelo**, no de tu portátil: sirven para validar la lógica de control. Las ganancias reales dependen de tu chasis (mídelo con `rnforge calibrate` y el registro `--log`).

## Arquitectura

```
src/rnforge/
  hardware/specs.py      límites y datos de ambos chips (fuente única de verdad)
  hardware/detect.py     detección CPUID / PCI (VEN_1002 DEV_743F)
  platform/ryzenadj.py   ctypes → libryzenadj (PM table + SMU), codificación CO
  platform/linux_gpu.py  amdgpu sysfs: OD, hwmon, perfiles, PCIe, D3cold
  platform/linux_os.py   amd-pstate EPP, boost, platform_profile, ASPM
  platform/windows_os.py powercfg (EPP, boost mode, parking, ASPM, gráficos conmutables), EcoQoS, preferencia de GPU
  platform/windows_gpu.py cliente de adlxbridge
  platform/sim.py        simulador físico
  control/               PID, clasificador de cuello de botella, árbitro
  daemon/                bucle principal, detección de juegos, drift, suspensión, emergencias
  vendor/hp/             BIOS WMI de HP (modo térmico, ventiladores, PL del EC), servidor PowerShell, curvas, hp-wmi Linux
  tuning/                Curve Optimizer, undervolt GPU, estrés autoverificado, errores WHEA/MCE, calibración
  profiles/builtin/      perfiles TOML + games.toml
native/adlxbridge/       puente C++ a AMD ADLX
```

Tests: `pip install -e .[dev] && pytest` (52 tests: codificación CO, parseo de amdgpu, PID, árbitro, demonio completo en simulación, recuperación tras cuelgue del tuner, protocolo BIOS de HP, curvas y keepalive de ventiladores).

## Estado y limitaciones (honestas)

- Desarrollado y probado en **simulación** y con tests; **no** se ha ejecutado aún en un 7535HS + 6550M real. Empieza por `diagnose`, `status` y `apply equilibrado` antes de `extremo` o de los tuners.
- `adlxbridge.exe` se distribuye compilado con MinGW-w64 contra el SDK oficial de ADLX; no se ha probado aún con una RX 6550M real.
- Algunos fabricantes bloquean o sobrescriben límites desde la BIOS/EC; rnforge los reafirma, pero no puede saltarse un bloqueo de firmware.
- El control de ventiladores solo está implementado para **HP Victus/OMEN** (ver arriba) y no se ha probado aún en una Victus 15 real; en otras marcas `platform_profile` en Linux sí cambia el modo del fabricante.

Basado en: [hp-wmi del kernel Linux](https://github.com/torvalds/linux/blob/master/drivers/platform/x86/hp/hp-wmi.c), [OmenMon](https://github.com/OmenMon/OmenMon), [FlyGoat/RyzenAdj](https://github.com/FlyGoat/RyzenAdj), [AMD ADLX SDK](https://github.com/GPUOpen-LibrariesAndSDKs/ADLX), [amkillam/ryzen_smu](https://github.com/amkillam/ryzen_smu), documentación de amdgpu y amd-pstate del kernel Linux.
