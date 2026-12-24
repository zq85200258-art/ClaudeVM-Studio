using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Drawing.Text;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

namespace ClaudeVMNative
{
    internal static class TrayWin32
    {
        public const int WS_EX_TOPMOST = 0x00000008;
        public const int WS_EX_TOOLWINDOW = 0x00000080;
        public const int WS_EX_LAYERED = 0x00080000;

        public const int WM_ACTIVATE = 0x0006;
        public const int WM_ERASEBKGND = 0x0014;
        public const int WM_DPICHANGED = 0x02E0;
        public const int WA_INACTIVE = 0;

        public const int SW_HIDE = 0;
        public const int SW_SHOW = 5;

        public const uint SWP_NOSIZE = 0x0001;
        public const uint SWP_NOMOVE = 0x0002;
        public const uint SWP_SHOWWINDOW = 0x0040;
        public static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);

        public const byte AC_SRC_OVER = 0x00;
        public const byte AC_SRC_ALPHA = 0x01;
        public const int ULW_ALPHA = 0x00000002;
        public const uint DIB_RGB_COLORS = 0;
        public const uint SPI_GETCLIENTAREAANIMATION = 0x1042;
        private const uint MONITOR_DEFAULTTONEAREST = 2;
        private const int MDT_EFFECTIVE_DPI = 0;

        [StructLayout(LayoutKind.Sequential)]
        public struct POINT
        {
            public int X;
            public int Y;

            public POINT(int x, int y)
            {
                X = x;
                Y = y;
            }
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct SIZE
        {
            public int cx;
            public int cy;

            public SIZE(int w, int h)
            {
                cx = w;
                cy = h;
            }
        }

        [StructLayout(LayoutKind.Sequential, Pack = 1)]
        public struct BLENDFUNCTION
        {
            public byte BlendOp;
            public byte BlendFlags;
            public byte SourceConstantAlpha;
            public byte AlphaFormat;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct BITMAPINFOHEADER
        {
            public uint biSize;
            public int biWidth;
            public int biHeight;
            public ushort biPlanes;
            public ushort biBitCount;
            public uint biCompression;
            public uint biSizeImage;
            public int biXPelsPerMeter;
            public int biYPelsPerMeter;
            public uint biClrUsed;
            public uint biClrImportant;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct BITMAPINFO
        {
            public BITMAPINFOHEADER bmiHeader;
            public uint bmiColors;
        }

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool UpdateLayeredWindow(
            IntPtr hwnd,
            IntPtr hdcDst,
            ref POINT pptDst,
            ref SIZE psize,
            IntPtr hdcSrc,
            ref POINT pptSrc,
            uint crKey,
            ref BLENDFUNCTION pblend,
            int dwFlags);

        [DllImport("user32.dll")]
        public static extern IntPtr GetDC(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);

        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        public static extern bool SetWindowPos(
            IntPtr hWnd, IntPtr hWndInsertAfter, int x, int y, int cx, int cy, uint uFlags);

        [DllImport("user32.dll")]
        public static extern uint GetDpiForWindow(IntPtr hwnd);

        [DllImport("user32.dll")]
        private static extern IntPtr MonitorFromPoint(POINT point, uint flags);

        [DllImport("user32.dll")]
        private static extern IntPtr MonitorFromWindow(IntPtr hwnd, uint flags);

        [DllImport("shcore.dll")]
        private static extern int GetDpiForMonitor(IntPtr monitor, int type, out uint dpiX, out uint dpiY);

        [DllImport("user32.dll")]
        public static extern bool SystemParametersInfo(
            uint uiAction, uint uiParam, ref bool pvParam, uint fWinIni);

        [DllImport("gdi32.dll")]
        public static extern IntPtr CreateCompatibleDC(IntPtr hdc);

        [DllImport("gdi32.dll")]
        public static extern bool DeleteDC(IntPtr hdc);

        [DllImport("gdi32.dll", SetLastError = true)]
        public static extern IntPtr CreateDIBSection(
            IntPtr hdc,
            ref BITMAPINFO pbmi,
            uint iUsage,
            out IntPtr ppvBits,
            IntPtr hSection,
            uint dwOffset);

        [DllImport("gdi32.dll")]
        public static extern IntPtr SelectObject(IntPtr hdc, IntPtr hgdiobj);

        [DllImport("gdi32.dll")]
        public static extern bool DeleteObject(IntPtr hObject);

        public static bool ClientAnimationsEnabled()
        {
            try
            {
                bool enabled = true;
                if (SystemParametersInfo(SPI_GETCLIENTAREAANIMATION, 0, ref enabled, 0))
                    return enabled;
            }
            catch
            {
            }
            return true;
        }

        public static float GetDpiScale(IntPtr hwnd, Point anchor)
        {
            IntPtr monitor = MonitorFromPoint(new POINT(anchor.X, anchor.Y), MONITOR_DEFAULTTONEAREST);
            try
            {
                uint dpiX, dpiY;
                if (monitor != IntPtr.Zero && GetDpiForMonitor(monitor, MDT_EFFECTIVE_DPI, out dpiX, out dpiY) == 0
                    && dpiX >= 72u && dpiX <= 480u)
                    return dpiX / 96f;
            }
            catch (DllNotFoundException) { }
            catch (EntryPointNotFoundException) { }

            // The hidden window may still be on the previous monitor.
            try
            {
                if (hwnd != IntPtr.Zero && monitor == MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST))
                {
                    uint dpi = GetDpiForWindow(hwnd);
                    if (dpi >= 72u && dpi <= 480u)
                        return dpi / 96f;
                }
            }
            catch
            {
            }
            IntPtr screenDc = IntPtr.Zero;
            try
            {
                screenDc = GetDC(IntPtr.Zero);
                if (screenDc != IntPtr.Zero)
                {
                    using (Graphics g = Graphics.FromHdc(screenDc))
                    {
                        if (g.DpiX >= 72f && g.DpiX <= 480f)
                            return g.DpiX / 96f;
                    }
                }
            }
            catch
            {
            }
            finally
            {
                if (screenDc != IntPtr.Zero)
                    ReleaseDC(IntPtr.Zero, screenDc);
            }
            return 1.0f;
        }
    }

    internal sealed class TrayAppearanceSpec
    {
        public bool IsDark;
        public string ColorStyle = "apple";
        public int GlassOpacity = 46;
        public int BlurPx = 28;
        public int GlowIntensity = 40;
        public int RimIntensity = 48;
    }

    internal sealed class TrayStatusRowSpec
    {
        public string Key = "";
        public string Value = "";
        public string Tone = "idle";
    }

    internal sealed class TrayActionSpec
    {
        public string Id = "";
        public string Label = "";
        public string Icon = "window";
        public bool Primary;
        public bool Danger;
        public bool SeparatorBefore;
    }

    internal sealed class TrayMenuModel
    {
        public string Title = "ClaudeVM Studio";
        public string BadgeText = "\u5c31\u7eea";
        public string BadgeTone = "idle";
        public TrayAppearanceSpec Appearance = new TrayAppearanceSpec();
        public List<TrayStatusRowSpec> StatusRows = new List<TrayStatusRowSpec>();
        public List<TrayActionSpec> Actions = new List<TrayActionSpec>();
    }

    internal sealed class TrayStylePalette
    {
        public Color GradStart;
        public Color GradMid;
        public Color GradEnd;
        public Color TileFill;
        public Color Orb1;
        public Color Orb2;
        public Color Orb3;
        public Color Accent;
        public Color BrandTop;
        public Color BrandBottom;
        public Color TextPrimary;
        public Color TextSecondary;
        public Color TextTertiary;

        public static TrayStylePalette Resolve(TrayAppearanceSpec spec)
        {
            bool dark = spec.IsDark;
            string style = (spec.ColorStyle ?? "apple").Trim().ToLowerInvariant();
            TrayStylePalette p = new TrayStylePalette();

            if (!dark)
            {
                p.TextPrimary = Color.FromArgb(250, 15, 23, 42);
                p.TextSecondary = Color.FromArgb(228, 45, 55, 72);
                p.TextTertiary = Color.FromArgb(214, 88, 102, 124);

                if (style == "cool")
                {
                    p.GradStart = Color.FromArgb(238, 246, 255);
                    p.GradMid = Color.FromArgb(246, 250, 255);
                    p.GradEnd = Color.FromArgb(232, 243, 254);
                    p.TileFill = Color.FromArgb(236, 243, 253);
                    p.Orb1 = Color.FromArgb(82, 158, 248);
                    p.Orb2 = Color.FromArgb(56, 189, 248);
                    p.Orb3 = Color.FromArgb(129, 140, 248);
                    p.Accent = Color.FromArgb(0, 112, 230);
                    p.BrandTop = Color.FromArgb(75, 155, 255);
                    p.BrandBottom = Color.FromArgb(0, 106, 224);
                }
                else if (style == "warm")
                {
                    p.GradStart = Color.FromArgb(252, 248, 242);
                    p.GradMid = Color.FromArgb(249, 243, 235);
                    p.GradEnd = Color.FromArgb(244, 233, 221);
                    p.TileFill = Color.FromArgb(245, 237, 227);
                    p.Orb1 = Color.FromArgb(224, 132, 98);
                    p.Orb2 = Color.FromArgb(222, 188, 148);
                    p.Orb3 = Color.FromArgb(192, 152, 126);
                    p.Accent = Color.FromArgb(197, 99, 66);
                    p.BrandTop = Color.FromArgb(226, 139, 107);
                    p.BrandBottom = Color.FromArgb(192, 94, 61);
                }
                else if (style == "neutral")
                {
                    p.GradStart = Color.FromArgb(249, 250, 252);
                    p.GradMid = Color.FromArgb(244, 246, 249);
                    p.GradEnd = Color.FromArgb(237, 240, 245);
                    p.TileFill = Color.FromArgb(238, 241, 246);
                    p.Orb1 = Color.FromArgb(148, 163, 184);
                    p.Orb2 = Color.FromArgb(203, 213, 225);
                    p.Orb3 = Color.FromArgb(182, 178, 170);
                    p.Accent = Color.FromArgb(44, 49, 58);
                    p.BrandTop = Color.FromArgb(62, 68, 80);
                    p.BrandBottom = Color.FromArgb(31, 35, 43);
                }
                else
                {
                    // Default: Apple Soft Liquid Glass (daylight sky / pearl / warm peach)
                    p.GradStart = Color.FromArgb(241, 246, 254);
                    p.GradMid = Color.FromArgb(247, 249, 254);
                    p.GradEnd = Color.FromArgb(250, 241, 236);
                    p.TileFill = Color.FromArgb(241, 245, 251);
                    p.Orb1 = Color.FromArgb(235, 148, 118);
                    p.Orb2 = Color.FromArgb(78, 178, 245);
                    p.Orb3 = Color.FromArgb(156, 138, 242);
                    p.Accent = Color.FromArgb(207, 109, 75);
                    p.BrandTop = Color.FromArgb(235, 156, 127);
                    p.BrandBottom = Color.FromArgb(196, 97, 64);
                }
            }
            else
            {
                p.TextPrimary = Color.FromArgb(244, 243, 245, 248);
                p.TextSecondary = Color.FromArgb(206, 198, 205, 216);
                p.TextTertiary = Color.FromArgb(182, 148, 158, 174);

                if (style == "cool")
                {
                    p.GradStart = Color.FromArgb(23, 36, 56);
                    p.GradMid = Color.FromArgb(18, 29, 46);
                    p.GradEnd = Color.FromArgb(22, 39, 64);
                    p.TileFill = Color.FromArgb(13, 21, 34);
                    p.Orb1 = Color.FromArgb(64, 148, 245);
                    p.Orb2 = Color.FromArgb(56, 189, 248);
                    p.Orb3 = Color.FromArgb(120, 134, 220);
                    p.Accent = Color.FromArgb(104, 176, 255);
                    p.BrandTop = Color.FromArgb(75, 155, 255);
                    p.BrandBottom = Color.FromArgb(29, 116, 235);
                }
                else if (style == "warm")
                {
                    p.GradStart = Color.FromArgb(40, 32, 27);
                    p.GradMid = Color.FromArgb(31, 25, 21);
                    p.GradEnd = Color.FromArgb(44, 33, 27);
                    p.TileFill = Color.FromArgb(21, 17, 14);
                    p.Orb1 = Color.FromArgb(220, 130, 95);
                    p.Orb2 = Color.FromArgb(190, 154, 120);
                    p.Orb3 = Color.FromArgb(158, 120, 98);
                    p.Accent = Color.FromArgb(224, 145, 116);
                    p.BrandTop = Color.FromArgb(220, 133, 101);
                    p.BrandBottom = Color.FromArgb(181, 87, 56);
                }
                else if (style == "neutral")
                {
                    p.GradStart = Color.FromArgb(33, 37, 44);
                    p.GradMid = Color.FromArgb(25, 28, 34);
                    p.GradEnd = Color.FromArgb(35, 40, 48);
                    p.TileFill = Color.FromArgb(17, 19, 24);
                    p.Orb1 = Color.FromArgb(195, 202, 214);
                    p.Orb2 = Color.FromArgb(145, 154, 168);
                    p.Orb3 = Color.FromArgb(168, 164, 158);
                    p.Accent = Color.FromArgb(216, 220, 228);
                    p.BrandTop = Color.FromArgb(70, 76, 88);
                    p.BrandBottom = Color.FromArgb(40, 44, 52);
                }
                else
                {
                    // Default Dark: Apple Soft Liquid Glass (deep indigo / sapphire / twilight)
                    p.GradStart = Color.FromArgb(30, 38, 58);
                    p.GradMid = Color.FromArgb(21, 30, 48);
                    p.GradEnd = Color.FromArgb(31, 29, 49);
                    p.TileFill = Color.FromArgb(14, 20, 33);
                    p.Orb1 = Color.FromArgb(226, 142, 110);
                    p.Orb2 = Color.FromArgb(74, 174, 242);
                    p.Orb3 = Color.FromArgb(136, 108, 228);
                    p.Accent = Color.FromArgb(224, 146, 118);
                    p.BrandTop = Color.FromArgb(232, 156, 128);
                    p.BrandBottom = Color.FromArgb(196, 98, 66);
                }
            }
            return p;
        }

        public static void ResolveSemanticTone(string tone, bool isDark, out Color dot, out Color ink)
        {
            string t = (tone ?? "idle").Trim().ToLowerInvariant();
            if (t == "ok")
            {
                dot = isDark ? Color.FromArgb(52, 199, 89) : Color.FromArgb(34, 197, 94);
                ink = isDark ? Color.FromArgb(107, 217, 149) : Color.FromArgb(21, 128, 61);
            }
            else if (t == "warn")
            {
                dot = Color.FromArgb(234, 179, 8);
                ink = isDark ? Color.FromArgb(233, 201, 100) : Color.FromArgb(161, 98, 7);
            }
            else if (t == "danger")
            {
                dot = Color.FromArgb(239, 68, 68);
                ink = isDark ? Color.FromArgb(243, 136, 130) : Color.FromArgb(200, 30, 30);
            }
            else if (t == "info")
            {
                dot = isDark ? Color.FromArgb(59, 130, 246) : Color.FromArgb(37, 99, 235);
                ink = isDark ? Color.FromArgb(133, 187, 249) : Color.FromArgb(29, 95, 196);
            }
            else
            {
                dot = isDark ? Color.FromArgb(116, 128, 146) : Color.FromArgb(148, 163, 184);
                ink = isDark ? Color.FromArgb(166, 176, 192) : Color.FromArgb(100, 116, 139);
            }
        }
    }

    internal static class TrayJson
    {
        private const int MaxJsonLength = 64 * 1024;
        private const int MaxStringLength = 256;

        public static TrayMenuModel ParseModel(string json)
        {
            TrayMenuModel model = CreateDefaultModel();
            if (string.IsNullOrEmpty(json) || json.Length > MaxJsonLength)
                return model;

            Dictionary<string, object> root = Parse(json) as Dictionary<string, object>;
            if (root == null)
                return model;

            string title = Str(root, "title", null);
            if (!string.IsNullOrEmpty(title))
                model.Title = title;

            Dictionary<string, object> badge = Obj(root, "badge");
            if (badge != null)
            {
                model.BadgeText = Str(badge, "text", model.BadgeText);
                model.BadgeTone = Str(badge, "tone", model.BadgeTone);
            }

            Dictionary<string, object> app = Obj(root, "appearance");
            if (app != null)
            {
                string theme = Str(app, "theme", "light").Trim().ToLowerInvariant();
                model.Appearance.IsDark = (theme == "dark");
                string cs = Str(app, "color_style", "apple").Trim().ToLowerInvariant();
                if (cs == "apple" || cs == "cool" || cs == "warm" || cs == "neutral")
                    model.Appearance.ColorStyle = cs;
                model.Appearance.GlassOpacity = ClampInt(Int(app, "glass_opacity", 46), 18, 94);
                model.Appearance.BlurPx = ClampInt(Int(app, "blur_px", 28), 0, 48);
                model.Appearance.GlowIntensity = ClampInt(Int(app, "glow_intensity", 40), 0, 100);
                model.Appearance.RimIntensity = ClampInt(Int(app, "rim_intensity", 48), 0, 100);
            }

            List<object> rows = Arr(root, "status_rows");
            if (rows != null)
            {
                model.StatusRows.Clear();
                for (int i = 0; i < rows.Count && i < 8; i++)
                {
                    Dictionary<string, object> r = rows[i] as Dictionary<string, object>;
                    if (r == null) continue;
                    TrayStatusRowSpec spec = new TrayStatusRowSpec();
                    spec.Key = Str(r, "key", "");
                    spec.Value = Str(r, "value", "");
                    spec.Tone = Str(r, "tone", "idle");
                    model.StatusRows.Add(spec);
                }
            }

            List<object> actions = Arr(root, "actions");
            if (actions != null && actions.Count > 0)
            {
                model.Actions.Clear();
                for (int i = 0; i < actions.Count && i < 12; i++)
                {
                    Dictionary<string, object> a = actions[i] as Dictionary<string, object>;
                    if (a == null) continue;
                    string id = Str(a, "id", "");
                    string label = Str(a, "label", "");
                    if (string.IsNullOrEmpty(id) || string.IsNullOrEmpty(label)) continue;
                    TrayActionSpec spec = new TrayActionSpec();
                    spec.Id = id;
                    spec.Label = label;
                    spec.Icon = Str(a, "icon", "window");
                    spec.Primary = Bool(a, "primary", false);
                    spec.Danger = Bool(a, "danger", false);
                    spec.SeparatorBefore = Bool(a, "separator_before", false);
                    model.Actions.Add(spec);
                }
            }

            return model;
        }

        private static TrayMenuModel CreateDefaultModel()
        {
            TrayMenuModel m = new TrayMenuModel();
            m.Actions.Add(new TrayActionSpec { Id = "restore", Label = "\u663e\u793a\u4e3b\u7a97\u53e3", Icon = "window", Primary = true });
            m.Actions.Add(new TrayActionSpec { Id = "network_verify", Label = "\u7acb\u5373\u5de1\u68c0\u51fa\u53e3", Icon = "globe" });
            m.Actions.Add(new TrayActionSpec { Id = "bridge_refresh_quota", Label = "\u5237\u65b0\u989d\u5ea6\u72b6\u6001", Icon = "sparkle" });
            m.Actions.Add(new TrayActionSpec { Id = "exit", Label = "\u9000\u51fa ClaudeVM Studio", Icon = "power", Danger = true, SeparatorBefore = true });
            return m;
        }

        private static int ClampInt(int v, int min, int max)
        {
            return v < min ? min : (v > max ? max : v);
        }

        private static string Str(Dictionary<string, object> d, string key, string fallback)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v) || v == null) return fallback;
            string s = v as string;
            if (s == null) return fallback;
            if (s.Length <= MaxStringLength) return s;
            int length = MaxStringLength;
            if (char.IsHighSurrogate(s[length - 1])) length--;
            return s.Substring(0, length);
        }

        private static int Int(Dictionary<string, object> d, string key, int fallback)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v) || v == null) return fallback;
            if (!(v is long) && !(v is double)) return fallback;
            double value = v is long ? (long)v : (double)v;
            if (double.IsNaN(value)) return fallback;
            if (value >= int.MaxValue) return int.MaxValue;
            if (value <= int.MinValue) return int.MinValue;
            return (int)Math.Round(value);
        }

        private static bool Bool(Dictionary<string, object> d, string key, bool fallback)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v) || !(v is bool)) return fallback;
            return (bool)v;
        }

        private static Dictionary<string, object> Obj(Dictionary<string, object> d, string key)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v)) return null;
            return v as Dictionary<string, object>;
        }

        private static List<object> Arr(Dictionary<string, object> d, string key)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v)) return null;
            return v as List<object>;
        }

        private static object Parse(string text)
        {
            Parser p = new Parser(text);
            p.SkipWs();
            object val = p.ReadValue(0);
            p.SkipWs();
            return val;
        }

        private sealed class Parser
        {
            private readonly string _s;
            public int Pos;

            public Parser(string s) { _s = s; }

            public void SkipWs()
            {
                while (Pos < _s.Length)
                {
                    char c = _s[Pos];
                    if (c == ' ' || c == '\t' || c == '\r' || c == '\n') Pos++;
                    else break;
                }
            }

            public object ReadValue(int depth)
            {
                if (depth > 32 || Pos >= _s.Length) return null;
                char c = _s[Pos];
                if (c == '{') return ReadObject(depth + 1);
                if (c == '[') return ReadArray(depth + 1);
                if (c == '"') return ReadString();
                if (c == 't' && Match("true")) return true;
                if (c == 'f' && Match("false")) return false;
                if (c == 'n' && Match("null")) return null;
                if (c == '-' || (c >= '0' && c <= '9')) return ReadNumber();
                return null;
            }

            private bool Match(string literal)
            {
                if (string.CompareOrdinal(_s, Pos, literal, 0, literal.Length) != 0) return false;
                Pos += literal.Length;
                return true;
            }

            private Dictionary<string, object> ReadObject(int depth)
            {
                Dictionary<string, object> dict = new Dictionary<string, object>(StringComparer.Ordinal);
                Pos++;
                SkipWs();
                if (Pos < _s.Length && _s[Pos] == '}') { Pos++; return dict; }
                while (Pos < _s.Length)
                {
                    SkipWs();
                    if (Pos >= _s.Length || _s[Pos] != '"') break;
                    string key = ReadString();
                    SkipWs();
                    if (Pos >= _s.Length || _s[Pos] != ':') break;
                    Pos++;
                    SkipWs();
                    dict[key] = ReadValue(depth);
                    SkipWs();
                    if (Pos >= _s.Length) break;
                    char c = _s[Pos++];
                    if (c == ',') continue;
                    if (c == '}') break;
                    break;
                }
                return dict;
            }

            private List<object> ReadArray(int depth)
            {
                List<object> list = new List<object>();
                Pos++;
                SkipWs();
                if (Pos < _s.Length && _s[Pos] == ']') { Pos++; return list; }
                while (Pos < _s.Length)
                {
                    SkipWs();
                    list.Add(ReadValue(depth));
                    SkipWs();
                    if (Pos >= _s.Length) break;
                    char c = _s[Pos++];
                    if (c == ',') continue;
                    if (c == ']') break;
                    break;
                }
                return list;
            }

            private string ReadString()
            {
                Pos++;
                StringBuilder sb = new StringBuilder();
                while (Pos < _s.Length)
                {
                    char c = _s[Pos++];
                    if (c == '"') return sb.ToString();
                    if (c != '\\') { sb.Append(c); continue; }
                    if (Pos >= _s.Length) break;
                    char e = _s[Pos++];
                    switch (e)
                    {
                        case '"': sb.Append('"'); break;
                        case '\\': sb.Append('\\'); break;
                        case '/': sb.Append('/'); break;
                        case 'b': sb.Append('\b'); break;
                        case 'f': sb.Append('\f'); break;
                        case 'n': sb.Append('\n'); break;
                        case 'r': sb.Append('\r'); break;
                        case 't': sb.Append('\t'); break;
                        case 'u':
                            if (Pos + 4 <= _s.Length)
                            {
                                int code;
                                if (int.TryParse(_s.Substring(Pos, 4), NumberStyles.AllowHexSpecifier, CultureInfo.InvariantCulture, out code))
                                    sb.Append((char)code);
                                Pos += 4;
                            }
                            break;
                        default:
                            sb.Append(e);
                            break;
                    }
                }
                return sb.ToString();
            }

            private object ReadNumber()
            {
                int start = Pos;
                if (_s[Pos] == '-') Pos++;
                while (Pos < _s.Length && _s[Pos] >= '0' && _s[Pos] <= '9') Pos++;
                bool isFloat = false;
                if (Pos < _s.Length && _s[Pos] == '.')
                {
                    isFloat = true;
                    Pos++;
                    while (Pos < _s.Length && _s[Pos] >= '0' && _s[Pos] <= '9') Pos++;
                }
                if (Pos < _s.Length && (_s[Pos] == 'e' || _s[Pos] == 'E'))
                {
                    isFloat = true;
                    Pos++;
                    if (Pos < _s.Length && (_s[Pos] == '+' || _s[Pos] == '-')) Pos++;
                    while (Pos < _s.Length && _s[Pos] >= '0' && _s[Pos] <= '9') Pos++;
                }
                string tok = _s.Substring(start, Pos - start);
                if (!isFloat)
                {
                    long l;
                    if (long.TryParse(tok, NumberStyles.Integer, CultureInfo.InvariantCulture, out l)) return l;
                }
                double d;
                if (double.TryParse(tok, NumberStyles.Float, CultureInfo.InvariantCulture, out d)) return d;
                return 0L;
            }
        }
    }

    internal sealed class TrayLayoutMetrics
    {
        public float Scale;
        public int ShadowPad;
        public int CardWidth;
        public int CardHeight;
        public int TotalWidth;
        public int TotalHeight;
        public Rectangle CardRect;
        public Rectangle HeaderRect;
        public Rectangle TileRect;
        public List<Rectangle> StatusRowRects = new List<Rectangle>();
        public List<Rectangle> ActionRects = new List<Rectangle>();
        public List<int> SeparatorYs = new List<int>();

        public int S(float px)
        {
            return Math.Max(1, (int)Math.Round(px * Scale));
        }

        public static TrayLayoutMetrics Compute(TrayMenuModel model, float dpiScale)
        {
            float s = dpiScale < 0.75f ? 1.0f : (dpiScale > 3.0f ? 3.0f : dpiScale);
            TrayLayoutMetrics m = new TrayLayoutMetrics();
            m.Scale = s;
            m.ShadowPad = m.S(18f);
            m.CardWidth = m.S(340f);

            int padX = m.S(14f);
            int padTop = m.S(13f);
            int padBottom = m.S(11f);
            int headerH = m.S(26f);

            int curY = m.ShadowPad + padTop;
            m.HeaderRect = new Rectangle(m.ShadowPad + padX, curY, m.CardWidth - padX * 2, headerH);
            curY += headerH;

            if (model.StatusRows.Count > 0)
            {
                curY += m.S(10f);
                int tilePadY = m.S(8f);
                int rowH = m.S(22f);
                int tileH = tilePadY * 2 + model.StatusRows.Count * rowH;
                m.TileRect = new Rectangle(m.ShadowPad + padX, curY, m.CardWidth - padX * 2, tileH);
                int rowY = curY + tilePadY;
                int tilePadX = m.S(11f);
                for (int i = 0; i < model.StatusRows.Count; i++)
                {
                    m.StatusRowRects.Add(new Rectangle(
                        m.TileRect.X + tilePadX,
                        rowY,
                        m.TileRect.Width - tilePadX * 2,
                        rowH));
                    rowY += rowH;
                }
                curY += tileH;
            }

            if (model.Actions.Count > 0)
            {
                curY += m.S(8f);
                int actionInsetX = m.S(10f);
                int actionH = m.S(36f);
                int actionGap = m.S(2f);
                for (int i = 0; i < model.Actions.Count; i++)
                {
                    TrayActionSpec act = model.Actions[i];
                    if (act.SeparatorBefore && i > 0)
                    {
                        curY += m.S(5f);
                        m.SeparatorYs.Add(curY);
                        curY += m.S(6f);
                    }
                    else if (i > 0)
                    {
                        curY += actionGap;
                    }
                    m.ActionRects.Add(new Rectangle(
                        m.ShadowPad + actionInsetX,
                        curY,
                        m.CardWidth - actionInsetX * 2,
                        actionH));
                    curY += actionH;
                }
            }

            curY += padBottom;
            m.CardHeight = curY - m.ShadowPad;
            m.CardRect = new Rectangle(m.ShadowPad, m.ShadowPad, m.CardWidth, m.CardHeight);
            m.TotalWidth = m.CardWidth + m.ShadowPad * 2;
            m.TotalHeight = m.CardHeight + m.ShadowPad * 2;
            return m;
        }
    }

    internal static class TrayCardRenderer
    {
        public static Bitmap RenderCard(
            TrayMenuModel model,
            TrayLayoutMetrics layout,
            float hoverY,
            float hoverAlpha,
            float hoverDangerMix,
            int activeHoverIndex)
        {
            Bitmap bmp = new Bitmap(layout.TotalWidth, layout.TotalHeight, PixelFormat.Format32bppArgb);
            try
            {
                DrawCard(bmp, model, layout, hoverY, hoverAlpha, hoverDangerMix, activeHoverIndex);
                return bmp;
            }
            catch
            {
                bmp.Dispose();
                throw;
            }
        }

        private static void DrawCard(
            Bitmap bmp, TrayMenuModel model, TrayLayoutMetrics layout,
            float hoverY, float hoverAlpha, float hoverDangerMix, int activeHoverIndex)
        {
            bmp.SetResolution(96f * layout.Scale, 96f * layout.Scale);

            TrayAppearanceSpec app = model.Appearance;
            TrayStylePalette pal = TrayStylePalette.Resolve(app);

            float opNorm = (Clamp(app.GlassOpacity, 18f, 94f) - 18f) / 76f;
            float glowNorm = Clamp(app.GlowIntensity, 0f, 100f) / 100f;
            float rimNorm = Clamp(app.RimIntensity, 0f, 100f) / 100f;

            // Frosted opacity tuned for crisp legibility over arbitrary desktop wallpapers while honoring slider
            int cardAlpha = app.IsDark
                ? ClampByte(218f + opNorm * 28f)
                : ClampByte(222f + opNorm * 26f);

            float cardRadius = 18f * layout.Scale;
            RectangleF cardRect = new RectangleF(
                layout.CardRect.X, layout.CardRect.Y, layout.CardRect.Width, layout.CardRect.Height);

            using (Graphics g = Graphics.FromImage(bmp))
            {
                g.SmoothingMode = SmoothingMode.AntiAlias;
                g.PixelOffsetMode = PixelOffsetMode.HighQuality;
                g.CompositingQuality = CompositingQuality.HighQuality;
                g.InterpolationMode = InterpolationMode.HighQualityBicubic;
                g.TextRenderingHint = TextRenderingHint.AntiAlias;
                g.Clear(Color.FromArgb(0, 0, 0, 0));

                using (GraphicsPath cardPath = RoundedRect(cardRect, cardRadius))
                {
                    // 1. Multi-pass soft ambient drop shadow strictly outside cardPath (never muddies glass interior)
                    DrawAmbientShadow(g, cardRect, cardPath, cardRadius, layout.Scale, app.IsDark);

                    // 2. Frosted Liquid Glass surface + ambient refraction orbs + top milky sheen
                    GraphicsState clipState = g.Save();
                    try
                    {
                        g.SetClip(cardPath, CombineMode.Replace);
                        DrawGlassBody(g, cardRect, pal, app.IsDark, cardAlpha, glowNorm, rimNorm);
                    }
                    finally
                    {
                        g.Restore(clipState);
                    }
                    ApplySubtleOrderedDither(bmp, layout.CardRect);

                    // 3. Dual-layer outer hairline + inner top-left specular bevel
                    DrawCardSpecularRim(g, cardRect, cardPath, cardRadius, layout.Scale, app.IsDark, rimNorm);

                    // 4. Content clipped cleanly inside card
                    GraphicsState contentState = g.Save();
                    try
                    {
                        g.SetClip(cardPath, CombineMode.Replace);
                        DrawHeader(g, model, layout, pal, app.IsDark, glowNorm);
                        if (model.StatusRows.Count > 0)
                            DrawStatusTile(g, model, layout, pal, app.IsDark, opNorm, glowNorm, rimNorm);
                        if (model.Actions.Count > 0)
                            DrawActions(g, model, layout, pal, app.IsDark, rimNorm, hoverY, hoverAlpha, hoverDangerMix, activeHoverIndex);
                    }
                    finally
                    {
                        g.Restore(contentState);
                    }
                }
            }
        }

        private static void DrawAmbientShadow(
            Graphics g, RectangleF cardRect, GraphicsPath cardPath, float radius, float scale, bool isDark)
        {
            GraphicsState st = g.Save();
            try
            {
                g.SetClip(cardPath, CombineMode.Exclude);
                Color shadowBase = isDark ? Color.FromArgb(0, 0, 0) : Color.FromArgb(18, 30, 56);
                int passes = 12;
                for (int i = passes; i >= 1; i--)
                {
                    float t = i / (float)passes;
                    float spread = (0.8f + t * 13.5f) * scale;
                    float offsetY = (0.5f + t * 5.0f) * scale;
                    float falloff = (1.0f - t);
                    int alpha = isDark
                        ? ClampByte(13.5f * falloff * falloff + 1.6f)
                        : ClampByte(9.0f * falloff * falloff + 1.4f);
                    RectangleF sr = new RectangleF(
                        cardRect.X - spread,
                        cardRect.Y - spread * 0.78f + offsetY,
                        cardRect.Width + spread * 2f,
                        cardRect.Height + spread * 1.88f);
                    using (GraphicsPath sp = RoundedRect(sr, radius + spread * 0.85f))
                    using (SolidBrush sb = new SolidBrush(Color.FromArgb(alpha, shadowBase)))
                    {
                        g.FillPath(sb, sp);
                    }
                }
            }
            finally
            {
                g.Restore(st);
            }
        }

        private static void DrawGlassBody(
            Graphics g,
            RectangleF cardRect,
            TrayStylePalette pal,
            bool isDark,
            int cardAlpha,
            float glowNorm,
            float rimNorm)
        {
            RectangleF gradBounds = new RectangleF(
                cardRect.X - 1f, cardRect.Y - 1f, cardRect.Width + 2f, cardRect.Height + 2f);
            using (LinearGradientBrush bg = new LinearGradientBrush(gradBounds, Color.Transparent, Color.Transparent, 142f))
            {
                ColorBlend cb = new ColorBlend(3);
                cb.Colors = new Color[]
                {
                    Color.FromArgb(cardAlpha, pal.GradStart),
                    Color.FromArgb(cardAlpha, pal.GradMid),
                    Color.FromArgb(cardAlpha, pal.GradEnd)
                };
                cb.Positions = new float[] { 0f, 0.52f, 1f };
                bg.InterpolationColors = cb;
                g.FillRectangle(bg, cardRect);
            }

            if (glowNorm > 0.005f)
            {
                float glowPower = (float)Math.Pow(glowNorm, 0.90);
                int a1 = ClampByte((isDark ? 56f : 46f) * glowPower);
                int a2 = ClampByte((isDark ? 50f : 44f) * glowPower);
                int a3 = ClampByte((isDark ? 42f : 34f) * glowPower);

                DrawRadialOrb(g,
                    new RectangleF(cardRect.X - cardRect.Width * 0.28f, cardRect.Y - cardRect.Height * 0.24f,
                        cardRect.Width * 0.95f, cardRect.Height * 0.72f),
                    Color.FromArgb(a1, pal.Orb1));
                DrawRadialOrb(g,
                    new RectangleF(cardRect.Right - cardRect.Width * 0.68f, cardRect.Y - cardRect.Height * 0.18f,
                        cardRect.Width * 0.92f, cardRect.Height * 0.68f),
                    Color.FromArgb(a2, pal.Orb2));
                DrawRadialOrb(g,
                    new RectangleF(cardRect.X - cardRect.Width * 0.15f, cardRect.Bottom - cardRect.Height * 0.56f,
                        cardRect.Width * 0.88f, cardRect.Height * 0.72f),
                    Color.FromArgb(a3, pal.Orb3));
            }

            // Soft diagonal top optical sheen across full card (multi-stop to zero so no cutoff seam ever appears)
            int sheenTop = isDark
                ? ClampByte(6f + rimNorm * 18f)
                : ClampByte(44f + rimNorm * 56f);
            int sheenMid = isDark
                ? ClampByte(2f + rimNorm * 6f)
                : ClampByte(14f + rimNorm * 20f);
            using (LinearGradientBrush sheen = new LinearGradientBrush(gradBounds, Color.Transparent, Color.Transparent, 125f))
            {
                ColorBlend scb = new ColorBlend(4);
                scb.Colors = new Color[]
                {
                    Color.FromArgb(sheenTop, 255, 255, 255),
                    Color.FromArgb(sheenMid, 255, 255, 255),
                    Color.FromArgb(0, 255, 255, 255),
                    Color.FromArgb(0, 255, 255, 255)
                };
                scb.Positions = new float[] { 0f, 0.34f, 0.68f, 1f };
                sheen.InterpolationColors = scb;
                g.FillRectangle(sheen, cardRect);
            }
        }

        private static void DrawRadialOrb(Graphics g, RectangleF bounds, Color centerColor)
        {
            if (centerColor.A <= 0 || bounds.Width < 4f || bounds.Height < 4f) return;
            using (GraphicsPath ep = new GraphicsPath())
            {
                ep.AddEllipse(bounds);
                using (PathGradientBrush pgb = new PathGradientBrush(ep))
                {
                    Color zero = Color.FromArgb(0, centerColor.R, centerColor.G, centerColor.B);
                    Color quarter = Color.FromArgb(centerColor.A / 4, centerColor.R, centerColor.G, centerColor.B);
                    Color half = Color.FromArgb((centerColor.A * 3) / 5, centerColor.R, centerColor.G, centerColor.B);
                    ColorBlend cb = new ColorBlend(4);
                    cb.Colors = new Color[] { zero, quarter, half, centerColor };
                    cb.Positions = new float[] { 0f, 0.35f, 0.70f, 1f };
                    pgb.InterpolationColors = cb;
                    g.FillPath(pgb, ep);
                }
            }
        }

        private static void DrawCardSpecularRim(
            Graphics g,
            RectangleF cardRect,
            GraphicsPath cardPath,
            float radius,
            float scale,
            bool isDark,
            float rimNorm)
        {
            // Outer crisp hairline so light cards stand off white desktops and dark cards stand off dark wallpapers
            int outerAlpha = isDark
                ? ClampByte(58f + rimNorm * 44f)
                : ClampByte(24f + rimNorm * 24f);
            Color outerColor = isDark
                ? Color.FromArgb(outerAlpha, 0, 0, 0)
                : Color.FromArgb(outerAlpha, 15, 23, 42);
            using (Pen outerPen = new Pen(outerColor, 1f * scale))
            {
                g.DrawPath(outerPen, cardPath);
            }

            // Inner beveled specular rim (bright top-left highlight tapering toward bottom-right)
            float inset = 0.9f * scale;
            RectangleF innerRect = new RectangleF(
                cardRect.X + inset,
                cardRect.Y + inset,
                cardRect.Width - inset * 2f,
                cardRect.Height - inset * 2f);
            int topSpec = isDark
                ? ClampByte(18f + rimNorm * 105f)
                : ClampByte(110f + rimNorm * 135f);
            int midSpec = isDark
                ? ClampByte(10f + rimNorm * 48f)
                : ClampByte(58f + rimNorm * 88f);
            int botSpec = isDark
                ? ClampByte(6f + rimNorm * 24f)
                : ClampByte(24f + rimNorm * 38f);

            using (GraphicsPath innerPath = RoundedRect(innerRect, Math.Max(2f, radius - inset)))
            using (LinearGradientBrush rimBrush = new LinearGradientBrush(
                new RectangleF(innerRect.X - 1f, innerRect.Y - 1f, innerRect.Width + 2f, innerRect.Height + 2f),
                Color.Transparent, Color.Transparent, 135f))
            {
                ColorBlend cb = new ColorBlend(3);
                cb.Colors = new Color[]
                {
                    Color.FromArgb(topSpec, 255, 255, 255),
                    Color.FromArgb(midSpec, 255, 255, 255),
                    Color.FromArgb(botSpec, 255, 255, 255)
                };
                cb.Positions = new float[] { 0f, 0.48f, 1f };
                rimBrush.InterpolationColors = cb;
                using (Pen specPen = new Pen(rimBrush, 1.05f * scale))
                {
                    g.DrawPath(specPen, innerPath);
                }
            }
        }

        private static void DrawHeader(
            Graphics g,
            TrayMenuModel model,
            TrayLayoutMetrics layout,
            TrayStylePalette pal,
            bool isDark,
            float glowNorm)
        {
            float s = layout.Scale;
            Rectangle hr = layout.HeaderRect;

            // Soft Liquid Glass brand jewel (20x20, 6px radius)
            float markSize = 20f * s;
            float markY = hr.Y + (hr.Height - markSize) * 0.5f;
            RectangleF markRect = new RectangleF(hr.X, markY, markSize, markSize);
            using (GraphicsPath mp = RoundedRect(markRect, 6f * s))
            {
                if (glowNorm > 0.01f)
                {
                    RectangleF halo = new RectangleF(
                        markRect.X - 3f * s, markRect.Y - 2f * s, markRect.Width + 6f * s, markRect.Height + 6f * s);
                    DrawRadialOrb(g, halo, Color.FromArgb(ClampByte(54f * glowNorm), pal.Accent));
                }
                using (LinearGradientBrush mb = new LinearGradientBrush(markRect, pal.BrandTop, pal.BrandBottom, 145f))
                {
                    g.FillPath(mb, mp);
                }
                using (Pen rim = new Pen(Color.FromArgb(isDark ? 72 : 120, 255, 255, 255), 0.9f * s))
                {
                    g.DrawPath(rim, mp);
                }
                DrawBrandSparkGlyph(g, markRect, s);
            }

            // Status pill badge on right
            Color dotColor, badgeInk;
            TrayStylePalette.ResolveSemanticTone(model.BadgeTone, isDark, out dotColor, out badgeInk);
            string badgeText = string.IsNullOrEmpty(model.BadgeText) ? "\u5c31\u7eea" : model.BadgeText;

            using (Font badgeFont = CreateUiFont(8.4f, FontStyle.Bold, s))
            using (Font titleFont = CreateUiFont(10.4f, FontStyle.Bold, s))
            {
                SizeF badgeMeasure = g.MeasureString(badgeText, badgeFont, 300, StringFormat.GenericTypographic);
                float dotD = 6.2f * s;
                float pillPadX = 9.5f * s;
                float dotGap = 5.5f * s;
                float pillH = 22f * s;
                float pillW = Math.Min(hr.Width * 0.48f, pillPadX * 2f + dotD + dotGap + badgeMeasure.Width + 3f * s);
                RectangleF pillRect = new RectangleF(
                    hr.Right - pillW,
                    hr.Y + (hr.Height - pillH) * 0.5f,
                    pillW,
                    pillH);

                using (GraphicsPath pp = RoundedRect(pillRect, pillH * 0.5f))
                using (SolidBrush fill = new SolidBrush(Color.FromArgb(isDark ? 34 : 30, dotColor)))
                using (Pen border = new Pen(Color.FromArgb(isDark ? 68 : 54, dotColor), 1f * s))
                {
                    g.FillPath(fill, pp);
                    g.DrawPath(border, pp);
                }

                float dotX = pillRect.X + pillPadX;
                float dotY = pillRect.Y + (pillRect.Height - dotD) * 0.5f;
                DrawSemanticDot(g, dotX, dotY, dotD, dotColor, glowNorm, s);

                RectangleF badgeTextRect = new RectangleF(
                    dotX + dotD + dotGap,
                    pillRect.Y,
                    Math.Max(10f, pillRect.Right - pillPadX - (dotX + dotD + dotGap) + 2f * s),
                    pillRect.Height);
                using (StringFormat sf = CreateLineFormat(StringAlignment.Near))
                using (SolidBrush tb = new SolidBrush(badgeInk))
                {
                    g.DrawString(badgeText, badgeFont, tb, badgeTextRect, sf);
                }

                // Bold app title on left
                float titleX = markRect.Right + 8.5f * s;
                RectangleF titleRect = new RectangleF(
                    titleX,
                    hr.Y,
                    Math.Max(20f, pillRect.X - 8f * s - titleX),
                    hr.Height);
                using (StringFormat sf = CreateLineFormat(StringAlignment.Near))
                using (SolidBrush titleBrush = new SolidBrush(pal.TextPrimary))
                {
                    g.DrawString(model.Title, titleFont, titleBrush, titleRect, sf);
                }
            }
        }

        private static void DrawStatusTile(
            Graphics g,
            TrayMenuModel model,
            TrayLayoutMetrics layout,
            TrayStylePalette pal,
            bool isDark,
            float opNorm,
            float glowNorm,
            float rimNorm)
        {
            float s = layout.Scale;
            RectangleF tr = new RectangleF(
                layout.TileRect.X, layout.TileRect.Y, layout.TileRect.Width, layout.TileRect.Height);
            float tileRadius = 12f * s;

            // Softer nested sub-tile depth hierarchy (DESIGN_SYSTEM_IOS27.md section 1)
            int tileAlpha = isDark
                ? ClampByte(108f + opNorm * 46f)
                : ClampByte(138f + opNorm * 58f);
            int tileBorderAlpha = isDark
                ? ClampByte(14f + rimNorm * 30f)
                : ClampByte(12f + rimNorm * 24f);
            Color tileBorderColor = isDark
                ? Color.FromArgb(tileBorderAlpha, 255, 255, 255)
                : Color.FromArgb(tileBorderAlpha, 15, 23, 42);

            using (GraphicsPath tp = RoundedRect(tr, tileRadius))
            {
                using (SolidBrush tb = new SolidBrush(Color.FromArgb(tileAlpha, pal.TileFill)))
                {
                    g.FillPath(tb, tp);
                }
                // Subtle top inner specular highlight
                GraphicsState st = g.Save();
                try
                {
                    g.SetClip(tp, CombineMode.Intersect);
                    int innerSpec = isDark
                        ? ClampByte(6f + rimNorm * 16f)
                        : ClampByte(48f + rimNorm * 72f);
                    using (Pen topLine = new Pen(Color.FromArgb(innerSpec, 255, 255, 255), 1f * s))
                    {
                        g.DrawLine(topLine, tr.X + tileRadius * 0.6f, tr.Y + 0.8f * s, tr.Right - tileRadius * 0.6f, tr.Y + 0.8f * s);
                    }
                }
                finally
                {
                    g.Restore(st);
                }
                using (Pen bp = new Pen(tileBorderColor, 1f * s))
                {
                    g.DrawPath(bp, tp);
                }
            }

            using (Font keyFont = CreateUiFont(8.4f, FontStyle.Regular, s))
            using (Font valFont = CreateUiFont(8.4f, FontStyle.Regular, s))
            using (StringFormat sf = CreateLineFormat(StringAlignment.Near))
            using (SolidBrush keyBrush = new SolidBrush(pal.TextTertiary))
            using (SolidBrush valBrush = new SolidBrush(pal.TextPrimary))
            {
                float dotD = 6.0f * s;
                float keyOffset = 12.5f * s;
                float keyWidth = 39f * s;
                float valOffset = keyOffset + keyWidth + 3.5f * s;

                for (int i = 0; i < model.StatusRows.Count && i < layout.StatusRowRects.Count; i++)
                {
                    TrayStatusRowSpec row = model.StatusRows[i];
                    Rectangle rr = layout.StatusRowRects[i];

                    if (i > 0)
                    {
                        int divAlpha = isDark ? 14 : 13;
                        Color divColor = isDark
                            ? Color.FromArgb(divAlpha, 255, 255, 255)
                            : Color.FromArgb(divAlpha, 15, 23, 42);
                        using (Pen divPen = new Pen(divColor, 1f * s))
                        {
                            g.DrawLine(divPen, rr.X + keyOffset, rr.Y, rr.Right, rr.Y);
                        }
                    }

                    Color dotColor, toneInk;
                    TrayStylePalette.ResolveSemanticTone(row.Tone, isDark, out dotColor, out toneInk);
                    DrawSemanticDot(
                        g,
                        rr.X + 1f * s,
                        rr.Y + (rr.Height - dotD) * 0.5f,
                        dotD,
                        dotColor,
                        glowNorm * 0.85f,
                        s);

                    RectangleF keyRect = new RectangleF(rr.X + keyOffset, rr.Y, keyWidth, rr.Height);
                    RectangleF valRect = new RectangleF(
                        rr.X + valOffset,
                        rr.Y,
                        Math.Max(20f, rr.Width - valOffset),
                        rr.Height);

                    g.DrawString(row.Key, keyFont, keyBrush, keyRect, sf);
                    g.DrawString(row.Value, valFont, valBrush, valRect, sf);
                }
            }
        }

        private static void DrawActions(
            Graphics g,
            TrayMenuModel model,
            TrayLayoutMetrics layout,
            TrayStylePalette pal,
            bool isDark,
            float rimNorm,
            float hoverY,
            float hoverAlpha,
            float hoverDangerMix,
            int activeHoverIndex)
        {
            float s = layout.Scale;
            float pillRadius = 10f * s;

            // Hairline dividers before separator_before actions
            for (int i = 0; i < layout.SeparatorYs.Count; i++)
            {
                float y = layout.SeparatorYs[i];
                float x1 = layout.CardRect.X + 14f * s;
                float x2 = layout.CardRect.Right - 14f * s;
                Color sepColor = isDark
                    ? Color.FromArgb(ClampByte(18f + rimNorm * 24f), 255, 255, 255)
                    : Color.FromArgb(ClampByte(15f + rimNorm * 18f), 15, 23, 42);
                using (Pen sp = new Pen(sepColor, 1f * s))
                {
                    g.DrawLine(sp, x1, y, x2, y);
                }
            }

            // Resting soft tinted pill on primary action (fades gently when hover pill glides elsewhere)
            for (int i = 0; i < model.Actions.Count && i < layout.ActionRects.Count; i++)
            {
                if (!model.Actions[i].Primary) continue;
                Rectangle pr = layout.ActionRects[i];
                float suppress = (activeHoverIndex == i) ? Clamp(hoverAlpha, 0f, 1f) * 0.65f : 0f;
                int fillA = ClampByte((isDark ? 34f : 27f) * (1f - suppress));
                int borderA = ClampByte((isDark ? 64f : 48f) * (1f - suppress));
                if (fillA <= 1) continue;
                RectangleF prf = new RectangleF(pr.X, pr.Y, pr.Width, pr.Height);
                using (GraphicsPath pp = RoundedRect(prf, pillRadius))
                using (SolidBrush fb = new SolidBrush(Color.FromArgb(fillA, pal.Accent)))
                using (Pen bp = new Pen(Color.FromArgb(borderA, pal.Accent), 1f * s))
                {
                    g.FillPath(fb, pp);
                    g.DrawPath(bp, pp);
                }
            }

            // Smoothly gliding floating glass highlight pill
            if (hoverAlpha > 0.01f && layout.ActionRects.Count > 0)
            {
                Rectangle refRect = layout.ActionRects[0];
                RectangleF hr = new RectangleF(refRect.X, hoverY, refRect.Width, refRect.Height);
                float dm = Clamp(hoverDangerMix, 0f, 1f);
                float ha = Clamp(hoverAlpha, 0f, 1f);

                Color normalFill = isDark
                    ? BlendRgb(Color.FromArgb(255, 255, 255), pal.Accent, 0.22f)
                    : BlendRgb(Color.FromArgb(255, 255, 255), pal.Accent, 0.14f);
                int normalFillA = isDark ? 34 : 185;
                Color normalBorder = isDark
                    ? Color.FromArgb(58, 255, 255, 255)
                    : Color.FromArgb(42, pal.Accent.R, pal.Accent.G, pal.Accent.B);

                Color dangerRgb = Color.FromArgb(239, 68, 68);
                int dangerFillA = isDark ? 46 : 34;
                Color dangerBorder = Color.FromArgb(isDark ? 88 : 68, 239, 68, 68);

                Color fillRgb = BlendRgb(normalFill, dangerRgb, dm);
                int fillAlpha = ClampByte((normalFillA * (1f - dm) + dangerFillA * dm) * ha);
                Color borderCol = BlendRgba(normalBorder, dangerBorder, dm, ha);

                using (GraphicsPath hp = RoundedRect(hr, pillRadius))
                {
                    using (SolidBrush hb = new SolidBrush(Color.FromArgb(fillAlpha, fillRgb)))
                    {
                        g.FillPath(hb, hp);
                    }
                    if (!isDark && dm < 0.5f)
                    {
                        using (Pen innerWhite = new Pen(Color.FromArgb(ClampByte(150f * ha * (1f - dm)), 255, 255, 255), 1f * s))
                        {
                            g.DrawPath(innerWhite, hp);
                        }
                    }
                    using (Pen bp = new Pen(borderCol, 1f * s))
                    {
                        g.DrawPath(bp, hp);
                    }
                }
            }

            // Icons + labels + subtle primary chevron
            using (Font regularFont = CreateUiFont(9.4f, FontStyle.Regular, s))
            using (Font primaryFont = CreateUiFont(9.4f, FontStyle.Bold, s))
            using (StringFormat sf = CreateLineFormat(StringAlignment.Near))
            {
                Color dangerInk = isDark ? Color.FromArgb(245, 138, 132) : Color.FromArgb(204, 34, 34);
                for (int i = 0; i < model.Actions.Count && i < layout.ActionRects.Count; i++)
                {
                    TrayActionSpec act = model.Actions[i];
                    Rectangle ar = layout.ActionRects[i];
                    bool hovered = (i == activeHoverIndex && hoverAlpha > 0.35f);

                    Color iconColor;
                    Color textColor;
                    if (act.Danger)
                    {
                        iconColor = dangerInk;
                        textColor = dangerInk;
                    }
                    else if (act.Primary)
                    {
                        iconColor = pal.Accent;
                        textColor = pal.TextPrimary;
                    }
                    else
                    {
                        iconColor = hovered ? pal.Accent : pal.TextSecondary;
                        textColor = hovered ? pal.TextPrimary : pal.TextPrimary;
                    }

                    float iconBox = 16f * s;
                    RectangleF iconRect = new RectangleF(
                        ar.X + 11f * s,
                        ar.Y + (ar.Height - iconBox) * 0.5f,
                        iconBox,
                        iconBox);
                    DrawActionVectorIcon(g, act.Icon, iconRect, iconColor, s);

                    float textLeft = iconRect.Right + 10.5f * s;
                    float rightReserve = act.Primary ? 22f * s : 10f * s;
                    RectangleF textRect = new RectangleF(
                        textLeft,
                        ar.Y,
                        Math.Max(20f, ar.Right - rightReserve - textLeft),
                        ar.Height);
                    using (SolidBrush tb = new SolidBrush(textColor))
                    {
                        g.DrawString(act.Label, act.Primary ? primaryFont : regularFont, tb, textRect, sf);
                    }

                    if (act.Primary)
                    {
                        float cx = ar.Right - 13f * s;
                        float cy = ar.Y + ar.Height * 0.5f;
                        float ch = 3.4f * s;
                        using (Pen cp = new Pen(Color.FromArgb(hovered ? 210 : 145, pal.Accent), 1.5f * s))
                        {
                            cp.StartCap = LineCap.Round;
                            cp.EndCap = LineCap.Round;
                            cp.LineJoin = LineJoin.Round;
                            g.DrawLines(cp, new PointF[]
                            {
                                new PointF(cx - ch * 0.55f, cy - ch),
                                new PointF(cx + ch * 0.55f, cy),
                                new PointF(cx - ch * 0.55f, cy + ch)
                            });
                        }
                    }
                }
            }
        }

        private static void DrawSemanticDot(
            Graphics g, float x, float y, float diameter, Color dotColor, float glowNorm, float scale)
        {
            if (glowNorm > 0.01f)
            {
                float haloPad = (2.2f + glowNorm * 3.8f) * scale;
                RectangleF halo = new RectangleF(
                    x - haloPad, y - haloPad, diameter + haloPad * 2f, diameter + haloPad * 2f);
                DrawRadialOrb(g, halo, Color.FromArgb(ClampByte((34f + glowNorm * 78f)), dotColor));
            }
            using (SolidBrush db = new SolidBrush(dotColor))
            {
                g.FillEllipse(db, x, y, diameter, diameter);
            }
            // Tiny top-left specular catchlight on dot
            using (SolidBrush hl = new SolidBrush(Color.FromArgb(115, 255, 255, 255)))
            {
                g.FillEllipse(hl, x + diameter * 0.18f, y + diameter * 0.14f, diameter * 0.34f, diameter * 0.34f);
            }
        }

        private static void DrawBrandSparkGlyph(Graphics g, RectangleF r, float scale)
        {
            float cx = r.X + r.Width * 0.5f;
            float cy = r.Y + r.Height * 0.5f;
            float rad = r.Width * 0.29f;
            using (GraphicsPath sp = CreateFourPointStar(cx, cy, rad, rad * 0.34f))
            using (SolidBrush wb = new SolidBrush(Color.FromArgb(246, 255, 255, 255)))
            {
                g.FillPath(wb, sp);
            }
        }

        private static void DrawActionVectorIcon(Graphics g, string iconName, RectangleF r, Color color, float scale)
        {
            string kind = (iconName ?? "window").Trim().ToLowerInvariant();
            float stroke = 1.55f * scale;
            using (Pen pen = new Pen(color, stroke))
            {
                pen.StartCap = LineCap.Round;
                pen.EndCap = LineCap.Round;
                pen.LineJoin = LineJoin.Round;

                if (kind == "window")
                {
                    RectangleF wr = new RectangleF(
                        r.X + r.Width * 0.08f,
                        r.Y + r.Height * 0.14f,
                        r.Width * 0.84f,
                        r.Height * 0.72f);
                    using (GraphicsPath wp = RoundedRect(wr, 2.6f * scale))
                    {
                        g.DrawPath(pen, wp);
                    }
                    float barY = wr.Y + wr.Height * 0.33f;
                    g.DrawLine(pen, wr.X + 1f * scale, barY, wr.Right - 1f * scale, barY);
                    float sideX = wr.X + wr.Width * 0.32f;
                    g.DrawLine(pen, sideX, barY, sideX, wr.Bottom - 0.8f * scale);
                }
                else if (kind == "globe")
                {
                    RectangleF gr = new RectangleF(
                        r.X + r.Width * 0.10f,
                        r.Y + r.Height * 0.10f,
                        r.Width * 0.80f,
                        r.Height * 0.80f);
                    g.DrawEllipse(pen, gr);
                    RectangleF meridian = new RectangleF(
                        gr.X + gr.Width * 0.27f,
                        gr.Y,
                        gr.Width * 0.46f,
                        gr.Height);
                    g.DrawEllipse(pen, meridian);
                    float eqY = gr.Y + gr.Height * 0.50f;
                    g.DrawLine(pen, gr.X + 0.6f * scale, eqY, gr.Right - 0.6f * scale, eqY);
                }
                else if (kind == "sparkle")
                {
                    float cx = r.X + r.Width * 0.44f;
                    float cy = r.Y + r.Height * 0.54f;
                    float outerR = r.Width * 0.38f;
                    using (GraphicsPath star = CreateFourPointStar(cx, cy, outerR, outerR * 0.32f))
                    {
                        g.DrawPath(pen, star);
                    }
                    float sx = r.X + r.Width * 0.80f;
                    float sy = r.Y + r.Height * 0.22f;
                    float sr = r.Width * 0.14f;
                    g.DrawLine(pen, sx - sr, sy, sx + sr, sy);
                    g.DrawLine(pen, sx, sy - sr, sx, sy + sr);
                }
                else if (kind == "power")
                {
                    RectangleF pr = new RectangleF(
                        r.X + r.Width * 0.15f,
                        r.Y + r.Height * 0.19f,
                        r.Width * 0.70f,
                        r.Height * 0.68f);
                    g.DrawArc(pen, pr, -52f, 284f);
                    float cx = r.X + r.Width * 0.50f;
                    g.DrawLine(pen, cx, r.Y + r.Height * 0.10f, cx, r.Y + r.Height * 0.48f);
                }
                else
                {
                    RectangleF cr = new RectangleF(
                        r.X + r.Width * 0.18f,
                        r.Y + r.Height * 0.18f,
                        r.Width * 0.64f,
                        r.Height * 0.64f);
                    g.DrawEllipse(pen, cr);
                }
            }
        }

        private static GraphicsPath CreateFourPointStar(float cx, float cy, float outerR, float waistR)
        {
            GraphicsPath p = new GraphicsPath();
            PointF top = new PointF(cx, cy - outerR);
            PointF right = new PointF(cx + outerR, cy);
            PointF bottom = new PointF(cx, cy + outerR);
            PointF left = new PointF(cx - outerR, cy);
            float k = waistR * 0.55f;

            p.AddBezier(top, new PointF(cx + k, cy - waistR), new PointF(cx + waistR, cy - k), right);
            p.AddBezier(right, new PointF(cx + waistR, cy + k), new PointF(cx + k, cy + waistR), bottom);
            p.AddBezier(bottom, new PointF(cx - k, cy + waistR), new PointF(cx - waistR, cy + k), left);
            p.AddBezier(left, new PointF(cx - waistR, cy - k), new PointF(cx - k, cy - waistR), top);
            p.CloseFigure();
            return p;
        }

        private static GraphicsPath RoundedRect(RectangleF r, float radius)
        {
            GraphicsPath path = new GraphicsPath();
            float maxR = Math.Min(r.Width, r.Height) * 0.5f;
            float rad = Math.Max(0.5f, Math.Min(radius, maxR));
            float d = rad * 2f;
            path.AddArc(r.X, r.Y, d, d, 180f, 90f);
            path.AddArc(r.Right - d, r.Y, d, d, 270f, 90f);
            path.AddArc(r.Right - d, r.Bottom - d, d, d, 0f, 90f);
            path.AddArc(r.X, r.Bottom - d, d, d, 90f, 90f);
            path.CloseFigure();
            return path;
        }

        private static readonly int[] Bayer4x4 = new int[]
        {
             0,  8,  2, 10,
            12,  4, 14,  6,
             3, 11,  1,  9,
            15,  7, 13,  5
        };

        // Eliminates 8-bit gradient/orb Mach banding on dark glass before crisp vector UI/text is drawn
        private static void ApplySubtleOrderedDither(Bitmap bmp, Rectangle region)
        {
            Rectangle bounds = Rectangle.Intersect(new Rectangle(0, 0, bmp.Width, bmp.Height), region);
            if (bounds.Width <= 0 || bounds.Height <= 0) return;

            BitmapData bd = bmp.LockBits(bounds, ImageLockMode.ReadWrite, PixelFormat.Format32bppArgb);
            try
            {
                int stride = bd.Stride;
                if (stride <= 0) return;
                int total = checked((bounds.Height - 1) * stride + bounds.Width * 4);
                byte[] buf = new byte[total];
                Marshal.Copy(bd.Scan0, buf, 0, total);
                for (int y = 0; y < bounds.Height; y++)
                {
                    int rowOff = y * stride;
                    int by = (y & 3) << 2;
                    for (int x = 0; x < bounds.Width; x++)
                    {
                        int idx = rowOff + (x << 2);
                        if (buf[idx + 3] < 32) continue;
                        // Centered [-1, +1] sub-LSB ordered dither
                        int delta = (Bayer4x4[by + (x & 3)] - 7) >> 2;
                        if (delta == 0) continue;
                        int b = buf[idx] + delta;
                        int gg = buf[idx + 1] + delta;
                        int r = buf[idx + 2] + delta;
                        buf[idx] = (byte)(b < 0 ? 0 : (b > 255 ? 255 : b));
                        buf[idx + 1] = (byte)(gg < 0 ? 0 : (gg > 255 ? 255 : gg));
                        buf[idx + 2] = (byte)(r < 0 ? 0 : (r > 255 ? 255 : r));
                    }
                }
                Marshal.Copy(buf, 0, bd.Scan0, total);
            }
            finally
            {
                bmp.UnlockBits(bd);
            }
        }

        private static Font CreateUiFont(float pointSize, FontStyle style, float dpiScale)
        {
            float px = pointSize * (96f / 72f) * dpiScale;
            string[] candidates = new string[] { "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI" };
            for (int i = 0; i < candidates.Length; i++)
            {
                try
                {
                    using (var family = new FontFamily(candidates[i]))
                    {
                        if (string.Equals(family.Name, candidates[i], StringComparison.OrdinalIgnoreCase) ||
                            string.Equals(family.GetName(1033), candidates[i], StringComparison.OrdinalIgnoreCase))
                            return new Font(family, px, style, GraphicsUnit.Pixel);
                    }
                }
                catch
                {
                }
            }
            using (var msgFont = SystemFonts.MessageBoxFont)
                return new Font(msgFont.Name, px, style, GraphicsUnit.Pixel);
        }

        private static StringFormat CreateLineFormat(StringAlignment horizontal)
        {
            StringFormat sf = new StringFormat(StringFormat.GenericTypographic);
            sf.Alignment = horizontal;
            sf.LineAlignment = StringAlignment.Center;
            sf.Trimming = StringTrimming.EllipsisCharacter;
            sf.FormatFlags = StringFormatFlags.NoWrap;
            return sf;
        }

        private static Color BlendRgb(Color a, Color b, float t)
        {
            float k = Clamp(t, 0f, 1f);
            return Color.FromArgb(
                ClampByte(a.R + (b.R - a.R) * k),
                ClampByte(a.G + (b.G - a.G) * k),
                ClampByte(a.B + (b.B - a.B) * k));
        }

        private static Color BlendRgba(Color a, Color b, float t, float alphaMul)
        {
            float k = Clamp(t, 0f, 1f);
            return Color.FromArgb(
                ClampByte((a.A + (b.A - a.A) * k) * alphaMul),
                ClampByte(a.R + (b.R - a.R) * k),
                ClampByte(a.G + (b.G - a.G) * k),
                ClampByte(a.B + (b.B - a.B) * k));
        }

        private static float Clamp(float v, float min, float max)
        {
            return v < min ? min : (v > max ? max : v);
        }

        private static int ClampByte(float v)
        {
            int n = (int)Math.Round(v);
            return n < 0 ? 0 : (n > 255 ? 255 : n);
        }
    }

    public sealed class LiquidGlassTrayMenu : Form
    {
        private enum AnimPhase
        {
            Hidden = 0,
            Opening = 1,
            Open = 2,
            Closing = 3
        }

        private const double OpenDurationMs = 190.0;
        private const double CloseDurationMs = 115.0;

        private readonly System.Windows.Forms.Timer _animTimer;
        private TrayMenuModel _model;
        private TrayLayoutMetrics _layout;
        private Bitmap _cachedBitmap;
        private bool _bitmapDirty = true;

        private AnimPhase _phase = AnimPhase.Hidden;
        private DateTime _phaseStartUtc;
        private float _phaseStartOpacity;
        private float _phaseStartOffsetY;
        private float _currentOpacity;
        private float _currentOffsetY;
        private Rectangle _targetBounds;

        private int _hoverIndex = -1;
        private int _pressedIndex = -1;
        private float _hoverY;
        private float _hoverAlpha;
        private float _hoverDangerMix;
        private bool _hoverInitialised;
        private bool _reducedMotion;
        private readonly int _ownerThreadId = Environment.CurrentManagedThreadId;
        private volatile bool _disposed;
        private bool _dispatchingAction;

        public event Action<string> ActionSelected;

        public LiquidGlassTrayMenu()
        {
            FormBorderStyle = FormBorderStyle.None;
            ShowInTaskbar = false;
            StartPosition = FormStartPosition.Manual;
            TopMost = true;
            ControlBox = false;
            MinimizeBox = false;
            MaximizeBox = false;
            KeyPreview = true;
            AutoScaleMode = AutoScaleMode.None;
            Text = "";
            Size = new Size(1, 1);

            SetStyle(
                ControlStyles.UserPaint |
                ControlStyles.AllPaintingInWmPaint |
                ControlStyles.OptimizedDoubleBuffer,
                true);

            _model = TrayJson.ParseModel(null);
            _layout = TrayLayoutMetrics.Compute(_model, 1.0f);

            _animTimer = new System.Windows.Forms.Timer();
            _animTimer.Interval = 16;
            _animTimer.Tick += OnAnimTick;
        }

        protected override CreateParams CreateParams
        {
            get
            {
                CreateParams cp = base.CreateParams;
                cp.ExStyle |= TrayWin32.WS_EX_LAYERED | TrayWin32.WS_EX_TOOLWINDOW | TrayWin32.WS_EX_TOPMOST;
                return cp;
            }
        }

        public static Rectangle ComputeClampedBounds(
            int anchorX,
            int anchorY,
            int menuWidth,
            int menuHeight,
            Rectangle workingArea)
        {
            int w = Math.Max(1, menuWidth);
            int h = Math.Max(1, menuHeight);
            int margin = 8;

            int minX = workingArea.Width >= w + margin * 2 ? workingArea.Left + margin : workingArea.Left;
            int maxX = Math.Max(minX, workingArea.Right - w - (workingArea.Width >= w + margin * 2 ? margin : 0));
            int minY = workingArea.Height >= h + margin * 2 ? workingArea.Top + margin : workingArea.Top;
            int maxY = Math.Max(minY, workingArea.Bottom - h - (workingArea.Height >= h + margin * 2 ? margin : 0));

            int x;
            int y;

            if (anchorY >= workingArea.Bottom)
            {
                // Bottom taskbar: sit cleanly above the taskbar, centered/clamped near the tray icon
                x = anchorX - w / 2;
                y = maxY;
            }
            else if (anchorY <= workingArea.Top)
            {
                // Top taskbar: sit cleanly below the top taskbar
                x = anchorX - w / 2;
                y = minY;
            }
            else if (anchorX <= workingArea.Left)
            {
                // Left taskbar: sit cleanly to the right of the left taskbar
                x = minX;
                y = anchorY - h / 2;
            }
            else if (anchorX >= workingArea.Right)
            {
                // Right taskbar: sit cleanly to the left of the right taskbar
                x = maxX;
                y = anchorY - h / 2;
            }
            else
            {
                // Inside working area (e.g. auto-hide taskbar): prefer opening upward when in lower half
                x = anchorX - w / 2;
                bool lowerHalf = anchorY >= workingArea.Top + (workingArea.Height / 2);
                if (lowerHalf && anchorY - h - margin >= minY)
                    y = anchorY - h - margin;
                else
                    y = anchorY + margin;
            }

            if (x < minX) x = minX;
            if (x > maxX) x = maxX;
            if (y < minY) y = minY;
            if (y > maxY) y = maxY;

            return new Rectangle(x, y, w, h);
        }

        public static void RenderPreviewPng(string payloadJson, string outputPath)
        {
            if (string.IsNullOrEmpty(outputPath))
                throw new ArgumentException("outputPath must not be empty.", "outputPath");

            string dir = Path.GetDirectoryName(Path.GetFullPath(outputPath));
            if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir))
                Directory.CreateDirectory(dir);

            TrayMenuModel model = TrayJson.ParseModel(payloadJson);
            TrayLayoutMetrics layout = TrayLayoutMetrics.Compute(model, 1.25f);
            float hoverY = layout.ActionRects.Count > 0 ? layout.ActionRects[0].Y : 0f;
            using (Bitmap bmp = TrayCardRenderer.RenderCard(model, layout, hoverY, 0f, 0f, -1))
            {
                bmp.Save(outputPath, ImageFormat.Png);
            }
        }

        public void EnsureHandleCreated()
        {
            if (_disposed || IsHandleCreated) return;
            if (Environment.CurrentManagedThreadId != _ownerThreadId ||
                System.Threading.Thread.CurrentThread.GetApartmentState() != System.Threading.ApartmentState.STA)
                throw new InvalidOperationException("Create the tray menu handle on its owning STA thread.");
            CreateHandle();
        }

        private void InvokeOnOwner(MethodInvoker callback)
        {
            // InvokeRequired alone returns false before creation and after handle destruction.
            try
            {
                if (!_disposed && IsHandleCreated && InvokeRequired)
                    Invoke(callback);
            }
            catch (InvalidOperationException)
            {
                // The STA can destroy the handle between the check and Invoke.
                if (!_disposed && IsHandleCreated) throw;
            }
        }

        public void ShowMenu(string payloadJson, int anchorScreenX, int anchorScreenY)
        {
            if (_disposed) return;
            if (Environment.CurrentManagedThreadId != _ownerThreadId)
            {
                InvokeOnOwner(delegate
                {
                    ShowMenu(payloadJson, anchorScreenX, anchorScreenY);
                });
                return;
            }

            EnsureHandleCreated();

            _dispatchingAction = false;
            _pressedIndex = -1;
            _hoverIndex = -1;
            _hoverAlpha = 0f;
            _hoverDangerMix = 0f;
            _hoverInitialised = false;
            Cursor = Cursors.Default;

            _reducedMotion = !TrayWin32.ClientAnimationsEnabled();
            float dpiScale = TrayWin32.GetDpiScale(Handle, new Point(anchorScreenX, anchorScreenY));
            _model = TrayJson.ParseModel(payloadJson);
            _layout = TrayLayoutMetrics.Compute(_model, dpiScale);
            _bitmapDirty = true;

            Screen screen = Screen.FromPoint(new Point(anchorScreenX, anchorScreenY));
            // Compensate slightly so visual card (inside ShadowPad) sits close to the taskbar margin
            Rectangle wa = screen != null ? screen.WorkingArea : Screen.PrimaryScreen.WorkingArea;
            Rectangle expandedWa = Rectangle.Inflate(wa, Math.Max(0, _layout.ShadowPad - _layout.S(8f)), Math.Max(0, _layout.ShadowPad - _layout.S(8f)));
            _targetBounds = ComputeClampedBounds(
                anchorScreenX,
                anchorScreenY,
                _layout.TotalWidth,
                _layout.TotalHeight,
                expandedWa);

            bool wasVisible = Visible && (_phase == AnimPhase.Open || _phase == AnimPhase.Opening);
            if (_reducedMotion || wasVisible)
            {
                _phase = AnimPhase.Open;
                _currentOpacity = 1f;
                _currentOffsetY = 0f;
            }
            else
            {
                _phase = AnimPhase.Opening;
                _phaseStartUtc = DateTime.UtcNow;
                _currentOpacity = 0.04f;
                _currentOffsetY = 10f * _layout.Scale;
            }

            Bounds = new Rectangle(
                _targetBounds.X,
                _targetBounds.Y + (int)Math.Round(_currentOffsetY),
                _targetBounds.Width,
                _targetBounds.Height);

            PresentFrame();

            if (!Visible)
                TrayWin32.ShowWindow(Handle, TrayWin32.SW_SHOW);

            TrayWin32.SetWindowPos(
                Handle,
                TrayWin32.HWND_TOPMOST,
                _targetBounds.X,
                _targetBounds.Y + (int)Math.Round(_currentOffsetY),
                _targetBounds.Width,
                _targetBounds.Height,
                TrayWin32.SWP_SHOWWINDOW);
            TrayWin32.SetForegroundWindow(Handle);
            Activate();
            Focus();

            if (_phase == AnimPhase.Opening)
                _animTimer.Start();
            else
                _animTimer.Stop();
        }

        public void HideMenu(bool animate)
        {
            if (_disposed) return;
            if (Environment.CurrentManagedThreadId != _ownerThreadId)
            {
                InvokeOnOwner(delegate { HideMenu(animate); });
                return;
            }

            if (!IsHandleCreated || !Visible || _phase == AnimPhase.Hidden)
            {
                _phase = AnimPhase.Hidden;
                _animTimer.Stop();
                return;
            }

            if (!animate || _reducedMotion)
            {
                _animTimer.Stop();
                _phase = AnimPhase.Hidden;
                _currentOpacity = 0f;
                _currentOffsetY = 0f;
                TrayWin32.ShowWindow(Handle, TrayWin32.SW_HIDE);
                Visible = false;
                return;
            }

            if (_phase == AnimPhase.Closing)
                return;

            _phase = AnimPhase.Closing;
            _phaseStartUtc = DateTime.UtcNow;
            _phaseStartOpacity = Math.Max(0.05f, _currentOpacity);
            _phaseStartOffsetY = _currentOffsetY;
            _animTimer.Start();
        }

        private void OnAnimTick(object sender, EventArgs e)
        {
            if (_disposed || !IsHandleCreated)
            {
                _animTimer.Stop();
                return;
            }

            bool keepRunning = false;

            if (_phase == AnimPhase.Opening)
            {
                double elapsed = (DateTime.UtcNow - _phaseStartUtc).TotalMilliseconds;
                float t = (float)Math.Min(1.0, Math.Max(0.0, elapsed / OpenDurationMs));
                float eased = SpringCubicOut(t);
                _currentOpacity = eased;
                _currentOffsetY = (1f - eased) * (10f * _layout.Scale);
                if (t >= 1f)
                {
                    _phase = AnimPhase.Open;
                    _currentOpacity = 1f;
                    _currentOffsetY = 0f;
                }
                else
                {
                    keepRunning = true;
                }
            }
            else if (_phase == AnimPhase.Closing)
            {
                double elapsed = (DateTime.UtcNow - _phaseStartUtc).TotalMilliseconds;
                float t = (float)Math.Min(1.0, Math.Max(0.0, elapsed / CloseDurationMs));
                float eased = t * t;
                _currentOpacity = _phaseStartOpacity * (1f - eased);
                _currentOffsetY = _phaseStartOffsetY + eased * (5f * _layout.Scale);
                if (t >= 1f)
                {
                    _animTimer.Stop();
                    _phase = AnimPhase.Hidden;
                    _currentOpacity = 0f;
                    TrayWin32.ShowWindow(Handle, TrayWin32.SW_HIDE);
                    Visible = false;
                    return;
                }
                keepRunning = true;
            }

            // Smooth hover pill glide
            if (StepHoverAnimation())
                keepRunning = true;

            PresentFrame();

            if (!keepRunning)
                _animTimer.Stop();
        }

        private bool StepHoverAnimation()
        {
            bool validHover = _hoverIndex >= 0 && _hoverIndex < _layout.ActionRects.Count && _hoverIndex < _model.Actions.Count;
            float targetAlpha = validHover ? 1f : 0f;
            float targetY = validHover ? _layout.ActionRects[_hoverIndex].Y : _hoverY;
            float targetDanger = (validHover && _model.Actions[_hoverIndex].Danger) ? 1f : 0f;

            if (_reducedMotion)
            {
                bool changed = Math.Abs(_hoverAlpha - targetAlpha) > 0.005f ||
                               (validHover && Math.Abs(_hoverY - targetY) > 0.2f) ||
                               Math.Abs(_hoverDangerMix - targetDanger) > 0.005f;
                _hoverAlpha = targetAlpha;
                if (validHover) { _hoverY = targetY; _hoverInitialised = true; }
                _hoverDangerMix = targetDanger;
                if (changed) _bitmapDirty = true;
                return false;
            }

            if (validHover && (!_hoverInitialised || _hoverAlpha < 0.04f))
            {
                _hoverY = targetY;
                _hoverDangerMix = targetDanger;
                _hoverInitialised = true;
            }

            bool moving = false;
            float nextAlpha = _hoverAlpha + (targetAlpha - _hoverAlpha) * 0.34f;
            if (Math.Abs(nextAlpha - targetAlpha) < 0.012f) nextAlpha = targetAlpha;
            else moving = true;

            float nextY = _hoverY + (targetY - _hoverY) * 0.38f;
            if (Math.Abs(nextY - targetY) < 0.35f) nextY = targetY;
            else if (validHover) moving = true;

            float nextDanger = _hoverDangerMix + (targetDanger - _hoverDangerMix) * 0.34f;
            if (Math.Abs(nextDanger - targetDanger) < 0.012f) nextDanger = targetDanger;
            else moving = true;

            if (Math.Abs(nextAlpha - _hoverAlpha) > 0.004f ||
                Math.Abs(nextY - _hoverY) > 0.15f ||
                Math.Abs(nextDanger - _hoverDangerMix) > 0.004f)
            {
                _hoverAlpha = nextAlpha;
                _hoverY = nextY;
                _hoverDangerMix = nextDanger;
                _bitmapDirty = true;
            }

            if (_hoverAlpha <= 0.01f && !validHover)
                _hoverInitialised = false;

            return moving;
        }

        // Approximates cubic-bezier(0.22, 1, 0.36, 1) cleanly on [0, 1]
        private static float SpringCubicOut(float t)
        {
            if (t <= 0f) return 0f;
            if (t >= 1f) return 1f;
            float inv = 1f - t;
            float fastOut = 1f - inv * inv * inv * inv;
            float cubicOut = 1f - inv * inv * inv;
            return cubicOut * 0.38f + fastOut * 0.62f;
        }

        private void EnsureRenderedBitmap()
        {
            if (!_bitmapDirty && _cachedBitmap != null &&
                _cachedBitmap.Width == _layout.TotalWidth &&
                _cachedBitmap.Height == _layout.TotalHeight)
            {
                return;
            }

            Bitmap next = TrayCardRenderer.RenderCard(
                _model,
                _layout,
                _hoverY,
                _hoverAlpha,
                _hoverDangerMix,
                _hoverIndex);

            if (_cachedBitmap != null)
            {
                _cachedBitmap.Dispose();
                _cachedBitmap = null;
            }
            _cachedBitmap = next;
            _bitmapDirty = false;
        }

        private void PresentFrame()
        {
            if (_disposed || !IsHandleCreated) return;
            EnsureRenderedBitmap();
            if (_cachedBitmap == null) return;

            int alphaInt = (int)Math.Round(Math.Max(0f, Math.Min(1f, _currentOpacity)) * 255f);
            byte masterAlpha = (byte)(alphaInt < 0 ? 0 : (alphaInt > 255 ? 255 : alphaInt));
            int dstX = _targetBounds.X;
            int dstY = _targetBounds.Y + (int)Math.Round(_currentOffsetY);

            BlitPremultipliedLayeredWindow(Handle, _cachedBitmap, dstX, dstY, masterAlpha);
        }

        private static void BlitPremultipliedLayeredWindow(
            IntPtr hwnd,
            Bitmap straightArgb,
            int screenX,
            int screenY,
            byte masterAlpha)
        {
            int w = straightArgb.Width;
            int h = straightArgb.Height;
            if (w <= 0 || h <= 0) return;

            IntPtr screenDc = IntPtr.Zero;
            IntPtr memDc = IntPtr.Zero;
            IntPtr hDib = IntPtr.Zero;
            IntPtr oldObj = IntPtr.Zero;
            try
            {
                screenDc = TrayWin32.GetDC(IntPtr.Zero);
                if (screenDc == IntPtr.Zero) return;

                memDc = TrayWin32.CreateCompatibleDC(screenDc);
                if (memDc == IntPtr.Zero) return;

                TrayWin32.BITMAPINFO bmi = new TrayWin32.BITMAPINFO();
                bmi.bmiHeader.biSize = (uint)Marshal.SizeOf(typeof(TrayWin32.BITMAPINFOHEADER));
                bmi.bmiHeader.biWidth = w;
                bmi.bmiHeader.biHeight = -h; // top-down DIB
                bmi.bmiHeader.biPlanes = 1;
                bmi.bmiHeader.biBitCount = 32;
                bmi.bmiHeader.biCompression = 0;

                IntPtr bitsPtr;
                hDib = TrayWin32.CreateDIBSection(screenDc, ref bmi, TrayWin32.DIB_RGB_COLORS, out bitsPtr, IntPtr.Zero, 0);
                if (hDib == IntPtr.Zero || bitsPtr == IntPtr.Zero) return;

                int byteLen = w * h * 4;
                byte[] buf = new byte[byteLen];

                BitmapData bd = straightArgb.LockBits(
                    new Rectangle(0, 0, w, h),
                    ImageLockMode.ReadOnly,
                    PixelFormat.Format32bppArgb);
                try
                {
                    int srcStride = bd.Stride;
                    int rowBytes = w * 4;
                    if (srcStride == rowBytes)
                    {
                        Marshal.Copy(bd.Scan0, buf, 0, byteLen);
                    }
                    else
                    {
                        for (int y = 0; y < h; y++)
                        {
                            IntPtr rowPtr = new IntPtr(bd.Scan0.ToInt64() + (long)y * srcStride);
                            Marshal.Copy(rowPtr, buf, y * rowBytes, rowBytes);
                        }
                    }
                }
                finally
                {
                    straightArgb.UnlockBits(bd);
                }

                // Straight BGRA -> Premultiplied BGRA for UpdateLayeredWindow AC_SRC_ALPHA
                for (int idx = 0; idx < byteLen; idx += 4)
                {
                    uint a = buf[idx + 3];
                    if (a == 0u)
                    {
                        buf[idx] = 0;
                        buf[idx + 1] = 0;
                        buf[idx + 2] = 0;
                    }
                    else if (a < 255u)
                    {
                        buf[idx] = (byte)((buf[idx] * a + 127u) / 255u);
                        buf[idx + 1] = (byte)((buf[idx + 1] * a + 127u) / 255u);
                        buf[idx + 2] = (byte)((buf[idx + 2] * a + 127u) / 255u);
                    }
                }
                Marshal.Copy(buf, 0, bitsPtr, byteLen);

                oldObj = TrayWin32.SelectObject(memDc, hDib);

                TrayWin32.POINT ptDst = new TrayWin32.POINT(screenX, screenY);
                TrayWin32.SIZE sz = new TrayWin32.SIZE(w, h);
                TrayWin32.POINT ptSrc = new TrayWin32.POINT(0, 0);
                TrayWin32.BLENDFUNCTION blend = new TrayWin32.BLENDFUNCTION();
                blend.BlendOp = TrayWin32.AC_SRC_OVER;
                blend.BlendFlags = 0;
                blend.SourceConstantAlpha = masterAlpha;
                blend.AlphaFormat = TrayWin32.AC_SRC_ALPHA;

                TrayWin32.UpdateLayeredWindow(
                    hwnd, screenDc, ref ptDst, ref sz, memDc, ref ptSrc, 0, ref blend, TrayWin32.ULW_ALPHA);
            }
            finally
            {
                if (oldObj != IntPtr.Zero && memDc != IntPtr.Zero)
                    TrayWin32.SelectObject(memDc, oldObj);
                if (hDib != IntPtr.Zero)
                    TrayWin32.DeleteObject(hDib);
                if (memDc != IntPtr.Zero)
                    TrayWin32.DeleteDC(memDc);
                if (screenDc != IntPtr.Zero)
                    TrayWin32.ReleaseDC(IntPtr.Zero, screenDc);
            }
        }

        private int HitTestAction(Point clientPt)
        {
            // PresentFrame moves the whole window, so client coordinates already follow the card.
            for (int i = 0; i < _layout.ActionRects.Count; i++)
            {
                if (_layout.ActionRects[i].Contains(clientPt))
                    return i;
            }
            return -1;
        }

        private void SetHoverIndex(int index)
        {
            if (index == _hoverIndex) return;
            _hoverIndex = index;
            Cursor = index >= 0 ? Cursors.Hand : Cursors.Default;
            if (StepHoverAnimation())
                _animTimer.Start();
            PresentFrame();
        }

        private void TriggerActionAt(int index)
        {
            if (_dispatchingAction || index < 0 || index >= _model.Actions.Count)
                return;

            _dispatchingAction = true;
            string actionId = _model.Actions[index].Id;
            // Exit hides synchronously so host teardown never races the close animation timer
            HideMenu(!string.Equals(actionId, "exit", StringComparison.OrdinalIgnoreCase));

            Action<string> handler = ActionSelected;
            if (handler != null)
                handler(actionId);
        }

        protected override void OnMouseMove(MouseEventArgs e)
        {
            base.OnMouseMove(e);
            if (_phase == AnimPhase.Closing || _phase == AnimPhase.Hidden) return;
            SetHoverIndex(HitTestAction(e.Location));
        }

        protected override void OnMouseLeave(EventArgs e)
        {
            base.OnMouseLeave(e);
            if (_phase == AnimPhase.Closing || _phase == AnimPhase.Hidden) return;
            SetHoverIndex(-1);
        }

        protected override void OnMouseDown(MouseEventArgs e)
        {
            base.OnMouseDown(e);
            if (e.Button == MouseButtons.Left && (_phase == AnimPhase.Open || _phase == AnimPhase.Opening))
            {
                _pressedIndex = HitTestAction(e.Location);
                SetHoverIndex(_pressedIndex);
            }
        }

        protected override void OnMouseUp(MouseEventArgs e)
        {
            base.OnMouseUp(e);
            if (e.Button == MouseButtons.Left && (_phase == AnimPhase.Open || _phase == AnimPhase.Opening))
            {
                int upIdx = HitTestAction(e.Location);
                if (upIdx >= 0 && (upIdx == _pressedIndex || _pressedIndex == -1))
                    TriggerActionAt(upIdx);
                _pressedIndex = -1;
            }
        }

        protected override bool ProcessCmdKey(ref Message msg, Keys keyData)
        {
            if (_phase == AnimPhase.Open || _phase == AnimPhase.Opening)
            {
                int count = _model.Actions.Count;
                if (keyData == Keys.Escape)
                {
                    HideMenu(true);
                    return true;
                }
                if (count > 0)
                {
                    if (keyData == Keys.Down || keyData == Keys.Tab)
                    {
                        int next = _hoverIndex < 0 ? 0 : (_hoverIndex + 1) % count;
                        SetHoverIndex(next);
                        return true;
                    }
                    if (keyData == Keys.Up || keyData == (Keys.Tab | Keys.Shift))
                    {
                        int prev = _hoverIndex <= 0 ? count - 1 : _hoverIndex - 1;
                        SetHoverIndex(prev);
                        return true;
                    }
                    if (keyData == Keys.Home)
                    {
                        SetHoverIndex(0);
                        return true;
                    }
                    if (keyData == Keys.End)
                    {
                        SetHoverIndex(count - 1);
                        return true;
                    }
                    if (keyData == Keys.Enter || keyData == Keys.Space)
                    {
                        int idx = _hoverIndex >= 0 ? _hoverIndex : 0;
                        TriggerActionAt(idx);
                        return true;
                    }
                }
            }
            return base.ProcessCmdKey(ref msg, keyData);
        }

        protected override void OnDeactivate(EventArgs e)
        {
            base.OnDeactivate(e);
            if (!_dispatchingAction && (_phase == AnimPhase.Open || _phase == AnimPhase.Opening))
                HideMenu(true);
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == TrayWin32.WM_ERASEBKGND)
            {
                m.Result = new IntPtr(1);
                return;
            }
            if (m.Msg == TrayWin32.WM_ACTIVATE)
            {
                int wa = (int)(m.WParam.ToInt64() & 0xFFFF);
                if (wa == TrayWin32.WA_INACTIVE && !_dispatchingAction &&
                    (_phase == AnimPhase.Open || _phase == AnimPhase.Opening))
                {
                    HideMenu(true);
                }
            }
            base.WndProc(ref m);
        }

        protected override void Dispose(bool disposing)
        {
            if (_disposed) return;
            if (disposing && Environment.CurrentManagedThreadId != _ownerThreadId)
            {
                InvokeOnOwner(Dispose);
                return;
            }

            _disposed = true;
            if (disposing)
            {
                ActionSelected = null;
                try { _animTimer.Stop(); } catch { }
                try { _animTimer.Dispose(); } catch { }
                if (_cachedBitmap != null)
                {
                    try { _cachedBitmap.Dispose(); } catch { }
                    _cachedBitmap = null;
                }
            }
            base.Dispose(disposing);
        }
    }
}
