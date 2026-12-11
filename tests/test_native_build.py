import os
import subprocess
import unittest
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from backend.common import ROOT


class NativeBuildTests(unittest.TestCase):
    def setUp(self):
        self.source = ROOT / "native" / "NativeRdpHost.cs"
        self.code = self.source.read_text(encoding="utf-8")
        self.build = self.source.with_name("Build-NativeRdp.ps1").read_text(encoding="utf-8")

    def block(self, start, end):
        first = self.code.index(start)
        return self.code[first:self.code.index(end, first)]

    def test_native_build_uses_csharp5_and_cleans_temporary_importer_on_failure(self):
        self.assertIn("/langversion:5 /warn:4 /warnaserror+", self.build)
        importer = self.build[self.build.index("[1/3]"):self.build.index("[3/3]")]
        run, cleanup = importer.split("} finally {")
        self.assertIn(r"& .\ImportRdp.exe MSTSCLib.dll", run)
        self.assertIn(r"Remove-Item -LiteralPath '.\ImportRdp.exe'", cleanup)

    def test_fullscreen_restoration_and_cancellation(self):
        toggle = self.block("private static bool SetFullscreenInternal", "private static void RecordDiagnostics")
        self.assertIn("NativeWin32.IsIconic(hwnd)", toggle)
        self.assertIn("NativeWin32.SW_RESTORE", toggle)
        self.assertEqual(toggle.count("SetDwmFrameMargins(hwnd, 0)"), 2)
        self.assertIn("srcR = wasMaximized ? 0 : 8;", self.code)
        run = self.block("private void Run()", "public static class WindowHelper")
        self.assertLess(run.index("if (_cancelled)"), run.index("new OverlayLayerForm"))
        self.assertIn("ReleaseSpecBitmaps();", run.split("finally", 1)[1])

    def test_native_icon_teardown_and_partial_replacement(self):
        icon = self.block("public static bool SetWindowIcon", "public static void CleanupWindow")
        for suffix in ("Small", "Big"):
            self.assertLess(icon.index(f"if (h{suffix} != IntPtr.Zero)"), icon.index(f"DestroyIcon(icons.{suffix})"))
        self.assertIn("lock (_stateLock)", icon)
        cleanup = self.block("public static void CleanupWindow", "public static void SetDarkTitleBar")
        for statement in ("CancelActiveTransition(hwndId)", "lock (_stateLock)", "FullscreenStates.Remove(hwndId)",
                          "IconHandles.Remove(hwndId)", "DestroyIcon(icons.Small)", "DestroyIcon(icons.Big)"):
            self.assertIn(statement, cleanup)

    def test_gdi_capture_offsets_and_region_updates_follow_successful_win32_calls(self):
        copy = self.block("private static bool CopyWindowPixels", "private static bool PrintWindowRegion")
        self.assertIn("region.X, region.Y", copy)
        self.assertIn("ReleaseDC(hwnd, windowDc)", copy.split("finally", 1)[1])
        self.assertIn("clippedSrc.X - srcCard.X, clippedSrc.Y - srcCard.Y", self.code)
        self.assertIn("if (tmp == IntPtr.Zero) return 0;", self.code)
        for method, following, cached in (
            ("public void ApplyRoundRegion", "public void BlitDirect", "_appliedW"),
            ("private void ApplyPanelRegion", "\n    }\n}", "_appliedWidth"),
        ):
            body = self.block(method, following)
            self.assertLess(body.index("if (!NativeWin32.ApplyRoundedWindowRegion"), body.index(f"{cached} = w;"))
        region = self.block("public static bool ApplyRoundedWindowRegion", "public static bool BitmapHasNonBlackSample")
        self.assertIn("if (region == IntPtr.Zero) return false;", region)
        self.assertIn("if (SetWindowRgn(hwnd, region, redraw) != 0) return true;", region)

    def test_native_disconnect_dispose_and_drive_redirection_policy(self):
        opened = self.block("public void Open(", "public void Disconnect(")
        self.assertIn("bool redirectDrives,\n            string allowedDriveLetter)", opened)
        self.assertIn("adv.RedirectDrives = RedirectDrivesEnabled;", opened)
        self.assertNotIn("DriveCollection", opened)
        dispose = self.block("protected override void Dispose(bool disposing)", "public int ConnectionState")
        self.assertIn("try { Disconnect(); } catch", dispose)
        self.assertIn("ClearPassword();", dispose)
        self.assertIn('session.ClearTextPassword = "";', self.code)
        self.assertLess(opened.index("_client.Connect();"), opened.index("ClearPassword();"))
        detach = self.block("public Task<bool> DetachAndDispose", "protected override void Dispose")
        self.assertIn("if (InvokeRequired) throw new InvalidOperationException", detach)
        self.assertIn("new TaskCompletionSource<bool>()", detach)
        self.assertIn("new System.Windows.Forms.Timer()", detach)
        self.assertIn("Math.Max(1, timeoutMs)", detach)
        self.assertNotIn("Task.Delay", detach)
        self.assertLess(detach.index("Hide();"), detach.index("_client.Disconnect();"))
        self.assertLess(detach.index("ClearPassword();"), detach.index("_client.Disconnect();"))
        for step in ("StopDetachTimer();", "Dispose();", "completion.TrySetResult(disconnected);",
                     "completion.TrySetException(error);"):
            self.assertIn(step, detach)
        disconnected = self.block("internal void HandleDisconnected", "private void ScheduleReclip")
        self.assertIn("StopDetachTimer();", disconnected)
        self.assertIn("BeginInvoke(new MethodInvoker(delegate { FinishDetach(true); }));", disconnected)
        for step in ("StopDetachTimer();", "_client = null;", "base.Dispose(true);", "completion.TrySetResult(true);"):
            self.assertIn(step, dispose)
        disconnect = self.block("public void Disconnect(", "private void ClearPassword(")
        self.assertIn("ClearPassword();", disconnect.split("finally", 1)[1])
        erase = self.block("protected override void WndProc(ref Message m)\n        {\n            if (m.Msg == NativeWin32.WM_ERASEBKGND)\n            {\n                try", "protected override void OnHandleCreated")
        self.assertLess(erase.index("catch (COMException)"), erase.index("base.WndProc"))

    @unittest.skipUnless(os.name == "nt", "Requires Windows .NET Framework 4.x")
    def test_native_sizing_modes_keep_policy_and_guard_display_updates(self):
        source = self.code
        self.assertIn("private bool _dynamicResize = true;", source)
        self.assertIn('fixedResolution != "1920x1080" && fixedResolution != "1600x900"', source)
        self.assertIn("adv.SmartSizing = !_dynamicResize;", source)
        self.assertIn("adv.AudioCaptureRedirectionMode = RedirectAudioCaptureEnabled;", source)
        chunk = source.split("public bool ResizeSession", 1)[1]
        self.assertLess(chunk.index("if (!_dynamicResize"), chunk.index("UpdateSessionDisplaySettings"))

    def test_compiled_policy_reads_same_constants_as_open_without_constructing_host(self):
        query = self.block("public static bool HasLockedRedirectionPolicy()", "public void Open(")
        opened = self.block("public void Open(", "public void Disconnect(")
        for setting in ("RedirectDrivesEnabled", "RedirectAudioCaptureEnabled", "RedirectDevicesEnabled"):
            self.assertIn(f"private const bool {setting} = false;", self.code)
            self.assertIn(setting, query)
            self.assertIn(f"= {setting};", opened)
        self.assertNotIn("new ", query)
        self.assertNotIn("EnsureAxReady", query)

    def test_native_build_compiles_with_zero_framework_warnings(self):
        framework = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Microsoft.NET" / "Framework64"
        compiler = next(framework.glob("v4.0*/csc.exe"), None)
        interop = self.source.with_name("MSTSCLib.dll")
        if compiler is None or not interop.is_file():
            self.skipTest("Requires csc.exe and the generated MSTSCLib.dll")
        output = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parent))) / "ClaudeVMNative.dll"
        result = subprocess.run(
            [str(compiler), "/nologo", "/langversion:5", "/warn:4", "/warnaserror+", "/target:library",
             f"/out:{output}", f"/r:{interop}", "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll", str(self.source)],
            capture_output=True, text=True, errors="replace", timeout=30, shell=False,
        )
        if result.returncode & 0xFFFFFFFF == 0xC0000142:
            self.skipTest("The sandbox prevents .NET Framework csc.exe from initializing (0xC0000142)")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(output.is_file())

        from backend.adapters.windows import powershell
        from backend.isolation_audit import NATIVE_POLICY

        copyfile(interop, output.with_name(interop.name))
        result = powershell(NATIVE_POLICY, {"STUDIO_NATIVE_DLL": str(output)})
        self.assertEqual(result.strip(), "locked")
