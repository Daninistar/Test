# rnforge: servidor de llamadas a la BIOS de HP (hpqBIntM) por stdin/stdout.
# Protocolo: una linea "<command> <commandtype> <hexdata|-> <outsize>" -> una linea JSON {rc, data}.
# outsize debe ser 0, 4, 128, 1024 o 4096 (elige el metodo hpqBIOSInt<outsize>).
$ErrorActionPreference = 'Stop'
$ns = 'root\wmi'
$sign = [byte[]](0x53, 0x45, 0x43, 0x55)   # "SECU"

function Out-Json($obj) { [Console]::Out.WriteLine(($obj | ConvertTo-Json -Compress)); [Console]::Out.Flush() }

try {
    $cls = Get-CimClass -Namespace $ns -ClassName hpqBDataIn
    $bios = Get-CimInstance -Namespace $ns -ClassName hpqBIntM | Select-Object -First 1
    if (-not $bios) { throw "hpqBIntM no encontrado (no es un equipo HP con BIOS WMI)" }
    Out-Json @{ ok = $true }
} catch {
    Out-Json @{ ok = $false; error = $_.Exception.Message }
    exit 1
}

while ($null -ne ($line = [Console]::In.ReadLine())) {
    $p = $line.Trim().Split(' ')
    if ($p[0] -eq 'quit') { break }
    try {
        $cmd = [uint32]$p[0]; $type = [uint32]$p[1]; $hex = $p[2]; $out = [int]$p[3]
        $props = @{ Sign = $sign; Command = $cmd; CommandType = $type; Size = [uint32]0 }
        if ($hex -ne '-') {
            $data = [byte[]]($hex -split '(..)' | Where-Object { $_ } | ForEach-Object { [Convert]::ToByte($_, 16) })
            $props.hpqBData = $data
            $props.Size = [uint32]$data.Length
        }
        $in = New-CimInstance -CimClass $cls -Property $props -ClientOnly
        $r = Invoke-CimMethod -InputObject $bios -MethodName ("hpqBIOSInt" + $out) -Arguments @{ InData = [ciminstance]$in }
        $o = $r.OutData
        $hexout = ''
        if ($out -gt 0 -and $o.Data) { $hexout = ($o.Data | ForEach-Object { $_.ToString('x2') }) -join '' }
        Out-Json @{ rc = [int]$o.rwReturnCode; data = $hexout }
    } catch {
        Out-Json @{ rc = -1; error = $_.Exception.Message }
    }
}
