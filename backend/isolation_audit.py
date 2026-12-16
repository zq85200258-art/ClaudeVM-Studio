"""Click-only isolation observations. Wire results come from a fixed vocabulary."""

import ipaddress
import json
import re
import subprocess
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .adapters.egress import EgressAdapter, TraceCancellation
from .adapters.hyperv import GPU_SAMPLE, HyperVAdapter, gpu_partition
from .adapters.windows import audit_powershell
from .common import BackendError, ROOT, reject_reparse_chain
from .config_store import _catalog_collisions, _promote, _topology, canonical_host

CHECKS = (
    "rdp_locks", "profile_uniqueness", "placeholders", "guest_locale", "guest_timezone",
    "guest_clock", "egress_boundary", "proxied_egress", "identity_drift",
    "gpu_acceleration", "memory_footprint",
)

# No subprocess diagnostics or user-controlled values cross the audit API boundary.
RESULTS = {
    "GPU_NOT_ATTACHED": ("warn", "No GPU partition is attached."),
    "GPU_DEVICE_READY": ("pass", "GPU 设备和驱动已识别，应用加速请运行专项验证"),
    "GPU_DRIVER_ERROR": ("fail", "The guest reported a GPU device error."),
    "GPU_DEVICE_MISSING": ("warn", "The guest did not report a GPU device."),
    "GPU_UNVERIFIED": ("warn", "GPU device and driver evidence is incomplete."),
    "MEMORY_FIXED": ("pass", "Fixed startup memory is a whole number of GiB."),
    "MEMORY_DYNAMIC_FRACTIONAL": ("warn", "Dynamic memory currently assigns a fractional GiB."),
    "MEMORY_DYNAMIC": ("warn", "Dynamic memory can change the assigned size."),
    "GPU_MEMORY_CONFLICT": ("fail", "The attached GPU requires fixed memory."),
    "MEMORY_UNAVAILABLE": ("skip", "Memory evidence is insufficient."),
    "DEMO": ("skip", "Live evidence is unavailable in demo mode."),
    "DEADLINE": ("skip", "The audit reached its time limit."),
    "RDP_LOCKED": ("pass", "Compiled, Studio and guest redirection locks agree."),
    "RDP_UNSAFE": ("fail", "A required redirection or remote keyboard policy is enabled or unset."),
    "RDP_OPTIONAL_MISSING": ("warn", "Optional guest camera or supported device restrictions are absent."),
    "RDP_NATIVE_UNKNOWN": ("warn", "The compiled native redirection policy could not be queried."),
    "RDP_GUEST_UNKNOWN": ("warn", "Host locks were observed. Guest redirection policy is unavailable."),
    "CATALOG_UNIQUE": ("pass", "Catalog bindings are distinct in the local inventory."),
    "CATALOG_COLLISION": ("fail", "The catalog contains overlapping bindings."),
    "CATALOG_UNVERIFIED": ("warn", "The catalog was checked with incomplete Hyper-V inventory evidence."),
    "CATALOG_SHARED_GATEWAY": ("warn", "Restarting a shared gateway affects its profiles."),
    "CATALOG_SHARED_SUBNET": ("warn", "Profiles share an expected exit subnet."),
    "CATALOG_SHARED_GATEWAY_SUBNET": ("warn", "Profiles share gateway infrastructure and an expected exit subnet."),
    "PLACEHOLDERS_CLEAR": ("pass", "The selected binding and installed Bridge enrollment passed validation."),
    "PLACEHOLDER_FOUND": ("fail", "The selected binding contains a reserved or example value."),
    "PLACEHOLDER_RDP_ONLY": ("skip", "Studio settings were checked. Bridge enrollment is skipped for this profile."),
    "BRIDGE_LEGACY": ("warn", "The Bridge binding is awaiting enrollment."),
    "BRIDGE_UNVERIFIED": ("warn", "The installed Bridge binding or its enrollment could not be validated."),
    "GUEST_OFF": ("skip", "PowerShell Direct requires a running VM."),
    "GUEST_CREDENTIAL_MISSING": ("skip", "There is no usable credential reference for PowerShell Direct."),
    "GUEST_UNAVAILABLE": ("skip", "Guest evidence is unavailable under the current Windows context."),
    "LOCALE_OK": ("pass", "Observed language, region, keyboard and browser launch policy agree."),
    "LOCALE_MISMATCH": ("fail", "An observed language, region, keyboard or browser launch policy differs."),
    "LOCALE_UNKNOWN": ("warn", "Language or browser launch surfaces could only be partially inspected."),
    "TIMEZONE_OK": ("pass", "The guest time zone matches the pin and guest redirection is disabled."),
    "TIMEZONE_MISMATCH": ("fail", "The guest time zone or timezone redirection policy differs."),
    "TIMEZONE_UNKNOWN": ("warn", "The time zone pin or guest policy evidence is incomplete."),
    "CLOCK_OK": ("pass", "Guest UTC is within tolerance and time synchronization is enabled."),
    "CLOCK_OK_UTC_RTC": ("pass", "Guest UTC is within tolerance, time sync is enabled and the RTC uses UTC."),
    "CLOCK_SKEW": ("fail", "Guest UTC differs from the bounded host sample."),
    "CLOCK_SKEW_UTC_RTC": ("fail", "Guest UTC differs from the bounded host sample. The RTC uses UTC."),
    "CLOCK_SYNC_UNKNOWN": ("warn", "Clock comparison or time synchronization could not be verified."),
    "CLOCK_SYNC_UNKNOWN_UTC_RTC": ("warn", "Clock comparison or time sync is unverified. The RTC uses UTC."),
    "EGRESS_OK": ("pass", "Host switches and the observed guest routes, DNS, IPv6 and firewall constrain egress."),
    "EGRESS_UNSAFE_SWITCH": ("fail", "A connected VM adapter uses an external or Default Switch."),
    "EGRESS_UNSAFE_GUEST": ("fail", "A guest default route, resolver or effective firewall setting permits an unapproved path."),
    "EGRESS_UNKNOWN": ("warn", "Switch or guest route, DNS, IPv6 or effective firewall evidence is incomplete."),
    "TRACE_NOT_CONFIGURED": ("skip", "A trace URL and profile SOCKS listener are required."),
    "TRACE_EXPECTATION_MISSING": ("skip", "Configure an expected IP or country to compare the trace."),
    "TRACE_UNAVAILABLE": ("warn", "The configured route did not return usable exit evidence."),
    "TRACE_MISMATCH": ("fail", "The observed exit differs from the configured expectation."),
    "TRACE_MATCH": ("pass", "The configured SOCKS route matches the expected exit."),
    "IDENTITY_OK": ("pass", "VM ID, static adapter MAC and guest hostname match the pins."),
    "IDENTITY_MISMATCH": ("fail", "An observed VM ID, static adapter MAC or guest hostname differs from its pin."),
    "IDENTITY_UNKNOWN": ("warn", "An identity pin or evidence required to compare it is missing."),
}

NATIVE_POLICY = r"""
$dll = $env:STUDIO_NATIVE_DLL
[void][Reflection.Assembly]::LoadFrom((Join-Path (Split-Path -Parent $dll) 'MSTSCLib.dll'))
[void][Reflection.Assembly]::LoadFrom($dll)
if ([ClaudeVMNative.NativeRdpHost]::HasLockedRedirectionPolicy()) { 'locked' } else { 'unlocked' }
"""

HOST_EVIDENCE = GPU_SAMPLE + r"""
$inputData = ConvertFrom-Json -InputObject $env:STUDIO_AUDIT_INPUT
$idMatches = $null
if ($inputData.vm_id) {
    $idMatches = [string]$vm.Id -eq $inputData.vm_id
    if ($env:STUDIO_VM_NAME) { $idMatches = $idMatches -and $vm.Name -eq $env:STUDIO_VM_NAME }
}
$macMatches = $null
$switches = $null
try {
    $nics = @(Get-VMNetworkAdapter -VM $vm)
    if ($inputData.mac) {
        $match = @($nics | Where-Object { $_.MacAddress -eq $inputData.mac })
        if ($match.Count -ne 1) { $macMatches = $false }
        elseif ($null -ne $match[0].DynamicMacAddressEnabled) {
            $macMatches = -not $match[0].DynamicMacAddressEnabled
        }
    }
    $connected = @($nics | Where-Object { $_.SwitchName -or ($_.SwitchId -and $_.SwitchId -ne [Guid]::Empty) })
    if ($connected.Count) {
        $switches = 'isolated'
        foreach ($nic in $connected) {
            if ($nic.SwitchName -eq 'Default Switch' -or
                [string]$nic.SwitchId -eq 'c08cb7b8-9b3c-408e-8e30-5e16a3aeb444') { $switches = 'unsafe'; break }
            try { $switch = Get-VMSwitch -Id $nic.SwitchId } catch { $switch = $null }
            if ($switch.SwitchType -eq 'External') { $switches = 'unsafe'; break }
            if ($switch.SwitchType -notin @('Internal', 'Private')) { $switches = 'unknown' }
        }
    }
} catch {}
$sync = $null
try {
    # Integration service GUID is independent of the host display language.
    $timeService = @(Get-VMIntegrationService -VM $vm | Where-Object {
        [string]$_.Id -match '2497F4DE-E9FA-4204-80E4-4B75C46419C0$'
    })
    if ($timeService.Count -eq 1) { $sync = [bool]$timeService[0].Enabled }
} catch {}
@{running=($vm.State -eq 'Running'); id_matches=$idMatches; mac_matches=$macMatches;
    gpu_partition=$gpu; dynamic_memory=$vm.DynamicMemoryEnabled
    memory_startup_mb=[long]($vm.MemoryStartup / 1MB)
    memory_assigned_mb=[long]($vm.MemoryAssigned / 1MB)
    switches=$switches; integration_sync=$sync} | ConvertTo-Json -Compress
"""

GUEST_EVIDENCE = r"""
$inputData = ConvertFrom-Json -InputObject $env:STUDIO_AUDIT_INPUT
if ($vm.State -ne 'Running') { return }
# The exporting Windows user decrypts the credential in this process.
$credentialPath = $env:STUDIO_CREDENTIAL_FILE
for ($item = Get-Item -LiteralPath $credentialPath -Force; $item; $item = $item.Parent) {
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Invalid credential path' }
    if ($item -is [IO.FileInfo]) {
        if ($item.Length -gt 65536) { throw 'Invalid credential file' }
        $item = $item.Directory
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Invalid credential path' }
    }
}
$credential = Import-Clixml -LiteralPath $credentialPath
if ($credential -isnot [PSCredential]) { throw 'Invalid credential object' }
if ($inputData.username) {
    $allowed = @($inputData.username, ('.\' + $inputData.username), ($inputData.host_name + '\' + $inputData.username))
    if ($credential.UserName -notin $allowed) { throw 'Guest credential principal differs' }
}
$guestScript = {
    param($settings)
    $ErrorActionPreference = 'Stop'
    $result = @{utc_ms=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds(); principal=$true}
    if ($settings.username -and $env:USERNAME -ne $settings.username) {
        return @{principal=$false}
    }
    if ($settings.host_name) { $result.hostname = $env:COMPUTERNAME -eq $settings.host_name }
    function Read-Dword($registryPath, $valueName, $wanted) {
        try {
            $key = Get-Item -LiteralPath $registryPath -ErrorAction Stop
            if ($null -eq $key.GetValue($valueName)) { return 'missing' }
            if ($key.GetValueKind($valueName) -eq 'DWord' -and $key.GetValue($valueName) -eq $wanted) {
                return 'ok'
            }
            return 'different'
        } catch [System.Management.Automation.ItemNotFoundException] { return 'missing' }
        catch { return 'unknown' }
    }

    $rdp = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services'
    $result.drives = Read-Dword $rdp 'fDisableCdm' 1
    $result.timezone_policy = Read-Dword $rdp 'fEnableTimeZoneRedirection' 0
    $result.capture = Read-Dword $rdp 'fDisableAudioCapture' 1
    $result.camera = Read-Dword $rdp 'fDisableCam' 1
    $result.pnp = Read-Dword $rdp 'fDisablePNPRedir' 1
    $result.keyboard = Read-Dword 'HKLM:\SYSTEM\CurrentControlSet\Control\Keyboard Layout' 'IgnoreRemoteKeyboardLayout' 1
    if ($settings.timezone) {
        try { $result.timezone = (Get-TimeZone).Id -eq $settings.timezone } catch {}
    }
    try { $result.w32time = (Get-Service -Name W32Time).Status -eq 'Running' } catch {}
    try { $result.guest_sync = (Get-Service -Name vmictimesync).Status -eq 'Running' } catch {}
    $result.rtc_utc = (Read-Dword 'HKLM:\SYSTEM\CurrentControlSet\Control\TimeZoneInformation' 'RealTimeIsUniversal' 1) -eq 'ok'

    try {
        $override = Get-WinUILanguageOverride
        $langs = @(Get-WinUserLanguageList)
        $regionMatches = $true
        if ($settings.country) {
            $location = Get-WinHomeLocation
            $region = [Globalization.RegionInfo]::new($settings.country)
            $regionMatches = $location.GeoId -eq $region.GeoId
        }
        $result.locale = (Get-WinSystemLocale).Name -eq 'en-US' -and (Get-UICulture).Name -eq 'en-US' -and
            (!$override -or $override.Name -eq 'en-US') -and (Get-Culture).Name -eq 'en-US' -and
            $langs.Count -eq 1 -and $langs[0].LanguageTag -eq 'en-US' -and
            (@($langs[0].InputMethodTips) -join ',') -eq '0409:00000409' -and $regionMatches
    } catch {}
    function BrowserPolicy {
        $complete = $true
        $flags = '(?i)(?:^|\s|")--(?:accept-lang|user-agent(?:-metadata)?|load-extension|disable-extensions-except)(?:=|\s|"|$)'
        try {
            $names = @('chrome.exe', 'msedge.exe', 'brave.exe', 'firefox.exe', 'chromium.exe')
            $filter = ($names | ForEach-Object { "Name='$_'" }) -join ' OR '
            $browsers = @(Get-CimInstance -ClassName Win32_Process -Filter $filter)
            foreach ($browser in $browsers) {
                if (!$browser.CommandLine) { $complete = $false }
                elseif ($browser.CommandLine -match $flags) { return $false }
            }
        } catch { $complete = $false }

        try {
            $launcher = New-Object -ComObject WScript.Shell
            $folders = @('DesktopDirectory', 'CommonDesktopDirectory', 'StartMenu', 'CommonStartMenu' |
                ForEach-Object { [Environment]::GetFolderPath($_) } | Select-Object -Unique)
            $pending = [Collections.Generic.Queue[string]]::new()
            foreach ($folder in $folders) {
                if (!$folder -or $folder -notmatch '^[A-Za-z]:\\') { $complete = $false; continue }
                $pending.Enqueue($folder)
            }
            $examined = 0
            while ($pending.Count -and $examined -lt 300) {
                foreach ($entry in Get-ChildItem -LiteralPath ($pending.Dequeue()) -Force) {
                    $examined++
                    if ($examined -gt 300) { break }
                    if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { $complete = $false; continue }
                    if ($entry.PSIsContainer) { $pending.Enqueue($entry.FullName); continue }
                    if ($entry.Extension -in @('.cmd', '.bat', '.ps1', '.vbs', '.js') -and
                        $entry.BaseName -match 'Chrome|Chromium|Edge|Brave|Firefox') {
                        if ($entry.Length -le 65536 -and [IO.File]::ReadAllText($entry.FullName) -match $flags) {
                            return $false
                        }
                        $complete = $false
                    }
                    if ($entry.Extension -ne '.lnk') { continue }
                    $link = $launcher.CreateShortcut($entry.FullName)
                    $name = [IO.Path]::GetFileName($link.TargetPath)
                    if ($name -in $names -and $link.Arguments -match $flags) { return $false }
                    if ($name -notin $names -and
                        ($entry.BaseName -match 'Chrome|Chromium|Edge|Brave|Firefox' -or
                         $link.Arguments -match '(?i)(chrome|msedge|brave|firefox|chromium)\.exe')) {
                        $complete = $false
                        if ($link.Arguments -match $flags) { return $false }
                    }
                }
            }
            if ($pending.Count -or $examined -ge 300) { $complete = $false }
        } catch { $complete = $false }

        foreach ($hive in @('HKLM:', 'HKCU:')) {
            foreach ($vendor in @('Google\Chrome','Microsoft\Edge','BraveSoftware\Brave','Chromium','Mozilla\Firefox')) {
                $policyPath = $hive + '\SOFTWARE\Policies\' + $vendor
                try { $key = Get-Item -LiteralPath $policyPath -ErrorAction Stop }
                catch [System.Management.Automation.ItemNotFoundException] { continue }
                catch { $complete = $false; continue }
                try {
                    foreach ($name in @('ExtensionInstallForcelist', 'Extensions\Install')) {
                        $forced = $key.OpenSubKey($name)
                        if ($forced) {
                            if ($forced.ValueCount -gt 0 -or $forced.SubKeyCount -gt 0) { return $false }
                        }
                    }
                    $extensionSettings = $key.GetValue('ExtensionSettings')
                    if ($extensionSettings -match '"installation_mode"\s*:\s*"(force_installed|normal_installed)"') {
                        return $false
                    }
                    if ($extensionSettings -or $key.OpenSubKey('ExtensionSettings')) { $complete = $false }
                } catch { $complete = $false }
            }
        }
        if ($complete) { return $true }
        return $null
    }
    $result.browsers = BrowserPolicy

    function GuestBoundary($gateway) {
        try {
            $routes = @(Get-NetRoute -PolicyStore ActiveStore)
            $interfaces = @(Get-NetIPInterface -PolicyStore ActiveStore | Where-Object {
                $_.ConnectionState -eq 'Connected' -and $_.InterfaceIndex -ne 1
            })
            if (!$interfaces.Count) { return 'unknown' }
            $activeIf = @($interfaces | Select-Object -ExpandProperty InterfaceIndex -Unique)
            $connectionProfiles = @(Get-NetConnectionProfile | Where-Object { $_.InterfaceIndex -in $activeIf })
            if (@($connectionProfiles.InterfaceIndex | Select-Object -Unique).Count -ne $activeIf.Count) { return 'unknown' }
            $profileNames = @($connectionProfiles | ForEach-Object {
                if ($_.NetworkCategory -eq 'DomainAuthenticated') { 'Domain' } else { [string]$_.NetworkCategory }
            } | Select-Object -Unique)
            $profiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore | Where-Object { $_.Name -in $profileNames })
            if (!$profiles.Count -or $profiles.Count -ne $profileNames.Count) { return 'unknown' }
            if (@($profiles | Where-Object { $_.Enabled -eq 'False' -or $_.DefaultOutboundAction -in @('Allow', 'NotConfigured') }).Count) {
                return 'unsafe'
            }
            if (@($profiles | Where-Object { $_.Enabled -ne 'True' -or $_.DefaultOutboundAction -ne 'Block' }).Count) {
                return 'unknown'
            }
            $allows = @(Get-NetFirewallRule -PolicyStore ActiveStore -Enabled True -Direction Outbound -Action Allow |
                Where-Object {
                    $ruleProfiles = ([string]$_.Profile) -split ',\s*'
                    'Any' -in $ruleProfiles -or @($ruleProfiles | Where-Object { $_ -in $profileNames }).Count
                })
            if ($allows.Count) {
                $filters = @($allows | Get-NetFirewallAddressFilter)
                if ($filters.Count -ne $allows.Count) { return 'unknown' }
                foreach ($filter in $filters) {
                    if (!$filter.RemoteAddress) { return 'unknown' }
                    if (@($filter.RemoteAddress | Where-Object {
                        $_ -notin @($gateway, '127.0.0.1', '::1', ($gateway + '/32'), ($gateway + '/128'))
                    }).Count) { return 'unsafe' }
                }
            }
            if (!$gateway -or !$routes.Count) { return 'unknown' }
            $routes = @($routes | Where-Object { $_.InterfaceIndex -in $activeIf })
            $defaults = @($routes | Where-Object { $_.DestinationPrefix -in @('0.0.0.0/0', '::/0') })
            if (@($defaults | Where-Object { $_.NextHop -ne $gateway }).Count) { return 'unsafe' }
            $dns = @(Get-DnsClientServerAddress | Where-Object { $_.InterfaceIndex -in $activeIf } |
                ForEach-Object { $_.ServerAddresses } | Where-Object { $_ })
            if (@($dns | Where-Object { $_ -ne $gateway }).Count) { return 'unsafe' }
            $bindings = @(Get-NetAdapterBinding -ComponentID ms_tcpip6 | Where-Object Enabled)
            $up = @(Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and $_.ifIndex -in $activeIf })
            $v6Adapters = @($up | Where-Object { $_.Name -in $bindings.Name })
            $v6Routes = @($routes | Where-Object { $_.AddressFamily -eq 'IPv6' })
            $v6Tunnel = @($defaults | Where-Object { $_.DestinationPrefix -eq '::/0' -and $_.NextHop -eq $gateway })
            $routedElsewhere = @($routes | Where-Object {
                $_.NextHop -notin @('0.0.0.0', '::', $gateway)
            })
            if ($routedElsewhere.Count) { return 'unsafe' }
            if (!$dns.Count -or !$up.Count -or $up.Count -ne $activeIf.Count) { return 'unknown' }
            if (($v6Adapters.Count -or $v6Routes.Count) -and !$v6Tunnel.Count) { return 'unknown' }
            if (!(Get-Service -Name MpsSvc | Where-Object Status -eq 'Running')) { return 'unknown' }
            return 'isolated'
        } catch { return 'unknown' }
    }
    $result.boundary = GuestBoundary $settings.gateway
    try {
        $cards = @(Get-CimInstance -ClassName Win32_PnPEntity -Filter "PNPClass='Display' OR PNPClass='ComputeAccelerator'" -ErrorAction Stop |
            Where-Object {
                ($_.PNPDeviceID -like 'VMBUS\*' -or $_.PNPDeviceID -like 'PCI\*') -and
                $_.PNPDeviceID -notlike 'PCI\VEN_1414&DEV_008C*' -and
                $_.Name -notmatch 'Microsoft Basic|Hyper-V Video|Remote Display|GDI Generic|BasicDisplay'
            })
        if (!$cards.Count) { $result.gpu_device = 'missing' }
        elseif (@($cards | Where-Object {
            $null -eq $_.ConfigManagerErrorCode -or $_.ConfigManagerErrorCode -ne 0
        }).Count) { $result.gpu_device = 'error' }
        else {
            # GPU-PV binds an inbox proxy while the vendor package lives in HostDriverStore.
            $packages = Join-Path ([Environment]::SystemDirectory) 'HostDriverStore\FileRepository\*\*.inf'
            $hasPackage = @(Get-ChildItem -Path $packages -File -ErrorAction SilentlyContinue |
                Where-Object { $_.Name -notmatch '^(basicdisplay|basicrender|wvmbusvideo|rdpidd)\.inf$' }).Count -gt 0
            $verified = @(Get-CimInstance -ClassName Win32_PnPSignedDriver -ErrorAction Stop |
                Where-Object {
                    if ($_.DeviceID -notin @($cards.PNPDeviceID)) { return $false }
                    if ($_.DeviceID -like 'PCI\VEN_1414&DEV_008E*') {
                        return $_.InfName -ieq 'vrd.inf' -and $_.DriverProviderName -eq 'Microsoft' -and $hasPackage
                    }
                    if ($_.DeviceID -like 'PCI\VEN_1414&DEV_008A*') {
                        return $_.InfName -ieq 'vca.inf' -and $_.DriverProviderName -eq 'Microsoft' -and $hasPackage
                    }
                    ![string]::IsNullOrWhiteSpace($_.DriverVersion) -and
                    ![string]::IsNullOrWhiteSpace($_.DriverProviderName) -and
                    $_.DriverProviderName -ne 'Microsoft' -and
                    $_.InfName -notin @('vrd.inf', 'vca.inf', 'basicdisplay.inf', 'basicrender.inf', 'wvmbusvideo.inf', 'rdpidd.inf')
                } | Select-Object -ExpandProperty DeviceID)
            if (!@($cards | Where-Object { $_.PNPDeviceID -notin $verified }).Count) {
                $result.gpu_device = 'ready'
            }
        }
    } catch {}
    return $result
}

$worker = [powershell]::Create()
$sessionWork = {
    param($vmId, $guestCredential, $probe, $settings)
    $ErrorActionPreference = 'Stop'
    $session = $null
    try {
        $session = New-PSSession -VMId $vmId -Credential $guestCredential
        $before = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $data = Invoke-Command -Session $session -ScriptBlock $probe -ArgumentList $settings
        $after = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
        if ($data -is [Collections.IDictionary] -and $data.Contains('utc_ms') -and
            [Math]::Abs(($after - $before) - $clock.ElapsedMilliseconds) -le 1000) {
            if ($data.utc_ms -lt ($before - 5000) -or $data.utc_ms -gt ($after + 5000)) {
                $data.clock = $false
            } elseif ($data.utc_ms -ge ($after - 5000) -and $data.utc_ms -le ($before + 5000)) {
                $data.clock = $true
            }
            $data.Remove('utc_ms')
        }
        if ($data -is [Collections.IDictionary]) { $data | ConvertTo-Json -Compress }
    } finally {
        if ($session) { Remove-PSSession -Session $session -ErrorAction SilentlyContinue }
    }
}
$null = $worker.AddScript($sessionWork.ToString()).AddArgument($vm.Id).AddArgument($credential).AddArgument($guestScript).AddArgument($inputData)
$timeoutMs = 6500
$pending = $worker.BeginInvoke()
if (!$pending.AsyncWaitHandle.WaitOne($timeoutMs)) {
    # The supervising Job Object enforces the outer wall deadline even if stop stalls.
    $null = $worker.BeginStop($null, $null)
    exit 1
}
try {
    $output = $worker.EndInvoke($pending)
    if (!$worker.HadErrors) { $output }
} finally { $worker.Dispose() }
"""


@dataclass(frozen=True)
class AuditBinding:
    catalog: dict
    base: Path
    demo: bool
    revision: int

    @classmethod
    def from_store(cls, store):
        # ConfigStore replaces its validated document at commit. Audit readers share
        # that immutable snapshot, never the writer lock or an uncommitted candidate.
        with store._lock:
            source = store._source
            document = store._document
            legacy = document["schema_version"] == "1.1"
            catalog = _promote(document) if legacy else document
            return cls(catalog, source.parent, source == store._example, 0 if legacy else catalog["topology_revision"])

    def select(self, profile_id, revision):
        if revision != self.revision:
            raise changed()
        for profile in self.catalog["profiles"]:
            if profile["id"] == profile_id:
                return profile
        raise BackendError("NOT_FOUND", "The profile was not found.")

    def same_topology(self, other):
        if self.catalog is other.catalog and self.demo == other.demo and self.base == other.base:
            return True
        if ((self.revision, self.base, self.demo, self.catalog["active_profile_id"])
                != (other.revision, other.base, other.demo, other.catalog["active_profile_id"])):
            return False
        if self.revision:
            return True
        return _topology(self.catalog["profiles"][0]) == _topology(other.catalog["profiles"][0])


def changed():
    return BackendError("PROFILE_CHANGED", "The profile binding changed. Refresh and try again.")


class AuditOperation(TraceCancellation):
    def __init__(self, *, audit_id=None):
        super().__init__()
        self.audit_id = audit_id or uuid4().hex
        self.lock = Lock()
        self.job = None
        self.expires = monotonic() + 30
        self.reason = None
        self.done = Event()
        self.results = {}
        self.worker = None
        self.released = False

    @property
    def retired(self):
        with self.lock:
            return self.released and (self.worker is None or not self.worker.is_alive())

    def release(self):
        with self.lock:
            self.released = True

    def cancel(self, reason="AUDIT_CANCELLED"):
        with self.lock:
            if self.reason is not None and reason != "PROFILE_CHANGED":
                return
            self.reason = reason
            super().cancel()
            if self.job:
                self.job.close()
            self.done.set()

    def deadline(self):
        if self() or monotonic() >= self.expires:
            raise TimeoutError
        return min(self.expires, monotonic() + 8)

    def record(self, check, code):
        with self.lock:
            if not self() and monotonic() < self.expires:
                self.results[check] = code

    def run(self, inspect):
        failed = False

        def work():
            nonlocal failed
            try:
                inspect()
            except Exception:
                with self.lock:
                    failed = True
            finally:
                self.done.set()

        with self.lock:
            self.worker = Thread(target=work, name="studio-isolation-audit", daemon=True)
            self.worker.start()
        if not self.done.wait(max(0, self.expires - monotonic())):
            self.cancel("DEADLINE")
        with self.lock:
            reason = self.reason
            codes = self.results.copy()
            incomplete = failed
        if reason is None:
            self.worker.join()
        if reason == "PROFILE_CHANGED":
            raise changed()
        if reason == "AUDIT_CANCELLED":
            raise BackendError("AUDIT_CANCELLED", "The isolation audit was cancelled.")
        if incomplete and reason != "DEADLINE":
            raise BackendError("AUDIT_UNAVAILABLE", "The isolation audit could not complete.")
        return report(codes, default="DEADLINE", audit_id=self.audit_id)


def report(codes=None, *, default="DEMO", audit_id=None):
    checks = []
    for check in CHECKS:
        code = (codes or {}).get(check, default)
        status, summary = RESULTS[code]
        checks.append({"check": check, "status": status, "code": code, "summary": summary})
    return {"audit_id": audit_id or uuid4().hex, "checks": checks}


def _read_signal(read):
    try:
        result = json.loads(read())
        return result if isinstance(result, dict) else {}
    except (BackendError, ImportError, OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return {}


def _native_policy(native, operation):
    try:
        interop = native.with_name("MSTSCLib.dll")
        reject_reparse_chain(native)
        reject_reparse_chain(interop)
        if native.is_file() and interop.is_file():
            code = audit_powershell(NATIVE_POLICY, {"STUDIO_NATIVE_DLL": str(native)},
                                    operation=operation, deadline=operation.deadline()).strip()
            return {"locked": True, "unlocked": False}.get(code)
    except (BackendError, ImportError, OSError, ValueError, subprocess.SubprocessError):
        return None


def _uniqueness(binding, operation):
    profiles, resolved = binding.catalog["profiles"], {}
    inventory = None
    try:
        inventory = HyperVAdapter.inventory(operation=operation, deadline=operation.deadline())
        for item in profiles:
            try:
                resolved[item["id"]] = HyperVAdapter(item["vm"]).resolve(inventory)
            except BackendError:
                continue
    except (BackendError, ImportError, OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        warnings = _catalog_collisions(profiles, binding.base, resolved)
    except BackendError:
        code = "CATALOG_COLLISION"
    else:
        if len(warnings) == 2:
            code = "CATALOG_SHARED_GATEWAY_SUBNET"
        elif "Restarting a shared gateway affects its profiles." in warnings:
            code = "CATALOG_SHARED_GATEWAY"
        elif warnings:
            code = "CATALOG_SHARED_SUBNET"
        else:
            code = "CATALOG_UNIQUE" if len(resolved) == len(profiles) else "CATALOG_UNVERIFIED"
    operation.record("profile_uniqueness", code)
    return inventory


DOCUMENTATION_NETWORKS = tuple(map(ipaddress.ip_network, (
    "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32",
)))
EXAMPLE_VM_ALIASES = frozenset(("example vm", "claude-sandbox-vm", "workstation-01", "claudeuser"))

EXAMPLE_ALIAS = re.compile(
    r"(?i)^(?:example|demo|placeholder|changeme|your[-_ ]+(?:vm|user|host|account))"
    r"(?:[-_ ].*|\.(?:com|net|org)|$)"
)


def _example(value, *, exit_address=False):
    if not value:
        return False
    value = value.rstrip(".")
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return bool(value.casefold() in EXAMPLE_VM_ALIASES or EXAMPLE_ALIAS.match(value) or value.lower().endswith(
            (".example", ".invalid", ".test", ".example.com", ".example.net", ".example.org")
        ))
    if any(address in network for network in DOCUMENTATION_NETWORKS):
        return True
    return exit_address and not address.is_global


def _placeholders(profile, installed, base):
    vm, identity, network, bridge = (profile[key] for key in ("vm", "identity", "network", "bridge"))
    if (any(_example(value) for value in (
            vm["vm_name"], vm["rdp"]["host"], identity["guest_computer_name"], identity["guest_username"],
            profile["account_label"], *(port["host"] for port in network["probe_ports"]),
            urlsplit(network["trace_url"]).hostname))
            or _example(network["expected_exit_ip"], exit_address=True)):
        return "PLACEHOLDER_FOUND"
    if not bridge["enabled"]:
        return "PLACEHOLDER_RDP_ONLY"
    if not bridge["locked_dir"]:
        return "BRIDGE_LEGACY"
    try:
        selected = installed(deepcopy(profile), base, strict=True, enroll=False)
    except (BackendError, KeyError, OSError, TypeError, ValueError, RecursionError):
        return "BRIDGE_UNVERIFIED"
    if selected is None:
        return "BRIDGE_UNVERIFIED"
    guest = selected["vm"]
    if any(_example(guest[key]) for key in ("name", "guest_computer_name", "guest_username")):
        return "PLACEHOLDER_FOUND"
    if ((identity["vm_id"] and guest["id"] and UUID(identity["vm_id"]) != UUID(guest["id"]))
            or (vm["vm_name"] and vm["vm_name"].casefold() != guest["name"].casefold())):
        return "BRIDGE_UNVERIFIED"
    if any(identity[key] and identity[key].casefold() != guest[key].casefold()
           for key in ("guest_computer_name", "guest_username")):
        return "BRIDGE_UNVERIFIED"
    # The installed config loader validates every populated enrolled basename.
    return "PLACEHOLDERS_CLEAR" if any(selected["guest_installation"].values()) else "BRIDGE_LEGACY"


def _verdicts(profile, native, host, guest, unavailable):
    vm, identity = profile["vm"], profile["identity"]
    rdp = vm["rdp"]
    mandatory = [guest.get(key) for key in ("drives", "capture", "timezone_policy", "keyboard")]
    optional = [guest.get(key) for key in ("camera", "pnp")]
    host_locked = (all(rdp[key] is False for key in ("redirect_drives", "redirect_timezone", "redirect_audio_capture"))
                   and not rdp["allowed_drive_letter"])
    if not host_locked or native is False or any(v in ("different", "missing") for v in mandatory) or "different" in optional:
        rdp_code = "RDP_UNSAFE"
    elif native is None:
        rdp_code = "RDP_NATIVE_UNKNOWN"
    elif mandatory != ["ok"] * len(mandatory):
        rdp_code = "RDP_GUEST_UNKNOWN"
    elif optional != ["ok"] * len(optional):
        rdp_code = "RDP_OPTIONAL_MISSING"
    else:
        rdp_code = "RDP_LOCKED"
    yield "rdp_locks", rdp_code

    locale = [guest.get("locale"), guest.get("browsers")]
    locale_code = "LOCALE_UNKNOWN"
    if any(value is False for value in locale) or guest.get("keyboard") in ("different", "missing"):
        locale_code = "LOCALE_MISMATCH"
    elif all(value is True for value in locale) and guest.get("keyboard") == "ok":
        locale_code = "LOCALE_OK"
    yield "guest_locale", locale_code if guest else unavailable

    policy = guest.get("timezone_policy")
    zone = guest.get("timezone")
    if rdp["redirect_timezone"] or zone is False or policy in ("different", "missing"):
        zone_code = "TIMEZONE_MISMATCH"
    elif zone is True and policy == "ok" and identity["expected_timezone_id"]:
        zone_code = "TIMEZONE_OK"
    else:
        zone_code = "TIMEZONE_UNKNOWN" if guest else unavailable
    yield "guest_timezone", zone_code

    clock = guest.get("clock")
    if clock is False:
        clock_code = "CLOCK_SKEW"
    else:
        sync = guest.get("w32time") is True or (
            host.get("integration_sync") is True and guest.get("guest_sync") is True)
        clock_code = "CLOCK_OK" if clock is True and sync else "CLOCK_SYNC_UNKNOWN"
    if guest.get("rtc_utc") is True:
        clock_code += "_UTC_RTC"
    yield "guest_clock", clock_code if guest else unavailable

    switches, boundary = host.get("switches"), guest.get("boundary")
    if switches == "unsafe":
        egress_code = "EGRESS_UNSAFE_SWITCH"
    elif boundary == "unsafe":
        egress_code = "EGRESS_UNSAFE_GUEST"
    elif switches == boundary == "isolated":
        egress_code = "EGRESS_OK"
    else:
        egress_code = "EGRESS_UNKNOWN"
    yield "egress_boundary", egress_code

    pins = [host.get("id_matches"), host.get("mac_matches"), guest.get("hostname")]
    if any(value is False for value in pins):
        identity_code = "IDENTITY_MISMATCH"
    elif all(value is True for value in pins) and all(identity[key] for key in ("vm_id", "static_mac", "guest_computer_name")):
        identity_code = "IDENTITY_OK"
    else:
        identity_code = "IDENTITY_UNKNOWN"
    yield "identity_drift", identity_code

    gpu = gpu_partition(host.get("gpu_partition"))["state"]
    if gpu in ("detached", "unavailable"):
        gpu_code = "GPU_NOT_ATTACHED"
    elif not guest and unavailable in ("GUEST_OFF", "GUEST_CREDENTIAL_MISSING"):
        gpu_code = unavailable
    elif gpu == "attached":
        device = guest.get("gpu_device")
        gpu_code = ("GPU_DEVICE_READY" if device == "ready" else
                    "GPU_DRIVER_ERROR" if device == "error" else
                    "GPU_DEVICE_MISSING" if device == "missing" else "GPU_UNVERIFIED")
    else:
        gpu_code = "GPU_UNVERIFIED"
    yield "gpu_acceleration", gpu_code

    dynamic = host.get("dynamic_memory")
    size = host.get("memory_assigned_mb" if dynamic else "memory_startup_mb")
    memory_code = "MEMORY_UNAVAILABLE"
    if dynamic is True and gpu in ("attached", "conflict"):
        memory_code = "GPU_MEMORY_CONFLICT"
    elif type(size) is int and size > 0:
        if dynamic is True:
            memory_code = "MEMORY_DYNAMIC_FRACTIONAL" if size % 1024 else "MEMORY_DYNAMIC"
        elif dynamic is False and size % 1024 == 0:
            memory_code = "MEMORY_FIXED"
    yield "memory_footprint", memory_code


def inspect_isolation(binding, profile, operation, installed, *, native=ROOT / "native" / "ClaudeVMNative.dll"):
    vm, identity, network = (profile[key] for key in ("vm", "identity", "network"))
    adapter = HyperVAdapter(vm)
    settings = {"vm_id": identity["vm_id"], "mac": identity["static_mac"]}
    values = {"STUDIO_AUDIT_INPUT": json.dumps(settings, ensure_ascii=True)}
    native_policy = _native_policy(native, operation)
    operation.record("placeholders", _placeholders(profile, installed, binding.base))
    inventory = _uniqueness(binding, operation)
    if inventory is not None and identity["vm_id"] and not any(
            entry["vm_id"].casefold() == identity["vm_id"].casefold() for entry in inventory):
        host = {"id_matches": False}
    else:
        host = _read_signal(lambda: adapter.audit_inspect(
            HOST_EVIDENCE, operation=operation, deadline=operation.deadline(), vm_id=identity["vm_id"], **values,
        ))
    guest, unavailable = {}, "GUEST_UNAVAILABLE"
    if host.get("running") is False:
        unavailable = "GUEST_OFF"
    elif host.get("running") is True and not vm["credential_ref"]:
        unavailable = "GUEST_CREDENTIAL_MISSING"

    # Record host/native stage verdicts incrementally before running the guest stage
    # so a guest timeout preserves already-collected host and native evidence.
    for check, code in _verdicts(profile, native_policy, host, {}, unavailable):
        if (check in ("rdp_locks", "egress_boundary", "identity_drift", "memory_footprint")
                or code == "GPU_NOT_ATTACHED" or unavailable != "GUEST_UNAVAILABLE"):
            operation.record(check, code)

    if host.get("running") is True and vm["credential_ref"] and host.get("id_matches") is not False:
        relay = next((p["host"] for p in network["probe_ports"] if p["id"] == "vm_relay"), "")
        try:
            gateway = ipaddress.ip_address(canonical_host(relay))
            relay = str(gateway) if not gateway.is_loopback and not _example(str(gateway)) else ""
        except ValueError:
            relay = ""
        settings.update(username=identity["guest_username"], host_name=identity["guest_computer_name"],
                        timezone=identity["expected_timezone_id"], country=network["expected_country"], gateway=relay)
        path = (binding.base / vm["credential_ref"]).absolute()
        try:
            reject_reparse_chain(path)
            if not path.is_file():
                unavailable = "GUEST_CREDENTIAL_MISSING"
            else:
                guest = _read_signal(lambda: adapter.audit_inspect(
                    GUEST_EVIDENCE, operation=operation, deadline=operation.deadline(), vm_id=identity["vm_id"],
                    STUDIO_AUDIT_INPUT=json.dumps(settings, ensure_ascii=True), STUDIO_CREDENTIAL_FILE=str(path),
                ))
                if guest.get("principal") is not True:
                    guest = {}
        except (OSError, ValueError):
            unavailable = "GUEST_CREDENTIAL_MISSING"

    for check, code in _verdicts(profile, native_policy, host, guest, unavailable):
        if not guest and operation():
            break
        operation.record(check, code)
    if operation():
        return
    try:
        deadline = operation.deadline()
    except TimeoutError:
        return
    trace_host = urlsplit(network["trace_url"]).hostname
    trace_code = ("TRACE_NOT_CONFIGURED" if _example(trace_host) else
                  EgressAdapter(network, binding.base).audit_route(cancelled=operation, deadline=deadline))
    operation.record("proxied_egress", trace_code)
