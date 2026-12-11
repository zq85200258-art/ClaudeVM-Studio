"""PR-1 boundary checks using isolated fixtures with no live task or guest."""

import json
import os
import re
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


BRIDGE = Path(__file__).resolve().parent
ADMIN = BRIDGE / "admin"
INSTALLER = "Install-Bridge.ps1"
DAEMON = "Host-VMBusDaemon.ps1"
GUEST = "Guest-RunClaude.ps1"


def source(name):
    return (ADMIN / name).read_text(encoding="utf-8-sig")


def function(name, definition):
    match = re.search(rf"^function {re.escape(name)} \{{\n.*?^\}}", definition, re.MULTILINE | re.DOTALL)
    if match is None:
        raise AssertionError(f"Missing PowerShell function {name}")
    return match[0]


class PrivilegedBridgeContractTests(unittest.TestCase):
    def assert_order(self, script, *steps):
        offset = 0
        for step in steps:
            position = script.find(step, offset)
            self.assertGreaterEqual(position, offset, f"Missing or out-of-order PowerShell step: {step}")
            offset = position + len(step)

    def test_drain_and_snapshot_precede_mutation_and_recovery_is_guarded(self):
        installer = source(INSTALLER)
        deployment = installer.split("if ($RuntimeHelpersOnly) { return }", 1)[1]
        self.assert_order(
            deployment, "$oldRoot = $requestedRoot", "Enter-InstallPause $root $quiesceWatch",
            "Assert-Drained $roots $quiesceWatch", "Assert-PlainTree $rootLayout[$name]",
            "Save-Recovery $rollback", "Stop-DeploymentTask -Roots $roots",
            "Initialize-DataLayout $layout", "-Mode Apply", "Register-ScheduledTask",
            "Start-ScheduledTask @taskKey", "Wait-DaemonHeartbeat -Since $launchTime",
            "Wait-DaemonHeartbeat -Since $requestTime", "[IO.File]::Delete($recoveryPath)",
        )
        self.assert_order(deployment, "} catch {", "if ($rollbackNeeded)", "Restore-Recovery $rollback")
        stop = function("Stop-DeploymentTask", installer)
        self.assert_order(stop, "Assert-Drained", "Disable-ScheduledTask", "Assert-Drained",
                          "Enable-ScheduledTask", "Stop-ScheduledTask")
        recover = function("Restore-Recovery", installer)
        self.assert_order(recover, "Stop-DeploymentTask -Roots", "if ($Snapshot.GuestDirty)",
                          "Assert-PythonRuntime", "Enable-ScheduledTask", "Start-ScheduledTask")

    def test_trust_checks_precede_acl_and_python_changes(self):
        installer = source(INSTALLER)
        deployment = installer.split("if ($RuntimeHelpersOnly) { return }", 1)[1]
        self.assert_order(deployment, "Assert-BridgeLayout $lockedDir $sourceRoot $requestedRoot",
                          "Set-BridgeLockedAcl $lockedDir", "Find-Python", "Invoke-TrustedPython")
        self.assert_order(function("Assert-PythonRuntime", installer), "Assert-LocalPath",
                          "Get-CanonicalLocalPath", "pyvenv.cfg", "Assert-TrustedPath",
                          "Assert-ProtectedTree", "Assert-NoReparsePath")
        self.assert_order(function("Assert-TrustedPath", installer), "Assert-NoReparsePath",
                          "GetOwner", "GetAccessRules", "Untrusted path write or replacement rights")

    def test_output_and_credentials_check_boundaries_before_copy_or_decrypt(self):
        installer = source(INSTALLER)
        self.assert_order(function("Publish-GuestTransfer", source(DAEMON)), "Resolve-TransferPath",
                          "Duplicate or conflicting", "Guest output case alias", "Guest result was missing",
                          "Assert-NoReparsePath", "[IO.Directory]::CreateDirectory", "'CreateNew'")
        self.assert_order(function("Resolve-GuestOutputPath", source(GUEST)), "Unsafe guest output",
                          "GetFullPath", "StartsWith", "Assert-GuestPath")
        self.assert_order(function("Get-CredentialEntropy", installer), "Bridge.Credential.v1",
                          "$VmId.ToByteArray()", "$GuestUser.ToUpperInvariant()", "$writer.Write($Salt)")
        self.assert_order(function("Read-MachineCredential", installer), "Assert-TrustedPath",
                          "Get-CredentialEntropy", "ProtectedData]::Unprotect", "'LocalMachine'")
        self.assert_order(function("Get-VMBusCredential", source(DAEMON)), "Read-MachineCredential",
                          "-VmId", "-GuestUser", "-BlobPath", "-SaltPath")

    def test_sampling_requires_running_vm_and_bounds_work_and_request_lifetime(self):
        daemon = source(DAEMON)
        self.assert_order(function("Probe-GuestHealth", daemon), "Get-BridgeVM", "-ne 'Running'",
                          "Open-DirectSession", "-TimeoutMs 5000", "Invoke-DirectCommand", "-TimeoutMs 8000")
        self.assert_order(function("Invoke-RequestedUsageProbe", daemon), "AddSeconds(-30)",
                          "-ne 'Running'", "TotalSeconds -lt 5", "Update-Heartbeat", "Remove-QuotaRefreshRequest")
        self.assert_order(function("Remove-QuotaRefreshRequest", daemon), "Get-QuotaRefreshRequest",
                          "$current.Stamp", "$current.Sample.Ticks", "RemoveMatching")
        self.assert_order(function("Invoke-BoundedPowerShell", source(INSTALLER)), "[powershell]::Create()",
                          "BeginInvoke()", "WaitOne($TimeoutMs)", "BeginStop", "WaitOne(2000)")
        self.assert_order(function("Invoke-QueuedJob", daemon), "$script:PostJobUsageProbed = $true",
                          "-ExistingSession $session -SkipExitIpProbe -PostJob",
                          "$result.state -eq 'auth_required'", "[IO.File]::Delete($runningPath)")
        config = json.loads((BRIDGE / "bridge.config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(config["guest_sampling"], {"usage_interval_sec": 300, "health_interval_sec": 1200})


PS_FIXTURE = r"""
$ErrorActionPreference = 'Stop'
$root = $env:PR1_FIXTURE
$admin = $env:PR1_ADMIN_SOURCE
$systemRoot = [IO.Path]::GetDirectoryName([Environment]::SystemDirectory)
$env:PSModulePath = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\Modules'
$utf8NoBom = [Text.UTF8Encoding]::new($false)
$adminSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$systemSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$servicingSid = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
$devicePattern = '^(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|(?:COM|LPT)[0-9\u00b9\u00b2\u00b3])$'

function Read-ScriptAst {
    param([string]$Name)
    $parseTokens = $null
    $parseErrors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile(
        (Join-Path $admin $Name), [ref]$parseTokens, [ref]$parseErrors)
    if ($parseErrors) { throw ($parseErrors | Out-String) }
    return $ast
}

function Import-FixtureFunctions {
    param([string]$Name, [string[]]$Functions)
    $ast = Read-ScriptAst $Name
    $definitions = foreach ($function in $Functions) {
        $node = $ast.Find({
            param($candidate)
            $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $candidate.Name -eq $function
        }, $false)
        if (-not $node) { throw "Missing function $function in $Name" }
        $node.Extent.Text
    }
    return [scriptblock]::Create($definitions -join [Environment]::NewLine)
}

function Assert-Fixture {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) { throw $Message }
}

function Assert-Throws {
    param([scriptblock]$Operation, [string]$Message)
    try { & $Operation | Out-Null }
    catch {
        if ($_.Exception.Message -like $Message) { return }
        throw
    }
    throw "Expected refusal matching $Message"
}
"""

QUEUE_FIXTURE = r"""
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Assert-LocalPath','Assert-NoReparsePath',
    'Enter-InstallPause','Assert-Drained','Stop-DeploymentTask','Restore-Recovery'))
$dataRoot = Join-Path $root 'data'
$null = [IO.Directory]::CreateDirectory((Join-Path $dataRoot 'state'))
$null = [IO.Directory]::CreateDirectory((Join-Path $dataRoot 'jobs\queued'))
$null = [IO.Directory]::CreateDirectory((Join-Path $dataRoot 'jobs\running'))
$null = [IO.Directory]::CreateDirectory((Join-Path $dataRoot 'jobs\staged'))
$working = Join-Path $dataRoot 'jobs\running\fixture.json'
$staging = Join-Path $dataRoot 'jobs\staged\fixture.txt'
[IO.File]::WriteAllText($staging, 'fixture')
$taskKey = @{ TaskPath = '\'; TaskName = 'Fixture' }
$script:taskEnabled = $true
$script:taskState = 'Running'
$script:injectBusy = $false
$calls = [Collections.Generic.List[string]]::new()
function Get-ScheduledTask {
    [CmdletBinding()]
    param($TaskPath, $TaskName)
    [pscustomobject]@{ State = $script:taskState; Settings = @{ Enabled = $script:taskEnabled }; Actions = @($taskAction) }
}
function Disable-ScheduledTask {
    param($TaskPath, $TaskName)
    $calls.Add('disable')
    $script:taskEnabled = $false
    if ($script:injectBusy) { [IO.File]::WriteAllText($working, '{}') }
}
function Enable-ScheduledTask {
    param($TaskPath, $TaskName)
    $calls.Add('enable')
    $script:taskEnabled = $true
}
function Stop-ScheduledTask {
    param($TaskPath, $TaskName)
    $calls.Add('stop')
    $script:taskState = 'Ready'
}
"""

PATH_FIXTURE = r"""
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Assert-LocalPath','Assert-NoReparsePath',
    'Assert-TrustedPath','Assert-PythonRuntime','Assert-BridgeLayout','Test-Descendant','Resolve-TransferPath'))
function Get-CanonicalLocalPath {
    param($Path)
    [IO.Path]::GetFullPath($Path)
}
"""


@unittest.skipUnless(os.name == "nt", "Windows PowerShell 5.1 is required")
class PrivilegedBridgePowerShellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        cls.flags = [str(cls.shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
        probe = subprocess.run(
            [*cls.flags, "-Command", "$PSVersionTable.PSVersion.ToString()"],
            capture_output=True, text=True, timeout=10,
        )
        if (probe.returncode & 0xFFFFFFFF) == 0xC0000142:
            raise unittest.SkipTest("The Windows sandbox prevents PowerShell initialization (0xC0000142)")
        if probe.returncode or not probe.stdout.strip().startswith("5.1."):
            raise AssertionError(f"Expected Windows PowerShell 5.1, exit {probe.returncode}")

    def setUp(self):
        self.fixture = Path(self.enterContext(TemporaryDirectory(dir=BRIDGE)))

    def run_ps(self, body):
        script = self.fixture / "fixture.ps1"
        script.write_text(PS_FIXTURE + body, encoding="utf-8-sig")
        completed = subprocess.run(
            [*self.flags, "-File", str(script)], capture_output=True, text=True, errors="replace",
            env={**os.environ, "PR1_FIXTURE": str(self.fixture), "PR1_ADMIN_SOURCE": str(ADMIN)}, timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def test_scripts_parse_with_windows_powershell_51(self):
        self.run_ps(r"""
foreach ($script in @('Install-Bridge.ps1','Host-VMBusDaemon.ps1','Guest-RunClaude.ps1')) {
    $ast = Read-ScriptAst $script
    $reserved = $ast.FindAll({
        param($node)
        $node -is [System.Management.Automation.Language.ParameterAst] -and $node.Name.VariablePath.UserPath -eq 'args'
    }, $true)
    Assert-Fixture ($reserved.Count -eq 0) 'Reserved automatic variable used as a parameter'
}
""")

    def test_busy_job_refuses_stop_and_recovery_without_changing_staging(self):
        self.run_ps(QUEUE_FIXTURE + r"""
$lock = Join-Path $dataRoot 'state\client.lock'
[IO.File]::WriteAllText($lock, 'active client')
Assert-Throws { Enter-InstallPause $dataRoot } '*submissions are active*'
Assert-Fixture (([IO.File]::ReadAllText($lock)) -ceq 'active client') 'Existing client lock was erased'
Assert-Fixture (-not [IO.File]::Exists((Join-Path $dataRoot '.bridge-installing'))) 'Refused pause leaked'
[IO.File]::Delete($lock)
$pause = Enter-InstallPause $dataRoot
$changed = $false
try {
    [IO.File]::WriteAllText($working, '{}')
    Assert-Throws { Stop-DeploymentTask -Roots $dataRoot -TaskChanged ([ref]$changed) } '*bridge is busy*'
    Assert-Throws { Restore-Recovery @{ OldRoot = $dataRoot; NewRoot = $dataRoot } } '*bridge is busy*'
    Assert-Fixture ($calls.Count -eq 0 -and $script:taskEnabled -and $script:taskState -eq 'Running') 'Busy task was mutated'
    [IO.File]::Delete($working)
    $script:injectBusy = $true
    Assert-Throws { Stop-DeploymentTask -Roots $dataRoot -TaskChanged ([ref]$changed) } '*bridge is busy*'
    Assert-Fixture (($calls -join ',') -eq 'disable,enable') 'A late job was stopped or its task stayed disabled'
    Assert-Fixture ($script:taskEnabled -and $script:taskState -eq 'Running') 'Running task was not preserved'
    Assert-Fixture ([IO.File]::Exists($working)) 'Active descriptor was changed'
    Assert-Fixture (([IO.File]::ReadAllText($staging)) -ceq 'fixture') 'Staging was changed'
} finally {
    $pause.Lock.Dispose()
    $pause.Marker.Dispose()
}
Assert-Fixture (-not [IO.File]::Exists((Join-Path $dataRoot '.bridge-installing'))) 'Installation pause leaked'
""")

    def test_rollback_restores_previous_bytes_acl_and_running_registration(self):
        self.run_ps(QUEUE_FIXTURE + r"""
$lockedBin = Join-Path $root 'bin'
$null = [IO.Directory]::CreateDirectory($lockedBin)
$lockedDir = $root
$deployedConfig = Join-Path $lockedBin 'config.json'
$daemonScript = Join-Path $lockedBin 'daemon.ps1'
$powerShell = Join-Path $root 'powershell.exe'
$actionArgs = '-File fixture.ps1'
$taskAction = @{ Execute = $powerShell; WorkingDirectory = $lockedBin; Arguments = $actionArgs }
$recoveryPath = Join-Path $root 'install-recovery.json'
[IO.File]::WriteAllText($recoveryPath, '{}')
[IO.File]::WriteAllText($daemonScript, 'new')
$py = Join-Path $lockedBin 'python.exe'
function Read-ConfigObject { @{ host = @{ python_exe = $py } } }
function Assert-TrustedPath { param($Path) }
function Assert-PythonRuntime { param($Path, $Locked) $calls.Add('validate-runtime') }
function Write-AtomicBytes { param($Path, $Bytes, [switch]$Locked) [IO.File]::WriteAllBytes($Path, $Bytes) }
function Get-Acl {
    param($LiteralPath)
    $acl = [pscustomobject]@{}
    $acl | Add-Member ScriptMethod SetSecurityDescriptorSddlForm { param($Sddl) $script:restoredSddl = $Sddl }
    $acl
}
function Set-Acl { param($LiteralPath, $AclObject) $calls.Add('restore-acl') }
function Register-ScheduledTask { param($TaskPath, $TaskName, $Xml, [switch]$Force) $calls.Add("register-$Xml") }
function Start-ScheduledTask { param($TaskPath, $TaskName) $calls.Add('start'); $script:taskState = 'Running' }
$files = @(@{ Path = $daemonScript; Exists = $true; AclOnly = $false; Sddl = 'fixture-acl'; Bytes = 'b2xk' })
Restore-Recovery @{ OldRoot = $dataRoot; NewRoot = $dataRoot; GuestDirty = $false; Files = $files
    Task = @{ Xml = 'fixture-xml'; Enabled = $true; Running = $true } }
Assert-Fixture (($calls -join ',') -eq 'disable,stop,restore-acl,register-fixture-xml,disable,validate-runtime,enable,start') 'Rollback order changed'
Assert-Fixture (([IO.File]::ReadAllText($daemonScript)) -ceq 'old' -and $script:restoredSddl -ceq 'fixture-acl') 'Original file was not restored'
Assert-Fixture ($script:taskEnabled -and $script:taskState -eq 'Running') 'Prior task was not resumed'
Assert-Fixture (-not [IO.File]::Exists($recoveryPath)) 'Successful recovery left its snapshot'
""")

    def test_layout_and_python_refuse_system_roots_overlap_and_untrusted_runtimes(self):
        self.run_ps(PATH_FIXTURE + r"""
$source = Join-Path $root 'source'
$data = Join-Path $root 'data'
$locked = Join-Path $root 'locked'
foreach ($bad in @([IO.Path]::GetPathRoot($root), $systemRoot, $env:ProgramData,
    $env:ProgramFiles, $env:USERPROFILE)) {
    if ($bad) { Assert-Throws { Assert-BridgeLayout $bad $source $data } '*dedicated locked directory*' }
}
foreach ($bad in @($root, $source.ToUpperInvariant(), (Join-Path $data 'bin'))) {
    Assert-Throws { Assert-BridgeLayout $bad $source $data } '*overlaps*'
}
Assert-BridgeLayout (Join-Path $env:ProgramData 'PR1Fixture') $source $data
Assert-Throws { Assert-PythonRuntime 'python.exe' $locked } '*absolute local path*'
Assert-Throws { Assert-PythonRuntime (Join-Path $locked '.venv\Scripts\python.exe') $locked } '*protected machine Python*'
Assert-Throws { Assert-PythonRuntime (Join-Path $root 'user\python.exe') $locked } '*protected machine Python*'
function Get-Acl {
    param($LiteralPath)
    $acl = [pscustomobject]@{}
    $acl | Add-Member ScriptMethod GetOwner { $adminSid }
    $acl | Add-Member ScriptMethod GetAccessRules {
        [pscustomobject]@{
            IdentityReference = @{ Value = 'S-1-5-32-545' }
            AccessControlType = 'Allow'
            PropagationFlags = 0
            FileSystemRights = [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles
        }
    }
    $acl
}
Assert-Throws { Assert-TrustedPath $root } '*Untrusted path write or replacement rights*'
""")

    def test_host_and_guest_reject_unsafe_outputs_and_real_junctions(self):
        target = self.fixture / "target"
        target.mkdir()
        junction = self.fixture / "junction"
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target)],
                                capture_output=True, text=True, errors="replace", timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(junction.is_junction())
        self.addCleanup(junction.rmdir)
        self.run_ps(PATH_FIXTURE + r"""
. (Import-FixtureFunctions 'Guest-RunClaude.ps1' @('Assert-GuestPath','Resolve-GuestOutputPath'))
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Publish-GuestTransfer'))
foreach ($relative in @('', '../escape.txt', './report.txt', 'empty//report.txt', '\rooted',
    'C:relative', '\\fixture\share', 'C:\absolute', 'COM0.txt', 'LPT0 .txt', 'CONIN$', 'CONOUT$',
    'report.txt:stream', 'space ', 'dot.', 'x|y', ([string][char]0xe9), ('x' + [char]9))) {
    Assert-Throws { Resolve-TransferPath $root $relative } '*Unsafe transfer*'
    Assert-Throws { Resolve-GuestOutputPath $root $relative } '*Unsafe guest output*'
}
Assert-Throws { Resolve-TransferPath $root 'junction\report.txt' } '*Reparse point rejected*'
Assert-Throws { Resolve-GuestOutputPath $root 'junction\report.txt' } '*reparse point*'
Assert-Fixture ((Resolve-TransferPath $root 'nested/report.txt') -ceq (Join-Path $root 'nested\report.txt')) 'Valid output was rejected'
$CompletedDir = Join-Path $root 'completed'
$MaxOutputBytes = 1024
foreach ($pair in @(@('A.txt','a.txt'),@('Folder/a.txt','folder/b.txt'),@('file','file/sub.txt'))) {
    $frames = @($pair | ForEach-Object { @{ Kind = 'file'; Relative = $_; Content = 'eA==' } })
    Assert-Throws { Publish-GuestTransfer -Frames $frames -JobId 'fixture' } '*guest output*'
}
Assert-Fixture (-not [IO.Directory]::Exists($CompletedDir)) 'Rejected output created files or directories'
""")
        self.assertEqual(list(target.iterdir()), [])

    def test_dpapi_entropy_binds_vm_principal_and_installation_salt(self):
        self.run_ps(r"""
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Get-CredentialEntropy'))
Add-Type -AssemblyName System.Security
$id = [guid]'00000000-0000-4000-8000-000000000001'
$otherId = [guid]'00000000-0000-4000-8000-000000000002'
$salt = [byte[]](0..31)
$otherSalt = [byte[]](1..32)
$plain = [byte[]](1..8)
$entropy = Get-CredentialEntropy $id 'FIXTURE\Operator' $salt
$sealed = [Security.Cryptography.ProtectedData]::Protect($plain, $entropy, 'LocalMachine')
$matching = Get-CredentialEntropy $id 'fixture\operator' $salt
$decoded = [Security.Cryptography.ProtectedData]::Unprotect($sealed, $matching, 'LocalMachine')
Assert-Fixture (($decoded -join ',') -ceq ($plain -join ',')) 'Canonical principal binding changed'
foreach ($wrong in @(
    (Get-CredentialEntropy $otherId 'FIXTURE\Operator' $salt),
    (Get-CredentialEntropy $id 'FIXTURE\Other' $salt),
    (Get-CredentialEntropy $id 'FIXTURE\Operator' $otherSalt)
)) {
    $rejected = $false
    try { $null = [Security.Cryptography.ProtectedData]::Unprotect($sealed, $wrong, 'LocalMachine') }
    catch { $rejected = $true }
    Assert-Fixture $rejected 'DPAPI accepted a swapped binding'
}
""")

    def test_stopped_vm_debounces_requests_and_bounds_powershell_direct_work(self):
        self.run_ps(r"""
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Probe-GuestHealth','Invoke-RequestedUsageProbe'))
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Close-DirectRunspace','Invoke-BoundedPowerShell'))
$credentials = [pscredential]::new('FIXTURE\Operator', (ConvertTo-SecureString 'fixture' -AsPlainText -Force))
$script:vmState = 'Off'
$script:request = @{ Stamp = 'fixture'; Time = [DateTimeOffset]::UtcNow }
$script:LastManualUsageRefreshUtc = [DateTime]::MinValue
$script:CachedGuestInfo = @{}
$script:probes = 0
$script:removed = 0
function Get-BridgeVM { @{ State = $script:vmState } }
function Open-DirectSession { throw 'Sampling attempted a session despite the stopped VM' }
function Get-QuotaRefreshRequest { $script:request }
function Remove-QuotaRefreshRequest { param($Consumed) $script:removed++ }
function Update-Heartbeat {
    param($Credential, $LastError, $RefreshRequest)
    $script:probes++
    $script:LastManualUsageRefreshUtc = [DateTime]::UtcNow
    $script:QuotaRefreshAck = @{ requested_at = $RefreshRequest.Stamp; state = 'sampled' }
}
$info = Probe-GuestHealth -Credential $credentials
Assert-Fixture (-not $info.probe_error) 'Stopped guest entered the PS Direct path'
Assert-Fixture (-not (Invoke-RequestedUsageProbe $credentials)) 'Stopped VM was sampled'
Assert-Fixture ($script:QuotaRefreshAck.state -eq 'deferred' -and $script:probes -eq 0 -and $script:removed -eq 0) 'Stopped VM advanced the sampling schedule'
$script:vmState = 'Running'
Assert-Fixture (Invoke-RequestedUsageProbe $credentials) 'Running VM did not sample'
$script:request = @{ Stamp = 'new-request'; Time = [DateTimeOffset]::UtcNow }
Assert-Fixture (-not (Invoke-RequestedUsageProbe $credentials)) 'Debounce performed another probe'
Assert-Fixture ($script:probes -eq 1 -and $script:removed -eq 1) 'Debounce consumed the newer request'
$script:request.Time = [DateTimeOffset]::UtcNow.AddSeconds(-31)
Assert-Fixture (-not (Invoke-RequestedUsageProbe $credentials)) 'Expired request was sampled'
Assert-Fixture ($script:removed -eq 2) 'Expired request was not removed'
Assert-Throws { Invoke-BoundedPowerShell -TimeoutMs 50 -Script { Start-Sleep -Seconds 15 } } '*exceeded its deadline*'
$result = Invoke-BoundedPowerShell -TimeoutMs 2000 -Script { 'ready' }
Assert-Fixture ($result -eq 'ready') 'A subsequent bounded runspace could not run'
""")
