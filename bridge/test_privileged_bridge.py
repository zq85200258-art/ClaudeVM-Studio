"""Privileged bridge boundary checks using isolated fixtures with no live task or guest."""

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

    def test_guard_covers_daemon_claim_and_start_without_holding_transition_lock(self):
        daemon = source(DAEMON)
        scripts = [daemon]
        local = BRIDGE.parent / "local_bridge_admin" / DAEMON
        if local.is_file():
            scripts.append(local.read_text(encoding="utf-8-sig"))
        self.assertNotIn("ConPTY", daemon)
        for script in scripts:
            self.assert_order(script, "if (-not (Test-PowerGuardActive", "$queued = @(Get-ChildItem",
                              "if (Test-PowerGuardActive", "Invoke-QueuedJob -QueuedFile")
            self.assert_order(function("Invoke-QueuedJob", script), "Test-PowerGuardActive", "[IO.File]::Move",
                              "$blockedAtClaim = Test-PowerGuardActive", "Ensure-GatewayHealthy",
                              "Test-PowerGuardActive", "Ensure-VMRunningAndSession", "Test-PowerGuardActive",
                              "Start-DetachedGuestRunner")
            self.assertIn("-PowerGuardPath $PowerGuardPath", function("Ensure-VMRunningAndSession", script))
        self.assert_order(function("Start-DeploymentSession", source(INSTALLER)),
                          "$permit = [IO.File]::Open", "Test-PowerGuardActive", "Exists($CancelPath)",
                          "Invoke-BoundedPowerShell", "$permit.Dispose()", "Open-DirectSession")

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

    def test_retention_uses_protected_paths_and_powershell_51_publication(self):
        daemon = source(DAEMON)
        writer = function("Write-AtomicJson", daemon)
        self.assert_order(writer, "[IO.FileMode]::CreateNew", "[IO.FileAccess]::Write", "[IO.FileShare]::None",
                          "[IO.FileOptions]::None", "Flush($true)", "for ($attempt", "Assert-NoReparsePath $Path",
                          "Assert-NoReparsePath $tmp", "[IO.File]::Exists($Path)", "[NullString]::Value",
                          "[IO.File]::Move", "Start-Sleep")
        self.assert_order(function("Test-InactiveCompletedJob", daemon), "$QueuedDir", "$RunningDir",
                          "Get-ActiveClientLock")
        self.assert_order(function("Clear-CompletedJobs", daemon), "Get-ProtectedCompletedTree", "LastWriteTimeUtc",
                          "Sort-Object", "$age.TotalMinutes -lt 10", "Test-InactiveCompletedJob",
                          "Get-ProtectedCompletedTree", "Test-InactiveCompletedJob", "[IO.Directory]::Delete")
        guest_cleanup = function("Clear-GuestRun", daemon)
        self.assert_order(guest_cleanup, "$parts.Push", "$parts.Pop", "ReparsePoint", "Get-ChildItem",
                          "ReparsePoint", "$entries.Count - 1", "[IO.Directory]::Delete($item.FullName, $false)")
        self.assert_order(function("Invoke-QueuedJob", daemon), "finally {", "Clear-GuestRun",
                          "[IO.File]::Delete($runningPath)")

    def test_completion_publication_uses_protected_files_and_preserves_claim(self):
        daemon = source(DAEMON)
        installer = source(INSTALLER)
        self.assertIn("Assert-TrustedPath $Layout.Completion -IngressParent $Layout.State", installer)
        self.assertIn("Set-BridgeLockedAcl $tmp -ReadAccount $usersSid", function("Initialize-DataLayout", installer))
        self.assertIn("Assert-TrustedPath $Path -IngressParent $StateDir", function("Write-AtomicJson", daemon))
        self.assert_order(daemon, "$daemonGuard = ", "Initialize-CompletionState", "Recover-OrphanedRunningJobs")
        self.assert_order(function("Write-JobResult", daemon), "Reserve-CompletionSequence", "Write-AtomicJson -Path $resultPath",
                          "Commit-CompletionSequence", "Write-AtomicJson -Path $liveJobFile")
        self.assert_order(function("Invoke-QueuedJob", daemon), "$publishing = $true", "if ($publishing) { throw }",
                          "Write-JobResult @failed", "if ($published) { [IO.File]::Delete($runningPath)")
        self.assertNotIn("settled_jobs.json", daemon)

    def test_pr4_legacy_deployment_snapshots_only_the_touched_artifacts(self):
        installer = source(INSTALLER)
        deploy = function("Invoke-GuestDeployment", installer)
        self.assert_order(deploy, "'bin\\Guest-StatusLine.ps1'", "'state\\cli-rate-limits.json'",
                          "IgnoreRemoteKeyboardLayout", "$request.Previous", "Read-GuestEntry $_",
                          "$Mode -eq 'Capture'", "changed after recovery capture", "$request.Approved.Count",
                          "New-ItemProperty", "[IO.File]::Delete($request.Paths[$index])")
        self.assertIn("WindowsPowerShell\\v1.0\\powershell.exe", deploy)
        self.assertIn("New-GuestEnrollment", installer)
        self.assertIn("Build-GuestJobHelper $candidate", installer)
        self.assertIn("Assert-InstanceAvailable $bridgeRoot", installer)

    def test_pr4_uses_one_route_producer_and_no_guest_cli_overrides(self):
        daemon = source(DAEMON)
        guest = source(GUEST)
        for removed in ("cloudflare.com", "CLAUDE_VM_VERIFIED_EXIT_IP", "--strict-mcp-config",
                        "empty-mcp.json", "Test-AccountRestrictedText", "Test-PolicyBlockText"):
            self.assertNotIn(removed, guest)
        self.assertNotIn("Invoke-GuestRouteTrace", function("Probe-GuestHealth", daemon))
        self.assert_order(function("Get-VerifiedRoute", daemon), "$Observation.Fresh", "$script:RouteTraceAttempted",
                          "$script:RouteTraceAttempted = $true", "Invoke-GuestRouteTrace", "$script:RouteTraceProof")
        self.assert_order(function("Get-VerifiedJob", daemon), "PSObject.Properties['effort']", "$DefaultEffort",
                          "foreach ($relative", "--check-job")
        self.assertIn("'.mcp.json'", function("Resolve-TransferPath", source(INSTALLER)))
        self.assertIn("$argList.Add('--effort')", guest)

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
                          "$state -eq 'auth_required'", "[IO.File]::Delete($runningPath)")
        config = json.loads((BRIDGE / "bridge.config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(config["guest_sampling"], {"usage_interval_sec": 300, "health_interval_sec": 1200})

    def test_daemon_resilience_has_no_suicide_exit_and_registers_keepalive_trigger(self):
        installer = source(INSTALLER)
        daemon = source(DAEMON)
        for fn_name in ("Close-DirectRunspace", "Invoke-BoundedPowerShell", "Close-DirectSession"):
            fn_body = function(fn_name, installer)
            self.assertNotIn("Exit(", fn_body)
            self.assertNotIn("[Environment]::Exit", fn_body)
        self.assertNotIn("[Environment]::Exit", installer)
        self.assertNotIn("[Environment]::Exit", daemon)
        self.assert_order(
            function("Close-DirectSession", installer),
            "if ($null -eq $Session) { return }",
            "if ($Session.State -eq 'Opened')",
            "Remove-PSSession",
            "} catch {} finally {",
            "Close-DirectRunspace $owner",
        )
        deployment = installer.split("if ($RuntimeHelpersOnly) { return }", 1)[1]
        self.assert_order(
            deployment,
            "$startup = New-ScheduledTaskTrigger -AtStartup",
            "$keepalive = New-ScheduledTaskTrigger -Once -At ([DateTime]::UtcNow.Date) -RepetitionInterval (New-TimeSpan -Minutes 5)",
            "$keepalive.Repetition.StopAtDurationEnd = $false",
            "-Trigger @($startup, $keepalive)",
        )

    def test_v3_targeted_orphan_kill_active_stage_heartbeat_and_cold_start_contracts(self):
        installer = source(INSTALLER)
        daemon = source(DAEMON)
        guest = source(GUEST)

        # B01: Zero VM-wide claude.exe sweep; exact start_ticks + pinned Process handle kill
        self.assertNotIn("Name = 'claude.exe'", daemon)
        self.assert_order(
            guest,
            "$assigned = [ClaudeVMJobObject.NativeJob]::AssignProcess($hJob, $proc.Handle)",
            "if (-not $assigned -and -not $proc.HasExited)",
            "Failed to assign guest Claude process to Job Object.",
            "start_ticks",
            "claude-runner.pid.json",
        )
        self.assert_order(
            function("Stop-GuestClaudeOrphans", daemon),
            "[string]$GuestRunDir",
            "claude-runner.pid.json",
            "Get-Process -Id $targetPid",
            "$null = $p.Handle",
            "$p.ProcessName -ine 'claude'",
            "[long]$p.StartTime.ToUniversalTime().Ticks -ne $expectedTicks",
            "ParentProcessId = $targetPid",
            "$null = $cp.Handle",
            "ProcessId = $cPid",
            "$p.Kill()",
            "$p.Dispose()",
        )
        self.assertIn("Stop-GuestClaudeOrphans -Credential $Credential -GuestRunDir $guestRunDir", function("Invoke-QueuedJob", daemon))

        # B02 + B12: Stateless pre-persisted PlannedBytes preservation & 32 MiB Read-RecoveryObject
        self.assert_order(
            function("Read-RecoveryObject", installer),
            "[BridgeFileBoundary]::Read($Path, 33554432)",
            "ConvertFrom-Json",
        )
        self.assertIn("4194304", function("Read-ConfigObject", installer))
        self.assertIn("33554432", function("Save-Recovery", installer))
        self.assertIn("Read-RecoveryObject $recoveryPath", installer)
        self.assertIn("PREWRITE_CONFLICT:", function("Invoke-GuestDeployment", installer))
        self.assertIn("MIDWRITE_CONFLICT:", function("Invoke-GuestDeployment", installer))
        deployment = installer.split("if ($RuntimeHelpersOnly) { return }", 1)[1]
        self.assert_order(
            deployment,
            "$sealedHostCred = New-SealedMachineCredential",
            "(Get-RecoveryFile $dpapiPath -PlannedBytes $sealedHostCred.Protected)",
            "(Get-RecoveryFile $entropyPath -PlannedBytes $sealedHostCred.Salt)",
            "Save-Recovery $rollback",
            "Stop-DeploymentTask -Roots $roots",
            "if ($_.Exception.Message -match '(?:^|\\s)PREWRITE_CONFLICT:')",
            "$rollback.GuestDirty = $false",
            "Assert-HostEntryMatchesPrevious $recEntry",
            "Write-AtomicBytes -Path $entropyPath",
            "Write-AtomicBytes -Path $dpapiPath",
            "Assert-HostEntryMatchesPrevious $recEntry",
            "Write-AtomicBytes -Path $destPath",
        )

        # B04: Sliced wait ticks + active_job_id / active_job_stage across preparing/running/exporting
        self.assert_order(
            function("Invoke-BoundedPowerShell", installer),
            "[scriptblock]$OnWaitTick = $null",
            "[int]$WaitTickMs = 10000",
            "[Math]::Min($WaitTickMs, $remainingMs)",
            "& $OnWaitTick",
        )
        self.assert_order(
            function("Update-Heartbeat", daemon),
            "active_job_id          = Get-Variable -Scope Script -Name ActiveJobId",
            "active_job_stage       = Get-Variable -Scope Script -Name ActiveJobStage",
        )
        self.assert_order(
            function("Invoke-QueuedJob", daemon),
            "$script:ActiveJobId = $jobId",
            "$script:ActiveJobStage = 'preparing'",
            "Update-Heartbeat",
            "Ensure-GatewayHealthy -OnWaitTick { Update-Heartbeat }",
            "Ensure-VMRunningAndSession -Credential $Credential -OnWaitTick { Update-Heartbeat }",
            "$script:ActiveJobStage = 'running'",
            "Update-Heartbeat",
            "-OnWaitTick { Update-Heartbeat }",
            "$script:ActiveJobStage = 'exporting'",
            "Update-Heartbeat",
            "$transfer = @{ RunDir = $guestRunDir; OnWaitTick = { Update-Heartbeat } }",
            "Get-GuestTransfer -Session $session @transfer",
            "$script:ActiveJobId = $script:ActiveJobStage = $null",
        )

        # P03 + P04: Precompiled BridgeFileBoundary.dll, Ordinal VerifiedPaths cache, and deferred housekeeping
        self.assertIn("BridgeFileBoundary.dll", function("Initialize-FileBoundary", installer))
        self.assertIn("$files['BridgeFileBoundary.dll'] = Build-BridgeFileBoundary $candidate", installer)
        self.assertNotIn("OrdinalIgnoreCase", function("Assert-ProtectedTree", installer))
        self.assertIn("[StringComparer]::Ordinal", function("Assert-ProtectedTree", installer))
        self.assertIn("[StringComparer]::Ordinal", daemon)
        self.assertIn("$nextHousekeepingSec = 60.0", daemon)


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

    def test_power_guard_expiry_owner_identity_and_start_permit(self):
        self.run_ps(r"""
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Assert-LocalPath','Assert-NoReparsePath',
    'Initialize-FileBoundary','Initialize-PowerGuard','Test-PowerGuardActive','Start-DeploymentSession'))
$assignment = (Read-ScriptAst 'Install-Bridge.ps1').Find({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.Extent.Text -ceq '$fileBoundarySource'
}, $false)
. ([scriptblock]::Create($assignment.Extent.Text))
Initialize-FileBoundary
$path = Join-Path $env:PR1_FIXTURE 'power_guard.json'
Initialize-PowerGuard $path
Assert-Fixture (-not (Test-PowerGuardActive $path)) 'Initial lease should be idle'
$guard = @{schema_version=1;generation=1;active=$true;owner_token='fixture';owner_pid=$PID
    process_creation_time_100ns=(Get-Process -Id $PID).StartTime.ToFileTimeUtc()
    expires_at=[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()+60}
function Write-Lease { [IO.File]::WriteAllText($path, ($guard | ConvertTo-Json -Compress)) }
Write-Lease
Assert-Fixture (Test-PowerGuardActive $path) 'Live lease ignored'
function Invoke-BoundedPowerShell {
    $blocked = $false
    try { [IO.File]::Delete($path) } catch [IO.IOException] { $blocked = $true }
    Assert-Fixture $blocked 'Start command allowed concurrent replacement'
    $script:starts++
}
function Open-DirectSession { [IO.File]::Delete($path) }
$script:starts = 0
$options = @{VM=@{State='Paused';Id='fixture'};CanStart=$true;PowerGuardPath=$path}
try { Start-DeploymentSession @options } catch { if ($_ -notmatch 'maintenance') { throw } }
Assert-Fixture ($script:starts -eq 0) 'Guarded resume'
$guard.process_creation_time_100ns = 1
Write-Lease
Assert-Fixture (-not (Test-PowerGuardActive $path)) 'Reused PID'
$guard.process_creation_time_100ns = $null
$guard.owner_pid = 2147483647
Write-Lease
Assert-Fixture (-not (Test-PowerGuardActive $path)) 'Dead owner'
$guard.owner_pid = $PID
$guard.expires_at = 1
Write-Lease
Assert-Fixture (-not (Test-PowerGuardActive $path)) 'Expired guard'
Start-DeploymentSession @options
Assert-Fixture ($script:starts -eq 1 -and -not [IO.File]::Exists($path)) 'Start permit leaked'
[IO.File]::WriteAllText($path, '{')
Assert-Fixture (Test-PowerGuardActive $path) 'Malformed guard'
""")

    def test_scripts_parse_with_windows_powershell_51(self):
        self.run_ps(r"""
foreach ($script in @('Install-Bridge.ps1','Host-VMBusDaemon.ps1','Guest-RunClaude.ps1','Guest-StatusLine.ps1')) {
    $ast = Read-ScriptAst $script
    $reserved = $ast.FindAll({
        param($node)
        $node -is [System.Management.Automation.Language.ParameterAst] -and $node.Name.VariablePath.UserPath -eq 'args'
    }, $true)
    Assert-Fixture ($reserved.Count -eq 0) 'Reserved automatic variable used as a parameter'
}
""")

    def test_effort_argv_uses_two_fixed_arguments_and_omits_auto(self):
        self.run_ps(r"""
. (Import-FixtureFunctions 'Guest-RunClaude.ps1' @('Quote-WinArg'))
$runner = [IO.File]::ReadAllText((Join-Path $admin 'Guest-RunClaude.ps1'))
$argvStart = $runner.IndexOf('$argList = New-Object')
$argvEnd = $runner.IndexOf('# 4. Run', $argvStart)
$build = [scriptblock]::Create($runner.Substring($argvStart, $argvEnd - $argvStart))
$Model = 'opus'
$MaxTurns = 10
$Mode = 'ask'
$ResumeSessionId = ''
$AllowBash = $false
foreach ($Effort in @('', 'auto', 'low', 'medium', 'high', 'xhigh', 'max')) {
    . $build
    $position = $argList.IndexOf('--effort')
    if ($Effort -and $Effort -ne 'auto') {
        Assert-Fixture ($position -ge 0 -and $argList[$position + 1] -ceq $Effort) 'Fixed effort argv was incorrect'
        Assert-Fixture (($argString -split ' ' | Where-Object { $_ -ceq '--effort' }).Count -eq 1) 'Effort flag was duplicated'
    } else {
        Assert-Fixture ($position -eq -1) 'Automatic effort passed a flag'
    }
}
""")

    def test_route_proof_is_reused_until_a_new_readiness_or_generation_event(self):
        self.run_ps(r"""
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Test-GatewayStatusFresh','Get-GatewayProbeKey',
    'Get-GatewayRouteStatus','New-VerifiedRoute','Read-RouteEvent','Get-VerifiedRoute'))
$GatewayEnabled = $true
$GatewayPaused = ''
$GatewayProbePorts = @(@{ host = '127.0.0.1'; port = 1080 })
$VmId = [guid]::NewGuid()
$ExpectedExitIP = '2001:db8::2'
$ExpectedCountry = 'GB'
$TraceUrl = 'https://trace.example.net/route'
$ports = @{ '127.0.0.1:1080' = $true }
$script:calls = 0
$script:answer = $null
$script:status = $null
function Get-GatewayStatusObject { $script:status }
function Invoke-GuestRouteTrace { param($Session) $script:calls++; $script:answer }
$observation = Read-RouteEvent $ports $true
Assert-Fixture (-not (Get-VerifiedRoute $observation $null 'session')) 'Failed trace supplied proof'
$null = Get-VerifiedRoute (Read-RouteEvent $ports $true) $null 'session'
Assert-Fixture ($script:calls -eq 1) 'Ready route retried a failed trace'
$expectedRoute = [pscustomobject]@{ VmId = ('{' + $VmId.ToString().ToUpperInvariant() + '}'); ProbePorts = $GatewayProbePorts }
$script:status = [pscustomobject]@{ Route = $expectedRoute; State = 'Online'; Generation = 'new';
    Time = [DateTimeOffset]::UtcNow.ToString('o'); ExitIP = '2001:0db8:0:0:0:0:0:2'; Country = 'gb' }
$verified = Get-VerifiedRoute (Read-RouteEvent $ports $true) $null 'session'
Assert-Fixture ($verified.ip -eq $ExpectedExitIP -and $verified.country -ceq 'GB') 'Canonical non-US proof failed'
Assert-Fixture ($script:calls -eq 1) 'Fresh bound telemetry triggered an external trace'
$script:status.Country = 'CA'
Assert-Fixture (-not (Get-VerifiedRoute (Read-RouteEvent $ports $true) $null 'session')) 'Wrong country supplied proof'
$ExpectedCountry = ''
Assert-Fixture ((Get-VerifiedRoute (Read-RouteEvent $ports $true) $null 'session').country -ceq 'CA') 'Any-country route was rejected'
$script:status.Time = [DateTimeOffset]::UtcNow.AddMinutes(-20).ToString('o')
Assert-Fixture (-not (Get-VerifiedRoute (Read-RouteEvent $ports $true) $null 'session')) 'Stale proof supplied verification'
Assert-Fixture ($script:calls -eq 1) 'Stale telemetry triggered a retry in the same generation'
$script:status.Generation = 'replacement'
$script:answer = @{ IP = $ExpectedExitIP; Country = 'CA' }
Assert-Fixture ((Get-VerifiedRoute (Read-RouteEvent $ports $true) $null 'session').ip -ceq $ExpectedExitIP) 'Replacement route did not trace'
Assert-Fixture ($script:calls -eq 2) 'Replacement route traced more than once'
""")

    def test_legacy_guest_upgrade_restores_settings_keyboard_and_files(self):
        self.run_ps(r"""
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('New-GuestEnrollment','Invoke-GuestDeployment'))
$env:USERPROFILE = Join-Path $root 'profile'
$legacy = Join-Path $root 'legacy'
$vm = @{ guest_work_root = $legacy; guest_control_root = $legacy; guest_workspace_root = (Join-Path $legacy 'workspace');
    guest_profile_dir = $env:USERPROFILE; guest_username = $env:USERNAME; guest_computer_name = $env:COMPUTERNAME }
foreach ($dir in @('bin','state','workspace')) { $null = [IO.Directory]::CreateDirectory((Join-Path $legacy $dir)) }
$null = [IO.Directory]::CreateDirectory((Join-Path $env:USERPROFILE '.claude'))
$legacyScript = Join-Path $legacy 'bin\Guest-StatusLine.ps1'
$legacyCache = Join-Path $legacy 'state\statusline-rate-limits.json'
$workspace = Join-Path $legacy 'workspace\project.txt'
$settings = Join-Path $env:USERPROFILE '.claude\settings.json'
$legacyCommand = 'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -StatePath "{1}"' -f
    $legacyScript.Replace('\', '/'), $legacyCache.Replace('\', '/')
$old = @{ statusLine = @{ type = 'command'; command = $legacyCommand }; unrelated = 'keep' } | ConvertTo-Json
[IO.File]::WriteAllText($settings, $old)
[IO.File]::WriteAllText($legacyScript, 'old script')
[IO.File]::WriteAllText($legacyCache, 'old cache')
[IO.File]::WriteAllText($workspace, 'keep workspace')
$files = @{
    'Guest-StatusLine.ps1' = $utf8NoBom.GetBytes('__BRIDGE_STATUS_CACHE__ __BRIDGE_CACHE_MUTEX__')
    'Guest-RunClaude.ps1' = $utf8NoBom.GetBytes('new runner')
}
$script:keyboard = 0
function Invoke-DirectCommand {
    param($Session, $TimeoutMs, $ArgumentList, $ScriptBlock)
    & $ScriptBlock @ArgumentList
}
function Get-Item {
    [CmdletBinding()]
    param([string]$LiteralPath, [switch]$Force)
    if ($LiteralPath -like 'HKLM:*') {
        $item = [pscustomobject]@{}
        $item | Add-Member ScriptMethod GetValue { $script:keyboard }
        $item | Add-Member ScriptMethod GetValueKind { 'DWord' }
        return $item
    }
    Microsoft.PowerShell.Management\Get-Item -LiteralPath $LiteralPath -Force:$Force -ErrorAction Stop
}
function New-ItemProperty { param($LiteralPath, $Name, $Value, $PropertyType, [switch]$Force); $script:keyboard = $Value }
function Get-Culture { [pscustomobject]@{ Name = 'en-US' } }
function Get-WinSystemLocale { [pscustomobject]@{ Name = 'en-US' } }
function Get-WinUILanguageOverride { 'en-US' }
function Set-WinUILanguageOverride { param($Language) }
$enrolled = New-GuestEnrollment
$names = @($enrolled.PSObject.Properties.Value)
Assert-Fixture ($names.Count -eq 5 -and @($names | Sort-Object -Unique).Count -eq 5) 'Enrollment names were not distinct'
$before = Invoke-GuestDeployment -Mode Capture -GuestConfig $vm -Installation $enrolled -LegacyRoot $legacy | ConvertFrom-Json
Invoke-GuestDeployment -Mode Apply -GuestConfig $vm -Installation $enrolled -LegacyRoot $legacy -Previous $before
$after = [IO.File]::ReadAllText($settings) | ConvertFrom-Json
Assert-Fixture ($after.unrelated -ceq 'keep' -and $after.statusLine.command.Contains($enrolled.statusline_script)) 'Settings adoption failed'
Assert-Fixture ($script:keyboard -eq 1 -and -not [IO.File]::Exists($legacyScript)) 'Legacy cleanup or keyboard setup failed'
Invoke-GuestDeployment -Mode Restore -GuestConfig $vm -Installation $enrolled -LegacyRoot $legacy -Previous $before
Assert-Fixture ([IO.File]::ReadAllText($settings) -ceq $old) 'Original settings were not restored byte-for-byte'
Assert-Fixture ([IO.File]::ReadAllText($legacyCache) -ceq 'old cache') 'Legacy cache was not restored'
Assert-Fixture ($script:keyboard -eq 0 -and [IO.File]::ReadAllText($workspace) -ceq 'keep workspace') 'Rollback changed keyboard or workspace'
""")

    def test_atomic_json_retries_real_sharing_and_rechecks_replace_or_move(self):
        self.run_ps(r"""
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Assert-LocalPath','Assert-NoReparsePath',
    'Write-AtomicJson','Clear-StaleAtomicTemps'))
function Assert-TrustedPath { param($Path) Assert-NoReparsePath $Path }
function Write-DaemonLog { param($Message, $Level) }
$StatusTempDir = Join-Path $root 'temps'
$null = [IO.Directory]::CreateDirectory($StatusTempDir)
$target = Join-Path $root 'fixture.json'
$script:retryCount = 0
$script:releaseReader = $false
function Start-Sleep {
    param([int]$Milliseconds)
    Assert-Fixture ($Milliseconds -ge 20 -and $Milliseconds -le 50) 'Retry delay was out of bounds'
    $script:retryCount++
    if ($script:releaseReader) {
        $reader.Dispose()
        [IO.File]::Delete($target)
    }
}
Write-AtomicJson $target @{ old = $true }
$reader = [IO.File]::Open($target, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
try {
    $failed = $false
    try { Write-AtomicJson $target @{ latest = 1 } } catch { $failed = $true }
    Assert-Fixture ($failed -and $script:retryCount -eq 4) 'Open reader did not exhaust the retry budget'
    Assert-Fixture ((Get-Content -Raw -LiteralPath $target | ConvertFrom-Json).old) 'Old result was lost'
    Assert-Fixture (@(Get-ChildItem -LiteralPath $StatusTempDir).Count -eq 0) 'Writer temp leaked after failure'

    $script:releaseReader = $true
    Write-AtomicJson $target @{ latest = 2 }
    Assert-Fixture ($script:retryCount -eq 5) 'Retry did not recover when the destination disappeared'
    Assert-Fixture ((Get-Content -Raw -LiteralPath $target | ConvertFrom-Json).latest -eq 2) 'New result was incomplete'
} finally { $reader.Dispose() }

$now = [DateTime]::UtcNow
$stale = Join-Path $StatusTempDir 'result.json.11111111111111111111111111111111.tmp'
$live = Join-Path $StatusTempDir 'job.json.22222222222222222222222222222222.tmp'
$nearMatch = Join-Path $StatusTempDir 'unknown.json.33333333333333333333333333333333.tmp'
foreach ($path in @($stale, $live, $nearMatch)) {
    [IO.File]::WriteAllText($path, '{}')
    [IO.File]::SetLastWriteTimeUtc($path, $now.AddHours(-2))
}
$recent = Join-Path $StatusTempDir 'status.json.44444444444444444444444444444444.tmp'
[IO.File]::WriteAllText($recent, '{}')
$writer = [IO.File]::Open($live, [IO.FileMode]::Open, [IO.FileAccess]::Write, [IO.FileShare]::None)
try { Clear-StaleAtomicTemps $now } finally { $writer.Dispose() }
Assert-Fixture (-not [IO.File]::Exists($stale)) 'A stale minted temp survived'
foreach ($path in @($live, $nearMatch, $recent)) {
    Assert-Fixture ([IO.File]::Exists($path)) 'A live temp or unrelated file was removed'
}
""")

    def test_completed_retention_checks_age_count_bytes_and_activity(self):
        self.run_ps(r"""
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Assert-LocalPath','Assert-NoReparsePath',
    'Get-ActiveClientLock','Test-InactiveCompletedJob','Get-ProtectedCompletedTree','Clear-CompletedJobs'))
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Initialize-FileBoundary'))
$assignment = (Read-ScriptAst 'Install-Bridge.ps1').Find({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.Extent.Text -ceq '$fileBoundarySource'
}, $false)
. ([scriptblock]::Create($assignment.Extent.Text))
Initialize-FileBoundary
function Assert-TrustedPath { param($Path, [switch]$AllowIngress) Assert-NoReparsePath $Path }
function Write-DaemonLog { param($Message, $Level) }
$ProducedJobIdPattern = '\Ajob-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}\z'
$StateDir = Join-Path $root 'state'
$CompletedDir = Join-Path $root 'completed'
$QueuedDir = Join-Path $root 'queued'
$RunningDir = Join-Path $root 'running'
foreach ($path in @($StateDir, $CompletedDir, $QueuedDir, $RunningDir)) { $null = [IO.Directory]::CreateDirectory($path) }
$now = [DateTime]::UtcNow
$script:CompletionState = @{ last_job_id = $null }
function New-CompletedFixture {
    param([string]$Id, [double]$AgeDays, [int]$Bytes = 0)
    $job = Join-Path $CompletedDir $Id
    $output = Join-Path $job 'outputs\nested'
    $null = [IO.Directory]::CreateDirectory($output)
    [IO.File]::WriteAllBytes((Join-Path $output 'test.txt'), [byte[]]::new($Bytes))
    $resultPath = Join-Path $job 'result.json'
    [IO.File]::WriteAllText($resultPath, (@{ job_id = $Id; state = 'completed' } | ConvertTo-Json), $utf8NoBom)
    [IO.File]::SetLastWriteTimeUtc($resultPath, $now.AddDays(-$AgeDays))
    return $job
}
$active = New-CompletedFixture 'job-20200101-000000-00000001' 21
$queued = New-CompletedFixture 'job-20200101-000000-00000002' 21
$running = New-CompletedFixture 'job-20200101-000000-00000003' 21
$grace = New-CompletedFixture 'job-20200101-000000-00000004' (9 / 1440.0)
$expired = New-CompletedFixture 'job-20200101-000000-00000005' 15
$legacy = New-CompletedFixture 'legacy-job' 30
$lockPath = Join-Path $StateDir 'client.lock'
$current = [Diagnostics.Process]::GetCurrentProcess()
try { $created = $current.StartTime.ToFileTimeUtc() } finally { $current.Dispose() }
$lock = @{ pid = $PID; process_creation_time_100ns = $created
           ownership_token = '11111111111111111111111111111111'; job_id = (Split-Path -Leaf $active) }
function Write-FixtureLock {
    [IO.File]::WriteAllText($lockPath, ($lock | ConvertTo-Json), $utf8NoBom)
}
$lock.process_creation_time_100ns = $created - 1
Write-FixtureLock
Assert-Fixture (Test-InactiveCompletedJob $lock.job_id) 'A reused PID was treated as the original owner'
$lock.process_creation_time_100ns = $created
Write-FixtureLock
[IO.File]::WriteAllText((Join-Path $QueuedDir ((Split-Path -Leaf $queued) + '.json')), '{}')
[IO.File]::WriteAllText((Join-Path $RunningDir ((Split-Path -Leaf $running) + '.json')), '{}')

$config = @{ retention = @{ max_completed_jobs = 100; max_completed_age_days = 14; max_completed_total_mb = 256 } }
Clear-CompletedJobs $now
Assert-Fixture (-not [IO.Directory]::Exists($expired)) 'Expired terminal publication survived'
foreach ($path in @($active, $queued, $running, $grace, $legacy)) {
    Assert-Fixture ([IO.Directory]::Exists($path)) 'A protected completed job was pruned'
}

$bytesOld = New-CompletedFixture 'job-20200101-000000-00000006' 2 800KB
$newer = New-CompletedFixture 'job-20200101-000000-00000007' 1 400KB
$config.retention.max_completed_total_mb = 1
Clear-CompletedJobs $now
Assert-Fixture (-not [IO.Directory]::Exists($bytesOld) -and [IO.Directory]::Exists($newer)) 'Byte limit pruned wrong jobs'

$countOld = New-CompletedFixture 'job-20200101-000000-00000008' 3
$config.retention.max_completed_jobs = 5
Clear-CompletedJobs $now
Assert-Fixture (-not [IO.Directory]::Exists($countOld) -and [IO.Directory]::Exists($newer)) 'Count limit pruned wrong jobs'

[IO.File]::WriteAllText($lockPath, '{')
$config.retention.max_completed_jobs = 0
Clear-CompletedJobs $now
Assert-Fixture ([IO.Directory]::Exists($newer)) 'Uncertain lock ownership allowed pruning'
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
$files = @(@{ Path = $daemonScript; Exists = $true; AclOnly = $false; Sddl = 'fixture-acl'; Bytes = 'b2xk'; HasPlanned = $true; PlannedBytes = 'bmV3' })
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
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Get-SafeField','Publish-GuestTransfer'))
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

    def test_guest_run_cleanup_leaves_junction_targets_and_workspaces(self):
        job = "job-20200101-000000-00000001"
        run = self.fixture / "runs" / job
        run.mkdir(parents=True)
        (run / "prompt.txt").write_text("fixture", encoding="ascii")
        nested = run / "nested"
        nested.mkdir()
        (nested / "result.json").write_text("{}", encoding="ascii")
        workspace = self.fixture / "workspace"
        workspace.mkdir()
        (workspace / "keep.txt").write_text("keep", encoding="ascii")
        junction = run / "link"
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(workspace)],
                                capture_output=True, text=True, errors="replace", timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.addCleanup(junction.rmdir)
        self.run_ps(r"""
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Assert-LocalPath','Clear-GuestRun'))
function Invoke-DirectCommand {
    param($Session, $ArgumentList, $ScriptBlock)
    & $ScriptBlock @ArgumentList
}
$ProducedJobIdPattern = '\Ajob-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}\z'
Clear-GuestRun $null 'job-20200101-000000-00000001' $root
""")
        self.assertEqual([path.name for path in run.iterdir()], ["link"])
        self.assertEqual((workspace / "keep.txt").read_text(encoding="ascii"), "keep")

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
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Get-SafeField','Probe-GuestHealth','Invoke-RequestedUsageProbe'))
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

    def test_assert_trusted_path_accepts_stock_programdata_and_rejects_generic_or_inherit_only_writes(self):
        self.run_ps(r"""
foreach ($scriptName in @('Install-Bridge.ps1', 'Host-VMBusDaemon.ps1')) {
    . (Import-FixtureFunctions $scriptName @('Assert-LocalPath', 'Assert-NoReparsePath', 'Assert-TrustedPath'))
    $commonData = [IO.Path]::GetFullPath([Environment]::GetFolderPath('CommonApplicationData')).TrimEnd('\')
    $driveRoot = [IO.Path]::GetPathRoot($commonData)
    $lockedChild = Join-Path $commonData 'FixtureBridge'
    $lockedLeaf = Join-Path $lockedChild 'bin\daemon.ps1'
    $otherAncestor = Join-Path $driveRoot 'CustomRoot'
    $otherLeaf = Join-Path $otherAncestor 'FixtureBridge\daemon.ps1'

    $sddlDrive = 'O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464G:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464D:PAI(A;;LC;;;AU)(A;OICIIO;SDGXGWGR;;;AU)(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)'
    $sddlStockProgramData = 'O:SYG:SYD:PAI(A;OICIIO;GA;;;CO)(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)(A;CI;DCLCRPCR;;;BU)'
    $sddlLocked = 'O:BAG:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'

    $script:aclMap = @{}
    function New-SddlAcl {
        param([string]$Sddl)
        $sec = [Security.AccessControl.DirectorySecurity]::new()
        $sec.SetSecurityDescriptorSddlForm($Sddl)
        return $sec
    }
    function Get-Item {
        [CmdletBinding()]
        param([string]$LiteralPath, [switch]$Force)
        [pscustomobject]@{ Attributes = [IO.FileAttributes]::Directory }
    }
    function Get-Acl {
        param([string]$LiteralPath)
        $norm = [IO.Path]::GetFullPath($LiteralPath).TrimEnd('\')
        if (-not $norm) { $norm = $driveRoot.TrimEnd('\') }
        if ($script:aclMap.ContainsKey($norm)) { return $script:aclMap[$norm] }
        return (New-SddlAcl $sddlLocked)
    }

    # 1. Stock Windows 11 C:\ (TrustedInstaller owner + AU:(AD) + AU:(OICIIO)(M)) + C:\ProgramData (D:PAI) passes
    $script:aclMap = @{
        ($driveRoot.TrimEnd('\')) = (New-SddlAcl $sddlDrive)
        $commonData               = (New-SddlAcl $sddlStockProgramData)
    }
    Assert-TrustedPath $lockedLeaf
    Assert-TrustedPath $commonData -AncestorOnly
    Assert-Throws { Assert-TrustedPath $driveRoot -AncestorOnly } '*Untrusted inheritable path write rights*'
    $unprotectedDir = Join-Path $driveRoot 'UnprotectedRoot'
    $script:aclMap[$unprotectedDir] = (New-SddlAcl 'O:BAG:BAD:AI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)')
    Assert-Throws { Assert-TrustedPath $unprotectedDir -AncestorOnly } '*Untrusted inheritable path write rights*'
    $script:aclMap[($driveRoot.TrimEnd('\'))] = (New-SddlAcl 'O:SYG:SYD:PAI(A;;0x1301bf;;;AU)(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)')
    Assert-Throws { Assert-TrustedPath $lockedLeaf } '*Untrusted path write or replacement rights*'
    $script:aclMap[($driveRoot.TrimEnd('\'))] = (New-SddlAcl $sddlDrive)

    # Same BUILTIN\Users:(CI)(WD,AD,WEA,WA) on a non-ProgramData ancestor or ProgramData checked as leaf is rejected
    $script:aclMap[$otherAncestor.TrimEnd('\')] = (New-SddlAcl $sddlStockProgramData)
    Assert-Throws { Assert-TrustedPath $otherLeaf } '*Untrusted path write or replacement rights*'
    Assert-Throws { Assert-TrustedPath $commonData } '*Untrusted inheritable path write rights*'
    $script:aclMap[$commonData] = (New-SddlAcl 'O:BAG:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)(A;CI;0x100116;;;BU)')
    Assert-Throws { Assert-TrustedPath $commonData } '*Untrusted path write or replacement rights*'
    $script:aclMap[$commonData] = (New-SddlAcl $sddlStockProgramData)

    # 2. Win32 generic rights (0x10000000 = GA, 0x40000000 = GW) are rejected (direct and InheritOnly)
    foreach ($genericMask in @('0x10000000', '0x40000000')) {
        $script:aclMap[$lockedChild] = (New-SddlAcl ("O:BAG:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;{0};;;BU)" -f $genericMask))
        Assert-Throws { Assert-TrustedPath $lockedLeaf } '*Untrusted path write or replacement rights*'
        $script:aclMap[$lockedChild] = (New-SddlAcl ("O:BAG:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICIIO;{0};;;BU)" -f $genericMask))
        Assert-Throws { Assert-TrustedPath $lockedLeaf } '*Untrusted inheritable path write rights*'
    }

    # 3. Untrusted InheritOnly write ACEs rejected while CREATOR OWNER (S-1-3-0) tolerated on ancestors only
    foreach ($inheritWrite in @('(A;OICIIO;WD;;;BU)', '(A;CIIO;SD;;;BU)', '(A;OICIIO;0x1301bf;;;BU)')) {
        $script:aclMap[$lockedChild] = (New-SddlAcl ('O:BAG:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)' + $inheritWrite))
        Assert-Throws { Assert-TrustedPath $lockedLeaf } '*Untrusted inheritable path write rights*'
    }
    $script:aclMap[$lockedChild] = (New-SddlAcl 'O:BAG:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICIIO;GA;;;CO)')
    Assert-TrustedPath $lockedLeaf
    Assert-Throws { Assert-TrustedPath $lockedChild } '*Untrusted inheritable path write rights*'
}
""")

    def test_guest_claude_mcp_discovery_strict_mode_managed_paths_and_rejected_keys(self):
        self.run_ps(r"""
Set-StrictMode -Version Latest
foreach ($scriptName in @('Install-Bridge.ps1', 'Host-VMBusDaemon.ps1', 'Guest-RunClaude.ps1', 'Guest-StatusLine.ps1')) {
    $ast = Read-ScriptAst $scriptName
    $badCalls = $ast.FindAll({
        param($node)
        $node -is [System.Management.Automation.Language.CommandAst] -and $node.GetCommandName() -ieq 'Invoke-NativeSafe'
    }, $true)
    Assert-Fixture ($badCalls.Count -eq 0) "Undefined Invoke-NativeSafe call found in $scriptName"
}
$runnerText = [IO.File]::ReadAllText((Join-Path $admin 'Guest-RunClaude.ps1'))
Assert-Fixture ($runnerText -notmatch 'Invoke-NativeSafe') 'Guest-RunClaude.ps1 still mentions Invoke-NativeSafe'

. (Import-FixtureFunctions 'Guest-RunClaude.ps1' @('Assert-GuestPath', 'Get-QuotaField', 'Assert-NoMcpRegistrations', 'Get-WorkspaceSnapshot'))
$checkStart = $runnerText.IndexOf('if ($env:CLAUDE_CONFIG_DIR)')
$checkEnd = $runnerText.IndexOf('} catch {', $checkStart)
Assert-Fixture ($checkStart -gt 0 -and $checkEnd -gt $checkStart) 'Could not locate MCP discovery block in Guest-RunClaude.ps1'
$discoveryCheck = [scriptblock]::Create($runnerText.Substring($checkStart, $checkEnd - $checkStart))

$GuestProfileDir = Join-Path $root 'guest-profile'
$workspaceDir = Join-Path $root 'guest-workspace\demo-app'
$env:ProgramFiles = Join-Path $root 'progfiles'
$env:ProgramData = Join-Path $root 'progdata'
Remove-Item Env:CLAUDE_CONFIG_DIR -ErrorAction SilentlyContinue
foreach ($dir in @($GuestProfileDir, (Join-Path $GuestProfileDir '.claude'), $workspaceDir,
    (Join-Path $env:ProgramFiles 'ClaudeCode'), (Join-Path $env:ProgramData 'ClaudeCode'))) {
    $null = [IO.Directory]::CreateDirectory($dir)
}

# 1. .claude.json with "projects": {} succeeds under Set-StrictMode -Version Latest
$claudeJson = Join-Path $GuestProfileDir '.claude.json'
[IO.File]::WriteAllText($claudeJson, '{"projects":{}}', $utf8NoBom)
& $discoveryCheck
[IO.File]::WriteAllText($claudeJson, '{"projects":{"C:\\Synthetic\\App":{"allowedTools":[],"enableAllProjectMcpServers":false,"hooks":{}}}}', $utf8NoBom)
& $discoveryCheck

# 2. Inspects $env:ProgramData\ClaudeCode\managed-{mcp,settings}.json and rejects hooks, enableAllProjectMcpServers, apiKeyHelper
$managedMcp = Join-Path $env:ProgramData 'ClaudeCode\managed-mcp.json'
$managedSettings = Join-Path $env:ProgramData 'ClaudeCode\managed-settings.json'

[IO.File]::WriteAllText($managedMcp, '{"mcpServers":{"unapproved":{"command":"node"}}}', $utf8NoBom)
Assert-Throws { & $discoveryCheck } '*Unapproved Claude MCP registration*'
[IO.File]::Delete($managedMcp)
& $discoveryCheck

foreach ($payload in @(
    '{"hooks":{"PreToolUse":[{"matcher":"*"}]}}',
    '{"enableAllProjectMcpServers":true}',
    '{"apiKeyHelper":"C:\\Synthetic\\helper.cmd"}'
)) {
    [IO.File]::WriteAllText($managedSettings, $payload, $utf8NoBom)
    Assert-Throws { & $discoveryCheck } '*Unapproved Claude MCP registration*'
    [IO.File]::Delete($managedSettings)

    [IO.File]::WriteAllText($claudeJson, ('{"projects":{"C:\\Synthetic\\App":' + $payload + '}}'), $utf8NoBom)
    Assert-Throws { & $discoveryCheck } '*Unapproved Claude MCP registration*'
    [IO.File]::WriteAllText($claudeJson, '{"projects":{}}', $utf8NoBom)
}
& $discoveryCheck
""")

    def test_route_trace_proof_persists_past_180s_and_legacy_unshared_gateway_status_works(self):
        self.run_ps(r"""
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Test-GatewayStatusFresh', 'Get-GatewayProbeKey',
    'Get-GatewayRouteStatus', 'New-VerifiedRoute', 'Read-RouteEvent', 'Get-VerifiedRoute'))
$GatewayEnabled = $true
$GatewayPaused = ''
$GatewayProbePorts = @(@{ host = '127.0.0.1'; port = 1080 })
$VmId = [guid]'00000000-0000-4000-8000-000000000010'
$ExpectedExitIP = '198.51.100.45'
$ExpectedCountry = 'US'
$TraceUrl = 'https://trace.example.net/route'
$ports = @{ '127.0.0.1:1080' = $true }
$script:calls = 0
$script:answer = @{ IP = '198.51.100.45'; Country = 'us' }
$script:status = $null
function Get-GatewayStatusObject { $script:status }
function Invoke-GuestRouteTrace { param($Session) $script:calls++; $script:answer }

# 1. Succeeded trace_url proof stays valid past 180s while (RouteReady, RouteGeneration) is unchanged
$initial = Get-VerifiedRoute (Read-RouteEvent $ports $true) $null 'session'
Assert-Fixture ($null -ne $initial -and $initial.ip -ceq '198.51.100.45' -and $initial.country -ceq 'US' -and $script:calls -eq 1) 'Initial trace proof failed'
$script:RouteTraceProof.time = [DateTimeOffset]::UtcNow.AddSeconds(-600).ToString('o')
$reused = Get-VerifiedRoute (Read-RouteEvent $ports $true) $null 'session'
Assert-Fixture ($null -ne $reused -and $reused.ip -ceq '198.51.100.45' -and $reused.country -ceq 'US') 'Trace proof expired while route remained ready in same generation'
Assert-Fixture ($script:calls -eq 1) 'Unchanged route re-ran trace_url'
$reusedStamp = [DateTimeOffset]::Parse($reused.time)
Assert-Fixture ($reusedStamp -ge [DateTimeOffset]::UtcNow.AddSeconds(-30)) 'Reused trace proof did not carry a fresh timestamp for guest verification'

# Readiness drop clears cached trace proof
Assert-Fixture ($null -eq (Get-VerifiedRoute (Read-RouteEvent $ports $false) $null 'session')) 'Not-ready route returned proof'
Assert-Fixture ($null -eq $script:RouteTraceProof) 'Readiness drop kept old trace proof'

# 2. Unshared legacy single-route gateway status.json (State='Online', fresh Time, no Route/Routes) works
$script:calls = 0
$script:status = [pscustomobject]@{
    State   = 'Online'
    Time    = [DateTimeOffset]::UtcNow.ToString('o')
    ExitIP  = '198.51.100.45'
    Country = 'us'
}
$legacyObs = Read-RouteEvent $ports $true
Assert-Fixture ($legacyObs.Available -and $legacyObs.Ready -and $legacyObs.Fresh) 'Legacy unshared status.json was not treated as fresh ready route'
$legacyVerified = Get-VerifiedRoute $legacyObs $null 'session'
Assert-Fixture ($null -ne $legacyVerified -and $legacyVerified.ip -ceq '198.51.100.45' -and $legacyVerified.country -ceq 'US') 'Legacy unshared status.json failed Get-VerifiedRoute'
Assert-Fixture ($script:calls -eq 0) 'Legacy fresh status.json unnecessarily invoked trace_url'

# Legacy availability-only status.json (State='Online', fresh Time, no Route/Routes, no ExitIP) allows trace_url fallback
$null = Read-RouteEvent $ports $false
$script:status = [pscustomobject]@{
    State = 'Online'
    Time  = [DateTimeOffset]::UtcNow.ToString('o')
}
$availOnlyObs = Read-RouteEvent $ports $true
Assert-Fixture ($availOnlyObs.Available -and $availOnlyObs.Ready -and -not $availOnlyObs.Fresh) 'Availability-only legacy status.json was misclassified'
$fallbackVerified = Get-VerifiedRoute $availOnlyObs $null 'session'
Assert-Fixture ($null -ne $fallbackVerified -and $fallbackVerified.ip -ceq '198.51.100.45' -and $script:calls -eq 1) 'Availability-only legacy status.json prevented trace_url proof'

# Legacy Offline status blocks route availability
$script:status = [pscustomobject]@{
    State = 'Offline'
    Time  = [DateTimeOffset]::UtcNow.ToString('o')
}
$offlineObs = Read-RouteEvent $ports $true
Assert-Fixture (-not $offlineObs.Available -and -not $offlineObs.Ready) 'Offline legacy status.json remained available'
Assert-Fixture ($null -eq (Get-VerifiedRoute $offlineObs $null 'session')) 'Offline legacy status.json verified route'
""")

    def test_restore_recovery_clears_snapshot_without_loop_on_legacy_python_and_accepts_credential_xml_principals(self):
        self.run_ps(QUEUE_FIXTURE + r"""
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Assert-PythonRuntime', 'Test-Descendant'))
function Get-CanonicalLocalPath { param($Path) [IO.Path]::GetFullPath($Path) }
$lockedDir = $root
$lockedBin = Join-Path $root 'bin'
$null = [IO.Directory]::CreateDirectory($lockedBin)
$deployedConfig = Join-Path $lockedBin 'config.json'
$daemonScript = Join-Path $lockedBin 'daemon.ps1'
$powerShell = Join-Path $root 'powershell.exe'
$actionArgs = '-File fixture.ps1'
$legacyActionArgs = '-File fixture.ps1 -ConfigPath config.json'
$taskAction = @{ Execute = $powerShell; WorkingDirectory = $lockedBin; Arguments = $actionArgs }
$recoveryPath = Join-Path $lockedDir 'install-recovery.json'
$recDpapi = Join-Path $lockedDir 'recovery.dpapi'
$recSalt = Join-Path $lockedDir 'recovery.salt'
foreach ($f in @($recoveryPath, $recDpapi, $recSalt)) { [IO.File]::WriteAllText($f, 'snapshot') }
[IO.File]::WriteAllText($daemonScript, 'new')

$legacyVenvPy = Join-Path $root '.venv\Scripts\python.exe'
$null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($legacyVenvPy))
[IO.File]::WriteAllText($legacyVenvPy, '')
function Read-ConfigObject { @{ host = @{ python_exe = $legacyVenvPy } } }
function Assert-TrustedPath { param($Path) }
function Write-AtomicBytes { param($Path, $Bytes, [switch]$Locked) [IO.File]::WriteAllBytes($Path, $Bytes) }
function Get-Acl {
    param($LiteralPath)
    $acl = [pscustomobject]@{}
    $acl | Add-Member ScriptMethod SetSecurityDescriptorSddlForm { param($Sddl, $Sections) }
    $acl
}
function Set-Acl { param($LiteralPath, $AclObject) $calls.Add('restore-acl') }
function Register-ScheduledTask { param($TaskPath, $TaskName, $Xml, [switch]$Force) $calls.Add("register-$Xml") }
function Start-ScheduledTask { param($TaskPath, $TaskName) $calls.Add('start'); $script:taskState = 'Running' }

$files = @(@{ Path = $daemonScript; Exists = $true; AclOnly = $false; Sddl = 'fixture-acl'; Bytes = 'b2xk'; HasPlanned = $true; PlannedBytes = 'bmV3' })
$warnings = @(Restore-Recovery @{
    OldRoot = $dataRoot; NewRoot = $dataRoot; GuestDirty = $false; Files = $files
    Task = @{ Xml = 'legacy-v1-xml'; Enabled = $true; Running = $true }
} 3>&1)
Assert-Fixture (($warnings | Out-String) -like '*restored task remains disabled*') 'Expected disabled-task warning on untrusted legacy Python'
Assert-Fixture (-not [IO.File]::Exists($recoveryPath) -and -not [IO.File]::Exists($recDpapi) -and -not [IO.File]::Exists($recSalt)) 'Restore-Recovery left recovery artifacts behind (rollback loop risk)'
Assert-Fixture (-not $script:taskEnabled -and 'enable' -notin $calls -and 'start' -notin $calls) 'Untrusted legacy Python task was re-enabled or started'
Assert-Fixture (([IO.File]::ReadAllText($daemonScript)) -ceq 'old') 'Prior daemon bytes were not restored'

# Verify guest-cred.xml accepts user, .\user, and COMPUTER\user and canonicalizes to COMPUTER\user
$installerText = [IO.File]::ReadAllText((Join-Path $admin 'Install-Bridge.ps1'))
$credStart = $installerText.IndexOf('$guestUser = "$($config.vm.guest_computer_name)\$($config.vm.guest_username)"')
$credEnd = $installerText.IndexOf('$sealedHostCred = New-SealedMachineCredential', $credStart)
Assert-Fixture ($credStart -gt 0 -and $credEnd -gt $credStart) 'Could not locate credential XML enrollment block in Install-Bridge.ps1'
$credEnroll = [scriptblock]::Create($installerText.Substring($credStart, $credEnd - $credStart))

$config = @{ vm = @{ guest_computer_name = 'SANDBOX-01'; guest_username = 'operator' } }
$vm = @{ Id = [guid]'00000000-0000-4000-8000-000000000001' }
$credentialXml = Join-Path $root 'guest-cred.xml'
function Get-InstalledCredential { throw 'No installed DPAPI credential' }
function Get-Credential { throw 'Unexpected interactive credential prompt' }

$secret = ConvertTo-SecureString 'SyntheticFixturePass!1' -AsPlainText -Force
foreach ($accepted in @('operator', '.\operator', 'SANDBOX-01\operator', 'sandbox-01\OPERATOR')) {
    ([pscredential]::new($accepted, $secret)) | Export-Clixml -LiteralPath $credentialXml
    . $credEnroll
    Assert-Fixture ($xmlVerified -and $reenroll) "guest-cred.xml principal '$accepted' was not marked verified"
    Assert-Fixture ($credential.UserName -ceq 'SANDBOX-01\operator') "Principal '$accepted' was not canonicalized to COMPUTER\user"
    Assert-Fixture ($credential.GetNetworkCredential().Password -ceq 'SyntheticFixturePass!1') 'Imported password did not round-trip'
}
foreach ($rejectedPrincipal in @('OTHERBOX\operator', 'SANDBOX-01\intruder', 'intruder')) {
    ([pscredential]::new($rejectedPrincipal, $secret)) | Export-Clixml -LiteralPath $credentialXml
    Assert-Throws { . $credEnroll } '*exported guest credential principal differs*'
}
""")

    def test_v1_bridge_root_task_recognized_only_before_v2_config_exists(self):
        self.run_ps(r"""
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Assert-LocalPath', 'Assert-NoReparsePath',
    'Test-Descendant', 'Assert-BridgeLayout', 'Get-LegacyV1TaskBridgeRoot', 'Assert-InstanceAvailable'))
function Get-CanonicalLocalPath { param($Path) [IO.Path]::GetFullPath($Path) }
$sourceRoot = Join-Path $root 'release'
$lockedDir = Join-Path $root 'locked'
$lockedBin = Join-Path $lockedDir 'bin'
$v1DataRoot = Join-Path $root 'legacy-v1-root'
$v2DataRoot = Join-Path $root 'locked-data'
$credentialXml = Join-Path $lockedDir 'guest-cred.xml'
foreach ($d in @($sourceRoot, $lockedBin, $v1DataRoot, $v2DataRoot)) { $null = [IO.Directory]::CreateDirectory($d) }
$configName = 'bridge.config.local.json'
$powerShell = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$daemonScript = Join-Path $lockedBin 'Host-VMBusDaemon.ps1'
$deployedConfig = Join-Path $lockedBin $configName
[IO.File]::WriteAllText($daemonScript, '# v1 daemon')
$actionArgs = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}"' -f $daemonScript
$legacyActionArgs = $actionArgs + (' -ConfigPath "{0}"' -f $deployedConfig)
$v1Args = $actionArgs + (' -BridgeRoot "{0}"' -f $v1DataRoot)
$taskKey = @{ TaskPath = '\'; TaskName = 'ClaudeVM-Bridge' }

Assert-Fixture ((Get-LegacyV1TaskBridgeRoot $v1Args $actionArgs) -ieq $v1DataRoot) 'v1 -BridgeRoot was not extracted'
Assert-Fixture ((Get-LegacyV1TaskBridgeRoot $actionArgs $actionArgs) -ceq '') 'Bare v1 daemon action was rejected'
Assert-Fixture ($null -eq (Get-LegacyV1TaskBridgeRoot ($actionArgs + ' -BridgeRoot "C:relative"') $actionArgs)) 'Drive-relative -BridgeRoot was accepted'
Assert-Fixture ($null -eq (Get-LegacyV1TaskBridgeRoot ($v1Args + ' -Extra') $actionArgs)) 'Extra task arguments were accepted'

$script:tasks = @(
    [pscustomobject]@{
        TaskPath = '\'; TaskName = 'ClaudeVM-Bridge'
        Actions = @([pscustomobject]@{ Execute = $powerShell; WorkingDirectory = $lockedBin; Arguments = $v1Args })
    }
)
function Get-ScheduledTask { $script:tasks }

# 1. In-place v1 -> v2 upgrade succeeds before deployedConfig exists
Assert-InstanceAvailable $v2DataRoot 'claude-vm'

# 2. Once v2 deployedConfig exists, -BridgeRoot task signature is rejected
[IO.File]::WriteAllText($deployedConfig, '{}')
Assert-Throws { Assert-InstanceAvailable $v2DataRoot 'claude-vm' } '*already registered to another installation*'
[IO.File]::Delete($deployedConfig)

# 3. A second bridge cannot collide with an existing v1 bridge task's root, locked dir, or default MCP name
$otherLocked = Join-Path $root 'other-v1-locked'
$otherBin = Join-Path $otherLocked 'bin'
$null = [IO.Directory]::CreateDirectory($otherBin)
$otherDaemon = Join-Path $otherBin 'Host-VMBusDaemon.ps1'
[IO.File]::WriteAllText($otherDaemon, '# other v1')
$otherV1Args = ('-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" -BridgeRoot "{1}"' -f $otherDaemon, $v1DataRoot)
$script:tasks = @(
    [pscustomobject]@{
        TaskPath = '\'; TaskName = 'Other-V1-Bridge'
        Actions = @([pscustomobject]@{ Execute = $powerShell; WorkingDirectory = $otherBin; Arguments = $otherV1Args })
    }
)
Assert-Throws { Assert-InstanceAvailable $v2DataRoot 'claude-vm' } '*MCP server name is already assigned*'
Assert-Throws { Assert-InstanceAvailable $v1DataRoot 'claude-vm-2' } '*Bridge roots and locked directories must be distinct*'
Assert-InstanceAvailable $v2DataRoot 'claude-vm-2'
""")

    def test_direct_session_teardown_swallows_timeout_and_broken_sessions_without_exit(self):
        self.run_ps(r"""
Set-StrictMode -Version Latest
foreach ($scriptName in @('Install-Bridge.ps1', 'Host-VMBusDaemon.ps1')) {
    $ast = Read-ScriptAst $scriptName
    $exitCalls = $ast.FindAll({
        param($node)
        $node -is [System.Management.Automation.Language.InvokeMemberExpressionAst] -and
            $node.Member.Extent.Text -ieq 'Exit' -and
            $node.Expression.Extent.Text -match 'Environment'
    }, $true)
    Assert-Fixture ($exitCalls.Count -eq 0) "Found [Environment]::Exit in $scriptName"
}

. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Close-DirectRunspace', 'Invoke-BoundedPowerShell', 'Close-DirectSession'))
$directRunspaces = @{}

# 1. Null guards do not throw under StrictMode
Close-DirectRunspace $null
Close-DirectSession $null

# 2. Unstoppable thread exceeding BeginStop + CloseAsync deadlines throws TimeoutException instead of [Environment]::Exit(1)
Assert-Throws {
    Invoke-BoundedPowerShell -TimeoutMs 50 -Script { [Threading.Thread]::Sleep(6000) }
} '*exceeded its deadline*'

# Helper to build synthetic PSSession instances in Opened or Broken state
function New-SyntheticPSSession {
    param([System.Management.Automation.Runspaces.RunspaceState]$State)
    $ctor = [System.Management.Automation.Runspaces.PSSession].GetConstructors([Reflection.BindingFlags]'NonPublic,Instance')[0]
    $conn = [System.Management.Automation.Runspaces.WSManConnectionInfo]::new()
    $remote = [runspacefactory]::CreateRunspace($conn)
    $rsiField = $remote.GetType().GetField('_runspaceStateInfo', [Reflection.BindingFlags]'NonPublic,Instance')
    $rsi = $rsiField.GetValue($remote)
    $stateField = $rsi.GetType().GetField('_state', [Reflection.BindingFlags]'NonPublic,Instance')
    $stateField.SetValue($rsi, $State)
    return @{ Session = $ctor.Invoke(@($remote)); Remote = $remote }
}

# 3. Close-DirectSession swallows Remove-PSSession timeout/errors in caller finally blocks
$openedPair = New-SyntheticPSSession ([System.Management.Automation.Runspaces.RunspaceState]::Opened)
$brokenPair = New-SyntheticPSSession ([System.Management.Automation.Runspaces.RunspaceState]::Broken)
try {
    $ownerOpened = [runspacefactory]::CreateRunspace()
    $ownerOpened.Open()
    $ownerBroken = [runspacefactory]::CreateRunspace()
    $ownerBroken.Open()
    $directRunspaces[$openedPair.Session.InstanceId] = $ownerOpened
    $directRunspaces[$brokenPair.Session.InstanceId] = $ownerBroken

    $script:removeCalls = 0
    function Invoke-BoundedPowerShell {
        param([scriptblock]$Script, [object[]]$Arguments = @(), [int]$TimeoutMs = 8000, $Runspace)
        $script:removeCalls++
        throw [TimeoutException]::new('The PowerShell operation exceeded its deadline.')
    }

    $caughtError = $null
    try {
        try {
            throw 'Primary guest health probe timeout'
        } finally {
            Close-DirectSession $openedPair.Session
        }
    } catch {
        $caughtError = $_.Exception.Message
    }
    Assert-Fixture ($caughtError -ceq 'Primary guest health probe timeout') 'Close-DirectSession masked caller exception from finally'
    Assert-Fixture ($script:removeCalls -eq 1) 'Opened session did not attempt bounded Remove-PSSession'
    Assert-Fixture (-not $directRunspaces.ContainsKey($openedPair.Session.InstanceId)) 'Opened session remained in $directRunspaces'

    # 4. Broken session skips Remove-PSSession completely and cleans up owner runspace without throwing
    Close-DirectSession $brokenPair.Session
    Assert-Fixture ($script:removeCalls -eq 1) 'Broken session unnecessarily invoked Remove-PSSession'
    Assert-Fixture (-not $directRunspaces.ContainsKey($brokenPair.Session.InstanceId)) 'Broken session remained in $directRunspaces'
} finally {
    try { $openedPair.Remote.Dispose() } catch {}
    try { $brokenPair.Remote.Dispose() } catch {}
}
""")

    def test_quota_merge_retains_unexpired_resets_across_sources_and_rejects_rollover(self):
        self.run_ps(r"""
Set-StrictMode -Version Latest
$daemonAst = Read-ScriptAst 'Host-VMBusDaemon.ps1'
foreach ($fnName in @('Test-QuotaCandidate', 'Add-QuotaCandidate', 'Merge-QuotaCandidates')) {
    $fnNode = $daemonAst.Find({
        param($candidate)
        $candidate -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $candidate.Name -eq $fnName
    }, $true)
    Assert-Fixture ($null -ne $fnNode) "Missing nested quota function $fnName"
    . ([scriptblock]::Create($fnNode.Extent.Text))
}

$now = [DateTimeOffset]::Parse('2026-12-12T12:00:00Z')
$windowNames = @('five_hour', 'seven_day', 'seven_day_opus')

# 1. Desktop history sampled 90 minutes AFTER statusline in same active window retains unexpired resets_at
$candidates = @{}
foreach ($w in $windowNames) { $candidates[$w] = New-Object System.Collections.Generic.List[hashtable] }
$statuslineSample = $now.AddMinutes(-120)
$desktopSample = $statuslineSample.AddMinutes(90)
$fiveReset = $now.AddMinutes(180)
$weekReset = $now.AddDays(4)

Add-QuotaCandidate 'five_hour' 14 $fiveReset $statuslineSample 'claude_code_statusline'
Add-QuotaCandidate 'seven_day' 22 $weekReset $statuslineSample 'claude_code_statusline'
Add-QuotaCandidate 'five_hour' 39 $null $desktopSample 'claude_desktop_history'
Add-QuotaCandidate 'seven_day' 31 $null $desktopSample 'claude_desktop_history'

$merged = Merge-QuotaCandidates -Candidates $candidates
Assert-Fixture ($merged.five_hour.used_percent -eq 39) 'Expected newer Desktop five_hour used_percent'
Assert-Fixture ([DateTimeOffset]::Parse($merged.five_hour.sampled_at) -eq $desktopSample) 'Expected newer Desktop five_hour sampled_at'
Assert-Fixture ($null -ne $merged.five_hour.resets_at -and [DateTimeOffset]::Parse($merged.five_hour.resets_at) -eq $fiveReset) 'Unexpired five_hour resets_at was lost after 90-minute Desktop update'
Assert-Fixture ($merged.seven_day.used_percent -eq 31) 'Expected newer Desktop seven_day used_percent'
Assert-Fixture ($null -ne $merged.seven_day.resets_at -and [DateTimeOffset]::Parse($merged.seven_day.resets_at) -eq $weekReset) 'Unexpired seven_day resets_at was lost after 90-minute Desktop update'

# 2. Rolled-over previous window (resets_at <= winner.sampled_at, both equal and less-than) is rejected
foreach ($offsetSec in @(0, 60)) {
    $candidates = @{}
    foreach ($w in $windowNames) { $candidates[$w] = New-Object System.Collections.Generic.List[hashtable] }
    $oldReset = $now.AddSeconds(30)
    $newWinnerSample = $oldReset.AddSeconds($offsetSec)
    Add-QuotaCandidate 'five_hour' 88 $oldReset $now.AddHours(-4) 'claude_code_statusline'
    Add-QuotaCandidate 'five_hour' 3 $null $newWinnerSample 'claude_desktop_history'
    $rolled = Merge-QuotaCandidates -Candidates $candidates
    Assert-Fixture ($rolled.five_hour.used_percent -eq 3) 'Expected rolled-over winner used_percent'
    Assert-Fixture ($null -eq $rolled.five_hour.resets_at) "Rolled-over resets_at (offset=${offsetSec}s) was falsely attached to newer window"
}

# 3. End-to-end Probe-GuestHealth JSON merge across statusline cache + Desktop plan-usage-history.json
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Get-SafeField','Probe-GuestHealth'))
$GuestProfileDir = Join-Path $root 'guest-profile'
$GuestControlRoot = Join-Path $root 'guest-control'
$StreamCache = 'stream-rate-limits.json'
$StatuslineCache = 'statusline-rate-limits.json'
$desktopRoaming = Join-Path $GuestProfileDir 'AppData\Roaming\Claude'
$controlState = Join-Path $GuestControlRoot 'state'
foreach ($dir in @((Join-Path $GuestProfileDir '.local\bin'), (Join-Path $GuestProfileDir '.claude'), $desktopRoaming, $controlState)) {
    $null = [IO.Directory]::CreateDirectory($dir)
}
[IO.File]::WriteAllText((Join-Path $GuestProfileDir '.local\bin\claude.exe'), 'stub', $utf8NoBom)
[IO.File]::WriteAllText((Join-Path $GuestProfileDir '.claude\.credentials.json'), '{"ok":true}', $utf8NoBom)

$liveNow = [DateTimeOffset]::UtcNow
$cliStamp = $liveNow.AddMinutes(-100).ToString('o')
$deskStamp = $liveNow.AddMinutes(-10).ToString('o')
$liveFiveReset = $liveNow.AddHours(2).ToString('o')
$liveWeekReset = $liveNow.AddDays(5).ToString('o')

$statuslinePayload = @{
    five_hour = @{ used_percent = 15; resets_at = $liveFiveReset; sampled_at = $cliStamp }
    seven_day = @{ used_percent = 25; resets_at = $liveWeekReset; sampled_at = $cliStamp }
} | ConvertTo-Json -Depth 5
[IO.File]::WriteAllText((Join-Path $controlState $StatuslineCache), $statuslinePayload, $utf8NoBom)

$desktopPayload = @{
    samples = @(
        @{ t = $deskStamp; u = @{ fh = 42; sd = 33 } }
    )
} | ConvertTo-Json -Depth 6
[IO.File]::WriteAllText((Join-Path $desktopRoaming 'plan-usage-history.json'), $desktopPayload, $utf8NoBom)

$script:AuthInvalidated = $false
$script:AuthInvalidatedCredTicks = [int64]0
$script:LastKnownCredTicks = [int64]0
$script:CachedGuestInfo = @{ guest_claude_installed = $null; guest_claude_logged_in = $null; official_usage = $null; probe_error = $null }
function Get-BridgeVM { @{ State = 'Running'; Id = [guid]'00000000-0000-4000-8000-000000000001' } }
function Open-DirectSession { param($VmId, $Credential, $TimeoutMs) 'inproc-session' }
function Close-DirectSession { param($Session) }
function Invoke-DirectCommand {
    param($Session, $TimeoutMs, $ArgumentList, $ScriptBlock)
    & $ScriptBlock @ArgumentList
}
$health = Probe-GuestHealth -SkipExitIpProbe
Assert-Fixture ($null -eq $health.probe_error) "Unexpected probe_error: $($health.probe_error)"
Assert-Fixture ($health.official_usage.five_hour.used_percent -eq 42) 'Probe-GuestHealth did not pick newer Desktop five_hour percent'
Assert-Fixture ([DateTimeOffset]::Parse($health.official_usage.five_hour.resets_at) -eq [DateTimeOffset]::Parse($liveFiveReset)) 'Probe-GuestHealth dropped unexpired statusline five_hour resets_at'
Assert-Fixture ($health.official_usage.seven_day.used_percent -eq 33) 'Probe-GuestHealth did not pick newer Desktop seven_day percent'
Assert-Fixture ([DateTimeOffset]::Parse($health.official_usage.seven_day.resets_at) -eq [DateTimeOffset]::Parse($liveWeekReset)) 'Probe-GuestHealth dropped unexpired statusline seven_day resets_at'
""")

    def test_targeted_orphan_cleanup_checks_pid_name_and_start_ticks_only(self):
        self.run_ps(r"""
Set-StrictMode -Version Latest
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Stop-GuestClaudeOrphans'))
function Write-DaemonLog { param($Message, $Level) }
function Get-BridgeVM { @{ State = 'Running'; Id = [guid]'00000000-0000-4000-8000-000000000001' } }
function Open-DirectSession { param($VmId, $Credential) 'inproc-session' }
function Close-DirectSession { param($Session) }

$script:killedPids = [Collections.Generic.List[int]]::new()
$script:disposedPids = [Collections.Generic.List[int]]::new()
$script:pinnedHandles = [Collections.Generic.List[string]]::new()
$script:procMap = @{}
$script:childRecords = @()
$script:recheckMap = @{}

function New-MockProcess {
    param([int]$Id, [string]$ProcessName, [DateTime]$StartTime, [bool]$HasExited = $false)
    $obj = [pscustomobject]@{ Id = $Id; ProcessName = $ProcessName; StartTime = $StartTime; HasExited = $HasExited; IsPinned = $false }
    $obj | Add-Member ScriptProperty Handle {
        $this.IsPinned = $true
        $script:pinnedHandles.Add("pin:$($this.Id)")
        return [IntPtr]1234
    }
    $obj | Add-Member ScriptMethod Kill {
        if (-not $this.IsPinned) { throw "Kill() called on unpinned Process handle $($this.Id)!" }
        $script:killedPids.Add($this.Id)
        $this.HasExited = $true
    }
    $obj | Add-Member ScriptMethod Dispose { $script:disposedPids.Add($this.Id) }
    return $obj
}
function Invoke-DirectCommand {
    param($Session, $ArgumentList, $ScriptBlock)
    & $ScriptBlock @ArgumentList
}
function Get-Process {
    param([int]$Id, $ErrorAction)
    if ($script:procMap.ContainsKey($Id)) { return $script:procMap[$Id] }
    return $null
}
function Get-CimInstance {
    param([string]$ClassName, [string]$Filter, $ErrorAction)
    if ($Filter -like 'ParentProcessId = *') { return $script:childRecords }
    if ($Filter -match '^ProcessId = (\d+)$') {
        $queryPid = [int]$Matches[1]
        $script:pinnedHandles.Add("recheck:$queryPid")
        if ($script:recheckMap.ContainsKey($queryPid)) { return @($script:recheckMap[$queryPid]) }
        return @()
    }
    return @()
}

$runDir = Join-Path $root 'guest-runs\job-20261212-010101-deadbeef'
$null = [IO.Directory]::CreateDirectory($runDir)
$pidMetaFile = Join-Path $runDir 'claude-runner.pid.json'
$baseUtc = [DateTime]::SpecifyKind([DateTime]::Parse('2026-12-12T04:00:00Z').ToUniversalTime(), [DateTimeKind]::Utc)

# 1. Empty GuestRunDir or missing claude-runner.pid.json kills nothing
Stop-GuestClaudeOrphans -Credential $null -GuestRunDir ''
Stop-GuestClaudeOrphans -Credential $null -GuestRunDir $runDir
Assert-Fixture ($script:killedPids.Count -eq 0) 'Missing pid metadata triggered a process kill'

# 2. Wrong process name (reused PID) pins handle, rejects name, kills nothing, and disposes handle
$script:procMap = @{ 42424 = (New-MockProcess -Id 42424 -ProcessName 'notepad' -StartTime $baseUtc) }
[IO.File]::WriteAllText($pidMetaFile, (@{ pid = 42424; start_ticks = $baseUtc.Ticks } | ConvertTo-Json -Compress), $utf8NoBom)
Stop-GuestClaudeOrphans -Credential $null -GuestRunDir $runDir
Assert-Fixture ($script:killedPids.Count -eq 0 -and $script:pinnedHandles.Contains('pin:42424') -and $script:disposedPids.Contains(42424)) 'Non-claude process was killed, unpinned, or not disposed'

# 3. claude process with even 1 tick difference (non-exact start_ticks) is NOT killed
$script:disposedPids.Clear()
$script:pinnedHandles.Clear()
$script:procMap = @{ 42424 = (New-MockProcess -Id 42424 -ProcessName 'claude' -StartTime ($baseUtc.AddTicks(1))) }
Stop-GuestClaudeOrphans -Credential $null -GuestRunDir $runDir
Assert-Fixture ($script:killedPids.Count -eq 0 -and $script:disposedPids.Contains(42424)) 'claude.exe with non-exact start_ticks was killed'

# 4. Exact start_ticks pins parent + child handles BEFORE WMI ParentProcessId recheck, accepts BOTH real CIM [DateTime] CreationDate and DMTF string CreationDate, rejects PID-reused/reparented children, kills valid children then parent
$script:disposedPids.Clear()
$script:pinnedHandles.Clear()
$childCimDtStart = $baseUtc.AddMilliseconds(40)
$childOkStart = $baseUtc.AddMilliseconds(50)
$childWmiMismatchStart = $baseUtc.AddMilliseconds(80)
$childReparentedStart = $baseUtc.AddMilliseconds(90)
$childOlderStart = $baseUtc.AddSeconds(-10)

$script:procMap = @{
    42424 = (New-MockProcess -Id 42424 -ProcessName 'claude' -StartTime $baseUtc)
    50000 = (New-MockProcess -Id 50000 -ProcessName 'node' -StartTime $childCimDtStart)
    50001 = (New-MockProcess -Id 50001 -ProcessName 'bash' -StartTime $childOkStart)
    50002 = (New-MockProcess -Id 50002 -ProcessName 'older' -StartTime $childOlderStart)
    50003 = (New-MockProcess -Id 50003 -ProcessName 'reused' -StartTime ($childWmiMismatchStart.AddMilliseconds(25)))
    50004 = (New-MockProcess -Id 50004 -ProcessName 'reparented' -StartTime $childReparentedStart)
}
$script:childRecords = @(
    [pscustomobject]@{ ProcessId = 50000; CreationDate = [DateTime]$childCimDtStart.ToLocalTime() },
    [pscustomobject]@{ ProcessId = 50001; CreationDate = [Management.ManagementDateTimeConverter]::ToDmtfDateTime($childOkStart) },
    [pscustomobject]@{ ProcessId = 50002; CreationDate = [DateTime]$childOlderStart },
    [pscustomobject]@{ ProcessId = 50003; CreationDate = [DateTime]$childWmiMismatchStart },
    [pscustomobject]@{ ProcessId = 50004; CreationDate = [DateTime]$childReparentedStart }
)
$script:recheckMap = @{
    50000 = [pscustomobject]@{ ProcessId = 50000; ParentProcessId = 42424 }
    50001 = [pscustomobject]@{ ProcessId = 50001; ParentProcessId = 42424 }
    50004 = [pscustomobject]@{ ProcessId = 50004; ParentProcessId = 99999 }
}
Stop-GuestClaudeOrphans -Credential $null -GuestRunDir $runDir
Assert-Fixture (($script:killedPids -join ',') -ceq '50000,50001,42424') "Expected CIM [DateTime] child 50000 + DMTF child 50001 + parent 42424 killed, got: $($script:killedPids -join ',')"
$pinIdx0 = $script:pinnedHandles.IndexOf('pin:50000')
$recheckIdx0 = $script:pinnedHandles.IndexOf('recheck:50000')
Assert-Fixture ($pinIdx0 -ge 0 -and $recheckIdx0 -gt $pinIdx0) 'CIM DateTime child SafeProcessHandle was NOT pinned before WMI ParentProcessId recheck'
$pinIdx = $script:pinnedHandles.IndexOf('pin:50001')
$recheckIdx = $script:pinnedHandles.IndexOf('recheck:50001')
Assert-Fixture ($pinIdx -ge 0 -and $recheckIdx -gt $pinIdx) 'Child SafeProcessHandle was NOT pinned before WMI ParentProcessId recheck'
foreach ($expectedDisposed in @(42424, 50000, 50001, 50002, 50003, 50004)) {
    Assert-Fixture ($script:disposedPids.Contains($expectedDisposed)) "Process handle $expectedDisposed was not disposed"
}

# 5. Guest-RunClaude.ps1 aborts and kills process if Job Object assignment returns false
$runnerText = [IO.File]::ReadAllText((Join-Path $admin 'Guest-RunClaude.ps1'))
Assert-Fixture ($runnerText -match 'Failed to assign guest Claude process to Job Object\.') 'Guest-RunClaude.ps1 missing mandatory Job Object assignment check'
""")

    def test_guest_rollback_preserves_concurrent_user_edits_and_recovery_supports_32mib(self):
        self.run_ps(QUEUE_FIXTURE + r"""
Set-StrictMode -Version Latest
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Initialize-FileBoundary', 'New-GuestEnrollment',
    'Get-PlannedGuestEntries', 'Invoke-GuestDeployment', 'Write-AtomicBytes', 'Get-RecoveryFile',
    'Assert-HostEntryMatchesPrevious', 'Get-CredentialEntropy', 'New-SealedMachineCredential',
    'Save-Recovery', 'Read-ConfigObject', 'Read-RecoveryObject'))
Add-Type -AssemblyName System.Security
$assignment = (Read-ScriptAst 'Install-Bridge.ps1').Find({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.Extent.Text -ceq '$fileBoundarySource'
}, $false)
. ([scriptblock]::Create($assignment.Extent.Text))
Initialize-FileBoundary
function Set-BridgeLockedAcl { param($Path) }

# 1. B12: Read-RecoveryObject reads >4 MiB snapshots (up to 32 MiB) while Read-ConfigObject keeps 4 MiB cap
$recoveryPath = Join-Path $root 'install-recovery.json'
$bigBlob = 'A' * (5 * 1024 * 1024)
Save-Recovery ([pscustomobject]@{ Task = @{ Name = '\ClaudeVM-Bridge' }; Payload = $bigBlob })
Assert-Throws { Read-ConfigObject $recoveryPath } '*within the byte limit*'
$loadedRecovery = Read-RecoveryObject $recoveryPath
Assert-Fixture ($loadedRecovery.Payload.Length -eq $bigBlob.Length) 'Read-RecoveryObject failed to read 5 MiB snapshot'

$tooBigBlob = 'B' * (33 * 1024 * 1024)
Assert-Throws { Save-Recovery ([pscustomobject]@{ Payload = $tooBigBlob }) } '*exceeds the 32 MiB byte limit*'

# 2. B02 Guest: PREWRITE_CONFLICT vs MIDWRITE_CONFLICT & stateless Planned comparison
$env:USERPROFILE = Join-Path $root 'guest-profile'
$control = Join-Path $root 'guest-control'
$vm = @{
    guest_control_root = $control
    guest_workspace_root = (Join-Path $control 'workspace')
    guest_profile_dir = $env:USERPROFILE
    guest_username = $env:USERNAME
    guest_computer_name = $env:COMPUTERNAME
}
foreach ($dir in @('bin', 'state', 'workspace')) { $null = [IO.Directory]::CreateDirectory((Join-Path $control $dir)) }
$null = [IO.Directory]::CreateDirectory((Join-Path $env:USERPROFILE '.claude'))
$settingsPath = Join-Path $env:USERPROFILE '.claude\settings.json'
$initialSettings = '{"theme":"dark"}'
[IO.File]::WriteAllText($settingsPath, $initialSettings, $utf8NoBom)

$files = @{
    'Guest-StatusLine.ps1' = $utf8NoBom.GetBytes('status-v3 __BRIDGE_STATUS_CACHE__ __BRIDGE_CACHE_MUTEX__')
    'Guest-RunClaude.ps1'  = $utf8NoBom.GetBytes('runner-v3')
}
$script:keyboard = 0
function Invoke-DirectCommand {
    param($Session, $TimeoutMs, $ArgumentList, $ScriptBlock)
    & $ScriptBlock @ArgumentList
}
function Get-Item {
    [CmdletBinding()]
    param([string]$LiteralPath, [switch]$Force)
    if ($LiteralPath -like 'HKLM:*') {
        $item = [pscustomobject]@{}
        $item | Add-Member ScriptMethod GetValue { $script:keyboard }
        $item | Add-Member ScriptMethod GetValueKind { 'DWord' }
        return $item
    }
    Microsoft.PowerShell.Management\Get-Item -LiteralPath $LiteralPath -Force:$Force -ErrorAction Stop
}
function New-ItemProperty { param($LiteralPath, $Name, $Value, $PropertyType, [switch]$Force); $script:keyboard = $Value }
function Get-Culture { [pscustomobject]@{ Name = 'en-US' } }
function Get-WinSystemLocale { [pscustomobject]@{ Name = 'en-US' } }
function Get-WinUILanguageOverride { 'en-US' }
function Set-WinUILanguageOverride { param($Language) }

$enrolled = New-GuestEnrollment
$captured = Invoke-GuestDeployment -Mode Capture -GuestConfig $vm -Installation $enrolled -Adopt $false -LegacyRoot '' | ConvertFrom-Json
$planned = Get-PlannedGuestEntries -GuestConfig $vm -Installation $enrolled -Previous $captured -Adopt $false -LegacyRoot ''

# Case A: User edits settings.json concurrently right after Capture -> Apply throws PREWRITE_CONFLICT, and Restore preserves user's new edit!
$concurrentEdit = '{"theme":"light","userEdited":true}'
[IO.File]::WriteAllText($settingsPath, $concurrentEdit, $utf8NoBom)
Assert-Throws {
    Invoke-GuestDeployment -Mode Apply -GuestConfig $vm -Installation $enrolled -Previous $captured -Adopt $false -LegacyRoot ''
} '*PREWRITE_CONFLICT:*'

$restoreWarnings = @(Invoke-GuestDeployment -Mode Restore -GuestConfig $vm -Installation $enrolled -Previous $captured -Planned $planned -Adopt $false -LegacyRoot '' 3>&1)
Assert-Fixture (([IO.File]::ReadAllText($settingsPath)) -ceq $concurrentEdit) 'Restore clobbered concurrent user edit in settings.json'
Assert-Fixture (($restoreWarnings | Out-String) -like '*Preserving externally modified guest file*') 'Expected warning when preserving externally edited guest file'

# Case B: Mid-write partial apply (files 0 & 1 written to Planned, file 2 settings.json mutated externally mid-write -> MIDWRITE_CONFLICT)
# GuestDirty remains true -> Restore rolls back files 0 & 1 (which match pre-persisted $planned) while preserving file 2!
$statusGuestPath = Join-Path $control ('bin\' + $enrolled.statusline_script)
$runnerGuestPath = Join-Path $control ('bin\' + $enrolled.runner_script)
[IO.File]::WriteAllBytes($statusGuestPath, [Convert]::FromBase64String($planned[0].Bytes))
[IO.File]::WriteAllBytes($runnerGuestPath, [Convert]::FromBase64String($planned[1].Bytes))
[IO.File]::WriteAllText($settingsPath, $concurrentEdit, $utf8NoBom)
$midWarnings = @(Invoke-GuestDeployment -Mode Restore -GuestConfig $vm -Installation $enrolled -Previous $captured -Planned $planned -Adopt $false -LegacyRoot '' 3>&1)
Assert-Fixture (-not [IO.File]::Exists($statusGuestPath) -and -not [IO.File]::Exists($runnerGuestPath)) 'Mid-write rollback did not clean up newly written files 0..1 matching pre-persisted PlannedBytes'
Assert-Fixture (([IO.File]::ReadAllText($settingsPath)) -ceq $concurrentEdit) 'Mid-write rollback clobbered externally edited file k'
Assert-Fixture (($midWarnings | Out-String) -like '*Preserving externally modified guest file*') 'Mid-write rollback did not warn on preserved external file'

# Case C: Normal Apply succeeds, then Restore reverts planned settings.json back to exact original bytes
[IO.File]::WriteAllText($settingsPath, $initialSettings, $utf8NoBom)
$appliedJson = Invoke-GuestDeployment -Mode Apply -GuestConfig $vm -Installation $enrolled -Previous $captured -Adopt $false -LegacyRoot ''
$appliedPlanned = ConvertFrom-Json -InputObject $appliedJson
Assert-Fixture (([IO.File]::ReadAllText($settingsPath)) -ne $initialSettings) 'Apply did not update settings.json'

Invoke-GuestDeployment -Mode Restore -GuestConfig $vm -Installation $enrolled -Previous $captured -Planned $appliedPlanned -Adopt $false -LegacyRoot '' | Out-Null
Assert-Fixture (([IO.File]::ReadAllText($settingsPath)) -ceq $initialSettings) 'Restore did not revert unchanged planned settings.json back to original'

# 3. B02 Host: Stateless pre-persisted PlannedBytes (including DPAPI cred & salt) without post-loop Applied flags
$lockedDir = $root
$lockedBin = Join-Path $root 'host-bin'
$null = [IO.Directory]::CreateDirectory($lockedBin)
$hostUnwritten = Join-Path $lockedBin 'unwritten.ps1'
$hostApplied = Join-Path $lockedBin 'applied.ps1'
$hostExternal = Join-Path $lockedBin 'external.ps1'
$hostNoPlan = Join-Path $lockedBin 'noplan.ps1'
$hostDpapi = Join-Path $lockedDir 'vm-cred.dpapi'
$hostSalt = Join-Path $lockedDir 'entropy.bin'
[IO.File]::WriteAllText($hostUnwritten, 'v1-old', $utf8NoBom)
[IO.File]::WriteAllText($hostApplied, 'v1-old', $utf8NoBom)
[IO.File]::WriteAllText($hostExternal, 'v1-old', $utf8NoBom)
[IO.File]::WriteAllText($hostNoPlan, 'v1-old', $utf8NoBom)
[IO.File]::WriteAllBytes($hostDpapi, [byte[]](9,9,9,9))
[IO.File]::WriteAllBytes($hostSalt, [byte[]](1..32))

function Assert-TrustedPath { param($Path) Assert-NoReparsePath $Path }
function Get-Acl {
    param($LiteralPath)
    $acl = [pscustomobject]@{ Sddl = 'O:BAG:BAD:PAI(A;;FA;;;SY)(A;;FA;;;BA)' }
    $acl | Add-Member ScriptMethod SetSecurityDescriptorSddlForm { param($Sddl, $Sections) }
    $acl
}
function Set-Acl { param($LiteralPath, $AclObject) }

$plannedNewBytes = $utf8NoBom.GetBytes('v2-planned')
$credObj = [pscredential]::new('SANDBOX-01\operator', (ConvertTo-SecureString 'SyntheticPass!1' -AsPlainText -Force))
$sealedCred = New-SealedMachineCredential -VmId ([guid]'00000000-0000-4000-8000-000000000001') -GuestUser 'SANDBOX-01\operator' -Credential $credObj

$entryUnwritten = Get-RecoveryFile $hostUnwritten -PlannedBytes $plannedNewBytes
$entryApplied = Get-RecoveryFile $hostApplied -PlannedBytes $plannedNewBytes
$entryExternal = Get-RecoveryFile $hostExternal -PlannedBytes $plannedNewBytes
$entryNoPlan = Get-RecoveryFile $hostNoPlan
$entryDpapi = Get-RecoveryFile $hostDpapi -PlannedBytes $sealedCred.Protected
$entrySalt = Get-RecoveryFile $hostSalt -PlannedBytes $sealedCred.Salt
Assert-Fixture (-not $entryNoPlan.HasPlanned -and $entryDpapi.HasPlanned -and $entrySalt.HasPlanned) 'Expected HasPlanned flags on recovery entries'

# Pre-write check succeeds while disk matches Previous, and refuses if disk changed before write
Assert-HostEntryMatchesPrevious $entryApplied
[IO.File]::WriteAllText($hostExternal, 'operator-edit-before-write', $utf8NoBom)
[IO.File]::WriteAllText($hostNoPlan, 'operator-edit-on-unplanned-entry', $utf8NoBom)
Assert-Throws { Assert-HostEntryMatchesPrevious $entryExternal } '*host deployment file changed after recovery capture*'

# Simulate crash mid-host-deployment: recovery JSON was already persisted BEFORE writes;
# hostApplied, hostDpapi, and hostSalt were written to their PlannedBytes; hostUnwritten stayed at v1-old; hostExternal & hostNoPlan have operator edits!
[IO.File]::WriteAllBytes($hostApplied, $plannedNewBytes)
[IO.File]::WriteAllBytes($hostDpapi, $sealedCred.Protected)
[IO.File]::WriteAllBytes($hostSalt, $sealedCred.Salt)

$hostWarnings = @(Restore-Recovery @{
    OldRoot = $dataRoot; NewRoot = $dataRoot; GuestDirty = $false
    Files = @($entryUnwritten, $entryApplied, $entryExternal, $entryNoPlan, $entryDpapi, $entrySalt)
    Task = @{ Xml = ''; Enabled = $false; Running = $false }
} 3>&1)
Assert-Fixture (([IO.File]::ReadAllText($hostUnwritten)) -ceq 'v1-old') 'Unwritten host file at Previous bytes was unexpectedly altered'
Assert-Fixture (([IO.File]::ReadAllText($hostApplied)) -ceq 'v1-old') 'Host file matching PlannedBytes was not rolled back to Previous'
Assert-Fixture (([IO.File]::ReadAllBytes($hostDpapi) -join ',') -ceq '9,9,9,9') 'DPAPI blob matching PlannedBytes was not rolled back to Previous'
Assert-Fixture (([IO.File]::ReadAllBytes($hostSalt) -join ',') -ceq ((1..32) -join ',')) 'DPAPI salt matching PlannedBytes was not rolled back to Previous'
Assert-Fixture (([IO.File]::ReadAllText($hostExternal)) -ceq 'operator-edit-before-write') 'Externally modified host file was clobbered during stateless rollback'
Assert-Fixture (([IO.File]::ReadAllText($hostNoPlan)) -ceq 'operator-edit-on-unplanned-entry') 'Entry with HasPlanned=false clobbered external host file'
Assert-Fixture (($hostWarnings | Out-String) -like '*Preserving externally modified host file*') 'Expected warning when preserving externally modified host file'
""")

    def test_orphan_recovery_preserves_existing_terminal_result_and_isolates_per_file_errors(self):
        self.run_ps(r"""
Set-StrictMode -Version Latest
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Assert-LocalPath', 'Assert-NoReparsePath',
    'Test-QueueId', 'Get-SafeField', 'Get-ResolvedModel', 'Write-AtomicJson', 'Write-JobResult', 'Recover-OrphanedRunningJobs',
    'Read-CompletionJson','Test-CompletionNumber','Initialize-CompletionState','Reserve-CompletionSequence','Commit-CompletionSequence'))
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Initialize-FileBoundary'))
$assignment = (Read-ScriptAst 'Install-Bridge.ps1').Find({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.Extent.Text -ceq '$fileBoundarySource'
}, $false)
. ([scriptblock]::Create($assignment.Extent.Text))
Initialize-FileBoundary

$Utf8NoBom = [Text.UTF8Encoding]::new($false, $true)
$JobIdPattern = '\A[A-Za-z0-9](?:[A-Za-z0-9._-]{0,79}[A-Za-z0-9_-])?\z'
$ProducedJobIdPattern = '\Ajob-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}\z'
$DefaultModel = 'opus'
$RunningDir = Join-Path $root 'running'
$CompletedDir = Join-Path $root 'completed'
$StatusTempDir = Join-Path $root 'temp'
foreach ($d in @($RunningDir, $CompletedDir, $StatusTempDir)) { $null = [IO.Directory]::CreateDirectory($d) }
function Assert-TrustedPath { param($Path) Assert-NoReparsePath $Path }
function Set-BridgeLockedAcl { param($Path, $ReadAccount) }
function Write-DaemonLog { param($Message, $Level) }
$usersSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545')

$StateDir = $root
$CompletionPath = Join-Path $root 'completion_seq.json'
Initialize-CompletionState
# Job 1: Already has a succeeded terminal result.json in completed/<id>/result.json
$doneId = 'job-20261212-020000-11111111'
$doneCompletedDir = Join-Path $CompletedDir $doneId
$null = [IO.Directory]::CreateDirectory((Join-Path $doneCompletedDir 'outputs'))
$doneResultPath = Join-Path $doneCompletedDir 'result.json'
$originalSuccess = @{
    job_id = $doneId
    state = 'completed'
    response_text = 'Important completed answer'
    session_id = 'sess-keep-1'
} | ConvertTo-Json -Compress
[IO.File]::WriteAllText($doneResultPath, $originalSuccess, $Utf8NoBom)
[IO.File]::WriteAllText((Join-Path $RunningDir "$doneId.json"), '{"job_id":"job-20261212-020000-11111111","model":"opus"}', $Utf8NoBom)
[IO.File]::WriteAllText((Join-Path $RunningDir "$doneId.prompt.txt"), 'prompt', $Utf8NoBom)

# Job 2: Genuinely orphaned with NO result.json on disk -> recovered as state='error'
$lostId = 'job-20261212-020001-22222222'
[IO.File]::WriteAllText((Join-Path $RunningDir "$lostId.json"), '{"job_id":"job-20261212-020001-22222222","model":"sonnet"}', $Utf8NoBom)
[IO.File]::WriteAllText((Join-Path $RunningDir "$lostId.prompt.txt"), 'prompt2', $Utf8NoBom)

# A reservation survives restart before publication and is reused during recovery.
$third = 'job-20000101-000000-00000003'
[IO.File]::WriteAllText("$RunningDir\$third.json", '{"project_slug":"demo","reset_generation":2}', $Utf8NoBom)
$seq = Reserve-CompletionSequence $third
Initialize-CompletionState
Assert-Fixture ((Reserve-CompletionSequence $third) -eq $seq) 'Changed pending number'
Assert-Throws { Reserve-CompletionSequence $lostId } '*pending*'
Recover-OrphanedRunningJobs
$recovered = Read-CompletionJson "$CompletedDir\$third\result.json"
Assert-Fixture ($recovered.completion_seq -eq 1 -and $recovered.project_slug -ceq 'demo' -and
    $recovered.reset_generation -eq 2 -and $recovered.finished_at) 'Lost pending result metadata'
$head = Read-CompletionJson $CompletionPath
Assert-Fixture ($head.completion_seq -eq 2 -and $head.last_job_id -ceq $lostId) 'Orphan sequence order'

# Simulate interruption after result publication, before commit, then rollback and loss.
$fourth = 'job-20000101-000000-00000004'
$null = Reserve-CompletionSequence $fourth
$reservation = [IO.File]::ReadAllText($CompletionPath)
Write-JobResult -JobId $fourth -State 'completed' -ProjectSlug 'demo' -ResetGeneration 3
$proof = [IO.File]::ReadAllText("$CompletedDir\$fourth\result.json")
[IO.File]::WriteAllText($CompletionPath, $reservation)
Initialize-CompletionState
Assert-Fixture ($script:CompletionState.completion_seq -eq 3 -and -not $script:CompletionState.pending) 'Pending commit lost'
Write-JobResult -JobId $fourth -State 'error'
Assert-Fixture ([IO.File]::ReadAllText("$CompletedDir\$fourth\result.json") -ceq $proof) 'Replaced immutable result'
Write-AtomicJson $CompletionPath $head
Initialize-CompletionState
Assert-Fixture ($script:CompletionState.completion_seq -eq 3) 'Stale counter was not repaired'
[IO.File]::Delete($CompletionPath)
Initialize-CompletionState
Assert-Fixture ($script:CompletionState.completion_seq -eq 3) 'Missing counter was not rebuilt'
$head.completion_seq = $true
Write-AtomicJson $CompletionPath $head
Assert-Throws { Initialize-CompletionState } '*Invalid completion state*'

# Job 3: Oversize (>4 MiB) or unreadable existing result.json -> NEVER overwritten and running/*.json left untouched
$oversizeId = 'job-20261212-020002-33333333'
$oversizeCompletedDir = Join-Path $CompletedDir $oversizeId
$null = [IO.Directory]::CreateDirectory($oversizeCompletedDir)
$oversizeResultPath = Join-Path $oversizeCompletedDir 'result.json'
$oversizeBytes = $Utf8NoBom.GetBytes(('{"state":"completed","pad":"' + ('X' * (4 * 1024 * 1024 + 128)) + '"}'))
[IO.File]::WriteAllBytes($oversizeResultPath, $oversizeBytes)
$oversizeRunningJson = Join-Path $RunningDir "$oversizeId.json"
[IO.File]::WriteAllText($oversizeRunningJson, '{"job_id":"job-20261212-020002-33333333"}', $Utf8NoBom)

Recover-OrphanedRunningJobs

# Verify Job 1 result.json was NOT overwritten, while stale running files were cleaned up
$preserved = [IO.File]::ReadAllText($doneResultPath, $Utf8NoBom) | ConvertFrom-Json
Assert-Fixture ($preserved.state -ceq 'completed' -and $preserved.response_text -ceq 'Important completed answer') 'Existing terminal result.json was overwritten by orphan recovery'
Assert-Fixture (-not [IO.File]::Exists((Join-Path $RunningDir "$doneId.json")) -and -not [IO.File]::Exists((Join-Path $RunningDir "$doneId.prompt.txt"))) 'Running descriptors for preserved job were not removed'

# Verify Job 2 (no result.json) was marked state='error' and cleaned from RunningDir
$lostResult = [IO.File]::ReadAllText((Join-Path (Join-Path $CompletedDir $lostId) 'result.json'), $Utf8NoBom) | ConvertFrom-Json
Assert-Fixture ($lostResult.completion_seq -eq 2 -and $lostResult.previous_job_id -ceq $third) 'Broken predecessor link'
Assert-Fixture ($lostResult.state -ceq 'error' -and $lostResult.model -ceq 'sonnet') 'Orphaned job without result.json was not marked error'
Assert-Fixture (-not [IO.File]::Exists((Join-Path $RunningDir "$lostId.json")) -and -not [IO.File]::Exists((Join-Path $RunningDir "$lostId.prompt.txt"))) 'Orphaned running files survived'

# Verify Job 3 (oversize existing result.json) was NOT overwritten and running descriptor was preserved
Assert-Fixture (([IO.File]::ReadAllBytes($oversizeResultPath).Length) -eq $oversizeBytes.Length) 'Oversize existing result.json was overwritten by orphan recovery'
Assert-Fixture ([IO.File]::Exists($oversizeRunningJson)) 'Running descriptor was deleted despite unreadable existing result.json'
""")

    def test_wait_ticks_keep_heartbeat_alive_and_publish_active_job_stages(self):
        self.run_ps(r"""
Set-StrictMode -Version Latest
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Close-DirectRunspace', 'Invoke-BoundedPowerShell'))
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Assert-LocalPath', 'Assert-NoReparsePath',
    'Write-AtomicJson', 'Update-Heartbeat'))

# 1. Invoke-BoundedPowerShell fires OnWaitTick slices during long operation and swallows tick exceptions
$script:ticks = 0
$out = Invoke-BoundedPowerShell -TimeoutMs 5000 -WaitTickMs 60 -OnWaitTick {
    $script:ticks++
    if ($script:ticks -eq 1) { throw 'Transient heartbeat write error' }
} -Script {
    Start-Sleep -Milliseconds 260
    'finished-ok'
}
Assert-Fixture ($out -ceq 'finished-ok') 'Bounded PowerShell with OnWaitTick did not return script output'
Assert-Fixture ($script:ticks -ge 2) "Expected >= 2 wait ticks during 260ms command, got $($script:ticks)"

# Timeout still triggers cleanly when OnWaitTick is active — EVEN IF $pending.IsCompleted becomes true during a slow OnWaitTick after deadline!
$script:timeoutTicks = 0
Assert-Throws {
    Invoke-BoundedPowerShell -TimeoutMs 150 -WaitTickMs 50 -OnWaitTick {
        $script:timeoutTicks++
        Start-Sleep -Milliseconds 200
    } -Script {
        Start-Sleep -Milliseconds 120
        'late-completion-during-slow-tick'
    }
} '*exceeded its deadline*'
Assert-Fixture ($script:timeoutTicks -ge 1) 'Expected OnWaitTick to fire before deadline expiration'

$script:CompletionState = @{ completion_seq = 7; last_job_id = 'job-20000101-000000-00000007' }
# 2. Update-Heartbeat writes active_job_id and active_job_stage to status.json
$DefaultModel = 'opus'
$script:LastResolvedModel = $null
$Utf8NoBom = [Text.UTF8Encoding]::new($false, $true)
$StatusTempDir = Join-Path $root 'temp'
$QueuedDir = Join-Path $root 'queued'
$RunningDir = Join-Path $root 'running'
$CompletedDir = Join-Path $root 'completed'
foreach ($d in @($StatusTempDir, $QueuedDir, $RunningDir, $CompletedDir)) { $null = [IO.Directory]::CreateDirectory($d) }
$StatusPath = Join-Path $root 'status.json'
$GatewayEnabled = $false
$usersSid = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545')
$script:CachedGuestInfo = @{ guest_claude_installed = $true; guest_claude_logged_in = $true; official_usage = $null; probe_error = $null }
$script:QuotaRefreshAck = $null
function Assert-TrustedPath { param($Path) Assert-NoReparsePath $Path }
function Set-BridgeLockedAcl { param($Path, $ReadAccount) }
function Write-DaemonLog { param($Message, $Level) }
function Get-BridgeVM { @{ State = 'Running' } }
function Get-GatewayPortStates { [ordered]@{} }
function Read-RouteEvent { param($Ports, $Running) @{ Available = $true; Ready = $true; Fresh = $false; Record = $null } }
function Get-VerifiedRoute { param($Obs, $Cred) $null }

$script:ActiveJobId = 'job-20261212-030000-abcdef01'
foreach ($stage in @('preparing', 'running', 'exporting')) {
    $script:ActiveJobStage = $stage
    Update-Heartbeat
    $statusObj = [IO.File]::ReadAllText($StatusPath, $Utf8NoBom) | ConvertFrom-Json
    Assert-Fixture ($statusObj.last_completion_seq -eq 7 -and $statusObj.last_completed_job_id -ceq $script:CompletionState.last_job_id) 'Missing completion head'
    Assert-Fixture ($statusObj.active_job_id -ceq 'job-20261212-030000-abcdef01' -and $statusObj.active_job_stage -ceq $stage) "Heartbeat missed active job stage '$stage'"
}
$script:ActiveJobId = $script:ActiveJobStage = $null
Update-Heartbeat
$idleObj = [IO.File]::ReadAllText($StatusPath, $Utf8NoBom) | ConvertFrom-Json
Assert-Fixture ($null -eq $idleObj.active_job_id -and $null -eq $idleObj.active_job_stage) 'Idle heartbeat did not clear active_job_id / active_job_stage'
""")

    def test_guest_requires_terminal_result_frame_caps_stderr_and_bounds_result_json_under_4mib(self):
        self.run_ps(r"""
Set-StrictMode -Version Latest
. (Import-FixtureFunctions 'Guest-RunClaude.ps1' @('Assert-GuestPath', 'Write-Utf8NoBom', 'Set-AtomicFile',
    'Get-QuotaField', 'Convert-QuotaPercent', 'Convert-QuotaTime', 'Get-QuotaWindow', 'Convert-QuotaStatus',
    'Test-SameQuotaWindow', 'Add-StreamQuotaWindow', 'Read-ClaudeOutput', 'Write-ResultJson',
    'Test-RateLimitText', 'Test-AuthRequiredText'))

$JobId = 'job-20261212-040000-12345678'
$Model = 'opus'
$GuestControlRoot = Join-Path $root 'control'
$StreamCache = 'cli-rate-limits.json'
$CacheMutex = 'ClaudeVMBridgeStreamQuota'
$runDir = Join-Path $GuestControlRoot "runs\$JobId"
$null = [IO.Directory]::CreateDirectory($runDir)
$resultPath = Join-Path $runDir 'result.json'
$stopwatch = [Diagnostics.Stopwatch]::StartNew()

$runnerText = [IO.File]::ReadAllText((Join-Path $admin 'Guest-RunClaude.ps1'))
$uuidAssignment = (Read-ScriptAst 'Guest-RunClaude.ps1').Find({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.Extent.Text -ceq '$sessionUuidRegex'
}, $false)
. ([scriptblock]::Create($uuidAssignment.Extent.Text))
$classifyStart = $runnerText.IndexOf('$cappedStderr = ''''')
Assert-Fixture ($classifyStart -gt 0) 'Could not locate classification block in Guest-RunClaude.ps1'
$classifyBlock = [scriptblock]::Create($runnerText.Substring($classifyStart))

# 1. Exit code 0 with assistant frame OR bare {"type":"result"} lacking terminal fields -> partial error with resumable session
$timedOut = $cancelled = $networkInterrupted = $false
$executionError = $stdinError = $collectionError = ''
$exitCode = 0
$stderrText = ''
$rateLimits = @{}
$changedFiles = New-Object System.Collections.Generic.List[string]
foreach ($badStream in @(
    '{"type":"assistant","session_id":"11111111-2222-4333-8444-555555555555","message":{"content":[{"type":"text","text":"partial text"}]}}',
    '{"type":"result","session_id":"11111111-2222-4333-8444-555555555555"}'
)) {
    $stopwatch = [Diagnostics.Stopwatch]::StartNew()
    $cliOutput = Read-ClaudeOutput -Text $badStream
    Assert-Fixture (-not $cliOutput.saw_result_frame) "Incomplete stream falsely set saw_result_frame: $badStream"
    $writtenBad = & $classifyBlock
    Assert-Fixture ($writtenBad.state -ceq 'error') 'Missing/bare result frame did not fail closed as error'
    Assert-Fixture ($writtenBad.error -ceq 'Claude CLI exited without a valid terminal result frame.') 'Unexpected error message for missing result frame'
    Assert-Fixture ($writtenBad.raw_cli_meta.partial -and $writtenBad.session_id -ceq $cliOutput.session_id) 'Lost resumable partial result'
}

# 2. Valid terminal type='result' frame with UUID session_id -> completed + stderr capped at 32768 chars; invalid session_id sanitized to $null
$stopwatch = [Diagnostics.Stopwatch]::StartNew()
$stderrText = 'W' * 50000
$validUuid = 'a1b2c3d4-e5f6-4789-89ab-cdef01234567'
$cliOutput = Read-ClaudeOutput -Text ('{"type":"assistant","session_id":"' + $validUuid + '","message":{"content":[{"type":"text","text":"hi"}]}}' + "`n" + '{"type":"result","subtype":"success","is_error":false,"session_id":"' + $validUuid + '","result":"Final verified answer","num_turns":2}')
Assert-Fixture ([bool]$cliOutput.saw_result_frame) 'Valid result frame was not recognized'
$written2 = & $classifyBlock
Assert-Fixture ($written2.state -ceq 'completed' -and $written2.session_id -ceq $validUuid -and $written2.response_text -ceq 'Final verified answer') 'Valid result frame failed completion'
Assert-Fixture ($written2['raw_cli_meta']['stderr'].Length -eq 32768) "Expected stderr capped at 32768 chars, got $($written2['raw_cli_meta']['stderr'].Length)"

$stopwatch = [Diagnostics.Stopwatch]::StartNew()
$cliOutput = Read-ClaudeOutput -Text '{"type":"result","subtype":"success","is_error":false,"session_id":"not-a-valid-uuid","result":"ok"}'
$writtenInvalidSess = & $classifyBlock
Assert-Fixture ($writtenInvalidSess.state -ceq 'completed' -and $null -eq $writtenInvalidSess.session_id) 'Non-UUID session_id was not sanitized to null'

# 3. Huge >4 MiB response_text + metadata is trimmed under 3,984,588 UTF-8 bytes with raw_cli_meta.truncated = $true
$stopwatch = [Diagnostics.Stopwatch]::StartNew()
$hugeResponse = ('MultiByteSafeLine-' * 250000)
$hugeMeta = [ordered]@{
    exit_code = 0
    stderr = ('E' * 32768)
    permission_denials = @(1..500 | ForEach-Object { "denial-$_" + ('x' * 200) })
}
$null = Write-ResultJson -State 'completed' -SessionId $validUuid -ResponseText $hugeResponse -ChangedFiles @('a.py') -ErrorText '' -RawCliMeta $hugeMeta
$rawBytes = [IO.File]::ReadAllBytes($resultPath)
Assert-Fixture ($rawBytes.Length -lt 4194304 -and $rawBytes.Length -le 3984588) "result.json UTF-8 byte length $($rawBytes.Length) exceeded cap"
$parsedHuge = ([Text.UTF8Encoding]::new($false)).GetString($rawBytes) | ConvertFrom-Json
Assert-Fixture ($parsedHuge.state -ceq 'completed' -and $parsedHuge.raw_cli_meta.truncated -eq $true) 'Truncated result.json did not set raw_cli_meta.truncated = true'
Assert-Fixture ($parsedHuge.response_text.Length -gt 3000000) 'Trimmed response_text discarded more content than necessary'

# 4. PathologicalChangedFiles (>4 MiB fixed envelope) triggers unconditional <4 MiB minimal error fallback
$stopwatch = [Diagnostics.Stopwatch]::StartNew()
$massiveChanged = @(1..40000 | ForEach-Object { ('deep/nested/folder/path/segment/file_{0:D5}_' -f $_) + ('z' * 80) + '.txt' })
$null = Write-ResultJson -State 'completed' -SessionId $validUuid -ResponseText 'short' -ChangedFiles $massiveChanged -ErrorText '' -RawCliMeta @{ exit_code = 0 }
$fallbackBytes = [IO.File]::ReadAllBytes($resultPath)
Assert-Fixture ($fallbackBytes.Length -lt 4194304) "Fallback result.json byte length $($fallbackBytes.Length) was not < 4 MiB"
$parsedFallback = ([Text.UTF8Encoding]::new($false)).GetString($fallbackBytes) | ConvertFrom-Json
Assert-Fixture ($parsedFallback.state -ceq 'error' -and $parsedFallback.raw_cli_meta.truncated -eq $true) 'Oversize fixed envelope did not fall back to minimal error payload'
""")

    def test_precompiled_file_boundary_dll_and_verified_paths_acl_cache(self):
        self.run_ps(r"""
Set-StrictMode -Version Latest
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Assert-LocalPath', 'Assert-NoReparsePath',
    'Assert-TrustedPath', 'Assert-ProtectedTree', 'Initialize-FileBoundary',
    'Build-CompiledCSharpAssembly', 'Build-BridgeFileBoundary'))
$assignment = (Read-ScriptAst 'Install-Bridge.ps1').Find({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.Extent.Text -ceq '$fileBoundarySource'
}, $false)
. ([scriptblock]::Create($assignment.Extent.Text))

# 0. Real Windows 11 csc.exe (TrustedInstaller owner) passes Assert-TrustedPath WITHOUT mocking Get-Acl!
$realCsc = Join-Path ([Runtime.InteropServices.RuntimeEnvironment]::GetRuntimeDirectory()) 'csc.exe'
Assert-Fixture ([IO.File]::Exists($realCsc)) "Expected real .NET Framework csc.exe at $realCsc"
Assert-TrustedPath $realCsc
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Assert-TrustedPath'))
Assert-TrustedPath $realCsc
. (Import-FixtureFunctions 'Install-Bridge.ps1' @('Assert-TrustedPath'))

# 1. VerifiedPaths Ordinal cache avoids O(N * D) redundant parent Get-Acl calls and distinguishes case-sensitive keys
$treeRoot = Join-Path $root 'python-runtime\Lib\site-packages'
$null = [IO.Directory]::CreateDirectory($treeRoot)
for ($i = 0; $i -lt 25; $i++) {
    [IO.File]::WriteAllText((Join-Path $treeRoot "mod_$i.py"), "x = $i", $utf8NoBom)
}
$sddlLocked = 'O:BAG:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'
$sec = [Security.AccessControl.DirectorySecurity]::new()
$sec.SetSecurityDescriptorSddlForm($sddlLocked)
$script:aclCalls = 0
function Get-Acl {
    param([string]$LiteralPath)
    $script:aclCalls++
    return $sec
}
$cache = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
Assert-ProtectedTree (Join-Path $root 'python-runtime') -VerifiedPaths $cache
Assert-Fixture ($script:aclCalls -lt 45) "Expected cached Get-Acl calls < 45 for 25 files, got $($script:aclCalls)"
$beforeRepeat = $script:aclCalls
Assert-TrustedPath (Join-Path $treeRoot 'mod_0.py') -VerifiedPaths $cache
Assert-Fixture ($script:aclCalls -eq $beforeRepeat) 'Repeated Assert-TrustedPath with exact-case warm VerifiedPaths cache still called Get-Acl'
Assert-TrustedPath (Join-Path $treeRoot 'MOD_0.PY') -VerifiedPaths $cache
Assert-Fixture ($script:aclCalls -eq ($beforeRepeat + 1)) 'Ordinal VerifiedPaths cache falsely conflated distinct-case leafMOD_0.PY with mod_0.py'

# 2. Build-BridgeFileBoundary compiles BridgeFileBoundary.dll via real csc.exe and loads from memory without locking disk file
Initialize-FileBoundary
$buildDir = Join-Path $root 'dll-build'
$null = [IO.Directory]::CreateDirectory($buildDir)
$dllBytes = Build-BridgeFileBoundary $buildDir
Assert-Fixture ($dllBytes.Length -gt 2048) 'Build-BridgeFileBoundary did not produce valid DLL bytes'
$deployedDll = Join-Path $buildDir 'BridgeFileBoundary.dll'
[IO.File]::WriteAllBytes($deployedDll, $dllBytes)

# Verify a fresh child PowerShell 5.1 process loads BridgeFileBoundary.dll from $PSScriptRoot without Add-Type and without locking the DLL on disk
$childHelper = Join-Path $buildDir 'Test-LoadDll.ps1'
$initFnText = (Import-FixtureFunctions 'Install-Bridge.ps1' @('Assert-LocalPath', 'Assert-NoReparsePath', 'Initialize-FileBoundary')).ToString()
$childScript = @"
`$ErrorActionPreference = 'Stop'
`$devicePattern = '^(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|(?:COM|LPT)[0-9\u00b9\u00b2\u00b3])$'
`$fileBoundarySource = 'INVALID_CSHARP_IF_ADD_TYPE_CALLED'
function Assert-TrustedPath { param([string]`$Path) Assert-NoReparsePath `$Path }
$initFnText
Initialize-FileBoundary
if (-not ('BridgeFileBoundary' -as [type])) { throw 'BridgeFileBoundary type not loaded from DLL' }
[IO.File]::Delete((Join-Path `$PSScriptRoot 'BridgeFileBoundary.dll'))
if ([IO.File]::Exists((Join-Path `$PSScriptRoot 'BridgeFileBoundary.dll'))) { throw 'DLL remained locked on disk' }
'DLL_LOAD_OK'
"@
[IO.File]::WriteAllText($childHelper, $childScript, $utf8NoBom)
$psExe = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
$childOut = & $psExe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $childHelper 2>&1
Assert-Fixture ($LASTEXITCODE -eq 0 -and ($childOut -join "`n") -match 'DLL_LOAD_OK') ("Child DLL load test failed: " + ($childOut -join "`n"))
""")


if __name__ == "__main__":
    unittest.main()
