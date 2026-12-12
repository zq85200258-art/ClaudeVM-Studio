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
                          "$result.state -eq 'auth_required'", "[IO.File]::Delete($runningPath)")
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
$expectedRoute = [pscustomobject]@{ VmId = $VmId.ToString(); ProbePorts = $GatewayProbePorts }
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

$files = @(@{ Path = $daemonScript; Exists = $true; AclOnly = $false; Sddl = 'fixture-acl'; Bytes = 'b2xk' })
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
$credEnd = $installerText.IndexOf('if (-not $SkipGuestSetup -or $reenroll)', $credStart)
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
. (Import-FixtureFunctions 'Host-VMBusDaemon.ps1' @('Probe-GuestHealth'))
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


if __name__ == "__main__":
    unittest.main()
