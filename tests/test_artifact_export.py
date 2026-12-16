import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
SOURCE = TOOLS / "ArtifactBoundary.cs"
SCRIPT = TOOLS / "Export-VmArtifact.ps1"

MOCKS = r"""
function Test-IsElevatedSession { $true }
function Resolve-ExactLocalVm {
    param([string]$VmName, [string]$VmId)
    if ($PSBoundParameters.Count -ne 1 -or !$PSBoundParameters.ContainsKey($env:SELECTOR) -or
        $PSBoundParameters[$env:SELECTOR] -ne $env:VM_VALUE) { throw 'VM_SELECTOR_INVALID' }
    [pscustomobject]@{VMId=[guid]::Empty}
}
function Enter-VmOperationLock { param($VmId) [IO.MemoryStream]::new() }
function Import-ProtectedVmCredential { param($CredentialFile) [pscredential]::Empty }
function Open-BoundedVmSession { param($VmId,$Credential) [powershell]::Create() }
function Invoke-BoundedVmCommand {
    param($Session,$ScriptBlock,$ArgumentList)
    $Session.Commands.Clear()
    [void]$Session.AddScript($ScriptBlock.ToString())
    foreach ($value in $ArgumentList) { [void]$Session.AddArgument($value) }
    $result = $Session.Invoke()
    if ($result.Count -eq 1 -and $result[0] -is [long]) {
        $length = [long]$result[0]
        Add-Member -InputObject $length -NotePropertyName PSComputerName -NotePropertyValue 'secret-guest'
        Add-Member -InputObject $length -NotePropertyName RunspaceId -NotePropertyValue 'private-runspace'
        if ($length.PSComputerName -ne 'secret-guest') { throw 'Missing metadata' }
        return $length
    }
    $result
    if ($Session.HadErrors) { throw $Session.Streams.Error[0] }
}
function Close-BoundedVmSession { param($Session) $Session.Dispose() }
$options = @{
    Profile='sample'; FileName='private.png'
    GuestDropRoot=$root; HostQuarantineDir=$q; CredentialFile="$root\private.xml"
}
$options[$env:SELECTOR] = $env:VM_VALUE
$plan = & $env:EXPORT_SCRIPT @options
if ($plan.status -ne 'dry_run' -or (Get-ChildItem -Force $q)) { throw 'Bad plan' }
& $env:EXPORT_SCRIPT @options -Apply | Out-Null
"""


@unittest.skipUnless(os.name == "nt", "Requires Windows PowerShell and NTFS")
class ArtifactExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(dir=TOOLS.parent)
        cls.addClassCleanup(temp.cleanup)
        cls.dll = Path(temp.name) / "ArtifactBoundary.dll"
        base = Path(os.environ["SystemRoot"]) / "Microsoft.NET"
        candidates = [base / arch / "v4.0.30319" / "csc.exe"
                      for arch in ("Framework64", "Framework")]
        compiler = next(p for p in candidates if p.exists())
        subprocess.run([compiler, "/nologo", "/langversion:5", "/warnaserror+",
                        "/target:library", "/out:" + str(cls.dll), SOURCE], check=True)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=self.dll.parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.q = self.root / "quarantine"
        self.q.mkdir()
        self.file = self.root / "private.png"
        self.file.write_bytes(b"abc")

    def ps(self, code, **extra):
        prelude = r"""
$ErrorActionPreference = 'Stop'
Add-Type -Path $env:BOUNDARY_DLL
$root = $env:TEST_ROOT
$q = Join-Path $root quarantine
$id = [guid]::Empty
function Assert-Rejected([scriptblock]$Action, [string]$Reason) {
    try { & $Action }
    catch {
        $why = $_.Exception.GetBaseException()
        if ($Reason -and $why.Message -ne $Reason) { throw }
        if ($why -is [IO.IOException] -or $why -is [ArgumentException]) { return }
        throw
    }
    throw 'Expected rejection'
}
"""
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", prelude + code],
            env=dict(os.environ, BOUNDARY_DLL=str(self.dll), TEST_ROOT=str(self.root),
                     EXPORT_SCRIPT=str(SCRIPT), TEMP=str(self.dll.parent),
                     TMP=str(self.dll.parent), **extra), capture_output=True, timeout=45)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))

    def reject_names(self, *names):
        self.ps("\n".join("Assert-Rejected { [ArtifactBoundary]::ValidateName('%s') }" % n
                          for n in names))

    def reject_file(self, root="$root", name="private.png", limit=100):
        self.ps("Assert-Rejected { [ArtifactBoundary+Reader]::new(%s,'%s',%d).Dispose() }"
                % (root, name, limit))

    def test_reject_parent_traversal(self):
        self.reject_names("../a.png", r"..\a.png", "a..b.zip", "d/a.png", "?.png",
                          "*.jpg", "a.exe", "a:zone.png", "\u00e9.png")

    def test_reject_drive_and_unc_paths(self):
        self.reject_names(r"C:\a.png", "C:a.png", r"\\test\share\a.png",
                          r"\\?\C:\a.png", r"\\.\a.png")

    def test_reject_reserved_device_names(self):
        self.reject_names("CON", "con.png", "PRN.zip", "aux.jpg", "nul.wav",
                          "COM1.png", "com9.mp4", "LPT1.obj", "lpt9 .glb")

    def test_reject_alternate_data_streams(self):
        Path(str(self.file) + ":zone").write_bytes(b"zone")
        self.reject_file()

    def link(self, flag, leaf, target):
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", flag, self.root / leaf, target],
                                capture_output=True)
        if not result.returncode:
            return self.root / leaf
        # Restricted Windows tokens can deny link creation. Require an actual
        # OS fixture and the specific handle check even on these runners.
        windows = Path(os.environ["SystemRoot"])
        if flag == "/J":
            fixture = windows.parent / "Documents and Settings"
            self.assertTrue(os.path.isjunction(fixture), result.stderr)
            return fixture
        for fixture in (windows / "Web").rglob("*.jpg"):
            if fixture.stat().st_nlink > 1:
                return fixture
        self.fail(result.stderr)

    def reject_junction(self, path):
        self.ps("""Assert-Rejected {
            [ArtifactBoundary+DirectoryPins]::new($env:PIN_ROOT).Dispose()
        } 'Reparse point rejected.'""", PIN_ROOT=str(path))

    def test_reject_reparse_parent(self):
        parent = self.root / "parent"
        child = parent / "child"
        child.mkdir(parents=True)
        (child / self.file.name).write_bytes(b"abc")
        self.reject_junction(self.link("/J", "alias", parent) / "child")

    def test_reject_directory_junction(self):
        self.reject_junction(self.link("/J", "alias", self.q))

    def test_reject_multi_link_file(self):
        fixture = self.link("/H", "second.png", self.file)
        self.assertGreater(fixture.stat().st_nlink, 1)
        self.ps("""Assert-Rejected {
            [ArtifactBoundary+Reader]::new($env:PIN_ROOT,$env:LEAF,1073741824).Dispose()
        } 'Invalid link count.'""", PIN_ROOT=str(fixture.parent), LEAF=fixture.name)

    def test_reject_oversized_file(self):
        self.reject_file(limit=2)

    def check_writer(self, action):
        self.ps("$w = [ArtifactBoundary+Writer]::new($q,$id,'.png',2,10)\n" + action)
        self.assertFalse(list(self.q.glob("*.part")))

    def test_reject_chunk_sequence_gap(self):
        self.check_writer("$w.WriteChunk(0,[byte[]]@(1)); "
                          "Assert-Rejected { $w.WriteChunk(2,[byte[]]@(2)) }")

    def test_reject_data_beyond_declared_length(self):
        self.check_writer("Assert-Rejected { $w.WriteChunk(0,[byte[]]@(1,2,3)) }")

    def test_preserve_existing_destination(self):
        dest = self.q / ("0" * 32 + ".png")
        dest.write_bytes(b"keep")
        self.check_writer("$w.WriteChunk(0,[byte[]]@(1,2)); Assert-Rejected { $w.Complete() }")
        self.assertEqual(dest.read_bytes(), b"keep")

    def test_abort_incomplete_transfer(self):
        self.check_writer("$w.WriteChunk(0,[byte[]]@(1)); $w.Dispose()")
        self.check_writer("Assert-Rejected { $w.Complete() }")
        self.assertFalse(list(self.q.iterdir()))

    def export(self, selector="VmName", value="test-vm"):
        (self.root / "private.xml").touch()
        self.ps(MOCKS, SELECTOR=selector, VM_VALUE=value)
        audit, = self.q.glob("*.json")
        return json.loads(audit.read_text(encoding="utf-8-sig"))

    def test_export_strips_remoting_metadata(self):
        record = self.export()
        raw = (self.q / (record["transfer_id"] + ".json")).read_text(encoding="utf-8-sig")
        self.assertIn('"bytes":3', raw)
        self.assertIs(type(record["bytes"]), int)
        self.assertEqual(record["bytes"], 3)
        self.assertNotRegex(raw, "PSComputerName|secret-guest|RunspaceId|private-runspace")

    def test_invalid_selectors(self):
        self.ps(MOCKS.split("$options[$env:SELECTOR]")[0] + """
foreach ($selector in @(@{VmName='vm'; VmId=[guid]::NewGuid()}, @{VmName='vm*'},
                        @{VmName="a`nb"}, @{VmId=[guid]::Empty}, @{VmId='bad'})) {
    try { & $env:EXPORT_SCRIPT @options @selector }
    catch {
        if ($_.Exception -is [Management.Automation.ParameterBindingException] -or
            $_.Exception.Message -eq 'An exact VM name or valid ID is required.') { continue }
        throw
    }
    throw 'Selector accepted'
}
exit 0
""")

    def test_export_by_id(self):
        record = self.export("VmId", "11111111-1111-1111-1111-111111111111")
        self.assertEqual(record["status"], "published")

    def test_quarantine_only_publication(self):
        payload = bytes(range(256)) * 4096 + b"tail"
        self.file.write_bytes(payload)
        record = self.export()
        token = record["transfer_id"]
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        self.assertEqual(sorted(p.name for p in self.q.iterdir()), [token+".json", token+".png"])
        self.assertEqual((self.q / (token+".png")).read_bytes(), payload)
        self.assertEqual(self.file.read_bytes(), payload)
        self.assertFalse((self.root / (token+".png")).exists())
        self.ps(r"""
foreach ($file in Get-ChildItem $q) {
    $acl = Get-Acl $file.FullName
    $allowed = @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value, 'S-1-5-32-544')
    if (!$acl.AreAccessRulesProtected) { throw 'Inherited permissions' }
    foreach ($rule in $acl.Access) {
        if ($rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value -notin $allowed) {
            throw 'Unexpected principal'
        }
    }
}
""")

    def test_audit_excludes_private_identity(self):
        record = self.export()
        self.assertEqual(set(record), set("operation transfer_id profile extension bytes status "
                                          "started_at completed_at".split()))
        self.assertEqual([record[k] for k in ("operation", "profile", "extension", "bytes", "status")],
                         ["artifact_pull", "sample", ".png", 3, "published"])
        self.assertNotRegex(json.dumps(record), r"private|test-vm|00000000-0000")

    def test_csharp5_compilation(self):
        self.assertTrue(self.dll.is_file())
        self.ps(r"""
if ($PSVersionTable.PSVersion.ToString(2) -ne '5.1') { throw 'Expected Windows PowerShell' }
$tokens = $errors = $null
[void][Management.Automation.Language.Parser]::ParseFile($env:EXPORT_SCRIPT,[ref]$tokens,[ref]$errors)
if ($errors.Count) { throw $errors[0] }
""")


if __name__ == "__main__":
    unittest.main()

