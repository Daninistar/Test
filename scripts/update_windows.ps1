# rnforge - actualizar a la ultima version de GitHub sin perder vendor\ (RyzenAdj, adlxbridge)
#   cd C:\rnforge ; Set-ExecutionPolicy -Scope Process Bypass -Force ; .\scripts\update_windows.ps1
param([string]$Repo = "Daninistar/Test", [string]$Branch = "main")
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$zip = Join-Path $env:TEMP "rnforge-update.zip"
$tmp = Join-Path $env:TEMP "rnforge-update"

Write-Host "==> Descargando $Repo ($Branch)"
Invoke-WebRequest "https://github.com/$Repo/archive/refs/heads/$Branch.zip" -OutFile $zip
Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
Expand-Archive $zip -DestinationPath $tmp -Force
$src = Get-ChildItem $tmp -Directory | Select-Object -First 1

Write-Host "==> Parando el daemon"
Stop-ScheduledTask rnforge -ErrorAction SilentlyContinue
Start-Sleep -Seconds 3

Write-Host "==> Copiando archivos (vendor\ y tus perfiles se conservan)"
Get-ChildItem $src.FullName -Force | Where-Object { $_.Name -ne "vendor" } | ForEach-Object {
    Copy-Item $_.FullName -Destination $Root -Recurse -Force
}
$pre = Join-Path $Root "native\adlxbridge\prebuilt\adlxbridge.exe"
$ven = Join-Path $Root "vendor"
if ((Test-Path $pre) -and (Test-Path $ven)) { Copy-Item $pre $ven -Force }
python -m pip install -e "$Root[tui]" | Out-Null

if (-not (Test-Path (Join-Path $ven "ryzenadj"))) {
    Write-Warning "Falta vendor\ryzenadj: ejecuta .\scripts\install_windows.ps1 una vez."
}
Write-Host "==> Arrancando el daemon"
Start-ScheduledTask rnforge -ErrorAction SilentlyContinue
Start-Sleep -Seconds 8
python -m rnforge verificar
