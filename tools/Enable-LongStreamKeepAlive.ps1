#Requires -Version 5.1
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [string]$VmName,
    [switch]$IncludeHost,
    [string]$MihomoConfigPath,
    [string]$GatewayScheduledTaskName,
    [switch]$RestartGateway,
    [string]$CredentialFile
)

$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSScriptRoot 'VmDirect.psm1') -ErrorAction Stop

# On a guest-to-gateway HTTP CONNECT socket using SO_KEEPALIVE and OS defaults,
# Windows sends an empty L4 TCP ACK probe every 45s of idle time (10s retries
# without an ACK). This helps keep mihomo/sing-box/NAT state warm on that leg
# during 10-30 min silent Opus adaptive-thinking phases. Probes do not cross
# a terminating proxy or change the HTTP User-Agent or TLS ClientHello.
$setTcpDefaults = {
    $ErrorActionPreference = 'Stop'
    $key = 'HKLM:\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters'
    $values = @{ KeepAliveTime = 45000; KeepAliveInterval = 10000 }
    foreach ($name in $values.Keys) {
        New-ItemProperty -LiteralPath $key -Name $name -PropertyType DWord -Value $values[$name] -Force | Out-Null
    }
    $actual = Get-ItemProperty -LiteralPath $key
    if ($actual.KeepAliveTime -ne 45000 -or $actual.KeepAliveInterval -ne 10000) {
        throw 'TCP keep-alive verification failed.'
    }
    [pscustomobject]@{
        KeepAliveTime = [long]$actual.KeepAliveTime
        KeepAliveInterval = [long]$actual.KeepAliveInterval
    }
}

function Update-MihomoConfig {
    param([string]$Path)
    # Support a single UTF-8 block mapping. Never serialize or log the document.
    $file = Get-Item -LiteralPath $Path -Force
    if ($file -isnot [IO.FileInfo] -or ($file.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Expected a regular gateway configuration file.'
    }
    $path = $file.FullName
    $tmp = "$path.$([guid]::NewGuid().ToString('N')).tmp"
    try {
        $utf8 = [Text.UTF8Encoding]::new($false, $true)
        $original = $utf8.GetString([IO.File]::ReadAllBytes($path))
        $bom = ''
        if ($original.StartsWith([string][char]0xfeff, [StringComparison]::Ordinal)) {
            $bom = [string][char]0xfeff
        }
        $body = $original.Substring($bom.Length)
        if ($body -match '\x00|\r(?!\n)') { throw 'Unsupported encoding.' }
        $newline = [regex]::Match($body, '\r?\n').Value
        if (!$newline) { $newline = [Environment]::NewLine }
        $lines = [regex]::Split($body, '(?<=\n)')
        $missing = [ordered]@{ 'keep-alive-interval' = 30; 'keep-alive-idle' = 60 }
        $first = -1
        $indent = ''
        $marker = $false
        $ended = $false
        $afterSetting = $false
        for ($i = 0; $i -lt $lines.Length; $i++) {
            $line = $lines[$i].TrimEnd([char[]]"`r`n")
            if ($line -match '^\s*(#|$)') { continue }
            if ($ended) { throw 'Multiple documents.' }
            if ($line -match '^---\s*(#.*)?$') {
                if ($marker -or $first -ge 0) { throw 'Multiple documents.' }
                $marker = $true
                continue
            }
            if ($line -match '^\.\.\.\s*(#.*)?$') {
                if ($first -lt 0) { $first = $i }
                $ended = $true
                continue
            }
            if ($first -lt 0) {
                $first = $i
                $indent = [regex]::Match($line, '^ *').Value
            }
            if (!$line.StartsWith($indent)) { throw 'Inconsistent indentation.' }
            $entry = $line.Substring($indent.Length)
            # Leave nested values and indentless sequences under other keys intact.
            if ($entry.StartsWith(' ') -or ($i -gt $first -and $entry -match '^-(\s|$)')) {
                if ($afterSetting) { throw 'Expected a single-line interval.' }
                continue
            }
            $afterSetting = $false
            if ($entry -cnotmatch '^([a-zA-Z0-9_.-]+|"[^"\\]+"|''[^'']+'')[ \t]*:(?=\s|$)(.*)$') {
                throw 'Unsupported top-level mapping.'
            }
            $name = $Matches[1].Trim([char[]]@("'",'"'))
            if ($name -cnotin 'keep-alive-interval','keep-alive-idle') { continue }
            if (!$missing.Contains($name)) { throw 'Duplicate setting.' }
            $afterSetting = $true
            if ($Matches[2] -notmatch '^(?:[ \t]+(?:[+-]?[0-9]+|"[+-]?[0-9]+"|''[+-]?[0-9]+''))?([ \t]+#.*|[ \t]*)$') {
                throw 'Unsupported interval value.'
            }
            $suffix = $Matches[1]
            $lines[$i] = "$indent$name`: $($missing[$name])$suffix" + $lines[$i].Substring($line.Length)
            $missing.Remove($name)
        }
        if ($first -lt 0) { $first = $lines.Length }
        $prefix = [string]::Join('', $lines, 0, $first)
        if ($prefix -and !$prefix.EndsWith("`n")) { $prefix += $newline }
        $insert = foreach ($name in $missing.Keys) { "$indent$name`: $($missing[$name])$newline" }
        $updated = $bom + $prefix + ($insert -join '') + [string]::Join('', $lines, $first, ($lines.Length - $first))
        if ([string]::Equals($original, $updated, [StringComparison]::Ordinal)) { return $false }

        # Copy the DACL and inheritance protection without assigning the original owner.
        $stream = [IO.File]::Open($tmp, 'CreateNew', 'Write', 'None')
        try {
            $stream.SetAccessControl([IO.File]::GetAccessControl($path, [Security.AccessControl.AccessControlSections]::Access))
            $bytes = $utf8.GetBytes($updated)
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush($true)
        } finally { $stream.Dispose() }
        if (![string]::Equals($original, $utf8.GetString([IO.File]::ReadAllBytes($path)), [StringComparison]::Ordinal)) {
            throw 'Concurrent update.'
        }
        [IO.File]::Replace($tmp, $path, [NullString]::Value)
        return $true
    } catch {
        throw 'Gateway YAML update failed. Check encoding, top-level keys, file permissions and concurrent edits.'
    } finally {
        if ([IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) }
    }
}

function Restart-ExactGatewayTask {
    param([string]$Name)
    if ($Name -match '[*?\[\]]') { throw 'An exact task name is required.' }
    $fullName = '\' + $Name.TrimStart('\')
    $split = $fullName.LastIndexOf('\') + 1
    $key = @{ TaskPath = $fullName.Substring(0, $split); TaskName = $fullName.Substring($split) }
    $task = Get-ScheduledTask @key
    if ($task.State -in 'Running','Queued') {
        Stop-ScheduledTask @key | Out-Null
        $deadline = [DateTime]::UtcNow.AddSeconds(20)
        while ((Get-ScheduledTask @key).State -in 'Running','Queued') {
            if ([DateTime]::UtcNow -ge $deadline) { throw 'Gateway task did not stop.' }
            Start-Sleep -Milliseconds 250
        }
    }
    Start-ScheduledTask @key | Out-Null
}

# An explicit pair is independent of Studio and Bridge configuration.
if ($PSBoundParameters.ContainsKey('CredentialFile')) {
    if ([string]::IsNullOrWhiteSpace($VmName) -or [string]::IsNullOrWhiteSpace($CredentialFile)) {
        throw 'Supply both -VmName and -CredentialFile for direct access.'
    }
    $vm = Resolve-ExactLocalVm -VmName $VmName
} else {
    $root = Split-Path -Parent $PSScriptRoot
    $configPath = Join-Path $root 'config.local.json'
    if (Test-Path -LiteralPath $configPath) {
        try {
            $studio = [IO.File]::ReadAllText($configPath) | ConvertFrom-Json
            if ($studio.schema_version -eq '2.0') {
                $active = @($studio.profiles | Where-Object { $_.id -ceq $studio.active_profile_id })
                if ($active.Count -ne 1) { throw 'Invalid profile.' }
                $studio = $active[0]
            }
            $configuredName = $studio.vm.vm_name
            $pinnedId = $studio.vm.vm_id
            $CredentialFile = $studio.vm.credential_ref
        } catch { throw 'Check the active VM profile in Studio config.local.json.' }
    } else {
        $configPath = Join-Path $root 'bridge\bridge.config.local.json'
        try {
            $bridge = [IO.File]::ReadAllText($configPath) | ConvertFrom-Json
            $configuredName = $bridge.vm.name
            $pinnedId = $bridge.vm.id
            $CredentialFile = $bridge.host.credential_xml
        } catch { throw 'Check bridge\bridge.config.local.json or supply -VmName and -CredentialFile.' }
    }
    if ([string]::IsNullOrWhiteSpace($CredentialFile)) {
        throw 'Set Studio vm.credential_ref or Bridge host.credential_xml in the selected configuration.'
    }
    if (![IO.Path]::IsPathRooted($CredentialFile)) {
        $CredentialFile = Join-Path (Split-Path -Parent $configPath) $CredentialFile
    }

    # A name override must still match the configured VM ID.
    if ($VmName) {
        $vm = Resolve-ExactLocalVm -VmName $VmName
        if ($pinnedId -and [guid]$pinnedId -ne $vm.Id) { throw 'VM identity mismatch.' }
    } elseif ($pinnedId) {
        $vm = Resolve-ExactLocalVm -VmId $pinnedId
    } else {
        $vm = Resolve-ExactLocalVm -VmName $configuredName
    }
}
$credential = Import-ProtectedVmCredential -CredentialFile $CredentialFile
$guard = Enter-VmOperationLock -VmId $vm.Id
try {
    $session = Open-BoundedVmSession -VmId $vm.Id -Credential $credential
    try {
        $result = Invoke-BoundedVmCommand -Session $session -ScriptBlock $setTcpDefaults
        if ($result.KeepAliveTime -ne 45000 -or $result.KeepAliveInterval -ne 10000) {
            throw 'Missing guest confirmation.'
        }
        $guest = [ordered]@{
            KeepAliveTime = [long]$result.KeepAliveTime
            KeepAliveInterval = [long]$result.KeepAliveInterval
        }
    } finally { Close-BoundedVmSession -Session $session }
    $hostSettings = $null
    if ($IncludeHost) { $hostSettings = & $setTcpDefaults }
    $yamlState = 'skipped'
    if ($MihomoConfigPath) {
        $yamlState = 'missing'
        if (Test-Path -LiteralPath $MihomoConfigPath -PathType Leaf) {
            $yamlState = if (Update-MihomoConfig $MihomoConfigPath) { 'updated' } else { 'unchanged' }
        }
    }
    $restart = $RestartGateway -and ![string]::IsNullOrWhiteSpace($GatewayScheduledTaskName)
    if ($restart) { Restart-ExactGatewayTask $GatewayScheduledTaskName }
    [ordered]@{
        guest = $guest
        host = $hostSettings
        mihomo = [string]$yamlState
        gatewayRestartRequested = [bool]$restart
    } | ConvertTo-Json -Depth 3
} finally { $guard.Dispose() }
