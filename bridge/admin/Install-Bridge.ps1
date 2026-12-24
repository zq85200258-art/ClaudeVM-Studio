#Requires -Version 5.1
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Alias('SkipStatusLineInstall')][switch]$SkipGuestSetup,
    [switch]$AdoptStatusLine,
    [string]$ConfigPath,
    [ValidatePattern('\A[A-Za-z0-9_-]{1,64}\z')][string]$McpServerName,
    [string]$StudioUserAccount,
    [switch]$RuntimeHelpersOnly
)

$ErrorActionPreference = 'Stop'
$system32 = [Environment]::SystemDirectory
$systemRoot = [IO.Path]::GetDirectoryName($system32)
$psHomeSystem = Join-Path $system32 'WindowsPowerShell\v1.0'
$env:PSModulePath = Join-Path $psHomeSystem 'Modules'
Add-Type -AssemblyName System.Security
$utf8NoBom = [Text.UTF8Encoding]::new($false)
$adminSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$systemSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$usersSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545')
$servicingSid = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
$devicePattern = '^(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|(?:COM|LPT)[0-9\u00b9\u00b2\u00b3])$'

function Assert-LocalPath {
    param([string]$Path)
    if ($Path -notmatch '^[A-Za-z]:[\\/]' -or $Path.Substring(2) -match '[:*?"<>|\p{Cc}]') {
        throw 'Expected an absolute local path.'
    }
    foreach ($part in ($Path.Substring(3) -split '[\\/]')) {
        if ($part -and ($part.EndsWith(' ') -or $part.EndsWith('.') -or
            ($part -split '\.', 2)[0].TrimEnd(' ') -match $devicePattern)) {
            throw 'Path contains an unsafe Windows name.'
        }
    }
}

function Assert-NoReparsePath {
    param([string]$Path)
    Assert-LocalPath $Path
    $current = [IO.Path]::GetFullPath($Path)
    while ($current) {
        try {
            $item = Get-Item -LiteralPath $current -Force -ErrorAction Stop
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Reparse point rejected: $current"
            }
        } catch [System.Management.Automation.ItemNotFoundException] {}
        $current = [IO.Path]::GetDirectoryName($current)
    }
}

function Assert-TrustedPath {
    param(
        [string]$Path,
        [switch]$AncestorOnly,
        [switch]$AllowIngress,
        [string]$IngressParent,
        [System.Collections.Generic.HashSet[string]]$VerifiedPaths = $null
    )
    Assert-NoReparsePath $Path
    $rights = [Security.AccessControl.FileSystemRights]
    $genericWrite = [uint32]0x10000000 -bor [uint32]0x40000000 -bor [uint32]0x02000000
    $replacement = [uint32]($rights::Delete -bor $rights::DeleteSubdirectoriesAndFiles -bor
        $rights::ChangePermissions -bor $rights::TakeOwnership) -bor $genericWrite
    $attributes = [uint32]($rights::WriteAttributes -bor $rights::WriteExtendedAttributes)
    $dataWrite = [uint32]($rights::WriteData -bor $rights::AppendData)
    $commonData = [IO.Path]::GetFullPath([Environment]::GetFolderPath('CommonApplicationData')).TrimEnd('\')
    $current = [IO.Path]::GetFullPath($Path)
    $leaf = -not $AncestorOnly
    $childProtected = $false
    while ($current) {
        $parent = [IO.Path]::GetDirectoryName($current)
        $cacheKey = if ($null -ne $VerifiedPaths) {
            '{0}|L={1}|AI={2}|IP={3}|CP={4}' -f $current.TrimEnd('\'), [int]$leaf, [int][bool]$AllowIngress, [string]$IngressParent, [int]$childProtected
        } else { '' }
        if ($null -ne $VerifiedPaths -and $VerifiedPaths.Contains($cacheKey)) { break }
        $acl = Get-Acl -LiteralPath $current
        $trusted = @($adminSid.Value, $systemSid.Value, $servicingSid)
        if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $trusted) {
            throw "Untrusted path owner: $current"
        }
        $mask = $replacement
        if ($leaf -or $current.TrimEnd('\') -ine $commonData) { $mask = $mask -bor $attributes }
        if ($leaf -and -not $AllowIngress) { $mask = $mask -bor $dataWrite }
        $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
        $ingress = ''
        if (($leaf -and $AllowIngress) -or ($IngressParent -and $current -ieq $IngressParent)) {
            # Recognize only the installer's explicit child delegation paired with directory access.
            $delegates = @($rules | Where-Object {
                $_.AccessControlType -eq 'Allow' -and -not $_.IsInherited -and
                $_.InheritanceFlags -eq 'None' -and $_.PropagationFlags -eq 'None' -and
                $_.IdentityReference.Value -match '\AS-1-(?:5-21(?:-[0-9]+){4}|12-1(?:-[0-9]+){4})\z' -and
                $_.FileSystemRights -in @(
                    [Security.AccessControl.FileSystemRights]'ReadAndExecute, CreateFiles, Synchronize',
                    [Security.AccessControl.FileSystemRights]'ReadAndExecute, CreateFiles, CreateDirectories, Synchronize')
            })
            if ($delegates.Count -eq 1) { $ingress = $delegates[0].IdentityReference.Value }
        }
        foreach ($rule in $rules) {
            $sid = $rule.IdentityReference.Value
            if ($rule.AccessControlType -ne 'Allow' -or $sid -in $trusted) { continue }
            $inheritOnly = $rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly
            if ($inheritOnly -and -not $leaf -and ($sid -eq 'S-1-3-0' -or (-not $parent -and $childProtected))) { continue }
            $bits = [BitConverter]::ToUInt32([BitConverter]::GetBytes([int]$rule.FileSystemRights.value__), 0)
            if ($inheritOnly) {
                if ($sid -eq $ingress -and -not $rule.IsInherited -and $rule.PropagationFlags -eq 'InheritOnly' -and
                    $rule.InheritanceFlags -in @('ObjectInherit', 'ContainerInherit, ObjectInherit') -and
                    $bits -eq [uint32]($rights::Modify -bor $rights::Synchronize)) { continue }
                if ($bits -band ($replacement -bor $attributes -bor $dataWrite)) {
                    throw "Untrusted inheritable path write rights: $current"
                }
            } elseif ($bits -band $mask) {
                throw "Untrusted path write or replacement rights: $current"
            }
        }
        if ($null -ne $VerifiedPaths) { $null = $VerifiedPaths.Add($cacheKey) }
        if ($acl.AreAccessRulesProtected) { $childProtected = $true }
        $leaf = $false
        $current = $parent
    }
}

$fileBoundarySource = @'
using System;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using Microsoft.Win32.SafeHandles;

public static class BridgeFileBoundary {
    [StructLayout(LayoutKind.Sequential)]
    private struct Info {
        public uint Attributes;
        public FileTime Creation, Access, Write;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct FileTime {
        public uint Low, High;
        public long Value { get { return ((long)High << 32) | Low; } }
    }

    public sealed class Sample {
        public byte[] Bytes;
        public long Ticks;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    private static extern SafeFileHandle CreateFileW(string path, uint access, uint share,
        IntPtr security, uint disposition, uint flags, IntPtr template);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetFileInformationByHandle(SafeFileHandle handle, out Info info);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    private static extern uint GetFinalPathNameByHandleW(SafeFileHandle handle, StringBuilder text, uint size, uint flags);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true, ExactSpelling = true)]
    private static extern uint GetLongPathNameW(string path, StringBuilder text, uint size);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool SetFileInformationByHandle(SafeFileHandle handle, int kind, ref int value, uint size);

    public static string LongPath(string path) {
        var text = new StringBuilder(32768);
        uint count = GetLongPathNameW(path, text, (uint)text.Capacity);
        if (count == 0 || count >= text.Capacity) throw new Win32Exception(Marshal.GetLastWin32Error());
        return text.ToString();
    }

    private static Sample ReadHandle(string path, int limit, SafeFileHandle handle, out FileStream stream) {
        stream = null;
        if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
        Info info;
        if (!GetFileInformationByHandle(handle, out info)) throw new Win32Exception(Marshal.GetLastWin32Error());
        if ((info.Attributes & 0x450) != 0 || info.Links != 1 || info.SizeHigh != 0 || info.SizeLow > limit)
            throw new IOException("Expected a regular, single-link file within the byte limit.");
        var text = new StringBuilder(32768);
        uint count = GetFinalPathNameByHandleW(handle, text, (uint)text.Capacity, 0);
        if (count == 0 || count >= text.Capacity ||
            !String.Equals(text.ToString(), @"\\?\" + Path.GetFullPath(path), StringComparison.OrdinalIgnoreCase))
            throw new IOException("The open file path differs from its expected path.");
        stream = new FileStream(handle, FileAccess.Read, 4096, false);
        var bytes = new byte[info.SizeLow];
        int offset = 0;
        while (offset < bytes.Length) {
            int read = stream.Read(bytes, offset, bytes.Length - offset);
            if (read == 0) throw new EndOfStreamException();
            offset += read;
        }
        if (stream.ReadByte() >= 0) throw new IOException("File length changed while reading.");
        return new Sample { Bytes = bytes, Ticks = DateTime.FromFileTimeUtc(info.Write.Value).Ticks };
    }

    public static Sample Read(string path, int limit) {
        using (var handle = CreateFileW(path, 0x80000000, 1, IntPtr.Zero, 3, 0x00300000, IntPtr.Zero)) {
            FileStream stream = null;
            try { return ReadHandle(path, limit, handle, out stream); }
            finally { if (stream != null) stream.Dispose(); }
        }
    }

    public static Sample ReadStaged(string root, string path, int limit) {
        var directories = new System.Collections.Generic.Stack<SafeFileHandle>();
        var parents = new System.Collections.Generic.Stack<string>();
        string current = Path.GetDirectoryName(path);
        while (!String.Equals(current, root, StringComparison.OrdinalIgnoreCase)) {
            if (String.IsNullOrEmpty(current)) throw new IOException("Path escapes staging.");
            parents.Push(current);
            current = Path.GetDirectoryName(current);
        }
        parents.Push(root);
        try {
            foreach (string directory in parents) {
                // Prevent writes and renames of each verified directory while opening the file.
                var handle = CreateFileW(directory, 0x80, 1, IntPtr.Zero, 3, 0x02300000, IntPtr.Zero);
                directories.Push(handle);
                if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
                Info info;
                if (!GetFileInformationByHandle(handle, out info)) throw new Win32Exception(Marshal.GetLastWin32Error());
                if ((info.Attributes & 0x410) != 0x10) throw new IOException("Reparse point in staging directory.");
            }
            return Read(path, limit);
        } finally {
            while (directories.Count != 0) directories.Pop().Dispose();
        }
    }

    public static Sample Claim(string path, int limit) {
        using (var handle = CreateFileW(path, 0x800C0000, 1, IntPtr.Zero, 3, 0x00300000, IntPtr.Zero)) {
            FileStream stream = null;
            try {
                Sample captured = ReadHandle(path, limit, handle, out stream);
                var security = new FileSecurity();
                security.SetAccessRuleProtection(true, false);
                var admins = new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null);
                var system = new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null);
                security.SetOwner(system);
                security.AddAccessRule(new FileSystemAccessRule(admins, FileSystemRights.FullControl, AccessControlType.Allow));
                security.AddAccessRule(new FileSystemAccessRule(system, FileSystemRights.FullControl, AccessControlType.Allow));
                stream.SetAccessControl(security);
                return captured;
            } finally { if (stream != null) stream.Dispose(); }
        }
    }

    public static bool RemoveMatching(string path, byte[] expected, long ticks) {
        using (var handle = CreateFileW(path, 0x80010000, 1, IntPtr.Zero, 3, 0x00300000, IntPtr.Zero)) {
            FileStream stream = null;
            try {
                Sample current = ReadHandle(path, expected.Length, handle, out stream);
                if (current.Ticks != ticks || current.Bytes.Length != expected.Length) return false;
                for (int i = 0; i < expected.Length; i++) if (current.Bytes[i] != expected[i]) return false;
                int delete = 1;
                if (!SetFileInformationByHandle(handle, 4, ref delete, 4))
                    throw new Win32Exception(Marshal.GetLastWin32Error());
                return true;
            } finally { if (stream != null) stream.Dispose(); }
        }
    }
}
'@

function Initialize-FileBoundary {
    if (-not ('BridgeFileBoundary' -as [type])) {
        if ($PSScriptRoot) {
            $dllPath = Join-Path $PSScriptRoot 'BridgeFileBoundary.dll'
            if ([IO.File]::Exists($dllPath)) {
                Assert-NoReparsePath $dllPath
                Assert-TrustedPath $dllPath
                $null = [Reflection.Assembly]::Load([IO.File]::ReadAllBytes($dllPath))
                if ('BridgeFileBoundary' -as [type]) { return }
            }
        }
        Add-Type -TypeDefinition $fileBoundarySource -Language CSharp
    }
}

function Get-CanonicalLocalPath {
    param([string]$Path)
    Assert-NoReparsePath $Path
    $full = [IO.Path]::GetFullPath($Path)
    $suffix = [Collections.Generic.Stack[string]]::new()
    while (-not ([IO.Directory]::Exists($full) -or [IO.File]::Exists($full))) {
        $parent = [IO.Path]::GetDirectoryName($full)
        if (-not $parent) { throw 'The local volume is unavailable.' }
        $suffix.Push([IO.Path]::GetFileName($full))
        $full = $parent
    }
    $full = [BridgeFileBoundary]::LongPath($full)
    foreach ($part in $suffix) { $full = Join-Path $full $part }
    return $full
}

function Assert-ProtectedTree {
    param([string]$Root, [System.Collections.Generic.HashSet[string]]$VerifiedPaths = $null)
    if ($null -eq $VerifiedPaths) {
        $VerifiedPaths = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    }
    Assert-TrustedPath $Root -VerifiedPaths $VerifiedPaths
    foreach ($item in Get-ChildItem -LiteralPath $Root -Force) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse point in protected tree.' }
        if ($item.PSIsContainer) { Assert-ProtectedTree $item.FullName -VerifiedPaths $VerifiedPaths }
        else { Assert-TrustedPath $item.FullName -VerifiedPaths $VerifiedPaths }
    }
}

function Assert-PlainTree {
    param([string]$Root)
    Assert-NoReparsePath $Root
    if (-not [IO.Directory]::Exists($Root)) { return }
    foreach ($item in Get-ChildItem -LiteralPath $Root -Force) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Unsafe existing bridge tree.' }
        if ($item.PSIsContainer) { Assert-PlainTree $item.FullName }
    }
}

function Test-Descendant {
    param([string]$Path, [string]$Parent)
    return $Path.StartsWith($Parent.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)
}

function Assert-BridgeLayout {
    param([string]$Locked, [string]$Source, [string]$Data, [System.Collections.Generic.HashSet[string]]$VerifiedPaths = $null)
    if ($Locked.TrimEnd('\') -ieq [IO.Path]::GetPathRoot($Locked).TrimEnd('\')) {
        throw 'Use a dedicated locked directory.'
    }
    foreach ($special in @($systemRoot, $env:ProgramData, $env:ProgramFiles, ([Environment]::GetEnvironmentVariable('ProgramFiles(x86)')), $env:USERPROFILE)) {
        if ($special -and $Locked -ieq (Get-CanonicalLocalPath $special).TrimEnd('\')) {
            throw 'Use a dedicated locked directory.'
        }
    }
    foreach ($other in @($Source, $Data)) {
        if ($other -and ($Locked -ieq $other -or (Test-Descendant $other $Locked) -or (Test-Descendant $Locked $other))) {
            throw 'Locked directory overlaps the source or data directory.'
        }
    }
}

function Resolve-TransferPath {
    param([string]$Root, [string]$Relative)
    if (-not $Relative -or $Relative -match '[^\x20-\x7e]|[:*?"<>|]') { throw 'Unsafe transfer path.' }
    foreach ($part in ($Relative -split '[\\/]')) {
        if (-not $part -or $part -ieq '.mcp.json' -or $part.EndsWith('.') -or $part.EndsWith(' ') -or
            ($part -split '\.', 2)[0].TrimEnd(' ') -match $devicePattern) { throw 'Unsafe transfer component.' }
    }
    $full = [IO.Path]::GetFullPath((Join-Path $Root ($Relative.Replace('/', '\'))))
    if (-not (Test-Descendant $full $Root)) { throw 'Transfer path escapes its root.' }
    Assert-NoReparsePath $full
    return $full
}

function Assert-PythonRuntime {
    param([string]$Path, [string]$Locked, [System.Collections.Generic.HashSet[string]]$VerifiedPaths = $null)
    if ($null -eq $VerifiedPaths) {
        $VerifiedPaths = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    }
    Assert-LocalPath $Path
    if ($Path -ine (Get-CanonicalLocalPath $Path) -or [IO.Path]::GetFileName($Path) -ine 'python.exe') {
        throw 'Specify the canonical absolute python.exe path.'
    }
    $runtime = [IO.Path]::GetDirectoryName($Path)
    $allowed = Test-Descendant $runtime $Locked
    foreach ($programDir in @($env:ProgramFiles, ([Environment]::GetEnvironmentVariable('ProgramFiles(x86)')))) {
        if ($programDir -and (Test-Descendant $runtime (Get-CanonicalLocalPath $programDir))) { $allowed = $true }
    }
    if (-not $allowed -or $runtime -match '(?:^|\\)(?:\.venv|venv)(?:\\|$)' -or
        [IO.File]::Exists((Join-Path $runtime 'pyvenv.cfg')) -or
        [IO.File]::Exists((Join-Path ([IO.Path]::GetDirectoryName($runtime)) 'pyvenv.cfg'))) {
        throw 'Use a protected machine Python or administrator-staged embeddable runtime.'
    }
    Assert-TrustedPath $Path -VerifiedPaths $VerifiedPaths
    Assert-ProtectedTree $runtime -VerifiedPaths $VerifiedPaths
    foreach ($pathFile in Get-ChildItem -LiteralPath $runtime -Filter '*._pth' -File -Force) {
        foreach ($raw in [IO.File]::ReadAllLines($pathFile.FullName)) {
            $line = $raw.Trim()
            if (-not $line -or $line.StartsWith('#')) { continue }
            if ($line -match '^(?:import\s)|[:]' -or [IO.Path]::IsPathRooted($line)) {
                throw 'Unsafe Python import path.'
            }
            $entry = [IO.Path]::GetFullPath((Join-Path $runtime $line))
            if ($entry -ine $runtime -and -not (Test-Descendant $entry $runtime)) { throw 'Python import path escapes the runtime.' }
            Assert-NoReparsePath $entry
        }
    }
}

function Set-BridgeProcessEnvironment {
    foreach ($entry in @(Get-ChildItem Env:)) {
        if ($entry.Name -notin @('SystemRoot', 'SystemDrive', 'WINDIR', 'ProgramData', 'COMPUTERNAME',
                'ProgramFiles', 'ProgramFiles(x86)', 'USERPROFILE')) {
            [Environment]::SetEnvironmentVariable($entry.Name, $null, 'Process')
        }
    }
    $env:SystemRoot = $systemRoot
    $env:WINDIR = $systemRoot
    $env:Path = $system32
    $env:PSModulePath = Join-Path $psHomeSystem 'Modules'
}

function Invoke-TrustedPython {
    param([string]$Python, [string]$Bin, [string[]]$Arguments)
    Assert-TrustedPath $Python
    Assert-TrustedPath $Bin
    $oldLocation = [Environment]::CurrentDirectory
    Push-Location -LiteralPath $Bin
    try {
        [Environment]::CurrentDirectory = $Bin
        $output = & $Python -I -S -B @Arguments
        if ($LASTEXITCODE -ne 0) { throw 'The protected Python check failed.' }
        return ($output -join [Environment]::NewLine)
    } finally {
        [Environment]::CurrentDirectory = $oldLocation
        Pop-Location
    }
}

function Import-SystemHyperVModule {
    $root = Join-Path $psHomeSystem 'Modules\Hyper-V'
    $manifest = Join-Path $root 'Hyper-V.psd1'
    if (-not [IO.File]::Exists($manifest)) {
        $manifest = Get-ChildItem -LiteralPath $root -Directory |
            Where-Object { $_.Name -match '^[0-9]+(?:\.[0-9]+){1,3}$' } |
            Sort-Object { [version]$_.Name } -Descending |
            ForEach-Object { Join-Path $_.FullName 'Hyper-V.psd1' } |
            Where-Object { [IO.File]::Exists($_) } | Select-Object -First 1
    }
    if (-not $manifest) { throw 'System Hyper-V module unavailable.' }
    Import-Module -Name $manifest -ErrorAction Stop
}

function Split-ExactTask {
    param([string]$Name)
    $parts = $Name -creplace '^\\', '' -split '\\'
    foreach ($part in $parts) {
        if (-not $part -or $part.Trim() -cne $part -or $part.EndsWith('.') -or
            $part -match '[/*?\[\]:"<>|\p{Cc}]') { throw 'Expected an exact scheduled task path.' }
    }
    $folder = '\'
    if ($parts.Count -gt 1) { $folder += ($parts[0..($parts.Count - 2)] -join '\') + '\' }
    return @{TaskName = $parts[-1]; TaskPath = $folder}
}

function Resolve-BridgeVM {
    param([string]$Id, [string]$Name)
    if ($Name -match '[*?\[\]\p{Cc}]') { throw 'Expected an exact VM name.' }
    if ($Id) { $found = @(Get-VM -Id ([guid]$Id)) }
    else { $found = @(Get-VM | Where-Object { $_.Name -ieq $Name }) }
    if ($found.Count -ne 1) { throw 'The configured local VM is unavailable or ambiguous.' }
    return $found[0]
}

function Set-BridgeLockedAcl {
    param(
        [string]$Path,
        [switch]$Directory,
        [Security.Principal.SecurityIdentifier]$ReadAccount,
        [ValidateSet('Read', 'Traverse', 'State', 'Ingress')][string]$Layout = 'Read'
    )
    Assert-NoReparsePath $Path
    $inherit = [Security.AccessControl.InheritanceFlags]::None
    $acl = if ($Directory) {
        $inherit = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
        [Security.AccessControl.DirectorySecurity]::new()
    } else {
        [Security.AccessControl.FileSecurity]::new()
    }
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner($adminSid)
    foreach ($sid in @($adminSid, $systemSid)) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($sid, 'FullControl', $inherit, 'None', 'Allow'))
    }
    if ($ReadAccount -and $ReadAccount -ne $adminSid -and $ReadAccount -ne $systemSid) {
        $grant = if ($Directory) { 'ReadAndExecute' } else { 'Read' }
        $flags = if ($Layout -eq 'Traverse') { 'None' } else { $inherit }
        if ($Layout -eq 'Traverse') { $grant = 'Traverse, ReadAttributes' }
        if ($Layout -in @('State', 'Ingress')) {
            $grant = 'ReadAndExecute, CreateFiles'
            $flags = 'None'
            if ($Layout -eq 'Ingress') { $grant += ', CreateDirectories' }
            $childFlags = if ($Layout -eq 'State') { 'ObjectInherit' } else { $inherit }
            $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
                $ReadAccount, 'Modify', $childFlags, 'InheritOnly', 'Allow'))
        }
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($ReadAccount, $grant, $flags, 'None', 'Allow'))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Write-AtomicBytes {
    param([string]$Path, [byte[]]$Bytes, [switch]$Locked, [string]$TempDirectory)
    Assert-NoReparsePath $Path
    $tmp = '{0}.{1}.tmp' -f $Path, [guid]::NewGuid().ToString('N')
    if ($TempDirectory) {
        Assert-TrustedPath $TempDirectory
        $tmp = Join-Path $TempDirectory ([IO.Path]::GetFileName($tmp))
    }
    try {
        [System.IO.File]::WriteAllBytes($tmp, $Bytes)
        if ($Locked) {
            Set-BridgeLockedAcl $tmp
            if ([System.IO.File]::Exists($Path)) { Set-BridgeLockedAcl $Path }
        }
        for ($attempt = 0; $attempt -le 3; $attempt++) {
            try {
                if ([System.IO.File]::Exists($Path)) {
                    [System.IO.File]::Replace($tmp, $Path, [NullString]::Value)
                } else {
                    [System.IO.File]::Move($tmp, $Path)
                }
                break
            } catch [System.IO.IOException] {
                if ($attempt -eq 3) { throw }
                Start-Sleep -Milliseconds 50
            }
        }
    } finally {
        if ([System.IO.File]::Exists($tmp)) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
    }
}

function Get-CredentialEntropy {
    param([guid]$VmId, [string]$GuestUser, [byte[]]$Salt)
    if ($VmId -eq [guid]::Empty -or $Salt.Length -ne 32) { throw 'Invalid credential binding.' }
    $stream = [IO.MemoryStream]::new()
    $writer = [IO.BinaryWriter]::new($stream, [Text.Encoding]::UTF8)
    try {
        $writer.Write('ClaudeVMBridge.Credential.v1')
        $writer.Write($VmId.ToByteArray())
        $writer.Write($GuestUser.ToUpperInvariant())
        $writer.Write($Salt)
        $writer.Flush()
        return ,$stream.ToArray()
    } finally { $writer.Dispose() }
}

function Read-MachineCredential {
    param([guid]$VmId, [string]$GuestUser, [string]$BlobPath, [string]$SaltPath)
    foreach ($path in @($BlobPath, $SaltPath)) { Assert-TrustedPath $path }
    $salt = [BridgeFileBoundary]::Read($SaltPath, 32).Bytes
    $entropy = Get-CredentialEntropy $VmId $GuestUser $salt
    $plain = $null
    $chars = $null
    try {
        $plain = [Security.Cryptography.ProtectedData]::Unprotect(
            [BridgeFileBoundary]::Read($BlobPath, 65536).Bytes, $entropy, 'LocalMachine')
        $chars = [Text.Encoding]::UTF8.GetChars($plain)
        $password = [Security.SecureString]::new()
        foreach ($ch in $chars) { $password.AppendChar($ch) }
        $password.MakeReadOnly()
        return [pscredential]::new($GuestUser, $password)
    } finally {
        if ($chars) { [Array]::Clear($chars, 0, $chars.Length) }
        if ($plain) { [Array]::Clear($plain, 0, $plain.Length) }
        [Array]::Clear($salt, 0, $salt.Length)
        [Array]::Clear($entropy, 0, $entropy.Length)
    }
}

function Get-InstalledCredential {
    param([guid]$VmId, [string]$GuestUser)
    return Read-MachineCredential $VmId $GuestUser $dpapiPath $entropyPath
}

function New-SealedMachineCredential {
    param([guid]$VmId, [string]$GuestUser, [pscredential]$Credential)
    if ($Credential.UserName -ine $GuestUser) { throw 'The guest credential principal differs from the configured principal.' }
    $salt = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($salt) } finally { $rng.Dispose() }
    $entropy = Get-CredentialEntropy $VmId $GuestUser $salt
    $marshal = [Runtime.InteropServices.Marshal]
    $ptr = $marshal::SecureStringToBSTR($Credential.Password)
    $chars = New-Object char[] $Credential.Password.Length
    $plain = $null
    try {
        $marshal::Copy($ptr, $chars, 0, $chars.Length)
        $plain = [Text.Encoding]::UTF8.GetBytes($chars)
        $protected = [Security.Cryptography.ProtectedData]::Protect($plain, $entropy, 'LocalMachine')
        $saltCopy = New-Object byte[] $salt.Length
        [Array]::Copy($salt, $saltCopy, $salt.Length)
        return @{ Salt = $saltCopy; Protected = $protected }
    } finally {
        $marshal::ZeroFreeBSTR($ptr)
        [Array]::Clear($chars, 0, $chars.Length)
        if ($plain) { [Array]::Clear($plain, 0, $plain.Length) }
        [Array]::Clear($salt, 0, $salt.Length)
        [Array]::Clear($entropy, 0, $entropy.Length)
    }
}

function Save-MachineCredential {
    param([guid]$VmId, [string]$GuestUser, [pscredential]$Credential,
        [string]$BlobPath = $dpapiPath, [string]$SaltPath = $entropyPath)
    $sealed = New-SealedMachineCredential -VmId $VmId -GuestUser $GuestUser -Credential $Credential
    try {
        Write-AtomicBytes -Path $SaltPath -Bytes $sealed.Salt -Locked
        Write-AtomicBytes -Path $BlobPath -Bytes $sealed.Protected -Locked
    } finally {
        if ($sealed.Salt) { [Array]::Clear($sealed.Salt, 0, $sealed.Salt.Length) }
        if ($sealed.Protected) { [Array]::Clear($sealed.Protected, 0, $sealed.Protected.Length) }
    }
}

$directRunspaces = @{}

function Close-DirectRunspace {
    param([System.Management.Automation.Runspaces.Runspace]$Runspace)
    if ($null -eq $Runspace) { return }
    try { $Runspace.CloseAsync() } catch { return }
    $watch = [Diagnostics.Stopwatch]::StartNew()
    while ($Runspace.RunspaceStateInfo.State -notin @('Closed', 'Broken')) {
        if ($watch.ElapsedMilliseconds -ge 2000) { return }
        Start-Sleep -Milliseconds 40
    }
    try { $Runspace.Dispose() } catch {}
}

function Invoke-BoundedPowerShell {
    param(
        [scriptblock]$Script,
        [object[]]$Arguments = @(),
        [int]$TimeoutMs = 8000,
        [System.Management.Automation.Runspaces.Runspace]$Runspace,
        [scriptblock]$OnWaitTick = $null,
        [int]$WaitTickMs = 10000
    )
    $owns = $null -eq $Runspace
    if ($owns) {
        $Runspace = [runspacefactory]::CreateRunspace()
        $Runspace.Open()
    }
    $worker = [powershell]::Create()
    $worker.Runspace = $Runspace
    $abandoned = $false
    try {
        $null = $worker.AddScript('$ErrorActionPreference = "Stop";' + $Script.ToString())
        foreach ($value in $Arguments) { $null = $worker.AddArgument($value) }
        $pending = $worker.BeginInvoke()
        $completed = $false
        if ($null -eq $OnWaitTick -or $WaitTickMs -le 0) {
            $completed = $pending.AsyncWaitHandle.WaitOne($TimeoutMs)
        } else {
            $waitWatch = [Diagnostics.Stopwatch]::StartNew()
            while (-not $pending.IsCompleted -and $waitWatch.ElapsedMilliseconds -lt $TimeoutMs) {
                $remainingMs = [int]([Math]::Max([long]0, [long]$TimeoutMs - $waitWatch.ElapsedMilliseconds))
                if ($remainingMs -le 0) { break }
                $sliceMs = [Math]::Min($WaitTickMs, $remainingMs)
                if ($pending.AsyncWaitHandle.WaitOne($sliceMs)) {
                    if ($waitWatch.ElapsedMilliseconds -lt $TimeoutMs) {
                        $completed = $true
                    }
                    break
                }
                if (-not $pending.IsCompleted -and $waitWatch.ElapsedMilliseconds -lt $TimeoutMs) {
                    try { & $OnWaitTick } catch {}
                }
            }
            if (-not $completed -and $pending.IsCompleted -and $waitWatch.ElapsedMilliseconds -lt $TimeoutMs) {
                $completed = $true
            }
        }
        if (-not $completed) {
            $abort = $null
            try { $abort = $worker.BeginStop($null, $null) } catch {}
            if ($null -eq $abort -or -not $abort.AsyncWaitHandle.WaitOne(2000) -or -not $pending.AsyncWaitHandle.WaitOne(500)) {
                $abandoned = $true
                throw [TimeoutException]::new('The PowerShell operation exceeded its deadline.')
            }
            try { $worker.EndStop($abort) } catch {}
            throw [TimeoutException]::new('The PowerShell operation exceeded its deadline.')
        }
        $result = $worker.EndInvoke($pending)
        if ($worker.HadErrors) { throw $worker.Streams.Error[0] }
        return $result
    } finally {
        if (-not $abandoned) {
            try { $worker.Dispose() } catch {}
        }
        if ($owns) { Close-DirectRunspace $Runspace }
    }
}

function Open-DirectSession {
    param([guid]$VmId, [pscredential]$Credential, [int]$TimeoutMs = 8000)
    $owner = [runspacefactory]::CreateRunspace()
    $owner.Open()
    try {
        $session = Invoke-BoundedPowerShell -Runspace $owner -TimeoutMs $TimeoutMs -Arguments @($VmId, $Credential) -Script {
            New-PSSession -VMId ([guid]$args[0]) -Credential $args[1] -ErrorAction Stop
        }
        if ($session -isnot [System.Management.Automation.Runspaces.PSSession]) { throw 'Session unavailable.' }
        $directRunspaces[$session.InstanceId] = $owner
        return $session
    } catch {
        Close-DirectRunspace $owner
        throw
    }
}

function Invoke-DirectCommand {
    param(
        [System.Management.Automation.Runspaces.PSSession]$Session,
        [scriptblock]$ScriptBlock,
        [object[]]$ArgumentList = @(),
        [int]$TimeoutMs = 8000,
        [scriptblock]$OnWaitTick = $null,
        [int]$WaitTickMs = 10000
    )
    return Invoke-BoundedPowerShell -TimeoutMs $TimeoutMs -OnWaitTick $OnWaitTick -WaitTickMs $WaitTickMs -Arguments @($Session, $ScriptBlock.ToString(), $ArgumentList) -Script {
        Invoke-Command -Session $args[0] -ScriptBlock ([scriptblock]::Create($args[1])) -ArgumentList $args[2] -ErrorAction Stop
    }
}

function Close-DirectSession {
    param([System.Management.Automation.Runspaces.PSSession]$Session)
    if ($null -eq $Session) { return }
    $owner = $directRunspaces[$Session.InstanceId]
    if ($null -eq $owner) { return }
    try {
        if ($Session.State -eq 'Opened') {
            Invoke-BoundedPowerShell -Runspace $owner -TimeoutMs 2000 -Arguments @($Session) -Script {
                Remove-PSSession -Session $args[0] -ErrorAction Stop
            } | Out-Null
        }
    } catch {} finally {
        $directRunspaces.Remove($Session.InstanceId)
        Close-DirectRunspace $owner
    }
}


function New-GuestEnrollment {
    $random = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $names = [ordered]@{}
        $roles = [ordered]@{
            runner_script = '.ps1'; statusline_script = '.ps1'
            stream_cache = '.json'; statusline_cache = '.json'; cache_mutex = ''
        }
        foreach ($role in $roles.Keys) {
            $bytes = [byte[]]::new(16)
            $random.GetBytes($bytes)
            $stem = [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
            $names[$role] = $stem + $roles[$role]
        }
        return [pscustomobject]$names
    } finally { $random.Dispose() }
}

function Build-CompiledCSharpAssembly {
    param([string]$Directory, [string]$AssemblyName, [string[]]$Sources)
    $outputAssembly = Join-Path $Directory $AssemblyName
    $csc = Join-Path ([Runtime.InteropServices.RuntimeEnvironment]::GetRuntimeDirectory()) 'csc.exe'
    if ([IO.File]::Exists($csc)) {
        Assert-TrustedPath $csc
        $tempSources = [Collections.Generic.List[string]]::new()
        try {
            $index = 0
            foreach ($src in $Sources) {
                $srcPath = Join-Path $Directory ('{0}.{1}.cs' -f [IO.Path]::GetFileNameWithoutExtension($AssemblyName), $index++)
                [IO.File]::WriteAllText($srcPath, $src, $utf8NoBom)
                $tempSources.Add($srcPath)
            }
            $cscArgs = @('/nologo', '/target:library', '/optimize+', '/langversion:5', ('/out:' + $outputAssembly), '/reference:System.dll') + $tempSources.ToArray()
            $cscOut = & $csc @cscArgs 2>&1
            if ($LASTEXITCODE -ne 0) {
                throw ("Could not compile ${AssemblyName}: " + ($cscOut -join [Environment]::NewLine))
            }
            Assert-TrustedPath $outputAssembly
            return ,([BridgeFileBoundary]::Read($outputAssembly, 1048576).Bytes)
        } finally {
            foreach ($srcPath in $tempSources) {
                if ([IO.File]::Exists($srcPath)) { [IO.File]::Delete($srcPath) }
            }
        }
    }
    $provider = [Microsoft.CSharp.CSharpCodeProvider]::new()
    $options = [CodeDom.Compiler.CompilerParameters]::new()
    $options.OutputAssembly = $outputAssembly
    $options.TempFiles = [CodeDom.Compiler.TempFileCollection]::new($Directory)
    $options.CompilerOptions = '/langversion:5'
    $null = $options.ReferencedAssemblies.Add('System.dll')
    try {
        $result = $provider.CompileAssemblyFromSource($options, $Sources)
        if ($result.Errors.HasErrors) { throw "Could not compile $AssemblyName." }
        Assert-TrustedPath $options.OutputAssembly
        return ,([BridgeFileBoundary]::Read($options.OutputAssembly, 1048576).Bytes)
    } finally {
        $options.TempFiles.Delete()
        $provider.Dispose()
    }
}

function Build-BridgeFileBoundary {
    param([string]$Directory)
    return ,(Build-CompiledCSharpAssembly -Directory $Directory -AssemblyName 'BridgeFileBoundary.dll' -Sources @($fileBoundarySource))
}

function Build-GuestJobHelper {
    param([string]$Directory, [byte[]]$Runner)
    $text = $utf8NoBom.GetString($Runner)
    $match = [regex]::Match($text, '(?s)BEGIN_GUEST_JOB_HELPER\r?\n(.*?)\r?\nEND_GUEST_JOB_HELPER')
    if (-not $match.Success) { throw 'The approved guest job helper source was not found.' }
    return ,(Build-CompiledCSharpAssembly -Directory $Directory -AssemblyName 'GuestJobHelper.dll' -Sources @($fileBoundarySource, $match.Groups[1].Value))
}

function Get-LegacyV1TaskBridgeRoot {
    param([string]$Arguments, [string]$ExpectedActionArgs)
    if (-not $Arguments) { return $null }
    if ($Arguments -ieq $ExpectedActionArgs) { return '' }
    $pattern = '\A' + [regex]::Escape($ExpectedActionArgs) + '\s+-BridgeRoot\s+"([^"\r\n*?]+)"\z'
    $match = [regex]::Match($Arguments, $pattern, [Text.RegularExpressions.RegexOptions]::IgnoreCase)
    if (-not $match.Success) { return $null }
    $candidateRoot = $match.Groups[1].Value
    if ($candidateRoot -match '^[A-Za-z]:[^\\/]') { return $null }
    try {
        Assert-LocalPath $candidateRoot
        return (Get-CanonicalLocalPath $candidateRoot).TrimEnd('\')
    } catch { return $null }
}

function Assert-InstanceAvailable {
    param([string]$DataRoot, [string]$ClientKey)
    $taskName = $taskKey.TaskPath + $taskKey.TaskName
    foreach ($task in Get-ScheduledTask) {
        $sameTask = ($task.TaskPath + $task.TaskName) -ieq $taskName
        $actions = @($task.Actions)
        if ($sameTask) {
            $validAction = $actions.Count -eq 1 -and $actions[0].Execute -ieq $powerShell -and
                $actions[0].WorkingDirectory -ieq $lockedBin
            $validV2 = $validAction -and $actions[0].Arguments -in @($actionArgs, $legacyActionArgs) -and
                [IO.File]::Exists($deployedConfig)
            $v1Root = if ($validAction -and -not [IO.File]::Exists($deployedConfig) -and [IO.File]::Exists($daemonScript)) {
                Get-LegacyV1TaskBridgeRoot $actions[0].Arguments $actionArgs
            } else { $null }
            if (-not $validV2 -and $null -eq $v1Root) {
                throw 'The scheduled task name is already registered to another installation.'
            }
            if ($v1Root) { Assert-BridgeLayout $lockedDir $sourceRoot $v1Root }
            continue
        }
        $otherActions = @($actions | Where-Object { $_.Arguments -match '(?i)\\Host-VMBusDaemon\.ps1"' })
        foreach ($action in $otherActions) {
            if ($action.Execute -ine $powerShell -or -not $action.WorkingDirectory) { continue }
            $otherBin = Get-CanonicalLocalPath $action.WorkingDirectory
            $otherDaemon = Join-Path $otherBin 'Host-VMBusDaemon.ps1'
            $otherPath = Join-Path $otherBin $configName
            $otherArgs = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}"' -f $otherDaemon
            $otherLegacyArgs = $otherArgs + (' -ConfigPath "{0}"' -f $otherPath)
            if ($action.Arguments -in @($otherArgs, $otherLegacyArgs) -and [IO.File]::Exists($otherPath)) {
                Assert-TrustedPath $otherPath
                $other = Read-ConfigObject $otherPath
                $otherRoot = (Get-CanonicalLocalPath $other.host.bridge_root).TrimEnd('\')
                $otherLocked = (Get-CanonicalLocalPath $other.host.locked_dir).TrimEnd('\')
                $otherKey = if ($other.host.mcp_server_name) { $other.host.mcp_server_name } else { 'claude-vm' }
                $otherCredXml = $other.host.credential_xml
            } else {
                if ([IO.File]::Exists($otherPath) -or -not [IO.File]::Exists($otherDaemon)) { continue }
                $otherV1Root = Get-LegacyV1TaskBridgeRoot $action.Arguments $otherArgs
                if ($null -eq $otherV1Root) { continue }
                $otherLocked = (Get-CanonicalLocalPath (Split-Path -Parent $otherBin)).TrimEnd('\')
                $otherRoot = if ($otherV1Root) { $otherV1Root } else { $otherLocked }
                $otherKey = 'claude-vm'
                $otherCredXml = ''
            }
            foreach ($pair in @(
                @{ First = $DataRoot; Second = $otherRoot }, @{ First = $DataRoot; Second = $otherLocked },
                @{ First = $lockedDir; Second = $otherRoot }, @{ First = $lockedDir; Second = $otherLocked }
            )) {
                if ($pair.First -ieq $pair.Second -or (Test-Descendant $pair.First $pair.Second) -or
                    (Test-Descendant $pair.Second $pair.First)) { throw 'Bridge roots and locked directories must be distinct.' }
            }
            if ($ClientKey -ieq $otherKey) { throw 'The MCP server name is already assigned to another bridge.' }
            if ($credentialXml -ieq $otherLocked -or (Test-Descendant $credentialXml $otherLocked)) {
                throw 'The credential export cannot reside in another bridge locked directory.'
            }
            if ($credentialXml -and $otherCredXml -and
                $credentialXml -ieq (Get-CanonicalLocalPath $otherCredXml)) {
                throw 'Each bridge requires its own credential export path.'
            }
        }
    }
}

function Get-PlannedGuestEntries {
    param($GuestConfig, $Installation, $Previous, [bool]$Adopt, [string]$LegacyRoot)
    if ($null -eq $Installation -or $null -eq $Previous -or $null -eq $Previous.Files) { return @() }
    $control = $GuestConfig.guest_control_root
    $statusPath = Join-Path $control ('bin\' + $Installation.statusline_script)
    $legacyStatusPath = if ($LegacyRoot) { Join-Path $LegacyRoot 'bin\Guest-StatusLine.ps1' } else { '' }
    $legacyStatePath = if ($LegacyRoot) { Join-Path $LegacyRoot 'state\statusline-rate-limits.json' } else { '' }
    $statusScript = $utf8NoBom.GetString($files['Guest-StatusLine.ps1']).TrimStart([char]0xfeff)
    $statusScript = $statusScript.Replace('__BRIDGE_STATUS_CACHE__', $Installation.statusline_cache)
    $statusScript = $statusScript.Replace('__BRIDGE_CACHE_MUTEX__', $Installation.cache_mutex)
    $runnerScript = $utf8NoBom.GetString($files['Guest-RunClaude.ps1']).TrimStart([char]0xfeff)
    $runnerScript = $runnerScript -replace '(?s)# The installer compiles this source together with BridgeFileBoundary\.\r?\n<#.*?END_GUEST_JOB_HELPER\r?\n#>', ''
    $guestSystem32 = if ($GuestConfig.PSObject -and $GuestConfig.PSObject.Properties['guest_system32'] -and $GuestConfig.guest_system32) {
        [string]$GuestConfig.guest_system32
    } else {
        [Environment]::SystemDirectory
    }
    $guestPowerShell = Join-Path $guestSystem32 'WindowsPowerShell\v1.0\powershell.exe'
    $command = '"{0}" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{1}"' -f $guestPowerShell, $statusPath
    $legacyCommand = ''
    if ($LegacyRoot) {
        $legacyCommand = 'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -StatePath "{1}"' -f
            $legacyStatusPath.Replace('\', '/'), $legacyStatePath.Replace('\', '/')
    }
    $plannedSettings = @{ Exists = $Previous.Files[2].Exists; Bytes = [string]$Previous.Files[2].Bytes }
    $settingsObj = [pscustomobject]@{}
    $settingsValid = $true
    if ($Previous.Files[2].Exists) {
        try {
            $settingsObj = $utf8NoBom.GetString([Convert]::FromBase64String($Previous.Files[2].Bytes)).TrimStart([char]0xfeff) | ConvertFrom-Json
            if ($settingsObj -isnot [pscustomobject]) { $settingsValid = $false }
        } catch { $settingsValid = $false }
    }
    if ($settingsValid) {
        $statusProp = $settingsObj.PSObject.Properties['statusLine']
        $currentCommand = if ($null -ne $statusProp -and $null -ne $statusProp.Value -and
            $null -ne $statusProp.Value.PSObject.Properties['type'] -and $statusProp.Value.type -eq 'command' -and
            $null -ne $statusProp.Value.PSObject.Properties['command']) {
            [string]$statusProp.Value.command
        } else { '' }
        $owned = $currentCommand -ceq $command -or ($legacyCommand -and $currentCommand -ceq $legacyCommand)
        if ($null -eq $statusProp -or $owned -or $Adopt) {
            if ($currentCommand -cne $command) {
                $settingsObj | Add-Member -NotePropertyName statusLine -NotePropertyValue @{
                    type = 'command'; command = $command
                } -Force
                $plannedSettings = @{
                    Exists = $true
                    Bytes  = [Convert]::ToBase64String($utf8NoBom.GetBytes((ConvertTo-Json -InputObject $settingsObj -Depth 100)))
                }
            }
        }
    }
    $planned = @(
        @{ Exists = $true; Bytes = [Convert]::ToBase64String($utf8NoBom.GetBytes($statusScript)) },
        @{ Exists = $true; Bytes = [Convert]::ToBase64String($utf8NoBom.GetBytes($runnerScript)) },
        $plannedSettings
    )
    if ($LegacyRoot) {
        for ($i = 0; $i -lt 4; $i++) {
            $planned += @{ Exists = $false; Bytes = '' }
        }
    }
    return ,$planned
}

function Invoke-GuestDeployment {
    param($Session, [string]$Mode, $GuestConfig, $Installation, $Previous, [bool]$Adopt, [string]$LegacyRoot, $Planned = $null)
    $legacyRecovery = $Mode -eq 'Restore' -and $null -eq $Installation
    $control = if ($legacyRecovery) { $GuestConfig.guest_work_root } else { $GuestConfig.guest_control_root }
    $runnerName = if ($legacyRecovery) { 'Guest-RunClaude.ps1' } else { $Installation.runner_script }
    $statusName = if ($legacyRecovery) { 'Guest-StatusLine.ps1' } else { $Installation.statusline_script }
    $paths = @(
        (Join-Path $control ('bin\' + $statusName)),
        (Join-Path $control ('bin\' + $runnerName)),
        (Join-Path $GuestConfig.guest_profile_dir '.claude\settings.json')
    )
    if (-not $legacyRecovery) {
        if ($LegacyRoot) {
            $paths += @(
                (Join-Path $LegacyRoot 'bin\Guest-StatusLine.ps1'),
                (Join-Path $LegacyRoot 'bin\Guest-RunClaude.ps1'),
                (Join-Path $LegacyRoot 'state\statusline-rate-limits.json'),
                (Join-Path $LegacyRoot 'state\cli-rate-limits.json')
            )
        }
    }
    $approved = @()
    if ($Mode -eq 'Apply') {
        $statusScript = $utf8NoBom.GetString($files['Guest-StatusLine.ps1']).TrimStart([char]0xfeff)
        $statusScript = $statusScript.Replace('__BRIDGE_STATUS_CACHE__', $Installation.statusline_cache)
        $statusScript = $statusScript.Replace('__BRIDGE_CACHE_MUTEX__', $Installation.cache_mutex)
        $runnerScript = $utf8NoBom.GetString($files['Guest-RunClaude.ps1']).TrimStart([char]0xfeff)
        $runnerScript = $runnerScript -replace '(?s)# The installer compiles this source together with BridgeFileBoundary\.\r?\n<#.*?END_GUEST_JOB_HELPER\r?\n#>', ''
        $approved = @(
            [Convert]::ToBase64String($utf8NoBom.GetBytes($statusScript)),
            [Convert]::ToBase64String($utf8NoBom.GetBytes($runnerScript))
        )
    }
        $plannedEntries = if ($null -ne $Planned) { @($Planned | ForEach-Object { $_ }) } else { @() }
        $payload = @{
            Paths = $paths; Previous = $Previous; Planned = $plannedEntries; Adopt = $Adopt; Approved = $approved; LegacyRoot = $LegacyRoot
            LegacyRecovery = $legacyRecovery; Profile = $GuestConfig.guest_profile_dir; Workspace = $GuestConfig.guest_workspace_root
            Username = $GuestConfig.guest_username; Computer = $GuestConfig.guest_computer_name
        }
    return Invoke-DirectCommand -Session $Session -TimeoutMs 30000 -ArgumentList @($Mode, ($payload | ConvertTo-Json -Depth 20 -Compress)) -ScriptBlock {
        param([string]$Mode, [string]$Json)
        $ErrorActionPreference = 'Stop'
        $request = ConvertFrom-Json -InputObject $Json
        $encoding = [Text.UTF8Encoding]::new($false)

        function Assert-GuestPath {
            param([string]$Path)
            while ($Path) {
                try {
                    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
                    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Guest path contains a reparse point.' }
                } catch [System.Management.Automation.ItemNotFoundException] {}
                $Path = [IO.Path]::GetDirectoryName($Path)
            }
        }

        function Read-GuestEntry {
            param([string]$Path)
            Assert-GuestPath $Path
            if (-not [IO.File]::Exists($Path)) { return @{ Exists = $false; Bytes = '' } }
            $source = [IO.File]::Open($Path, 'Open', 'Read', 'Read')
            try {
                if ($source.Length -gt 1048576) { throw 'Guest deployment file is too large.' }
                $data = [IO.MemoryStream]::new()
                try {
                    $source.CopyTo($data)
                    return @{ Exists = $true; Bytes = [Convert]::ToBase64String($data.ToArray()) }
                } finally { $data.Dispose() }
            } finally { $source.Dispose() }
        }

        function Write-GuestEntry {
            param([string]$Path, [byte[]]$Bytes)
            Assert-GuestPath $Path
            $parent = [IO.Path]::GetDirectoryName($Path)
            $null = [IO.Directory]::CreateDirectory($parent)
            Assert-GuestPath $Path
            $temp = Join-Path $parent ([guid]::NewGuid().ToString('N') + '.tmp')
            $stream = [IO.File]::Open($temp, 'CreateNew', 'Write', 'None')
            try { $stream.Write($Bytes, 0, $Bytes.Length) } finally { $stream.Dispose() }
            try {
                if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temp, $Path, [NullString]::Value) }
                else { [IO.File]::Move($temp, $Path) }
            } finally { [IO.File]::Delete($temp) }
        }

        $keyboardKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Keyboard Layout'
        $keyboardName = 'IgnoreRemoteKeyboardLayout'
        if ($Mode -eq 'Restore') {
            $entries = if ($request.LegacyRecovery) { $request.Previous } else { $request.Previous.Files }
            $plannedProp = $request.PSObject.Properties['Planned']
            $plannedEntries = if ($null -ne $plannedProp -and $null -ne $plannedProp.Value) {
                @($plannedProp.Value | ForEach-Object { $_ })
            } else { @() }
            for ($index = 0; $index -lt $request.Paths.Count; $index++) {
                $path = $request.Paths[$index]
                $entry = $entries[$index]
                $current = Read-GuestEntry $path
                if ($current.Exists -eq [bool]$entry.Exists -and [string]$current.Bytes -ceq [string]$entry.Bytes) {
                    continue
                }
                if ($index -lt $plannedEntries.Count -and $null -ne $plannedEntries[$index]) {
                    $plan = $plannedEntries[$index]
                    $planExistsProp = if ($plan -is [System.Collections.IDictionary]) { $plan.Contains('Exists') } else { $null -ne $plan.PSObject.Properties['Exists'] }
                    if ($planExistsProp) {
                        $matchesPlanned = ($current.Exists -eq [bool]$plan.Exists -and [string]$current.Bytes -ceq [string]$plan.Bytes)
                        if (-not $matchesPlanned) {
                            Write-Warning "Preserving externally modified guest file during rollback: $path"
                            continue
                        }
                    }
                }
                if ($entry.Exists) { Write-GuestEntry $path ([Convert]::FromBase64String($entry.Bytes)) }
                else {
                    Assert-GuestPath $path
                    if ([IO.File]::Exists($path)) { [IO.File]::Delete($path) }
                }
            }
            if (-not $request.LegacyRecovery) {
                $old = $request.Previous
                $curKey = Get-Item -LiteralPath $keyboardKey
                $curKeyboard = $curKey.GetValue($keyboardName)
                $curKeyboardExists = $null -ne $curKeyboard
                $curKeyboardType = if ($curKeyboardExists) { [string]$curKey.GetValueKind($keyboardName) } else { '' }
                $sameAsOldKb = ($curKeyboardExists -eq [bool]$old.KeyboardExists -and
                    (-not $curKeyboardExists -or ([string]$curKeyboard -ceq [string]$old.Keyboard -and $curKeyboardType -ceq [string]$old.KeyboardType)))
                $sameAsPlannedKb = ($curKeyboardExists -and [string]$curKeyboard -ceq '1' -and $curKeyboardType -ceq 'DWord')
                if (-not $sameAsOldKb) {
                    if ($plannedEntries.Count -gt 0 -and -not $sameAsPlannedKb) {
                        Write-Warning 'Preserving externally modified guest keyboard layout setting during rollback.'
                    } elseif ($old.KeyboardExists) {
                        $null = New-ItemProperty -LiteralPath $keyboardKey -Name $keyboardName -Value $old.Keyboard -PropertyType $old.KeyboardType -Force
                    } else {
                        if ($curKeyboardExists) {
                            Remove-ItemProperty -LiteralPath $keyboardKey -Name $keyboardName -ErrorAction Stop
                        }
                    }
                }
                $curCulture = (Get-Culture).Name
                if ($curCulture -ne $old.Culture) {
                    if ($plannedEntries.Count -gt 0 -and $curCulture -ne 'en-US') {
                        Write-Warning "Preserving externally modified guest culture '$curCulture' during rollback."
                    } else { Set-Culture $old.Culture }
                }
                $curSysLocale = (Get-WinSystemLocale).Name
                if ($curSysLocale -ne $old.SystemLocale) {
                    if ($plannedEntries.Count -gt 0 -and $curSysLocale -ne 'en-US') {
                        Write-Warning "Preserving externally modified guest system locale '$curSysLocale' during rollback."
                    } else { Set-WinSystemLocale $old.SystemLocale }
                }
                $curUiLang = [string](Get-WinUILanguageOverride)
                if ($curUiLang -ne [string]$old.UILanguage) {
                    if ($plannedEntries.Count -gt 0 -and $curUiLang -ne 'en-US') {
                        Write-Warning "Preserving externally modified guest UI language '$curUiLang' during rollback."
                    } elseif ($old.UILanguage) { Set-WinUILanguageOverride -Language $old.UILanguage }
                    else { Set-WinUILanguageOverride }
                }
            }
            return
        }
        if ($request.Profile -ine $env:USERPROFILE -or $request.Username -ine $env:USERNAME -or
            $request.Computer -ine $env:COMPUTERNAME) { throw 'The configured guest identity or profile does not match the session.' }
        Assert-GuestPath $request.Workspace
        $guestPowerShell = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
        Assert-GuestPath $guestPowerShell
        $command = '"{0}" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{1}"' -f $guestPowerShell, $request.Paths[0]
        $legacyCommand = ''
        if ($request.LegacyRoot) {
            $legacyCommand = 'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -StatePath "{1}"' -f
                $request.Paths[3].Replace('\', '/'), $request.Paths[5].Replace('\', '/')
        }
        $before = @($request.Paths | ForEach-Object { Read-GuestEntry $_ })
        $settings = [pscustomobject]@{}
        if ($before[2].Exists) {
            $settings = $encoding.GetString([Convert]::FromBase64String($before[2].Bytes)).TrimStart([char]0xfeff) |
                ConvertFrom-Json
            if ($settings -isnot [pscustomobject]) { throw 'Guest settings.json must be a JSON object.' }
        }
        $statusLineProp = $settings.PSObject.Properties['statusLine']
        $currentCommand = if ($null -ne $statusLineProp -and $null -ne $statusLineProp.Value -and
            $null -ne $statusLineProp.Value.PSObject.Properties['type'] -and $statusLineProp.Value.type -eq 'command' -and
            $null -ne $statusLineProp.Value.PSObject.Properties['command']) {
            [string]$statusLineProp.Value.command
        } else { '' }
        $owned = $currentCommand -ceq $command -or ($legacyCommand -and $currentCommand -ceq $legacyCommand)
        if ($null -ne $statusLineProp -and -not $owned -and -not $request.Adopt) {
            if ($Mode -eq 'Apply') {
                throw [InvalidOperationException]::new('PREWRITE_CONFLICT: An existing statusLine requires -AdoptStatusLine.')
            }
            throw 'An existing statusLine requires -AdoptStatusLine.'
        }
        $key = Get-Item -LiteralPath $keyboardKey
        $keyboard = $key.GetValue($keyboardName)
        $beforeSettings = @{
            Files = $before; Keyboard = $keyboard; KeyboardExists = $null -ne $keyboard
            KeyboardType = if ($null -ne $keyboard) { [string]$key.GetValueKind($keyboardName) } else { '' }
            Culture = (Get-Culture).Name; SystemLocale = (Get-WinSystemLocale).Name
            UILanguage = [string](Get-WinUILanguageOverride)
        }
        if ($Mode -eq 'Capture') { return (ConvertTo-Json -InputObject $beforeSettings -Depth 6 -Compress) }
        $previous = $request.Previous
        foreach ($name in @('Keyboard', 'KeyboardExists', 'KeyboardType', 'Culture', 'SystemLocale', 'UILanguage')) {
            if ($beforeSettings[$name] -cne $previous.$name) {
                throw [InvalidOperationException]::new('PREWRITE_CONFLICT: Guest system settings changed after recovery capture.')
            }
        }
        for ($index = 0; $index -lt $before.Count; $index++) {
            if ($before[$index].Exists -ne $previous.Files[$index].Exists -or
                $before[$index].Bytes -cne $previous.Files[$index].Bytes) {
                throw [InvalidOperationException]::new('PREWRITE_CONFLICT: A guest deployment file changed after recovery capture.')
            }
        }
        $plannedOut = [Collections.Generic.List[object]]::new()
        $wroteAnyGuestFile = $false
        for ($index = 0; $index -lt $request.Approved.Count; $index++) {
            $recheck = Read-GuestEntry $request.Paths[$index]
            if ($recheck.Exists -ne $previous.Files[$index].Exists -or $recheck.Bytes -cne $previous.Files[$index].Bytes) {
                $prefix = if ($wroteAnyGuestFile) { 'MIDWRITE_CONFLICT' } else { 'PREWRITE_CONFLICT' }
                throw [InvalidOperationException]::new("${prefix}: A guest deployment file changed after recovery capture.")
            }
            Write-GuestEntry $request.Paths[$index] ([Convert]::FromBase64String($request.Approved[$index]))
            $wroteAnyGuestFile = $true
            $plannedOut.Add(@{ Exists = $true; Bytes = [string]$request.Approved[$index] })
        }
        if ($currentCommand -cne $command) {
            $recheckSettings = Read-GuestEntry $request.Paths[2]
            if ($recheckSettings.Exists -ne $previous.Files[2].Exists -or $recheckSettings.Bytes -cne $previous.Files[2].Bytes) {
                $prefix = if ($wroteAnyGuestFile) { 'MIDWRITE_CONFLICT' } else { 'PREWRITE_CONFLICT' }
                throw [InvalidOperationException]::new("${prefix}: A guest deployment file changed after recovery capture.")
            }
            $settings | Add-Member -NotePropertyName statusLine -NotePropertyValue @{
                type = 'command'; command = $command
            } -Force
            $settingsBytes = $encoding.GetBytes((ConvertTo-Json -InputObject $settings -Depth 100))
            Write-GuestEntry $request.Paths[2] $settingsBytes
            $wroteAnyGuestFile = $true
            $plannedOut.Add(@{ Exists = $true; Bytes = [Convert]::ToBase64String($settingsBytes) })
        } else {
            $plannedOut.Add(@{ Exists = [bool]$before[2].Exists; Bytes = [string]$before[2].Bytes })
        }
        $null = New-ItemProperty -LiteralPath $keyboardKey -Name $keyboardName -Value 1 -PropertyType DWord -Force
        if ($beforeSettings.Culture -ne 'en-US') { Set-Culture en-US }
        if ($beforeSettings.SystemLocale -ne 'en-US') { Set-WinSystemLocale en-US }
        if ($beforeSettings.UILanguage -ne 'en-US') { Set-WinUILanguageOverride -Language en-US }

        if ($request.LegacyRoot) {
            # Remove only the known legacy files after the replacement is in place.
            for ($index = 3; $index -lt $request.Paths.Count; $index++) {
                if ($before[$index].Exists) {
                    $recheckLegacy = Read-GuestEntry $request.Paths[$index]
                    if ($recheckLegacy.Exists -ne $previous.Files[$index].Exists -or $recheckLegacy.Bytes -cne $previous.Files[$index].Bytes) {
                        throw [InvalidOperationException]::new('MIDWRITE_CONFLICT: A guest deployment file changed after recovery capture.')
                    }
                    Assert-GuestPath $request.Paths[$index]
                    [IO.File]::Delete($request.Paths[$index])
                }
                $plannedOut.Add(@{ Exists = $false; Bytes = '' })
            }
        }
        return (ConvertTo-Json -InputObject @($plannedOut.ToArray()) -Depth 6 -Compress)
    }
}

function Initialize-PowerGuard {
    param([string]$Path)
    # Inherit the State operator ACL. Never replace a concurrently registered lease.
    Assert-NoReparsePath $Path
    if ([IO.File]::Exists($Path)) { return }
    $tmp = "$Path.$([guid]::NewGuid().ToString('N')).tmp"
    $stream = [IO.File]::Open($tmp, 'CreateNew', 'Write', 'None')
    try {
        try {
            $bytes = [Text.Encoding]::ASCII.GetBytes('{"schema_version":1,"generation":0,"active":false}')
            $stream.Write($bytes, 0, $bytes.Length)
        } finally { $stream.Dispose() }
        try { [IO.File]::Move($tmp, $Path) }
        catch [IO.IOException] { if (-not [IO.File]::Exists($Path)) { throw } }
    } finally { [IO.File]::Delete($tmp) }
}

function Test-PowerGuardActive {
    param([string]$Path)
    try {
        Assert-NoReparsePath $Path
        if (-not [IO.File]::Exists($Path)) { return [IO.Directory]::Exists($Path) }
        $sample = [BridgeFileBoundary]::Read($Path, 4096)
        $guard = [Text.Encoding]::UTF8.GetString($sample.Bytes) | ConvertFrom-Json -ErrorAction Stop
        if ($guard.schema_version -isnot [int] -or $guard.schema_version -ne 1 -or $guard.active -isnot [bool] -or
            ($guard.generation -isnot [int] -and $guard.generation -isnot [long]) -or $guard.generation -lt 0) { return $true }
        if (-not $guard.active) { return $false }
        if ($guard.owner_pid -isnot [int] -or $guard.owner_pid -le 0 -or
            ($guard.expires_at -isnot [int] -and $guard.expires_at -isnot [long]) -or
            $guard.owner_token -isnot [string] -or -not $guard.owner_token) { return $true }
        $now = [DateTimeOffset]::UtcNow
        if ($now.ToUnixTimeSeconds() -ge $guard.expires_at -or
            $now.UtcTicks -ge $sample.Ticks + [TimeSpan]::FromSeconds(300).Ticks) { return $false }
        try { $owner = [Diagnostics.Process]::GetProcessById($guard.owner_pid) }
        catch [ArgumentException] { return $false }
        try {
            if ($owner.HasExited) { return $false }
            $created = $guard.process_creation_time_100ns
            return ($null -eq $created -or $owner.StartTime.ToFileTimeUtc() -eq $created)
        } finally { $owner.Dispose() }
    } catch {
        # Invalid or unreadable coordination data cannot authorize an automatic start.
        return $true
    }
}

function Start-DeploymentSession {
    param($VM, [pscredential]$Credential, [switch]$CanStart, [scriptblock]$OnWaitTick = $null,
          [string]$PowerGuardPath, [string]$CancelPath)
    if ($VM.State -ne 'Running' -and -not $CanStart) {
        throw 'The guest must be running for credential verification.'
    }
    if ($VM.State -in @('Off', 'Saved', 'Paused')) {
        $command = if ($VM.State -eq 'Paused') { 'Resume-VM' } else { 'Start-VM' }
        $permit = $null
        try {
            if ($PowerGuardPath) {
                Initialize-PowerGuard $PowerGuardPath
                # Deny marker replacement only across the bounded start/resume command.
                $permit = [IO.File]::Open($PowerGuardPath, 'Open', 'Read', 'Read')
                if ((Test-PowerGuardActive $PowerGuardPath) -or [IO.File]::Exists($CancelPath)) {
                    throw 'Automatic start blocked by power maintenance.'
                }
            }
            Invoke-BoundedPowerShell -TimeoutMs 30000 -OnWaitTick $OnWaitTick -Arguments @($command, $VM) -Script {
                & $args[0] -VM $args[1] | Out-Null
            }
        } finally { if ($permit) { $permit.Dispose() } }
    } elseif ($VM.State -notin @('Running', 'Starting', 'Resuming')) {
        throw 'The guest is in an unavailable state.'
    }
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $nextTickSec = 10.0
    do {
        try { return Open-DirectSession -VmId $VM.Id -Credential $Credential }
        catch {
            if ($watch.Elapsed.TotalSeconds -ge 90) { throw }
            if ($null -ne $OnWaitTick -and $watch.Elapsed.TotalSeconds -ge $nextTickSec) {
                $nextTickSec = $watch.Elapsed.TotalSeconds + 10.0
                try { & $OnWaitTick } catch {}
            }
        }
        Start-Sleep -Seconds 1
    } while ($true)
}

function Get-DataLayout {
    param([string]$Root)
    return [ordered]@{
        Root = $Root
        State = Join-Path $Root 'state'
        Jobs = Join-Path $Root 'jobs'
        Queued = Join-Path $Root 'jobs\queued'
        Running = Join-Path $Root 'jobs\running'
        Staged = Join-Path $Root 'jobs\staged'
        Completed = Join-Path $Root 'jobs\completed'
        Logs = Join-Path $Root 'logs'
        Temp = Join-Path $Root '.daemon-temp'
        Status = Join-Path $Root 'state\status.json'
        Completion = Join-Path $Root 'state\completion_seq.json'
    }
}

function Assert-DaemonOwnership {
    param($Layout, [System.Collections.Generic.HashSet[string]]$VerifiedPaths = $null)
    if ($null -eq $VerifiedPaths) {
        $VerifiedPaths = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    }
    foreach ($name in @('Root', 'Jobs', 'Running', 'Completed', 'Logs', 'Temp')) {
        Assert-TrustedPath $Layout[$name] -VerifiedPaths $VerifiedPaths
    }
    foreach ($name in @('State', 'Queued', 'Staged')) { Assert-TrustedPath $Layout[$name] -AllowIngress -VerifiedPaths $VerifiedPaths }
    Assert-TrustedPath $Layout.Status -IngressParent $Layout.State -VerifiedPaths $VerifiedPaths
    Assert-NoReparsePath $Layout.Completion
    if ([IO.File]::Exists($Layout.Completion)) {
        Assert-TrustedPath $Layout.Completion -IngressParent $Layout.State -VerifiedPaths $VerifiedPaths
    }
    foreach ($name in @('Completed', 'Logs', 'Temp')) { Assert-ProtectedTree $Layout[$name] -VerifiedPaths $VerifiedPaths }
    foreach ($name in @('Queued', 'Running', 'Staged', 'State')) { Assert-PlainTree $Layout[$name] }
}

function Initialize-DataLayout {
    param($Layout, [Security.Principal.SecurityIdentifier]$Account)
    Assert-TrustedPath ([IO.Path]::GetDirectoryName($Layout.Root)) -AncestorOnly
    Assert-NoReparsePath $Layout.Root
    if ([IO.Directory]::Exists($Layout.Root)) {
        Assert-DaemonOwnership $Layout
    } else {
        foreach ($name in @('Root', 'Jobs', 'Running', 'Completed', 'Logs', 'Temp', 'State', 'Queued', 'Staged')) {
            $null = [IO.Directory]::CreateDirectory($Layout[$name])
            if ($name -eq 'Temp') { Set-BridgeLockedAcl $Layout[$name] -Directory }
            else { Set-BridgeLockedAcl $Layout[$name] -Directory -ReadAccount $usersSid }
        }
        Write-AtomicBytes -Path $Layout.Status -Bytes ($utf8NoBom.GetBytes('{}')) -Locked
        Set-BridgeLockedAcl $Layout.Status -ReadAccount $usersSid
    }
    # Publish from the protected temp directory. Never replace an ingress file during upgrade.
    if (-not [IO.File]::Exists($Layout.Completion)) {
        $tmp = Join-Path $Layout.Temp ("completion_seq.json.{0}.tmp" -f [guid]::NewGuid().ToString('N'))
        try {
            [IO.File]::WriteAllText($tmp, '{"schema_version":1,"completion_seq":0,"last_job_id":null,"pending":null}', $utf8NoBom)
            Set-BridgeLockedAcl $tmp -ReadAccount $usersSid
            [IO.File]::Move($tmp, $Layout.Completion)
        } finally { [IO.File]::Delete($tmp) }
    }
    Set-BridgeLockedAcl $Layout.State -Directory -ReadAccount $Account -Layout State
    Initialize-PowerGuard (Join-Path $Layout.State 'power_guard.json')
    Set-BridgeLockedAcl $Layout.Queued -Directory -ReadAccount $Account -Layout State
    Set-BridgeLockedAcl $Layout.Staged -Directory -ReadAccount $Account -Layout Ingress
    Assert-DaemonOwnership $Layout
}

function Enter-InstallPause {
    param([string]$Root, [Diagnostics.Stopwatch]$QuiesceWatch)
    $state = Join-Path $Root 'state'
    if (-not [IO.Directory]::Exists($state)) { return }
    Assert-NoReparsePath $state
    $pause = Join-Path $Root '.bridge-installing'
    $lock = Join-Path $state 'client.lock'
    $handle = $null
    $lockHandle = $null
    try {
        # Use the FileOptions overload in PowerShell 5.1 so interrupted installs release admission.
        $handle = [IO.FileStream]::new($pause, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write,
            [IO.FileShare]::Read, 4096, [IO.FileOptions]::DeleteOnClose)
        while (-not $lockHandle) {
            try {
                $lockHandle = [IO.FileStream]::new($lock, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write,
                    [IO.FileShare]::Read, 4096, [IO.FileOptions]::DeleteOnClose)
            } catch [IO.IOException] {
                $failure = $_.Exception
                if ($failure.InnerException -is [IO.IOException]) { $failure = $failure.InnerException }
                if (($failure.HResult -band 0xffff) -notin @(80, 183)) { throw }
                if (-not $QuiesceWatch -or $QuiesceWatch.Elapsed.TotalSeconds -ge 15) {
                    throw 'Bridge submissions are active. Wait for the client and daemon to drain.'
                }
                Start-Sleep -Milliseconds 200
            }
        }
        $record = $utf8NoBom.GetBytes((@{ pid = $PID; job_id = 'install'; acquired_at = [DateTime]::UtcNow.ToString('o') } |
            ConvertTo-Json -Compress))
        $lockHandle.Write($record, 0, $record.Length)
        $lockHandle.Flush()
        return @{ Marker = $handle; Lock = $lockHandle }
    } catch {
        if ($lockHandle) { $lockHandle.Dispose() }
        if ($handle) { $handle.Dispose() }
        throw
    }
}

function Assert-Drained {
    param([string[]]$Roots, [Diagnostics.Stopwatch]$QuiesceWatch)
    do {
        $busy = $false
        foreach ($root in $Roots) {
            # The daemon claims a descriptor by moving it from queued to running.
            foreach ($folder in @('jobs\queued', 'jobs\running')) {
                $path = Join-Path $root $folder
                Assert-NoReparsePath $path
                if ([IO.Directory]::Exists($path) -and
                    @(Get-ChildItem -LiteralPath $path -Filter '*.json' -Force).Count) {
                    $busy = $true
                }
            }
        }
        if (-not $busy) { return }
        if (-not $QuiesceWatch -or $QuiesceWatch.Elapsed.TotalSeconds -ge 15) { break }
        Start-Sleep -Milliseconds 200
    } while ($true)
    throw 'The bridge is busy. Wait for queued and running work to finish.'
}

function Stop-DeploymentTask {
    param([string[]]$Roots, [ref]$TaskChanged)
    Assert-Drained $Roots
    $task = Get-ScheduledTask @taskKey -ErrorAction SilentlyContinue
    if (-not $task) { return }
    $wasEnabled = $task.Settings.Enabled
    $wasActive = $task.State -in @('Running', 'Queued')
    if ($null -ne $TaskChanged) { $TaskChanged.Value = $true }
    try {
        Disable-ScheduledTask @taskKey | Out-Null
        $current = Get-ScheduledTask @taskKey
        Assert-Drained $Roots
    } catch {
        if ($wasEnabled) { Enable-ScheduledTask @taskKey | Out-Null }
        if ($null -ne $TaskChanged) { $TaskChanged.Value = $false }
        throw
    }
    if ($wasActive -or $current.State -in @('Running', 'Queued')) { Stop-ScheduledTask @taskKey }
    $watch = [Diagnostics.Stopwatch]::StartNew()
    do {
        $current = Get-ScheduledTask @taskKey
        if ($current.State -notin @('Running', 'Queued')) { return }
        Start-Sleep -Milliseconds 200
    } while ($watch.Elapsed.TotalSeconds -lt 15)
    throw 'The bridge task did not stop.'
}

function Get-RecoveryFile {
    param([string]$Path, [switch]$AclOnly, [byte[]]$PlannedBytes = $null)
    Assert-NoReparsePath $Path
    $hasPlanned = ($null -ne $PlannedBytes)
    $plannedB64 = if ($hasPlanned) { [Convert]::ToBase64String($PlannedBytes) } else { '' }
    $entry = @{
        Path         = $Path
        Exists       = [IO.File]::Exists($Path)
        AclOnly      = [bool]$AclOnly
        Bytes        = ''
        Sddl         = ''
        HasPlanned   = $hasPlanned
        PlannedBytes = $plannedB64
    }
    if ($entry.Exists) {
        $entry.Sddl = (Get-Acl -LiteralPath $Path).Sddl
        if (-not $AclOnly) {
            Assert-TrustedPath $Path
            $entry.Bytes = [Convert]::ToBase64String([BridgeFileBoundary]::Read($Path, 2097152).Bytes)
        }
    }
    return $entry
}

function Assert-HostEntryMatchesPrevious {
    param($Entry)
    Assert-NoReparsePath $Entry.Path
    $curExists = [IO.File]::Exists($Entry.Path)
    if ($curExists -ne [bool]$Entry.Exists) {
        throw "A host deployment file changed after recovery capture: $($Entry.Path)"
    }
    if ($curExists -and -not $Entry.AclOnly) {
        Assert-TrustedPath $Entry.Path
        $curB64 = [Convert]::ToBase64String([BridgeFileBoundary]::Read($Entry.Path, 2097152).Bytes)
        if ($curB64 -cne [string]$Entry.Bytes) {
            throw "A host deployment file changed after recovery capture: $($Entry.Path)"
        }
    }
}

function Save-Recovery {
    param($Snapshot)
    $data = ConvertTo-Json -InputObject $Snapshot -Depth 32 -Compress
    $bytes = $utf8NoBom.GetBytes($data)
    if ($bytes.Length -gt 33554432) { throw 'Recovery snapshot exceeds the 32 MiB byte limit.' }
    Write-AtomicBytes -Path $recoveryPath -Bytes $bytes -Locked
}

function Restore-Recovery {
    param($Snapshot)
    Stop-DeploymentTask -Roots @($Snapshot.OldRoot, $Snapshot.NewRoot)
    if ($Snapshot.GuestDirty) {
        $guest = $Snapshot.Guest
        $guestUser = "$($guest.Config.guest_computer_name)\$($guest.Config.guest_username)"
        $binding = @{
            VmId = $guest.VmId; GuestUser = $guestUser
            BlobPath = Join-Path $lockedDir 'recovery.dpapi'
            SaltPath = Join-Path $lockedDir 'recovery.salt'
        }
        $credential = Read-MachineCredential @binding
        $session = Open-DirectSession -VmId $guest.VmId -Credential $credential
        try {
            $plannedGuest = if ($guest -is [System.Collections.IDictionary]) {
                $guest['Planned']
            } elseif ($guest -and $guest.PSObject.Properties['Planned']) {
                $guest.Planned
            } else { $null }
            Invoke-GuestDeployment -Session $session -Mode Restore -GuestConfig $guest.Config -Installation $guest.Installation -LegacyRoot $guest.LegacyRoot -Previous $guest.Files -Planned $plannedGuest | Out-Null
        } finally { Close-DirectSession $session }
    }
    foreach ($entry in $Snapshot.Files) {
        Assert-NoReparsePath $entry.Path
        if ($entry.AclOnly) {
            if ($entry.Exists -and [IO.File]::Exists($entry.Path)) {
                $acl = Get-Acl -LiteralPath $entry.Path
                $acl.SetSecurityDescriptorSddlForm($entry.Sddl, [Security.AccessControl.AccessControlSections]::Access)
                Set-Acl -LiteralPath $entry.Path -AclObject $acl
            }
            continue
        }
        $hasPlannedValue = if ($entry -is [System.Collections.IDictionary]) {
            ($entry.Contains('HasPlanned') -and [bool]$entry['HasPlanned']) -or
            ($entry.Contains('PlannedBytes') -and -not [string]::IsNullOrEmpty([string]$entry['PlannedBytes']))
        } else {
            ($null -ne $entry.PSObject.Properties['HasPlanned'] -and [bool]$entry.HasPlanned) -or
            ($null -ne $entry.PSObject.Properties['PlannedBytes'] -and -not [string]::IsNullOrEmpty([string]$entry.PlannedBytes))
        }
        if (-not $hasPlannedValue) {
            continue
        }
        $curExists = [IO.File]::Exists($entry.Path)
        $curB64 = ''
        if ($curExists) {
            try { $curB64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($entry.Path)) } catch {}
        }
        if ($curExists -eq [bool]$entry.Exists -and $curB64 -ceq [string]$entry.Bytes) {
            continue
        }
        if (-not $curExists -or $curB64 -cne [string]$entry.PlannedBytes) {
            Write-Warning "Preserving externally modified host file during rollback: $($entry.Path)"
            continue
        }
        if ($entry.Exists) {
            Write-AtomicBytes -Path $entry.Path -Bytes ([Convert]::FromBase64String($entry.Bytes)) -Locked
            $acl = Get-Acl -LiteralPath $entry.Path
            $acl.SetSecurityDescriptorSddlForm($entry.Sddl, [Security.AccessControl.AccessControlSections]::Access)
            Set-Acl -LiteralPath $entry.Path -AclObject $acl
        } else {
            if ([IO.File]::Exists($entry.Path)) { [IO.File]::Delete($entry.Path) }
        }
    }
    if ($Snapshot.Task.Xml) {
        Register-ScheduledTask @taskKey -Xml $Snapshot.Task.Xml -Force | Out-Null
        Disable-ScheduledTask @taskKey | Out-Null
        if ($Snapshot.Task.Enabled) {
            try {
                $old = Read-ConfigObject $deployedConfig
                foreach ($path in @($deployedConfig, $daemonScript, (Join-Path $lockedBin 'gate.py'),
                        (Join-Path $lockedBin 'config_loader.py'))) { Assert-TrustedPath $path }
                Assert-PythonRuntime $old.host.python_exe $lockedDir
                $actions = @((Get-ScheduledTask @taskKey).Actions)
                if ($actions.Count -ne 1 -or $actions[0].Execute -ine $powerShell -or
                    $actions[0].WorkingDirectory -ine $lockedBin -or
                    $actions[0].Arguments -notin @($actionArgs, $legacyActionArgs)) { throw 'The restored task action is not trusted.' }
                Enable-ScheduledTask @taskKey | Out-Null
                if ($Snapshot.Task.Running) { Start-ScheduledTask @taskKey }
            } catch {
                Disable-ScheduledTask @taskKey -ErrorAction SilentlyContinue | Out-Null
                Write-Warning "The restored task remains disabled. Verify its runtime and action before enabling it. $($_.Exception.Message)"
            }
        }
    } elseif (Get-ScheduledTask @taskKey -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask @taskKey -Confirm:$false
    }
    if ([IO.File]::Exists($recoveryPath)) { [IO.File]::Delete($recoveryPath) }
    foreach ($name in @('recovery.dpapi', 'recovery.salt')) {
        $path = Join-Path $lockedDir $name
        if ([IO.File]::Exists($path)) { [IO.File]::Delete($path) }
    }
}

function Read-ConfigObject {
    param([string]$Path)
    Assert-NoReparsePath $Path
    $data = [BridgeFileBoundary]::Read($Path, 4194304).Bytes
    $value = $utf8NoBom.GetString($data).TrimStart([char]0xfeff) | ConvertFrom-Json
    if ($value -isnot [pscustomobject]) { throw 'Expected a JSON configuration object.' }
    return $value
}

function Read-RecoveryObject {
    param([string]$Path)
    Assert-NoReparsePath $Path
    $data = [BridgeFileBoundary]::Read($Path, 33554432).Bytes
    $value = $utf8NoBom.GetString($data).TrimStart([char]0xfeff) | ConvertFrom-Json
    if ($value -isnot [pscustomobject]) { throw 'Expected a JSON recovery snapshot object.' }
    return $value
}

function Wait-DaemonHeartbeat {
    param([DateTimeOffset]$Since, [int]$TimeoutSec, [string]$RequestStamp, [switch]$AllowDeferred)
    $watch = [Diagnostics.Stopwatch]::StartNew()
    do {
        $status = $null
        try { $status = Read-ConfigObject $layout.Status } catch {}
        $updated = [DateTimeOffset]::MinValue
        if ($status.daemon -eq 'running' -and
            [DateTimeOffset]::TryParse([string]$status.updated_at, [ref]$updated) -and $updated -ge $Since) {
            if (-not $RequestStamp -or ($status.quota_refresh_ack.requested_at -ceq $RequestStamp -and
                ($status.quota_refresh_ack.state -eq 'sampled' -or
                 ($AllowDeferred -and $status.quota_refresh_ack.state -eq 'deferred')))) {
                return $status
            }
        }
        Start-Sleep -Milliseconds 250
    } while ($watch.Elapsed.TotalSeconds -lt $TimeoutSec)
    throw 'The daemon did not publish the expected fresh heartbeat and refresh acknowledgement.'
}

function Find-Python {
    param([string]$Path)
    Assert-LocalPath $Path
    $candidate = Get-CanonicalLocalPath $Path
    Assert-PythonRuntime $candidate $lockedDir
    return $candidate
}

if ($RuntimeHelpersOnly) { return }

$rootOverride = if (-not $ConfigPath) { $env:CLAUDE_VM_BRIDGE_ROOT } else { "" }
$configOverride = if ($ConfigPath) { $ConfigPath } else { $env:CLAUDE_VM_BRIDGE_CONFIG }
Set-BridgeProcessEnvironment
Assert-TrustedPath $PSCommandPath
Initialize-FileBoundary
$sourceRoot = Get-CanonicalLocalPath (Split-Path -Parent $PSScriptRoot)
$configName = 'bridge.config.local.json'
$configPath = if ($configOverride) {
    if ($configOverride -match '^[A-Za-z]:[^\\/]') { throw 'Drive-relative configuration paths are forbidden.' }
    $resolvedConfig = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($configOverride)
    Get-CanonicalLocalPath $resolvedConfig
} else { Join-Path $sourceRoot $configName }
if ([IO.Path]::GetExtension($configPath) -ine '.json' -or
    [IO.Path]::GetFileName($configPath) -in @('bridge.config.example.json', 'config.example.json', 'config.local.json') -or
    [IO.Path]::GetFileName([IO.Path]::GetDirectoryName($configPath)) -ieq 'bin') {
    throw 'Select a user-mode Bridge configuration JSON file.'
}
$configBase = [IO.Path]::GetDirectoryName($configPath)
$examplePath = Join-Path $sourceRoot 'bridge.config.example.json'
Assert-TrustedPath $examplePath
$config = Read-ConfigObject $examplePath
$overrides = Read-ConfigObject $configPath
foreach ($override in $overrides.PSObject.Properties) {
    $section = $config.PSObject.Properties[$override.Name]
    if ($null -eq $section -or $override.Value -isnot [pscustomobject]) { throw 'Invalid Bridge configuration section.' }
    foreach ($setting in $override.Value.PSObject.Properties) {
        $section.Value | Add-Member -NotePropertyName $setting.Name -NotePropertyValue $setting.Value -Force
    }
}

$rootSetting = if ($rootOverride) { $rootOverride } else { $config.host.bridge_root }
if ($rootSetting -isnot [string] -or $config.host.locked_dir -isnot [string] -or
    $config.host.credential_xml -isnot [string] -or $config.host.python_exe -isnot [string] -or
    $config.host.daemon_task_name -isnot [string]) { throw 'Invalid host configuration fields.' }
if ($rootSetting -match '^[A-Za-z]:[^\\/]' -or $config.host.credential_xml -match '^[A-Za-z]:[^\\/]') {
    throw 'Drive-relative deployment paths are forbidden.'
}
$requestedRoot = (Get-CanonicalLocalPath ([IO.Path]::Combine($configBase, $rootSetting))).TrimEnd('\')
$lockedDir = (Get-CanonicalLocalPath $config.host.locked_dir).TrimEnd('\')
Assert-BridgeLayout $lockedDir $sourceRoot $requestedRoot
if ($configPath -ieq $lockedDir -or (Test-Descendant $configPath $lockedDir)) {
    throw 'The operator configuration must be outside the protected daemon directory.'
}
Assert-TrustedPath ([IO.Path]::GetDirectoryName($lockedDir)) -AncestorOnly
if (-not [IO.Directory]::Exists($lockedDir)) {
    $null = [IO.Directory]::CreateDirectory($lockedDir)
    Assert-TrustedPath $lockedDir -AncestorOnly
    Set-BridgeLockedAcl $lockedDir -Directory
}
Assert-TrustedPath $lockedDir
$lockedBin = Join-Path $lockedDir 'bin'
if (-not [IO.Directory]::Exists($lockedBin)) { $null = [IO.Directory]::CreateDirectory($lockedBin) }
Assert-TrustedPath $lockedBin
$dpapiPath = Join-Path $lockedDir 'vm-cred.dpapi'
$entropyPath = Join-Path $lockedDir 'entropy.bin'
$recoveryPath = Join-Path $lockedDir 'install-recovery.json'
$credentialXml = Get-CanonicalLocalPath ([IO.Path]::Combine($configBase, $config.host.credential_xml))
if ([IO.Path]::GetExtension($credentialXml) -ine '.xml' -or
    [IO.Path]::GetFileName($credentialXml) -in @('vm-cred.dpapi', 'entropy.bin', 'install-recovery.json', 'recovery.dpapi', 'recovery.salt')) {
    throw 'host.credential_xml must name a guest credential XML export.'
}
$studioSid = [Security.Principal.WindowsIdentity]::GetCurrent().User
if ($StudioUserAccount) {
    $account = [Security.Principal.NTAccount]::new($StudioUserAccount)
    $studioSid = $account.Translate([Security.Principal.SecurityIdentifier])
}
if ([IO.File]::Exists($credentialXml)) {
    Assert-TrustedPath $credentialXml -AncestorOnly
    $null = [BridgeFileBoundary]::Read($credentialXml, 1048576)
}
$taskKey = Split-ExactTask $config.host.daemon_task_name
$powerShell = Join-Path $psHomeSystem 'powershell.exe'
$daemonScript = Join-Path $lockedBin 'Host-VMBusDaemon.ps1'
$deployedConfig = Join-Path $lockedBin $configName
$actionArgs = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}"' -f $daemonScript
$legacyActionArgs = $actionArgs + (' -ConfigPath "{0}"' -f $deployedConfig)
$installLockPath = Join-Path $lockedDir 'install.lock'
Assert-NoReparsePath $installLockPath
if ([IO.File]::Exists($installLockPath)) { Assert-TrustedPath $installLockPath }
try {
    $installGuard = [IO.File]::Open($installLockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
} catch [IO.IOException] {
    throw 'Could not acquire the protected installation lock. Check whether an installation is in progress.'
}
try {
    $pauses = @()
    $candidate = $null
    $guestSession = $null
    $rollback = $null
    $rollbackNeeded = $false
    try {
        if ([IO.File]::Exists($recoveryPath)) {
            Assert-TrustedPath $recoveryPath
            $interrupted = Read-RecoveryObject $recoveryPath
            $taskKey = Split-ExactTask $interrupted.Task.Name
            $roots = @($interrupted.OldRoot, $interrupted.NewRoot) | Select-Object -Unique
            $quiesceWatch = [Diagnostics.Stopwatch]::StartNew()
            foreach ($root in $roots) {
                $pause = Enter-InstallPause $root $quiesceWatch
                if ($pause) { $pauses += $pause }
            }
            Assert-Drained $roots $quiesceWatch
            Restore-Recovery $interrupted
            foreach ($pause in $pauses) { $pause.Lock.Dispose(); $pause.Marker.Dispose() }
            $pauses = @()
            $taskKey = Split-ExactTask $config.host.daemon_task_name
        }

        $oldRoot = $requestedRoot
        $installed = $null
        if ([IO.File]::Exists($deployedConfig)) {
            Assert-TrustedPath $deployedConfig
            $installed = Read-ConfigObject $deployedConfig
            if ((Split-ExactTask $installed.host.daemon_task_name).TaskName -ine $taskKey.TaskName -or
                (Split-ExactTask $installed.host.daemon_task_name).TaskPath -ine $taskKey.TaskPath) {
                throw 'The locked directory belongs to another scheduled task.'
            }
            if ($installed.host.operator_config_path -and $installed.host.operator_config_path -ine $configPath) {
                throw 'The locked directory belongs to another operator configuration.'
            }
            $oldRoot = (Get-CanonicalLocalPath $installed.host.bridge_root).TrimEnd('\')
            Assert-BridgeLayout $lockedDir $sourceRoot $oldRoot
        } elseif ([IO.File]::Exists($daemonScript)) {
            $existingTask = Get-ScheduledTask @taskKey -ErrorAction SilentlyContinue
            $existingActions = if ($existingTask) { @($existingTask.Actions) } else { @() }
            if ($existingActions.Count -eq 1 -and $existingActions[0].Execute -ieq $powerShell -and
                $existingActions[0].WorkingDirectory -ieq $lockedBin) {
                $v1Root = Get-LegacyV1TaskBridgeRoot $existingActions[0].Arguments $actionArgs
                if ($v1Root) {
                    $oldRoot = $v1Root
                    Assert-BridgeLayout $lockedDir $sourceRoot $oldRoot
                }
            }
        }
        if ($McpServerName) { $config.host.mcp_server_name = $McpServerName }
        elseif ($installed.host.mcp_server_name -and -not $overrides.host.mcp_server_name) {
            $config.host.mcp_server_name = $installed.host.mcp_server_name
        }
        if ($config.host.mcp_server_name -isnot [string] -or $config.host.mcp_server_name -cnotmatch '\A[A-Za-z0-9_-]{1,64}\z') {
            throw 'Invalid MCP server name.'
        }
        foreach ($field in @('status_file', 'paused_file')) {
            $value = $config.gateway.$field
            if ($value -isnot [string] -or $value -match '^[A-Za-z]:[^\\/]') { throw 'Invalid gateway path.' }
            if ($value) { $config.gateway.$field = Get-CanonicalLocalPath ([IO.Path]::Combine($configBase, $value)) }
        }
        if (-not $overrides.vm -or -not $overrides.vm.PSObject.Properties['guest_profile_dir']) {
            $config.vm.guest_profile_dir = [IO.Path]::Combine('C:\Users', $config.vm.guest_username)
        }
        $legacyRoot = ''
        if ($installed -and -not $installed.guest_installation.runner_script) {
            $legacyRoot = if ($installed.vm.guest_work_root) { $installed.vm.guest_work_root } else { $installed.vm.guest_control_root }
        } elseif (-not $installed -and $config.vm.guest_work_root) { $legacyRoot = $config.vm.guest_work_root }
        if ($legacyRoot -and -not $config.vm.guest_work_root) {
            $config.vm | Add-Member -NotePropertyName guest_work_root -NotePropertyValue $legacyRoot
        }
        foreach ($entry in $config.guest_installation.PSObject.Properties) {
            if ($entry.Name -notin @('runner_script', 'statusline_script', 'stream_cache', 'statusline_cache', 'cache_mutex') -or
                $entry.Value -isnot [string] -or
                ($entry.Value -and $entry.Value -cne $installed.guest_installation.($entry.Name))) {
                throw 'Guest enrollment is generated by the installer and stored in its protected config.'
            }
        }
        if ($installed.guest_installation.runner_script) { $config.guest_installation = $installed.guest_installation }
        elseif (-not $SkipGuestSetup) { $config.guest_installation = New-GuestEnrollment }
        $bridgeRoot = $requestedRoot
        Assert-InstanceAvailable $bridgeRoot $config.host.mcp_server_name
        $layout = Get-DataLayout $bridgeRoot
        $roots = @($oldRoot, $requestedRoot) | Select-Object -Unique
        $quiesceWatch = [Diagnostics.Stopwatch]::StartNew()
        foreach ($root in $roots) {
            $pause = Enter-InstallPause $root $quiesceWatch
            if ($pause) { $pauses += $pause }
        }
        Assert-Drained $roots $quiesceWatch
        foreach ($root in $roots) {
            $rootLayout = Get-DataLayout $root
            foreach ($name in @('State','Jobs','Logs','Temp')) { Assert-PlainTree $rootLayout[$name] }
        }
        if ([IO.Directory]::Exists($bridgeRoot)) {
            try { Assert-DaemonOwnership $layout }
            catch {
                # A checkout can retain its old queue while a dedicated data root takes over.
                $bridgeRoot = if ($oldRoot -ieq "$lockedDir-data") { $oldRoot } else { "$lockedDir-data" }
                $layout = Get-DataLayout $bridgeRoot
            }
        }
        Assert-BridgeLayout $lockedDir $sourceRoot $bridgeRoot
        if ($bridgeRoot -ine $requestedRoot) { Assert-InstanceAvailable $bridgeRoot $config.host.mcp_server_name }
        if ($bridgeRoot -notin $roots) {
            $pause = Enter-InstallPause $bridgeRoot $quiesceWatch
            if ($pause) { $pauses += $pause }
            $roots = @($roots) + $bridgeRoot
            Assert-Drained $roots $quiesceWatch
        }
        $config.host.bridge_root = $bridgeRoot
        $config.host.locked_dir = $lockedDir
        $config.host.operator_config_path = $configPath
        $config.host.credential_xml = $credentialXml
        if ([string]::IsNullOrWhiteSpace($config.host.python_exe)) {
            try {
                if (-not $installed.host.python_exe) { throw 'No installed runtime.' }
                Assert-PythonRuntime $installed.host.python_exe $lockedDir
                $config.host.python_exe = $installed.host.python_exe
            } catch {
                throw 'host.python_exe must point to a machine-wide python.exe or an administrator-staged python.exe under locked_dir.'
            }
        }
        $config.host.python_exe = $python = Find-Python $config.host.python_exe
        $candidate = Join-Path $lockedDir ('candidate-' + [guid]::NewGuid().ToString('N'))
        $null = [IO.Directory]::CreateDirectory($candidate)
        Assert-TrustedPath $candidate

        $files = [ordered]@{}
        foreach ($name in @('config_loader.py', 'gate.py', 'bridge.config.example.json')) {
            $path = Join-Path $sourceRoot $name
            Assert-TrustedPath $path
            $files[$name] = [BridgeFileBoundary]::Read($path, 1048576).Bytes
        }
        foreach ($name in @('Install-Bridge.ps1', 'Host-VMBusDaemon.ps1', 'Guest-RunClaude.ps1', 'Guest-StatusLine.ps1')) {
            $path = Join-Path $PSScriptRoot $name
            Assert-TrustedPath $path
            $syntaxTokens = $null
            $syntaxErrors = $null
            $null = [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$syntaxTokens, [ref]$syntaxErrors)
            if ($syntaxErrors) { throw "Invalid PowerShell deployment script: $name" }
            $files[$name] = [BridgeFileBoundary]::Read($path, 1048576).Bytes
        }

        $files[$configName] = $utf8NoBom.GetBytes((ConvertTo-Json -InputObject $config -Depth 32))
        foreach ($name in $files.Keys) {
            Write-AtomicBytes -Path (Join-Path $candidate $name) -Bytes $files[$name] -Locked
        }
        $probe = 'import ntpath,sys; root=ntpath.normcase(ntpath.dirname(sys.executable)); sys.exit(sys.version_info < (3,12) or not sys.flags.isolated or not sys.flags.no_site or any(not p or ntpath.commonpath((root,ntpath.normcase(p))) != root for p in sys.path))'
        $null = Invoke-TrustedPython $python $candidate @('-c', $probe)
        $validated = Invoke-TrustedPython $python $candidate @((Join-Path $candidate 'config_loader.py'), (Join-Path $candidate $configName))
        $config = $validated | ConvertFrom-Json
        $files['BridgeFileBoundary.dll'] = Build-BridgeFileBoundary $candidate
        $files['GuestJobHelper.dll'] = Build-GuestJobHelper $candidate $files['Guest-RunClaude.ps1']

        Import-SystemHyperVModule
        $vm = Resolve-BridgeVM $config.vm.id $config.vm.name
        $config.vm.id = $vm.Id.ToString()
        $files[$configName] = $utf8NoBom.GetBytes((ConvertTo-Json -InputObject $config -Depth 32))
        Write-AtomicBytes -Path (Join-Path $candidate $configName) -Bytes $files[$configName] -Locked
        $null = Invoke-TrustedPython $python $candidate @((Join-Path $candidate 'config_loader.py'), (Join-Path $candidate $configName))

        Assert-Drained $roots
        $guestUser = "$($config.vm.guest_computer_name)\$($config.vm.guest_username)"
        $credential = $null
        try { $credential = Get-InstalledCredential $vm.Id $guestUser } catch {}
        $reenroll = -not $credential
        $xmlVerified = $false
        $acceptedUsers = @($config.vm.guest_username, ".\$($config.vm.guest_username)", $guestUser)
        if (-not $credential -and [IO.File]::Exists($credentialXml)) {
            try { $export = Import-Clixml -LiteralPath $credentialXml } catch { $export = $null }
            if ($export) {
                if ($export -isnot [pscredential] -or $export.UserName -notin $acceptedUsers) {
                    throw 'The exported guest credential principal differs from the configured principal.'
                }
                $credential = $export
                $xmlVerified = $true
            }
        }
        if (-not $credential) {
            $credential = Get-Credential -UserName $guestUser -Message 'Enter the guest credential for this bridge.'
        }
        if ($credential -isnot [pscredential] -or $credential.UserName -notin $acceptedUsers) {
            throw 'The guest credential principal differs from the configured principal.'
        }
        $credential = [pscredential]::new($guestUser, $credential.Password)

        $sealedHostCred = New-SealedMachineCredential -VmId $vm.Id -GuestUser $guestUser -Credential $credential
        try {
            $previous = Get-ScheduledTask @taskKey -ErrorAction SilentlyContinue
            $rollback = @{
                OldRoot = $oldRoot; NewRoot = $bridgeRoot
                Task = @{
                    Name = $taskKey.TaskPath + $taskKey.TaskName
                    Xml = if ($previous) { Export-ScheduledTask @taskKey } else { '' }
                    Enabled = [bool]($previous -and $previous.Settings.Enabled)
                    Running = [bool]($previous -and $previous.State -in @('Running', 'Queued'))
                }
                Files = @(foreach ($name in $files.Keys) { Get-RecoveryFile (Join-Path $lockedBin $name) -PlannedBytes $files[$name] })
                Guest = $null
                GuestDirty = $false
                GuestPowerDirty = $false
            }
            $rollback.Files += @(
                (Get-RecoveryFile $dpapiPath -PlannedBytes $sealedHostCred.Protected),
                (Get-RecoveryFile $entropyPath -PlannedBytes $sealedHostCred.Salt)
            )
            if ([IO.File]::Exists($credentialXml) -and ((Test-Descendant $credentialXml $lockedDir) -or $xmlVerified)) {
                $rollback.Files += Get-RecoveryFile $credentialXml -AclOnly
            }
            Save-Recovery $rollback
            Stop-DeploymentTask -Roots $roots -TaskChanged ([ref]$rollbackNeeded)
            Assert-Drained $roots
            $rollbackNeeded = $true
            $dataExisted = [IO.Directory]::Exists($bridgeRoot)
            Initialize-DataLayout $layout $studioSid
            if (-not $dataExisted) { $pauses += Enter-InstallPause $bridgeRoot }

            if (-not $SkipGuestSetup -or $reenroll) {
                $rollback.Guest = @{ VmId = $vm.Id.ToString(); Config = $config.vm; Installation = $config.guest_installation; LegacyRoot = $legacyRoot; Files = @(); Planned = @(); PriorPower = [string]$vm.State }
                if (-not $SkipGuestSetup -and $vm.State -in @('Off', 'Saved', 'Paused')) {
                    $rollback.GuestPowerDirty = $true
                    Save-Recovery $rollback
                }
                $guestSession = Start-DeploymentSession -VM $vm -Credential $credential -CanStart:(-not $SkipGuestSetup)
            }
            if (-not $SkipGuestSetup) {
                $captured = Invoke-GuestDeployment -Session $guestSession -Mode Capture -GuestConfig $config.vm -Installation $config.guest_installation -LegacyRoot $legacyRoot -Adopt ([bool]$AdoptStatusLine)
                $rollback.Guest.Files = $captured | ConvertFrom-Json
                $rollback.Guest.Planned = Get-PlannedGuestEntries -GuestConfig $config.vm -Installation $config.guest_installation -Previous $rollback.Guest.Files -Adopt ([bool]$AdoptStatusLine) -LegacyRoot $legacyRoot
                $recoveryBinding = @{
                    VmId = $vm.Id; GuestUser = $guestUser; Credential = $credential
                    BlobPath = Join-Path $lockedDir 'recovery.dpapi'
                    SaltPath = Join-Path $lockedDir 'recovery.salt'
                }
                Save-MachineCredential @recoveryBinding
                $rollback.GuestDirty = $true
                Save-Recovery $rollback
                try {
                    $appliedPlanned = Invoke-GuestDeployment -Session $guestSession -Mode Apply -GuestConfig $config.vm -Installation $config.guest_installation -LegacyRoot $legacyRoot -Previous $rollback.Guest.Files -Adopt ([bool]$AdoptStatusLine)
                    if ($appliedPlanned) {
                        try {
                            $parsedApplied = ConvertFrom-Json -InputObject ([string]$appliedPlanned)
                            $rollback.Guest.Planned = if ($parsedApplied -is [array]) { $parsedApplied } else { @($parsedApplied) }
                            Save-Recovery $rollback
                        } catch {}
                    }
                } catch {
                    if ($_.Exception.Message -match '(?:^|\s)PREWRITE_CONFLICT:') {
                        $rollback.GuestDirty = $false
                        Save-Recovery $rollback
                    }
                    throw
                }
            }
            if ($guestSession) { Close-DirectSession $guestSession; $guestSession = $null }
            foreach ($recEntry in $rollback.Files) {
                if ($recEntry.Path -ieq $entropyPath) { Assert-HostEntryMatchesPrevious $recEntry }
                elseif ($recEntry.Path -ieq $dpapiPath) { Assert-HostEntryMatchesPrevious $recEntry }
            }
            Write-AtomicBytes -Path $entropyPath -Bytes $sealedHostCred.Salt -Locked
            Write-AtomicBytes -Path $dpapiPath -Bytes $sealedHostCred.Protected -Locked
        } finally {
            if ($sealedHostCred.Salt) { [Array]::Clear($sealedHostCred.Salt, 0, $sealedHostCred.Salt.Length) }
            if ($sealedHostCred.Protected) { [Array]::Clear($sealedHostCred.Protected, 0, $sealedHostCred.Protected.Length) }
        }
        if ([IO.File]::Exists($credentialXml) -and ((Test-Descendant $credentialXml $lockedDir) -or $xmlVerified)) {
            Set-BridgeLockedAcl $credentialXml -ReadAccount $studioSid
        }

        foreach ($name in $files.Keys) {
            $destPath = Join-Path $lockedBin $name
            foreach ($recEntry in $rollback.Files) {
                if ($recEntry.Path -ieq $destPath) {
                    Assert-HostEntryMatchesPrevious $recEntry
                }
            }
            Write-AtomicBytes -Path $destPath -Bytes $files[$name] -Locked
        }
        Set-BridgeLockedAcl $lockedDir -Directory -ReadAccount $studioSid -Layout Traverse
        Set-BridgeLockedAcl $lockedBin -Directory -ReadAccount $studioSid -Layout Traverse
        foreach ($name in @($configName, 'bridge.config.example.json')) {
            Set-BridgeLockedAcl (Join-Path $lockedBin $name) -ReadAccount $studioSid
        }
        $action = New-ScheduledTaskAction -Execute $powerShell -Argument $actionArgs -WorkingDirectory $lockedBin
        $startup = New-ScheduledTaskTrigger -AtStartup
        $keepalive = New-ScheduledTaskTrigger -Once -At ([DateTime]::UtcNow.Date) -RepetitionInterval (New-TimeSpan -Minutes 5)
        $keepalive.Repetition.StopAtDurationEnd = $false
        $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
        $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
        $null = Register-ScheduledTask @taskKey -Action $action -Trigger @($startup, $keepalive) -Principal $principal -Settings $settings -Force
        $launchTime = [DateTimeOffset]::UtcNow
        Start-ScheduledTask @taskKey
        $null = Wait-DaemonHeartbeat -Since $launchTime -TimeoutSec 60
        $requestTime = [DateTimeOffset]::UtcNow
        $requestStamp = $requestTime.ToString('o')
        $request = @{ requested_at = $requestStamp } | ConvertTo-Json -Compress
        Write-AtomicBytes -Path (Join-Path $layout.State 'quota_refresh_request.json') -Bytes ($utf8NoBom.GetBytes($request)) -TempDirectory $layout.Temp
        $null = Wait-DaemonHeartbeat -Since $requestTime -TimeoutSec 35 -RequestStamp $requestStamp -AllowDeferred:$SkipGuestSetup
        [IO.File]::Delete($recoveryPath)
        $rollback = $null
        foreach ($name in @('recovery.dpapi', 'recovery.salt')) { [IO.File]::Delete((Join-Path $lockedDir $name)) }
    } catch {
        if ($guestSession) { Close-DirectSession $guestSession }
        if ($rollback -and [IO.File]::Exists($recoveryPath)) {
            if ($rollbackNeeded) {
                try { Restore-Recovery $rollback }
                catch { throw "Installation recovery is pending in the locked directory. $($_.Exception.Message)" }
            } else {
                [IO.File]::Delete($recoveryPath)
            }
        }
        throw
    } finally {
        foreach ($pause in $pauses) { $pause.Lock.Dispose(); $pause.Marker.Dispose() }
        if ($candidate -and [IO.Directory]::Exists($candidate)) {
            Assert-ProtectedTree $candidate
            foreach ($item in Get-ChildItem -LiteralPath $candidate -File -Force) { [IO.File]::Delete($item.FullName) }
            [IO.Directory]::Delete($candidate)
        }
    }
} finally {
    $installGuard.Dispose()
}

Write-Host 'Bridge is running and acknowledged the quota refresh request.'
Write-Host 'Configure Studio bridge.root_dir and the MCP client for the installed data root:'
$snippet = [ordered]@{
    bridge = @{ root_dir = $bridgeRoot; config_path = $configPath; daemon_task_name = $config.host.daemon_task_name }
    mcpServers = [ordered]@{
        ($config.host.mcp_server_name) = [ordered]@{
            command = $python
            args = @('-B', (Join-Path $sourceRoot 'mcp_server.py'))
            env = [ordered]@{
                CLAUDE_VM_BRIDGE_CONFIG = $configPath
                CLAUDE_VM_BRIDGE_ROOT = $bridgeRoot
            }
        }
    }
}
Write-Host (ConvertTo-Json -InputObject $snippet -Depth 6)
