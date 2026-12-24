import json
import os
import shutil
import struct
import subprocess
import unittest
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from backend.common import ROOT


POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")


def _sample_payload(theme="light", color_style="apple", glass_opacity=46, glow=40, rim=48):
    return {
        "title": "ClaudeVM Studio",
        "badge": {"text": "运行中", "tone": "ok"},
        "appearance": {
            "theme": theme,
            "color_style": color_style,
            "glass_opacity": glass_opacity,
            "blur_px": 28,
            "glow_intensity": glow,
            "rim_intensity": rim,
        },
        "status_rows": [
            {"key": "虚拟机", "value": "Example VM · 运行中（4.0/12 GB）", "tone": "ok"},
            {"key": "出口", "value": "US · 203.0.113.10（已校验）", "tone": "ok"},
            {"key": "桥接", "value": "OPUS · 已登录 · 5h 28% · 周 16%", "tone": "ok"},
            {"key": "桌面", "value": "未连接", "tone": "idle"},
        ],
        "actions": [
            {"id": "restore", "label": "显示主窗口", "icon": "window", "primary": True, "danger": False, "separator_before": False},
            {"id": "network_verify", "label": "立即巡检出口", "icon": "globe", "primary": False, "danger": False, "separator_before": False},
            {"id": "bridge_refresh_quota", "label": "刷新额度状态", "icon": "sparkle", "primary": False, "danger": False, "separator_before": False},
            {"id": "exit", "label": "退出 ClaudeVM Studio", "icon": "power", "primary": False, "danger": True, "separator_before": True},
        ],
    }


class NativeTrayMenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.native_dir = ROOT / "native"
        cls.rdp_source = cls.native_dir / "NativeRdpHost.cs"
        cls.tray_source = cls.native_dir / "NativeTrayMenu.cs"
        cls.build_script = cls.native_dir / "Build-NativeRdp.ps1"
        cls.tray_code = cls.tray_source.read_text(encoding="utf-8")
        cls.build_code = cls.build_script.read_text(encoding="utf-8")

        cls._tmp = None
        cls.compiled_dll = None
        if os.name == "nt":
            framework = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Microsoft.NET" / "Framework64"
            compiler = next(framework.glob("v4.0*/csc.exe"), None)
            interop = cls.native_dir / "MSTSCLib.dll"
            if compiler is not None and interop.is_file():
                cls._tmp = TemporaryDirectory(prefix="cvm-tray-test-")
                out_dir = Path(cls._tmp.name)
                copyfile(interop, out_dir / interop.name)
                out_dll = out_dir / "ClaudeVMNative.dll"
                res = subprocess.run(
                    [
                        str(compiler),
                        "/nologo",
                        "/langversion:5",
                        "/warn:4",
                        "/warnaserror+",
                        "/target:library",
                        f"/out:{out_dll}",
                        f"/r:{interop}",
                        "/r:System.Windows.Forms.dll",
                        "/r:System.Drawing.dll",
                        str(cls.rdp_source),
                        str(cls.tray_source),
                    ],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=60,
                    shell=False,
                )
                if (res.returncode & 0xFFFFFFFF) != 0xC0000142:
                    if res.returncode != 0:
                        cls._tmp.cleanup()
                        cls._tmp = None
                        raise AssertionError("ClaudeVMNative.dll C# 5 compile failed:\n" + res.stdout + res.stderr)
                    cls.compiled_dll = out_dll

    @classmethod
    def tearDownClass(cls):
        if cls._tmp is not None:
            cls._tmp.cleanup()
            cls._tmp = None

    def _run_sta(self, script):
        if not self.compiled_dll or not POWERSHELL:
            self.skipTest("Requires Windows PowerShell and compiled ClaudeVMNative.dll")
        prelude = """
        $ErrorActionPreference = 'Stop'
        Add-Type -AssemblyName System.Drawing
        Add-Type -AssemblyName System.Windows.Forms
        $asm = [Reflection.Assembly]::LoadFrom($env:TRAY_DLL)
        """
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-STA", "-Command", prelude + script],
            env={**os.environ, "TRAY_DLL": str(self.compiled_dll)},
            capture_output=True, text=True, errors="replace", timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_extreme_numbers_and_display_string_limits(self):
        data = self._run_sta(r"""
        $parse = $asm.GetType('ClaudeVMNative.TrayJson').GetMethod('ParseModel')
        $long = ('x' * 255) + [char]::ConvertFromUtf32(0x1F600) + 'end'
        $json = '{"appearance":{"glass_opacity":9223372036854775807,"blur_px":-4294967295,' +
                '"glow_intensity":1e300,"rim_intensity":-1e300},"title":"' + $long +
                '","status_rows":[{"value":"' + ('y' * 9000) + '"}]}'
        $model = $parse.Invoke($null, @($json))
        $oversize = $parse.Invoke($null, @((' ' * 65536 + $json)))
        @{
            appearance = $model.Appearance
            title = $model.Title
            length = $model.StatusRows[0].Value.Length
            fallback = $oversize.Title
        } | ConvertTo-Json -Compress
        """)
        self.assertEqual(data["appearance"]["GlassOpacity"], 94)
        self.assertEqual(data["appearance"]["BlurPx"], 0)
        self.assertEqual(data["appearance"]["GlowIntensity"], 100)
        self.assertEqual(data["appearance"]["RimIntensity"], 0)
        self.assertEqual(data["title"], "x" * 255)
        self.assertEqual(data["length"], 256)
        self.assertEqual(data["fallback"], "ClaudeVM Studio")

    def test_animation_hit_test_uses_client_coordinates(self):
        data = self._run_sta(r"""
        [Windows.Forms.Control]::CheckForIllegalCrossThreadCalls = $true
        $menu = [ClaudeVMNative.LiquidGlassTrayMenu]::new()
        $menu.EnsureHandleCreated()
        $type = $menu.GetType()
        $flags = [Reflection.BindingFlags]'Instance,NonPublic'
        $type.GetField('_currentOffsetY', $flags).SetValue($menu, [single]10)
        $rect = $type.GetField('_layout', $flags).GetValue($menu).ActionRects[0]
        $hit = $type.GetMethod('HitTestAction', $flags)
        $top = $hit.Invoke($menu, @([Drawing.Point]::new($rect.Left, $rect.Top)))
        $below = $hit.Invoke($menu, @([Drawing.Point]::new($rect.Left, $rect.Bottom)))
        $menu.Dispose()
        @{ top = $top; below = $below } | ConvertTo-Json -Compress
        """)
        self.assertEqual(data["top"], 0)
        self.assertEqual(data["below"], -1)

    def test_worker_hides_and_disposes_on_sta(self):
        data = self._run_sta(r"""
        [Windows.Forms.Control]::CheckForIllegalCrossThreadCalls = $true
        $menu = [ClaudeVMNative.LiquidGlassTrayMenu]::new()
        $menu.EnsureHandleCreated()
        $owner = [Environment]::CurrentManagedThreadId
        $menu.add_HandleDestroyed({ $script:destroyed = [Environment]::CurrentManagedThreadId })
        $hide = [Delegate]::CreateDelegate([Action[bool]], $menu, 'HideMenu')
        $pending = $hide.BeginInvoke($false, $null, $null)
        while (!$pending.IsCompleted) { [Windows.Forms.Application]::DoEvents(); Start-Sleep -Milliseconds 5 }
        $hide.EndInvoke($pending)
        $dispose = [Delegate]::CreateDelegate([Action], $menu, 'Dispose')
        $task = [Threading.Tasks.Task]::Run($dispose)
        while (!$task.IsCompleted) { [Windows.Forms.Application]::DoEvents(); Start-Sleep -Milliseconds 5 }
        $task.Wait()
        @{
            owner = $owner
            destroyed = $script:destroyed
            disposed = $menu.IsDisposed
        } | ConvertTo-Json -Compress
        """)
        self.assertTrue(data["disposed"])
        self.assertEqual(data["destroyed"], data["owner"])

    def test_build_script_and_public_contract_hygiene(self):
        self.assertIn("NativeRdpHost.cs NativeTrayMenu.cs", self.build_code)
        self.assertIn("/langversion:5 /warn:4 /warnaserror+", self.build_code)
        for needle in (
            "namespace ClaudeVMNative",
            "public sealed class LiquidGlassTrayMenu : Form",
            "public event Action<string> ActionSelected;",
            "public void ShowMenu(string payloadJson, int anchorScreenX, int anchorScreenY)",
            "public void HideMenu(bool animate)",
            "public static void RenderPreviewPng(string payloadJson, string outputPath)",
            "public static Rectangle ComputeClampedBounds(",
            "WS_EX_LAYERED",
            "WS_EX_TOOLWINDOW",
            "WS_EX_TOPMOST",
            "UpdateLayeredWindow",
            "CreateDIBSection",
            "SPI_GETCLIENTAREAANIMATION",
        ):
            self.assertIn(needle, self.tray_code)

        # Verify GDI cleanup discipline in BlitPremultipliedLayeredWindow finally block
        blit = self.tray_code.split("private static void BlitPremultipliedLayeredWindow", 1)[1]
        finally_block = blit.split("finally", 1)[1].split("private int HitTestAction", 1)[0]
        for cleanup in ("SelectObject(memDc, oldObj)", "DeleteObject(hDib)", "DeleteDC(memDc)", "ReleaseDC(IntPtr.Zero, screenDc)"):
            self.assertIn(cleanup, finally_block)

    @unittest.skipUnless(os.name == "nt" and POWERSHELL, "Requires Windows PowerShell and .NET Framework 4.x")
    def test_clamped_bounds_across_taskbar_edges_and_multimonitor(self):
        if self.compiled_dll is None:
            self.skipTest("Requires compiled ClaudeVMNative.dll")

        ps = r"""
        $ErrorActionPreference = 'Stop'
        Add-Type -AssemblyName System.Drawing
        Add-Type -AssemblyName System.Windows.Forms
        [void][Reflection.Assembly]::LoadFrom($env:TRAY_DLL)

        function Call-Clamp($ax, $ay, $mw, $mh, $wx, $wy, $ww, $wh) {
            $wa = [Drawing.Rectangle]::new($wx, $wy, $ww, $wh)
            $r = [ClaudeVMNative.LiquidGlassTrayMenu]::ComputeClampedBounds($ax, $ay, $mw, $mh, $wa)
            return @{ x = $r.X; y = $r.Y; w = $r.Width; h = $r.Height; right = $r.Right; bottom = $r.Bottom }
        }

        $out = @{
            bottom_right = Call-Clamp 1860 1060 360 400 0 0 1920 1040
            bottom_left  = Call-Clamp 12   1060 360 400 0 0 1920 1040
            top_bar      = Call-Clamp 1700 18   360 400 0 40 1920 1040
            left_bar     = Call-Clamp 20   600  360 400 64 0 1856 1080
            right_bar    = Call-Clamp 1900 500  360 400 0 0 1856 1080
            neg_monitor  = Call-Clamp -120 1055 360 400 -1920 0 1920 1040
            upper_mon    = Call-Clamp 500  -30  360 400 0 -1080 1920 1040
            tiny_screen  = Call-Clamp 100  100  360 400 0 0 300 320
        }
        $out | ConvertTo-Json -Compress
        """
        res = subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", ps],
            env={**os.environ, "TRAY_DLL": str(self.compiled_dll)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout.strip())

        # Bottom taskbar: sits 8px above workingArea.Bottom (1040 - 400 - 8 = 632), clamped 8px from right (1920 - 360 - 8 = 1552)
        self.assertEqual(data["bottom_right"]["y"], 632)
        self.assertEqual(data["bottom_right"]["x"], 1552)
        self.assertEqual(data["bottom_left"]["x"], 8)
        self.assertEqual(data["bottom_left"]["y"], 632)

        # Top taskbar: sits 8px below workingArea.Top (40 + 8 = 48)
        self.assertEqual(data["top_bar"]["y"], 48)
        self.assertLessEqual(data["top_bar"]["right"], 1920 - 8)

        # Left taskbar: sits 8px to the right of workingArea.Left (64 + 8 = 72)
        self.assertEqual(data["left_bar"]["x"], 72)

        # Right taskbar: sits 8px to the left of workingArea.Right (1856 - 360 - 8 = 1488)
        self.assertEqual(data["right_bar"]["x"], 1488)

        # Negative multi-monitor coordinates stay strictly inside (-1920..0, 0..1040)
        self.assertGreaterEqual(data["neg_monitor"]["x"], -1920 + 8)
        self.assertLessEqual(data["neg_monitor"]["right"], -8)
        self.assertEqual(data["neg_monitor"]["y"], 632)

        self.assertGreaterEqual(data["upper_mon"]["y"], -1080 + 8)
        self.assertLessEqual(data["upper_mon"]["bottom"], -40 - 8)

        # Tiny screen fallback never throws or returns invalid dimensions
        self.assertEqual(data["tiny_screen"]["w"], 360)
        self.assertEqual(data["tiny_screen"]["h"], 400)

    @unittest.skipUnless(os.name == "nt" and POWERSHELL, "Requires Windows PowerShell and .NET Framework 4.x")
    def test_render_preview_png_all_themes_per_pixel_alpha_and_sta_lifecycle(self):
        if self.compiled_dll is None:
            self.skipTest("Requires compiled ClaudeVMNative.dll")

        with TemporaryDirectory(prefix="cvm-tray-png-") as tmp:
            tmp_dir = Path(tmp)
            specs = {
                "apple-light": _sample_payload("light", "apple", glass_opacity=46),
                "apple-dark": _sample_payload("dark", "apple", glass_opacity=46),
                "cool-light": _sample_payload("light", "cool", glass_opacity=46),
                "warm-dark": _sample_payload("dark", "warm", glass_opacity=46),
                "neutral-dark-lo": _sample_payload("dark", "neutral", glass_opacity=20),
                "neutral-dark-hi": _sample_payload("dark", "neutral", glass_opacity=90),
            }
            manifest_path = tmp_dir / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {name: {"json": json.dumps(payload, ensure_ascii=False), "out": str(tmp_dir / f"{name}.png")}
                     for name, payload in specs.items()},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            ps = r"""
            $ErrorActionPreference = 'Stop'
            Add-Type -AssemblyName System.Drawing
            Add-Type -AssemblyName System.Windows.Forms
            [void][Reflection.Assembly]::LoadFrom($env:TRAY_DLL)

            $manifest = [IO.File]::ReadAllText($env:TRAY_MANIFEST, [Text.Encoding]::UTF8) | ConvertFrom-Json
            $metrics = @{}
            foreach ($prop in $manifest.PSObject.Properties) {
                $name = $prop.Name
                $entry = $prop.Value
                [ClaudeVMNative.LiquidGlassTrayMenu]::RenderPreviewPng($entry.json, $entry.out)
                $bmp = [Drawing.Bitmap]::new($entry.out)
                try {
                    $corner = $bmp.GetPixel(1, 1)
                    $shadow = $bmp.GetPixel([int]($bmp.Width / 2), $bmp.Height - 10)
                    $bgSample = $bmp.GetPixel($bmp.Width - 34, $bmp.Height - 40)
                    $metrics[$name] = @{
                        w = $bmp.Width
                        h = $bmp.Height
                        corner_a = [int]$corner.A
                        shadow_a = [int]$shadow.A
                        bg_a = [int]$bgSample.A
                        bg_r = [int]$bgSample.R
                        bg_g = [int]$bgSample.G
                        bg_b = [int]$bgSample.B
                    }
                } finally {
                    $bmp.Dispose()
                }
            }

            # Offline STA instantiation + HideMenu + Dispose lifecycle check (never steals foreground focus)
            $menu = [ClaudeVMNative.LiquidGlassTrayMenu]::new()
            try {
                $menu.add_ActionSelected([Action[string]]{ param($id) })
                $menu.HideMenu($false)
            } finally {
                $menu.Dispose()
            }

            $metrics | ConvertTo-Json -Compress
            """
            res = subprocess.run(
                [POWERSHELL, "-NoProfile", "-NonInteractive", "-STA", "-Command", ps],
                env={**os.environ, "TRAY_DLL": str(self.compiled_dll), "TRAY_MANIFEST": str(manifest_path)},
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            metrics = json.loads(res.stdout.strip())

            for name in ("apple-light", "apple-dark", "cool-light", "warm-dark"):
                png_path = tmp_dir / f"{name}.png"
                raw = png_path.read_bytes()
                self.assertEqual(raw[:8], b"\x89PNG\r\n\x1a\n")
                # IHDR color_type == 6 (32-bit RGBA)
                _, _, bit_depth, color_type = struct.unpack(">IIBB", raw[16:26])
                self.assertEqual((bit_depth, color_type), (8, 6))

                m = metrics[name]
                self.assertGreater(m["w"], 380)
                self.assertGreater(m["h"], 360)
                # True transparent outer corner (rounded 18px ARGB layered card)
                self.assertEqual(m["corner_a"], 0, f"{name} outer corner must be transparent")
                # Soft translucent ambient drop shadow outside the bottom card rim
                self.assertGreater(m["shadow_a"], 0, f"{name} must render soft drop shadow")
                self.assertLess(m["shadow_a"], 120, f"{name} drop shadow must stay soft/translucent")
                # Frosted glass interior translucency
                self.assertGreaterEqual(m["bg_a"], 215)
                self.assertLessEqual(m["bg_a"], 252)

            # Light vs Dark luminance separation & color style tint distinction
            for light_name in ("apple-light", "cool-light"):
                m = metrics[light_name]
                self.assertGreater(m["bg_r"] + m["bg_g"] + m["bg_b"], 620)
            for dark_name in ("apple-dark", "warm-dark"):
                m = metrics[dark_name]
                self.assertLess(m["bg_r"] + m["bg_g"] + m["bg_b"], 220)

            # Warm dark has warmer red channel than blue; Apple dark has deeper blue/indigo channel than red
            self.assertGreater(metrics["warm-dark"]["bg_r"], metrics["warm-dark"]["bg_b"])
            self.assertGreater(metrics["apple-dark"]["bg_b"], metrics["apple-dark"]["bg_r"])

            # Higher glass_opacity slider produces strictly higher frosted surface alpha
            self.assertGreater(metrics["neutral-dark-hi"]["bg_a"], metrics["neutral-dark-lo"]["bg_a"])


if __name__ == "__main__":
    unittest.main()
