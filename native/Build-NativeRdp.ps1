#Requires -Version 5.1
<#
.SYNOPSIS
    Compiles MSTSCLib.dll (from Windows' own mstscax.dll) and ClaudeVMNative.dll locally.
#>
$ErrorActionPreference = 'Stop'

$csc = Get-ChildItem 'C:\Windows\Microsoft.NET\Framework64\v4.0*\csc.exe' -ErrorAction SilentlyContinue |
    Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
if (-not $csc) {
    throw '.NET Framework 4.x csc.exe was not found.'
}

Push-Location $PSScriptRoot
try {
    try {
        Write-Host '[1/3] Compiling ImportRdp.exe...' -ForegroundColor Cyan
        & $csc /nologo /target:exe /out:ImportRdp.exe ImportRdp.cs
        if ($LASTEXITCODE -ne 0) { throw "ImportRdp.cs compile failed (exit=$LASTEXITCODE)" }

        Write-Host '[2/3] Generating MSTSCLib.dll from System32\mstscax.dll...' -ForegroundColor Cyan
        & .\ImportRdp.exe MSTSCLib.dll
        if ($LASTEXITCODE -ne 0) { throw "ImportRdp.exe failed (exit=$LASTEXITCODE)" }
    } finally {
        Remove-Item -LiteralPath '.\ImportRdp.exe' -Force -ErrorAction SilentlyContinue
    }

    Write-Host '[3/3] Compiling ClaudeVMNative.dll...' -ForegroundColor Cyan
    & $csc /nologo /langversion:5 /warn:4 /warnaserror+ /target:library /out:ClaudeVMNative.dll /r:MSTSCLib.dll /r:System.Windows.Forms.dll /r:System.Drawing.dll NativeRdpHost.cs NativeTrayMenu.cs
    if ($LASTEXITCODE -ne 0) { throw "ClaudeVMNative.dll compile failed (exit=$LASTEXITCODE)" }

    Write-Host '[OK] Built native/MSTSCLib.dll and native/ClaudeVMNative.dll successfully.' -ForegroundColor Green
} finally {
    Pop-Location
}
