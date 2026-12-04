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

**Windows 10/11** (PowerShell como administrador):
```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\install_windows.ps1
rnforge diagnose
```
Descarga RyzenAdj, clona el SDK ADLX, compila `adlxbridge.exe` (necesita Visual Studio Build Tools con C++ y CMake) y registra una tarea programada al iniciar sesión.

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

Orden recomendado: `diagnose` → `tune-co` → `tune-gpu` → `daemon`. Los perfiles usan `"tuned"` para tomar automáticamente tus resultados.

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
  tuning/                Curve Optimizer, undervolt GPU, estrés autoverificado, errores WHEA/MCE, calibración
  profiles/builtin/      perfiles TOML + games.toml
native/adlxbridge/       puente C++ a AMD ADLX
```

Tests: `pip install -e .[dev] && pytest` (34 tests: codificación CO, parseo de amdgpu, PID, árbitro, demonio completo en simulación, recuperación tras cuelgue del tuner).

## Estado y limitaciones (honestas)

- Desarrollado y probado en **simulación** y con tests; **no** se ha ejecutado aún en un 7535HS + 6550M real. Empieza por `diagnose`, `status` y `apply equilibrado` antes de `extremo` o de los tuners.
- `adlxbridge` se ha comprobado sintácticamente contra las cabeceras oficiales de ADLX, pero hay que compilarlo en Windows con MSVC.
- Algunos fabricantes bloquean o sobrescriben límites desde la BIOS/EC; rnforge los reafirma, pero no puede saltarse un bloqueo de firmware.
- El control de ventiladores depende del EC de cada marca (HP, Lenovo, ASUS…) y no está incluido; `platform_profile` en Linux sí cambia el modo del fabricante.

Basado en: [FlyGoat/RyzenAdj](https://github.com/FlyGoat/RyzenAdj), [AMD ADLX SDK](https://github.com/GPUOpen-LibrariesAndSDKs/ADLX), [amkillam/ryzen_smu](https://github.com/amkillam/ryzen_smu), documentación de amdgpu y amd-pstate del kernel Linux.
