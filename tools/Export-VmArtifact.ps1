#Requires -Version 5.1
[CmdletBinding(DefaultParameterSetName = 'Name', PositionalBinding = $false)]
param(
    [Parameter(Mandatory, ParameterSetName = 'Name')][string]$VmName,
    [Parameter(Mandatory, ParameterSetName = 'Id')][string]$VmId,
    [Parameter(Mandatory)][string]$CredentialFile,
    [Parameter(Mandatory)][string]$FileName,
    [Parameter(Mandatory)][string]$GuestDropRoot,
    [Parameter(Mandatory)][string]$HostQuarantineDir,
    [long]$MaxBytes = 1073741824,
    [string]$Profile = 'local',
    [switch]$Apply
)
$ErrorActionPreference = 'Stop'
if (($PSCmdlet.ParameterSetName -eq 'Name' -and
     ([string]::IsNullOrWhiteSpace($VmName) -or $VmName -match '[*?\[\]\p{Cc}]')) -or
    ($PSCmdlet.ParameterSetName -eq 'Id' -and
     ($null -eq ($VmId -as [guid]) -or [guid]$VmId -eq [guid]::Empty))) {
    throw 'An exact VM name or valid ID is required.'
}
if ($MaxBytes -lt 0 -or $Profile -cnotmatch '\A[a-zA-Z0-9_-]{1,32}\z' -or ($Profile -as [guid])) {
    throw 'Invalid size limit or local alias.'
}
$source = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'ArtifactBoundary.cs'))
if (-not ('ArtifactBoundary' -as [type])) { Add-Type -TypeDefinition $source }
$extension = [ArtifactBoundary]::ValidateName($FileName)
$GuestDropRoot = [ArtifactBoundary]::ValidateRoot($GuestDropRoot)
$HostQuarantineDir = [ArtifactBoundary]::ValidateRoot($HostQuarantineDir)
$CredentialFile = [ArtifactBoundary]::ValidateRoot($CredentialFile)
if (![IO.File]::Exists($CredentialFile) -or
    ([IO.File]::GetAttributes($CredentialFile) -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Expected a local credential file.'
}

# Keep the reader alive in one dedicated session. One response per request
# bounds memory even when the command wrapper buffers its entire output.
$openReader = {
    param($code, $root, $leaf, $limit)
    $ErrorActionPreference = 'Stop'
    Add-Type -TypeDefinition $code
    $global:artifactReader = [ArtifactBoundary+Reader]::new($root, $leaf, $limit)
    $global:artifactIndex = 0L
    $global:artifactReader.Length
}
$readFrame = {
    $ErrorActionPreference = 'Stop'
    $data = $global:artifactReader.ReadChunk()
    if ($null -eq $data) {
        $global:artifactReader.Dispose()
        return 'end'
    }
    $frame = '{0}:{1}' -f $global:artifactIndex, [Convert]::ToBase64String($data)
    $global:artifactIndex++
    return $frame
}

$pins = [ArtifactBoundary+DirectoryPins]::new($HostQuarantineDir)
try {
    if (!$Apply) {
        return [pscustomobject]@{
            operation = 'artifact_pull'; status = 'dry_run'; profile = $Profile
            extension = $extension; max_bytes = $MaxBytes; destination = 'quarantine'
        }
    }

    $id = [guid]::NewGuid()
    $audit = [ordered]@{
        operation = 'artifact_pull'
        transfer_id = $id.ToString('N')
        profile = $Profile
        extension = $extension
        bytes = 0L
        status = 'failed'
        started_at = [datetime]::UtcNow.ToString('o')
        completed_at = $null
    }
    $lock = $session = $writer = $null
    try {
        if (-not (Get-Command Resolve-ExactLocalVm -ErrorAction SilentlyContinue)) { Import-Module (Join-Path $PSScriptRoot 'VmDirect.psm1') -ErrorAction Stop }
        if (!(Test-IsElevatedSession)) { throw 'Elevation required.' }
        if ($VmName) { $vm = Resolve-ExactLocalVm -VmName $VmName }
        else { $vm = Resolve-ExactLocalVm -VmId $VmId }
        if ($vm.PSObject.Properties['VMId']) { $target = [guid]$vm.VMId }
        else { $target = [guid]$vm.Id }
        $lock = Enter-VmOperationLock -VmId $target.ToString()
        $credential = Import-ProtectedVmCredential -CredentialFile $CredentialFile
        $session = Open-BoundedVmSession -VmId $target -Credential $credential
        $length = Invoke-BoundedVmCommand -Session $session -ScriptBlock $openReader -ArgumentList @($source, $GuestDropRoot, $FileName, $MaxBytes)
        if ($length -isnot [long] -and $length -isnot [int]) { throw 'Invalid length declaration.' }
        $length = [long]$length
        $writer = [ArtifactBoundary+Writer]::new($HostQuarantineDir, $id, $extension, $length, $MaxBytes)
        while ($true) {
            $frame = Invoke-BoundedVmCommand -Session $session -ScriptBlock $readFrame
            if ($frame -isnot [string]) { throw 'Invalid response.' }
            if ($frame -ceq 'end') { break }
            $separator = $frame.IndexOf(':')
            if ($separator -lt 1 -or $separator -gt 19 -or $frame.Length -gt 699072 -or
                $frame.Substring(0, $separator) -notmatch '\A[0-9]+\z') { throw 'Invalid frame.' }
            $writer.WriteChunk([long]$frame.Substring(0, $separator), [Convert]::FromBase64String($frame.Substring($separator + 1)))
        }
        $writer.Complete()
        $audit.bytes = $length
        $audit.status = 'published'
    } finally {
        try {
            if ($null -ne $writer) { $writer.Dispose() }
        } finally {
            try {
                if ($null -ne $session) { Close-BoundedVmSession -Session $session }
            } finally {
                try {
                    if ($null -ne $lock) { $lock.Dispose() }
                } finally {
                    $audit.completed_at = [datetime]::UtcNow.ToString('o')
                    [ArtifactBoundary]::Audit($HostQuarantineDir, $id, ($audit | ConvertTo-Json -Compress))
                }
            }
        }
    }
    [pscustomobject]$audit
} finally { $pins.Dispose() }
