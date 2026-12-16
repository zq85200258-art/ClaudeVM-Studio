#Requires -Version 5.1
<#
.SYNOPSIS
    Compiles the AF_HYPERV workspace transport from native/HvSocketBridge.cs:
      * native/ClaudeVMHvSock.dll      (library: ClaudeVMNative.HvSocket.HvSocketClient, host side / pythonnet)
      * native/ClaudeVMGuestAgent.exe  (guest daemon, /define:BUILD_AGENT, also --loopback-test for offline tests)
    Both are build outputs and are git-ignored; never commit them.
#>
[CmdletBinding()]
param(
    # Optional alternate output directory (used by hermetic tests); defaults to native\.
    [string]$OutputDirectory
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$csc = Get-ChildItem 'C:\Windows\Microsoft.NET\Framework64\v4.0*\csc.exe' -ErrorAction SilentlyContinue |
    Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
if (-not $csc) {
    $csc = Get-ChildItem 'C:\Windows\Microsoft.NET\Framework\v4.0*\csc.exe' -ErrorAction SilentlyContinue |
        Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $csc) {
    throw '.NET Framework 4.x csc.exe was not found.'
}

function Assert-NoReparse {
    param([string]$Path)
    $current = [IO.Path]::GetFullPath($Path)
    while ($current) {
        if (Test-Path -LiteralPath $current) {
            $item = Get-Item -LiteralPath $current -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Reparse point rejected: $current"
            }
        }
        $current = [IO.Path]::GetDirectoryName($current)
    }
}

function Invoke-Csc {
    param([string]$Label, [string[]]$Arguments)
    Write-Host $Label -ForegroundColor Cyan
    $output = @(& $csc @Arguments 2>&1 | ForEach-Object { "$_" })
    $exit = $LASTEXITCODE
    foreach ($line in $output) { if ($line.Trim()) { Write-Host "    $line" } }
    $diagnostics = @($output | Where-Object { $_ -match '\b(?:warning|error) CS[0-9]{4}\b' })
    if ($exit -ne 0) { throw "csc failed (exit=$exit, diagnostics=$($diagnostics.Count))" }
    if ($diagnostics.Count -gt 0) { throw "csc reported $($diagnostics.Count) diagnostic(s)" }
}

$native = $PSScriptRoot
$source = Join-Path $native 'HvSocketBridge.cs'
$outDir = if ($OutputDirectory) { [IO.Path]::GetFullPath($OutputDirectory) } else { $native }
Assert-NoReparse $outDir
if (-not [IO.Directory]::Exists($outDir)) { [void][IO.Directory]::CreateDirectory($outDir) }
$dll = Join-Path $outDir 'ClaudeVMHvSock.dll'
$exe = Join-Path $outDir 'ClaudeVMGuestAgent.exe'
foreach ($path in @($source, $dll, $exe)) { Assert-NoReparse $path }
if (-not [IO.File]::Exists($source)) { throw "Source not found: $source" }

$common = @('/nologo', '/langversion:5', '/warn:4', '/warnaserror+', '/optimize+', '/platform:anycpu')
Write-Host "Using $csc" -ForegroundColor DarkGray

Push-Location $native
try {
    Invoke-Csc '[1/2] Compiling ClaudeVMHvSock.dll (library)...' ($common + @('/target:library', "/out:$dll", $source))
    Invoke-Csc '[2/2] Compiling ClaudeVMGuestAgent.exe (guest agent)...' ($common + @('/target:winexe', '/define:BUILD_AGENT', "/out:$exe", $source))

    foreach ($file in @($dll, $exe)) {
        $info = Get-Item -LiteralPath $file
        $sha = [Security.Cryptography.SHA256]::Create()
        try { $hash = -join ($sha.ComputeHash([IO.File]::ReadAllBytes($file)) | ForEach-Object { $_.ToString('x2') }) } finally { $sha.Dispose() }
        Write-Host ("    {0,-24} {1,8} bytes  sha256={2}" -f $info.Name, $info.Length, $hash)
    }
    Write-Host "[OK] Built ClaudeVMHvSock.dll and ClaudeVMGuestAgent.exe in $outDir (0 warnings, 0 errors)." -ForegroundColor Green
} finally {
    Pop-Location
}
