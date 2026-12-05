# rnforge - instalador para Windows 10/11 (ejecutar en PowerShell como Administrador)
#   cd C:\rnforge            (la carpeta del proyecto, NO C:\Windows\system32)
#   Set-ExecutionPolicy -Scope Process Bypass -Force
#   .\scripts\install_windows.ps1
param(
    [switch]$NoTask,          # no registrar la tarea programada
    [switch]$SkipBridge,      # no instalar adlxbridge (sin control de la RX 6550M)
    [switch]$BuildBridge      # compilar adlxbridge con MSVC en vez de usar el precompilado
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Vendor = Join-Path $Root "vendor"
New-Item -ItemType Directory -Force -Path $Vendor | Out-Null

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw "Ejecuta este script como Administrador." }

Write-Host "==> Python y dependencias"
$py = (Get-Command python -ErrorAction SilentlyContinue)
if (-not $py) { throw "Instala Python 3.11+ (winget install Python.Python.3.12)" }
python -m pip install --upgrade pip | Out-Null
python -m pip install -e "$Root[tui]"

Write-Host "==> RyzenAdj (FlyGoat/RyzenAdj, ultima version)"
$rel = Invoke-RestMethod "https://api.github.com/repos/FlyGoat/RyzenAdj/releases/latest"
$asset = $rel.assets | Where-Object { $_.name -match "win.*\.zip$|\.zip$" } | Select-Object -First 1
$zip = Join-Path $env:TEMP $asset.name
Invoke-WebRequest $asset.browser_download_url -OutFile $zip
$dst = Join-Path $Vendor "ryzenadj"
Remove-Item -Recurse -Force $dst -ErrorAction SilentlyContinue
Expand-Archive $zip -DestinationPath $dst
$dll = Get-ChildItem -Recurse $dst -Filter libryzenadj.dll | Select-Object -First 1
if (-not $dll) { throw "libryzenadj.dll no encontrada en el release" }
[Environment]::SetEnvironmentVariable("RNFORGE_RYZENADJ", $dll.FullName, "Machine")
$env:RNFORGE_RYZENADJ = $dll.FullName
Write-Host "    $($dll.FullName)"
if (Get-ChildItem -Recurse $dst -Filter "WinRing0*" -ErrorAction SilentlyContinue) {
    Write-Warning "Este release de RyzenAdj incluye el driver WinRing0 para acceder al SMU. Microsoft Defender
lo detecta como 'VulnerableDriver:WinNT/Winring0' (CVE-2020-14979). Permitirlo es un riesgo de seguridad real
(cualquier programa con admin podria abusar de el). Decide tu si lo aceptas; sin el, rnforge solo podra
leer telemetria de CPU y aplicar los ajustes de Windows/GPU."
}

$prebuilt = Join-Path $Root "native\adlxbridge\prebuilt\adlxbridge.exe"
if (-not $SkipBridge -and -not $BuildBridge -and (Test-Path $prebuilt)) {
    Write-Host "==> adlxbridge (precompilado, no necesita Visual Studio)"
    Copy-Item $prebuilt $Vendor -Force
    Write-Host "    $(Join-Path $Vendor 'adlxbridge.exe')"
} elseif (-not $SkipBridge) {
    Write-Host "==> AMD ADLX SDK + adlxbridge (compilando con MSVC)"
    $adlx = Join-Path $Vendor "ADLX"
    $git = Get-Command git -ErrorAction SilentlyContinue
    if (-not (Test-Path $adlx) -and $git) { git clone --depth 1 https://github.com/GPUOpen-LibrariesAndSDKs/ADLX $adlx }
    $cmake = Get-Command cmake -ErrorAction SilentlyContinue
    if (-not (Test-Path $adlx)) {
        Write-Warning "git no encontrado: no se pudo descargar ADLX (winget install Git.Git)."
    } elseif ($cmake) {
        $src = Join-Path $Root "native\adlxbridge"
        cmake -S $src -B "$src\build" -DADLX_ROOT="$adlx"
        cmake --build "$src\build" --config Release
        Copy-Item "$src\build\Release\adlxbridge.exe" $Vendor -Force
        Write-Host "    adlxbridge.exe listo"
    } else {
        Write-Warning "cmake/Visual Studio Build Tools no encontrados (solo hacen falta con -BuildBridge)."
    }
}

if (-not $NoTask) {
    Write-Host "==> Tarea programada (al iniciar sesion, privilegios maximos)"
    $pyw = (Get-Command pythonw).Source
    $action = New-ScheduledTaskAction -Execute $pyw -Argument "-m rnforge daemon --log `"$env:ProgramData\rnforge\telemetry.jsonl`""
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit 0
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -RunLevel Highest -LogonType Interactive
    Register-ScheduledTask -TaskName "rnforge" -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Force | Out-Null
    Write-Host "    Tarea 'rnforge' registrada. Iniciala ya con: Start-ScheduledTask rnforge"
}

Write-Host "`nListo. Siguiente paso (en esta misma ventana):"
Write-Host "    python -m rnforge diagnose"
Write-Host "    python -m rnforge hp info"
Write-Host "    Start-ScheduledTask rnforge      # arranca el optimizador (luego se inicia solo al encender)"
Write-Host "    python -m rnforge verificar      # comprueba que todo esta aplicado"
Write-Host "(el comando corto 'rnforge' funciona al abrir una ventana nueva de PowerShell)"
