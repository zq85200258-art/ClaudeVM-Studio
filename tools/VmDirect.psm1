#Requires -Version 5.1
$ErrorActionPreference = 'Stop'

function Test-IsElevatedSession {
    $principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Resolve-ExactLocalVm {
    param([string]$VmName, [string]$VmId)
    if ($PSBoundParameters.Count -ne 1) { throw 'VM_SELECTOR_INVALID' }
    if ($VmId) {
        $id = [guid]$VmId
        if ($id -eq [guid]::Empty) { throw 'VM_SELECTOR_INVALID' }
        $found = @(Get-VM -Id $id | Where-Object { $_.Id -eq $id })
    } else {
        if ([string]::IsNullOrWhiteSpace($VmName) -or $VmName -match '[*?\[\]\x00-\x1f]') {
            throw 'VM_SELECTOR_INVALID'
        }
        $found = @(Get-VM | Where-Object { [string]::Equals($_.Name, $VmName, [StringComparison]::OrdinalIgnoreCase) })
    }
    if ($found.Count -ne 1 -or !$found[0].Id -or [guid]$found[0].Id -eq [guid]::Empty) {
        throw 'VM_NOT_UNIQUE'
    }
    return $found[0]
}

function Import-ProtectedVmCredential {
    param([Parameter(Mandatory)][string]$CredentialFile)
    if ($CredentialFile -match '^[\\/]{2}') { throw 'FILE_INVALID' }
    $file = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($CredentialFile)
    if ($file -notmatch '^[a-z]:\\[^:]+\.xml$' -or
        [IO.DriveInfo]::new($file.Substring(0, 1)).DriveType -ne 'Fixed') { throw 'FILE_INVALID' }
    $chain = [Collections.Generic.Stack[string]]::new()
    for ($part = $file; $part; $part = [IO.Path]::GetDirectoryName($part)) { $chain.Push($part) }
    foreach ($part in $chain) {
        $item = Get-Item -LiteralPath $part -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'FILE_INVALID' }
    }
    if ($item -isnot [IO.FileInfo] -or $item.Length -gt 1MB) { throw 'FILE_INVALID' }
    $credential = Import-Clixml -LiteralPath $file
    if ($credential -isnot [pscredential]) { throw 'CREDENTIAL_INVALID' }
    return $credential
}

class VmOperationGuard : System.IDisposable {
    hidden [Threading.Mutex]$Handle
    VmOperationGuard([string]$name, [int]$milliseconds) {
        $this.Handle = [Threading.Mutex]::new($false, $name)
        try {
            if (!$this.Handle.WaitOne($milliseconds)) { throw 'VM_BUSY' }
        } catch [Threading.AbandonedMutexException] {
            # WaitOne has transferred ownership to this thread.
        } catch {
            $this.Handle.Dispose()
            throw
        }
    }
    [void]Dispose() {
        if ($this.Handle) {
            $this.Handle.ReleaseMutex()
            $this.Handle.Dispose()
            $this.Handle = $null
        }
    }
}

function Enter-VmOperationLock {
    param([Parameter(Mandatory)][string]$VmId, [int]$TimeoutMs = 15000)
    $id = [guid]$VmId
    if ($id -eq [guid]::Empty -or $TimeoutMs -lt 0) { throw 'LOCK_INVALID' }
    return [VmOperationGuard]::new("Global\ClaudeVM-Studio-$id", $TimeoutMs)
}

# Keep the opening runspace alive for the lifetime of its PSSession.
function Invoke-DirectPipeline($runner, [int]$TimeoutSec, [switch]$KeepOpen) {
    $dispose = $true
    try {
        if ($TimeoutSec -lt 1 -or $TimeoutSec -gt 2147483) { throw 'TIMEOUT_INVALID' }
        $pending = $runner.BeginInvoke()
        if (!$pending.AsyncWaitHandle.WaitOne($TimeoutSec * 1000)) {
            # Synchronous Dispose waits for a stalled pipeline. Request stop asynchronously.
            $dispose = $false
            try {
                $stop = $runner.BeginStop($null, $null)
                if ($stop.AsyncWaitHandle.WaitOne(250)) {
                    $runner.EndStop($stop)
                    $dispose = $true
                } else { $runner.Runspace.CloseAsync() }
            } catch {}
            throw 'GUEST_TIMEOUT'
        }
        $result = $runner.EndInvoke($pending)
        if ($runner.HadErrors) { throw $runner.Streams.Error[0] }
        if ($KeepOpen) {
            if ($result.Count -ne 1 -or $result[0].State -ne 'Opened') { throw 'GUEST_UNAVAILABLE' }
            $runner.Commands.Clear()
            $result[0] | Add-Member -NotePropertyName DirectOwner -NotePropertyValue $runner
            $dispose = $false
        }
        $result
    } finally {
        if ($dispose) { $runner.Dispose() }
    }
}

function Open-BoundedVmSession {
    param(
        [Parameter(Mandatory)][guid]$VmId,
        [Parameter(Mandatory)][pscredential]$Credential,
        [int]$TimeoutSec = 20
    )
    $runner = [powershell]::Create()
    $null = $runner.AddCommand('New-PSSession').AddParameter('VMId', $VmId).AddParameter('Credential', $Credential)
    Invoke-DirectPipeline $runner $TimeoutSec -KeepOpen
}

function Invoke-BoundedVmCommand {
    param(
        [Parameter(Mandatory)]$Session,
        [Parameter(Mandatory)][scriptblock]$ScriptBlock,
        [object[]]$ArgumentList = @(),
        [int]$TimeoutSec = 30
    )
    $runner = [powershell]::Create()
    $null = $runner.AddCommand('Invoke-Command').AddParameter('Session', $Session).AddParameter('ScriptBlock', $ScriptBlock)
    if ($ArgumentList.Count) { $null = $runner.AddParameter('ArgumentList', $ArgumentList) }
    try { Invoke-DirectPipeline $runner $TimeoutSec }
    catch {
        if ($_.Exception.Message -eq 'GUEST_TIMEOUT') { Close-BoundedVmSession $Session }
        throw
    }
}

function Close-BoundedVmSession {
    param($Session)
    if (!$Session -or $Session.State -eq 'Closed' -and !$Session.DirectOwner) { return }
    try {
        $runner = $Session.DirectOwner
        if (!$runner) { $runner = [powershell]::Create() }
        else { $Session.DirectOwner = $null }
        $null = $runner.AddCommand('Remove-PSSession').AddParameter('Session', $Session)
        Invoke-DirectPipeline $runner 5 | Out-Null
    } catch {
        try { $Session.Runspace.CloseAsync() } catch {}
    }
}

Export-ModuleMember -Function Test-IsElevatedSession, Resolve-ExactLocalVm, Import-ProtectedVmCredential,
    Enter-VmOperationLock, Open-BoundedVmSession, Invoke-BoundedVmCommand, Close-BoundedVmSession
