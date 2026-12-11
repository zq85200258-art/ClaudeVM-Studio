using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using MSTSCLib;

namespace ClaudeVMNative
{
    internal static class NativeWin32
    {
        public const int GWL_STYLE = -16;
        public const int GWL_EXSTYLE = -20;

        public const long WS_POPUP = 0x80000000L;
        public const long WS_CHILD = 0x40000000L;
        public const long WS_CLIPSIBLINGS = 0x04000000L;
        public const long WS_CLIPCHILDREN = 0x02000000L;
        public const long WS_MINIMIZE = 0x20000000L;
        public const long WS_MAXIMIZE = 0x01000000L;
        public const long WS_CAPTION = 0x00C00000L;
        public const long WS_BORDER = 0x00800000L;
        public const long WS_DLGFRAME = 0x00400000L;
        public const long WS_SYSMENU = 0x00080000L;
        public const long WS_THICKFRAME = 0x00040000L;
        public const long WS_MINIMIZEBOX = 0x00020000L;
        public const long WS_MAXIMIZEBOX = 0x00010000L;

        public const long WS_EX_DLGMODALFRAME = 0x00000001L;
        public const long WS_EX_TOPMOST = 0x00000008L;
        public const long WS_EX_TRANSPARENT = 0x00000020L;
        public const long WS_EX_TOOLWINDOW = 0x00000080L;
        public const long WS_EX_WINDOWEDGE = 0x00000100L;
        public const long WS_EX_CLIENTEDGE = 0x00000200L;
        public const long WS_EX_STATICEDGE = 0x00020000L;
        public const long WS_EX_LAYERED = 0x00080000L;
        public const long WS_EX_NOACTIVATE = 0x08000000L;

        public static readonly IntPtr HWND_TOP = IntPtr.Zero;
        public static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);

        public const uint SWP_NOSIZE = 0x0001;
        public const uint SWP_NOMOVE = 0x0002;
        public const uint SWP_NOZORDER = 0x0004;
        public const uint SWP_NOREDRAW = 0x0008;
        public const uint SWP_NOACTIVATE = 0x0010;
        public const uint SWP_FRAMECHANGED = 0x0020;
        public const uint SWP_SHOWWINDOW = 0x0040;
        public const uint SWP_NOCOPYBITS = 0x0100;
        public const uint SWP_NOOWNERZORDER = 0x0200;

        public const uint RDW_INVALIDATE = 0x0001;
        public const uint RDW_ALLCHILDREN = 0x0080;
        public const uint RDW_UPDATENOW = 0x0100;

        public const int WM_ERASEBKGND = 0x0014;
        public const int WM_MOUSEACTIVATE = 0x0021;
        public const int WM_WINDOWPOSCHANGED = 0x0047;
        public const int WM_SETICON = 0x0080;
        public const int WM_NCHITTEST = 0x0084;
        public const int MA_NOACTIVATE = 3;
        public const int HTTRANSPARENT = -1;

        public const int ICON_SMALL = 0;
        public const int ICON_BIG = 1;
        public const uint IMAGE_ICON = 1;
        public const uint LR_LOADFROMFILE = 0x0010;
        public const int SM_CXICON = 11;
        public const int SM_CYICON = 12;
        public const int SM_CXSMICON = 49;
        public const int SM_CYSMICON = 50;

        public const uint MONITOR_DEFAULTTONEAREST = 2;
        public const int SW_SHOWNORMAL = 1;
        public const int SW_SHOWMAXIMIZED = 3;
        public const int SW_SHOWNOACTIVATE = 4;
        public const int SW_RESTORE = 9;

        public const uint LWA_ALPHA = 0x00000002;
        public const uint SRCCOPY = 0x00CC0020;
        public const uint CAPTUREBLT = 0x40000000;
        public const uint PW_RENDERFULLCONTENT = 0x00000002;
        public const int COLORONCOLOR = 3;
        public const int HALFTONE = 4;

        public const uint DWMWA_TRANSITIONS_FORCEDISABLED = 3;
        public const uint DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
        public const uint DWMWA_WINDOW_CORNER_PREFERENCE = 33;
        public const uint DWMWA_BORDER_COLOR = 34;
        public const int DWMWCP_DEFAULT = 0;
        public const int DWMWCP_DONOTROUND = 1;
        public const int DWMWA_COLOR_NONE = unchecked((int)0xFFFFFFFE);
        public const int DWMWA_COLOR_DEFAULT = unchecked((int)0xFFFFFFFF);

        [StructLayout(LayoutKind.Sequential)]
        public struct MARGINS
        {
            public int cxLeftWidth;
            public int cxRightWidth;
            public int cyTopHeight;
            public int cyBottomHeight;
        }

        [ComImport]
        [Guid("602D4995-B13A-429b-A66E-1935E44F4317")]
        [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        public interface ITaskbarList2
        {
            [PreserveSig] int HrInit();
            [PreserveSig] int AddTab(IntPtr hwnd);
            [PreserveSig] int DeleteTab(IntPtr hwnd);
            [PreserveSig] int ActivateTab(IntPtr hwnd);
            [PreserveSig] int SetActiveAlt(IntPtr hwnd);
            [PreserveSig] int MarkFullscreenWindow(IntPtr hwnd, [MarshalAs(UnmanagedType.Bool)] bool fFullscreen);
        }

        public static readonly Guid CLSID_TaskbarList = new Guid("56FDF344-FD6D-11d0-958A-006097C9A090");

        public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

        [StructLayout(LayoutKind.Sequential)]
        public struct POINT
        {
            public int X;
            public int Y;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct RECT
        {
            public int Left;
            public int Top;
            public int Right;
            public int Bottom;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct MONITORINFO
        {
            public int cbSize;
            public RECT rcMonitor;
            public RECT rcWork;
            public uint dwFlags;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct WINDOWPLACEMENT
        {
            public int length;
            public int flags;
            public int showCmd;
            public POINT ptMinPosition;
            public POINT ptMaxPosition;
            public RECT rcNormalPosition;
        }

        [DllImport("gdi32.dll")]
        public static extern IntPtr CreateRoundRectRgn(int x1, int y1, int x2, int y2, int cx, int cy);

        [DllImport("gdi32.dll")]
        public static extern IntPtr CreateRectRgn(int x1, int y1, int x2, int y2);

        [DllImport("gdi32.dll")]
        public static extern bool DeleteObject(IntPtr hObject);

        [DllImport("user32.dll")]
        public static extern int SetWindowRgn(IntPtr hWnd, IntPtr hRgn, bool bRedraw);

        [DllImport("user32.dll")]
        public static extern int GetWindowRgn(IntPtr hWnd, IntPtr hRgn);

        [DllImport("user32.dll")]
        public static extern bool EnumChildWindows(IntPtr hWndParent, EnumWindowsProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern bool RedrawWindow(IntPtr hWnd, IntPtr lprcUpdate, IntPtr hrgnUpdate, uint flags);

        [DllImport("user32.dll")]
        public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int x, int y, int cx, int cy, uint uFlags);

        [DllImport("user32.dll", EntryPoint = "GetWindowLong")]
        private static extern int GetWindowLong32(IntPtr hWnd, int nIndex);

        [DllImport("user32.dll", EntryPoint = "GetWindowLongPtr")]
        private static extern IntPtr GetWindowLongPtr64(IntPtr hWnd, int nIndex);

        [DllImport("user32.dll", EntryPoint = "SetWindowLong")]
        private static extern int SetWindowLong32(IntPtr hWnd, int nIndex, int dwNewLong);

        [DllImport("user32.dll", EntryPoint = "SetWindowLongPtr")]
        private static extern IntPtr SetWindowLongPtr64(IntPtr hWnd, int nIndex, IntPtr dwNewLong);

        public static long GetWindowLongAuto(IntPtr hWnd, int nIndex)
        {
            return IntPtr.Size == 8 ? GetWindowLongPtr64(hWnd, nIndex).ToInt64() : (long)GetWindowLong32(hWnd, nIndex);
        }

        public static void SetWindowLongAuto(IntPtr hWnd, int nIndex, long value)
        {
            if (IntPtr.Size == 8)
                SetWindowLongPtr64(hWnd, nIndex, new IntPtr(value));
            else
                SetWindowLong32(hWnd, nIndex, (int)value);
        }

        [DllImport("user32.dll")]
        public static extern IntPtr MonitorFromWindow(IntPtr hwnd, uint dwFlags);

        [DllImport("user32.dll")]
        public static extern bool GetMonitorInfo(IntPtr hMonitor, ref MONITORINFO lpmi);

        [DllImport("user32.dll")]
        public static extern bool GetWindowPlacement(IntPtr hWnd, ref WINDOWPLACEMENT lpwndpl);

        [DllImport("user32.dll")]
        public static extern bool SetWindowPlacement(IntPtr hWnd, ref WINDOWPLACEMENT lpwndpl);

        [DllImport("user32.dll")]
        public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        public static extern uint GetDpiForWindow(IntPtr hwnd);

        [DllImport("user32.dll")]
        public static extern IntPtr GetDC(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern IntPtr GetWindowDC(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);

        [DllImport("user32.dll")]
        public static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);

        [DllImport("user32.dll")]
        public static extern bool SetLayeredWindowAttributes(IntPtr hwnd, uint crKey, byte bAlpha, uint dwFlags);

        [DllImport("gdi32.dll")]
        public static extern IntPtr CreateCompatibleDC(IntPtr hdc);

        [DllImport("gdi32.dll")]
        public static extern bool DeleteDC(IntPtr hdc);

        [DllImport("gdi32.dll")]
        public static extern IntPtr CreateCompatibleBitmap(IntPtr hdc, int nWidth, int nHeight);

        [DllImport("gdi32.dll")]
        public static extern IntPtr SelectObject(IntPtr hdc, IntPtr hgdiobj);

        [DllImport("gdi32.dll")]
        public static extern bool BitBlt(
            IntPtr hdcDest, int xDest, int yDest, int width, int height,
            IntPtr hdcSrc, int xSrc, int ySrc, uint rop);

        [DllImport("gdi32.dll")]
        public static extern bool StretchBlt(
            IntPtr hdcDest, int xDest, int yDest, int wDest, int hDest,
            IntPtr hdcSrc, int xSrc, int ySrc, int wSrc, int hSrc, uint rop);

        [DllImport("gdi32.dll")]
        public static extern int SetStretchBltMode(IntPtr hdc, int mode);

        [DllImport("gdi32.dll")]
        public static extern bool SetBrushOrgEx(IntPtr hdc, int x, int y, IntPtr lppt);

        [DllImport("gdi32.dll")]
        public static extern uint GetPixel(IntPtr hdc, int x, int y);

        [DllImport("dwmapi.dll")]
        public static extern int DwmSetWindowAttribute(IntPtr hwnd, uint dwAttribute, ref int pvAttribute, int cbAttribute);

        [DllImport("dwmapi.dll")]
        public static extern int DwmExtendFrameIntoClientArea(IntPtr hWnd, ref MARGINS pMarInset);

        [DllImport("dwmapi.dll")]
        public static extern int DwmFlush();

        [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr LoadImage(IntPtr hInst, string lpszName, uint uType, int cxDesired, int cyDesired, uint fuLoad);

        [DllImport("user32.dll")]
        public static extern bool DestroyIcon(IntPtr hIcon);

        [DllImport("user32.dll")]
        public static extern IntPtr SendMessage(IntPtr hWnd, int msg, IntPtr wParam, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern int GetSystemMetrics(int nIndex);

        [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
        public static extern int SetCurrentProcessExplicitAppUserModelID(string appId);

        public static int SetDwmInt(IntPtr hwnd, uint attr, int value)
        {
            try
            {
                return DwmSetWindowAttribute(hwnd, attr, ref value, Marshal.SizeOf(typeof(int)));
            }
            catch
            {
                return -1;
            }
        }

        public static void SetDwmFrameMargins(IntPtr hwnd, int margin)
        {
            try
            {
                MARGINS m = new MARGINS
                {
                    cxLeftWidth = margin,
                    cxRightWidth = margin,
                    cyTopHeight = margin,
                    cyBottomHeight = margin
                };
                DwmExtendFrameIntoClientArea(hwnd, ref m);
            }
            catch { }
        }

        public static uint SafeGetDpiForWindow(IntPtr hwnd)
        {
            try
            {
                uint dpi = GetDpiForWindow(hwnd);
                return dpi >= 72u && dpi <= 480u ? dpi : 96u;
            }
            catch
            {
                return 96u;
            }
        }

        public static int MarkTaskbarFullscreen(IntPtr hwnd, bool fullscreen)
        {
            object obj = null;
            try
            {
                Type t = Type.GetTypeFromCLSID(CLSID_TaskbarList, false);
                if (t == null) return -1;
                obj = Activator.CreateInstance(t);
                ITaskbarList2 tb = obj as ITaskbarList2;
                if (tb == null) return -1;
                tb.HrInit();
                return tb.MarkFullscreenWindow(hwnd, fullscreen);
            }
            catch
            {
                return -1;
            }
            finally
            {
                if (obj != null && Marshal.IsComObject(obj))
                {
                    try { Marshal.ReleaseComObject(obj); } catch { }
                }
            }
        }

        public static bool RectEquals(RECT a, RECT b)
        {
            return a.Left == b.Left && a.Top == b.Top && a.Right == b.Right && a.Bottom == b.Bottom;
        }

        public static Rectangle ToRectangle(RECT r)
        {
            return new Rectangle(r.Left, r.Top, Math.Max(0, r.Right - r.Left), Math.Max(0, r.Bottom - r.Top));
        }

        public static IntPtr CaptureScreenRegion(Rectangle rect)
        {
            if (rect.Width <= 0 || rect.Height <= 0) return IntPtr.Zero;
            IntPtr screenDc = GetDC(IntPtr.Zero);
            if (screenDc == IntPtr.Zero) return IntPtr.Zero;
            IntPtr memDc = IntPtr.Zero;
            IntPtr hbm = IntPtr.Zero;
            IntPtr old = IntPtr.Zero;
            try
            {
                memDc = CreateCompatibleDC(screenDc);
                if (memDc == IntPtr.Zero) return IntPtr.Zero;
                hbm = CreateCompatibleBitmap(screenDc, rect.Width, rect.Height);
                if (hbm == IntPtr.Zero) return IntPtr.Zero;
                old = SelectObject(memDc, hbm);
                bool ok = BitBlt(memDc, 0, 0, rect.Width, rect.Height, screenDc, rect.X, rect.Y, SRCCOPY);
                SelectObject(memDc, old);
                old = IntPtr.Zero;
                if (!ok)
                {
                    DeleteObject(hbm);
                    hbm = IntPtr.Zero;
                }
                return hbm;
            }
            catch
            {
                if (old != IntPtr.Zero && memDc != IntPtr.Zero) SelectObject(memDc, old);
                if (hbm != IntPtr.Zero) DeleteObject(hbm);
                return IntPtr.Zero;
            }
            finally
            {
                if (memDc != IntPtr.Zero) DeleteDC(memDc);
                ReleaseDC(IntPtr.Zero, screenDc);
            }
        }

        private static bool CopyWindowPixels(IntPtr hwnd, IntPtr destination, Rectangle region)
        {
            IntPtr windowDc = GetWindowDC(hwnd);
            if (windowDc == IntPtr.Zero) return false;
            try
            {
                return BitBlt(destination, 0, 0, region.Width, region.Height, windowDc, region.X, region.Y, SRCCOPY);
            }
            finally
            {
                ReleaseDC(hwnd, windowDc);
            }
        }

        private static bool PrintWindowRegion(IntPtr hwnd, IntPtr screenDc, IntPtr destination, Rectangle region)
        {
            if (region.X == 0 && region.Y == 0) return PrintWindow(hwnd, destination, PW_RENDERFULLCONTENT);
            IntPtr printDc = CreateCompatibleDC(screenDc);
            if (printDc == IntPtr.Zero) return false;
            IntPtr bitmap = IntPtr.Zero;
            IntPtr previous = IntPtr.Zero;
            try
            {
                bitmap = CreateCompatibleBitmap(screenDc, region.Right, region.Bottom);
                if (bitmap == IntPtr.Zero) return false;
                previous = SelectObject(printDc, bitmap);
                if (previous == IntPtr.Zero || previous == new IntPtr(-1)) return false;
                return PrintWindow(hwnd, printDc, PW_RENDERFULLCONTENT) &&
                    BitBlt(destination, 0, 0, region.Width, region.Height, printDc, region.X, region.Y, SRCCOPY);
            }
            finally
            {
                if (previous != IntPtr.Zero && previous != new IntPtr(-1)) SelectObject(printDc, previous);
                DeleteDC(printDc);
                if (bitmap != IntPtr.Zero) DeleteObject(bitmap);
            }
        }

        public static IntPtr CaptureWindowRegion(IntPtr hwnd, Rectangle region, bool preferBitBlt)
        {
            if (hwnd == IntPtr.Zero || region.Width <= 0 || region.Height <= 0) return IntPtr.Zero;
            IntPtr screenDc = GetDC(IntPtr.Zero);
            if (screenDc == IntPtr.Zero) return IntPtr.Zero;
            IntPtr memDc = IntPtr.Zero;
            IntPtr hbm = IntPtr.Zero;
            IntPtr old = IntPtr.Zero;
            bool captured = false;
            try
            {
                memDc = CreateCompatibleDC(screenDc);
                if (memDc == IntPtr.Zero) return IntPtr.Zero;
                hbm = CreateCompatibleBitmap(screenDc, region.Width, region.Height);
                if (hbm == IntPtr.Zero) return IntPtr.Zero;
                old = SelectObject(memDc, hbm);
                if (old == IntPtr.Zero || old == new IntPtr(-1)) return IntPtr.Zero;
                captured = preferBitBlt
                    ? CopyWindowPixels(hwnd, memDc, region) || PrintWindowRegion(hwnd, screenDc, memDc, region)
                    : PrintWindowRegion(hwnd, screenDc, memDc, region) || CopyWindowPixels(hwnd, memDc, region);
                return captured ? hbm : IntPtr.Zero;
            }
            catch
            {
                return IntPtr.Zero;
            }
            finally
            {
                if (old != IntPtr.Zero && old != new IntPtr(-1)) SelectObject(memDc, old);
                if (memDc != IntPtr.Zero) DeleteDC(memDc);
                if (hbm != IntPtr.Zero && !captured) DeleteObject(hbm);
                ReleaseDC(IntPtr.Zero, screenDc);
            }
        }

        public static bool ApplyRoundedWindowRegion(IntPtr hwnd, int width, int height, int radius, bool redraw)
        {
            if (radius <= 0) return SetWindowRgn(hwnd, IntPtr.Zero, redraw) != 0;
            int diameter = radius * 2;
            IntPtr region = CreateRoundRectRgn(0, 0, width + 1, height + 1, diameter, diameter);
            if (region == IntPtr.Zero) return false;
            if (SetWindowRgn(hwnd, region, redraw) != 0) return true;
            DeleteObject(region);
            return false;
        }

        public static bool BitmapHasNonBlackSample(IntPtr hbm, int width, int height)
        {
            if (hbm == IntPtr.Zero || width <= 4 || height <= 4) return false;
            IntPtr screenDc = GetDC(IntPtr.Zero);
            if (screenDc == IntPtr.Zero) return false;
            IntPtr memDc = CreateCompatibleDC(screenDc);
            if (memDc == IntPtr.Zero)
            {
                ReleaseDC(IntPtr.Zero, screenDc);
                return false;
            }
            IntPtr old = SelectObject(memDc, hbm);
            try
            {
                int[] xs = new int[] { width / 6, width / 2, (width * 5) / 6 };
                int[] ys = new int[] { height / 6, height / 2, (height * 5) / 6 };
                for (int i = 0; i < xs.Length; i++)
                {
                    for (int j = 0; j < ys.Length; j++)
                    {
                        uint px = GetPixel(memDc, xs[i], ys[j]);
                        if (px != 0u && px != 0xFFFFFFFFu) return true;
                    }
                }
                return false;
            }
            finally
            {
                SelectObject(memDc, old);
                DeleteDC(memDc);
                ReleaseDC(IntPtr.Zero, screenDc);
            }
        }

        public static void StripFrameBorders(IntPtr hwnd)
        {
            if (hwnd == IntPtr.Zero) return;
            long style = GetWindowLongAuto(hwnd, GWL_STYLE);
            long newStyle = style & ~(WS_BORDER | WS_DLGFRAME | WS_THICKFRAME);
            long ex = GetWindowLongAuto(hwnd, GWL_EXSTYLE);
            long newEx = ex & ~(WS_EX_CLIENTEDGE | WS_EX_STATICEDGE | WS_EX_WINDOWEDGE | WS_EX_DLGMODALFRAME);
            if (newStyle != style || newEx != ex)
            {
                if (newStyle != style) SetWindowLongAuto(hwnd, GWL_STYLE, newStyle);
                if (newEx != ex) SetWindowLongAuto(hwnd, GWL_EXSTYLE, newEx);
                SetWindowPos(hwnd, IntPtr.Zero, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED);
            }
        }
    }

    internal sealed class FullscreenTransitionSpec
    {
        public bool Entering;
        public Rectangle MonitorRect;
        public Rectangle SrcCardRect;
        public Rectangle DstCardRect;
        public int SrcRadius;
        public int DstRadius;
        public Color TintColor;
        public bool ExpectRdpResize;
        public IntPtr HbmMonitor;
        public IntPtr HbmCard;
        public int CardBitmapWidth;
        public int CardBitmapHeight;
        public int CardSrcX;
        public int CardSrcY;
        public string CaptureMode;
    }

    internal sealed class FullscreenTransitionStats
    {
        public string CaptureMode;
        public bool Completed;
        public bool Cancelled;
        public int ZoomFrames;
        public int FadeFrames;
        public int LayoutReadyMs;
        public int ContentReadyMs;
        public int TotalMs;
    }

    internal sealed class OverlayLayerForm : Form
    {
        private readonly bool _isSolid;
        private readonly Color _solidColor;
        private IntPtr _memDc;
        private int _srcX;
        private int _srcY;
        private int _srcW;
        private int _srcH;
        private int _appliedW = -1;
        private int _appliedH = -1;
        private int _appliedR = -1;
        private bool _highQuality;

        public OverlayLayerForm(Color solidColor, bool isSolid)
        {
            _solidColor = solidColor;
            _isSolid = isSolid;
            FormBorderStyle = FormBorderStyle.None;
            ShowInTaskbar = false;
            StartPosition = FormStartPosition.Manual;
            TopMost = true;
            ControlBox = false;
            MinimizeBox = false;
            MaximizeBox = false;
            Text = "";
            BackColor = solidColor;
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint | ControlStyles.Opaque, true);
        }

        public void SetSourceDc(IntPtr memDc, int srcX, int srcY, int srcW, int srcH)
        {
            _memDc = memDc;
            _srcX = srcX;
            _srcY = srcY;
            _srcW = srcW;
            _srcH = srcH;
        }

        public void SetHighQuality(bool highQuality)
        {
            _highQuality = highQuality;
        }

        protected override bool ShowWithoutActivation
        {
            get { return true; }
        }

        protected override CreateParams CreateParams
        {
            get
            {
                CreateParams cp = base.CreateParams;
                cp.Style = unchecked((int)(NativeWin32.WS_POPUP | NativeWin32.WS_CLIPSIBLINGS));
                cp.ExStyle |= (int)(
                    NativeWin32.WS_EX_TOPMOST |
                    NativeWin32.WS_EX_TOOLWINDOW |
                    NativeWin32.WS_EX_NOACTIVATE |
                    NativeWin32.WS_EX_TRANSPARENT |
                    NativeWin32.WS_EX_LAYERED
                );
                return cp;
            }
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            NativeWin32.SetDwmInt(Handle, NativeWin32.DWMWA_TRANSITIONS_FORCEDISABLED, 1);
            NativeWin32.SetDwmInt(Handle, NativeWin32.DWMWA_WINDOW_CORNER_PREFERENCE, NativeWin32.DWMWCP_DONOTROUND);
            NativeWin32.SetDwmInt(Handle, NativeWin32.DWMWA_BORDER_COLOR, NativeWin32.DWMWA_COLOR_NONE);
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == NativeWin32.WM_ERASEBKGND)
            {
                m.Result = new IntPtr(1);
                return;
            }
            if (m.Msg == NativeWin32.WM_MOUSEACTIVATE)
            {
                m.Result = new IntPtr(NativeWin32.MA_NOACTIVATE);
                return;
            }
            if (m.Msg == NativeWin32.WM_NCHITTEST)
            {
                m.Result = new IntPtr(NativeWin32.HTTRANSPARENT);
                return;
            }
            base.WndProc(ref m);
        }

        public void SetAlpha(byte alpha)
        {
            if (!IsHandleCreated || IsDisposed) return;
            NativeWin32.SetLayeredWindowAttributes(Handle, 0u, alpha, NativeWin32.LWA_ALPHA);
        }

        public void ApplyRoundRegion(int w, int h, int radius)
        {
            if (!IsHandleCreated || IsDisposed || w <= 0 || h <= 0) return;
            int r = radius > 0 ? Math.Min(radius, Math.Min(w / 2, h / 2)) : 0;
            if (w == _appliedW && h == _appliedH && r == _appliedR) return;
            if (!NativeWin32.ApplyRoundedWindowRegion(Handle, w, h, r, false)) return;
            _appliedW = w;
            _appliedH = h;
            _appliedR = r;
        }

        public void BlitDirect(int dstW, int dstH, bool highQuality)
        {
            if (!IsHandleCreated || IsDisposed || dstW <= 0 || dstH <= 0) return;
            _highQuality = highQuality;
            if (_isSolid || _memDc == IntPtr.Zero || _srcW <= 0 || _srcH <= 0)
            {
                using (Graphics g = Graphics.FromHwnd(Handle))
                using (SolidBrush brush = new SolidBrush(_solidColor))
                {
                    g.FillRectangle(brush, 0, 0, dstW, dstH);
                }
                return;
            }
            IntPtr hdc = NativeWin32.GetDC(Handle);
            if (hdc == IntPtr.Zero) return;
            try
            {
                BlitToDc(hdc, dstW, dstH, highQuality);
            }
            finally
            {
                NativeWin32.ReleaseDC(Handle, hdc);
            }
        }

        private void BlitToDc(IntPtr hdc, int dstW, int dstH, bool highQuality)
        {
            if (dstW == _srcW && dstH == _srcH)
            {
                NativeWin32.BitBlt(hdc, 0, 0, dstW, dstH, _memDc, _srcX, _srcY, NativeWin32.SRCCOPY);
                return;
            }
            NativeWin32.SetStretchBltMode(hdc, highQuality ? NativeWin32.HALFTONE : NativeWin32.COLORONCOLOR);
            if (highQuality)
            {
                NativeWin32.SetBrushOrgEx(hdc, 0, 0, IntPtr.Zero);
            }
            NativeWin32.StretchBlt(hdc, 0, 0, dstW, dstH, _memDc, _srcX, _srcY, _srcW, _srcH, NativeWin32.SRCCOPY);
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            int w = ClientSize.Width;
            int h = ClientSize.Height;
            if (w <= 0 || h <= 0) return;
            if (_isSolid || _memDc == IntPtr.Zero || _srcW <= 0 || _srcH <= 0)
            {
                using (SolidBrush brush = new SolidBrush(_solidColor))
                {
                    e.Graphics.FillRectangle(brush, 0, 0, w, h);
                }
                return;
            }
            IntPtr hdc = e.Graphics.GetHdc();
            try
            {
                BlitToDc(hdc, w, h, _highQuality);
            }
            finally
            {
                e.Graphics.ReleaseHdc(hdc);
            }
        }
    }

    internal sealed class FullscreenTransitionSession
    {
        private const double SpringK = 6.2;
        private static readonly double SpringDenom = 1.0 - (1.0 + SpringK) * Math.Exp(-SpringK);

        private readonly FullscreenTransitionSpec _spec;
        private readonly Action _onFinished;
        private readonly ManualResetEventSlim _frame0Ready = new ManualResetEventSlim(false);
        private readonly ManualResetEventSlim _exited = new ManualResetEventSlim(false);
        private readonly Stopwatch _clock = Stopwatch.StartNew();
        private volatile bool _cancelled;
        private volatile int _layoutReadyMs = -1;
        private volatile int _contentReadyMs = -1;
        private Thread _thread;

        public FullscreenTransitionStats Stats { get; private set; }

        public FullscreenTransitionSession(FullscreenTransitionSpec spec, Action onFinished)
        {
            _spec = spec;
            _onFinished = onFinished;
            Stats = new FullscreenTransitionStats
            {
                CaptureMode = spec.CaptureMode ?? "none",
                LayoutReadyMs = -1,
                ContentReadyMs = -1
            };
        }

        public bool StartAndAwaitFrame0(int timeoutMs)
        {
            _thread = new Thread(Run);
            _thread.IsBackground = true;
            _thread.Priority = ThreadPriority.AboveNormal;
            _thread.Name = "ClaudeVM.FullscreenTransition";
            _thread.SetApartmentState(ApartmentState.STA);
            try
            {
                _thread.Start();
            }
            catch
            {
                ReleaseSpecBitmaps();
                if (_onFinished != null)
                {
                    try { _onFinished(); } catch { }
                }
                _exited.Set();
                return false;
            }
            return _frame0Ready.Wait(timeoutMs);
        }

        public void NotifyLayoutReady()
        {
            if (_layoutReadyMs < 0)
            {
                _layoutReadyMs = (int)_clock.ElapsedMilliseconds;
            }
        }

        public void NotifyContentReady()
        {
            int now = (int)_clock.ElapsedMilliseconds;
            if (_layoutReadyMs < 0) _layoutReadyMs = now;
            if (_contentReadyMs < 0) _contentReadyMs = now;
        }

        public void Cancel()
        {
            _cancelled = true;
        }

        public void WaitExit(int timeoutMs)
        {
            try { _exited.Wait(timeoutMs); } catch { }
        }

        private void ReleaseSpecBitmaps()
        {
            if (_spec.HbmCard != IntPtr.Zero && _spec.HbmCard != _spec.HbmMonitor)
            {
                NativeWin32.DeleteObject(_spec.HbmCard);
            }
            _spec.HbmCard = IntPtr.Zero;
            if (_spec.HbmMonitor != IntPtr.Zero)
            {
                NativeWin32.DeleteObject(_spec.HbmMonitor);
                _spec.HbmMonitor = IntPtr.Zero;
            }
        }

        private static double EaseSpringSmooth(double t)
        {
            if (t <= 0.0) return 0.0;
            if (t >= 1.0) return 1.0;
            double v = (1.0 - (1.0 + SpringK * t) * Math.Exp(-SpringK * t)) / SpringDenom;
            return v < 0.0 ? 0.0 : (v > 1.0 ? 1.0 : v);
        }

        private static double EaseOutQuad(double t)
        {
            if (t <= 0.0) return 0.0;
            if (t >= 1.0) return 1.0;
            double inv = 1.0 - t;
            return 1.0 - inv * inv;
        }

        private static int LerpInt(int a, int b, double t)
        {
            return (int)Math.Round(a + (b - a) * t);
        }

        private static void WaitNextFrame(Stopwatch clock, long frameStartTicks)
        {
            try
            {
                NativeWin32.DwmFlush();
            }
            catch { }
            double elapsedMs = (clock.ElapsedTicks - frameStartTicks) * 1000.0 / Stopwatch.Frequency;
            if (elapsedMs < 7.5)
            {
                int sleepMs = (int)Math.Ceiling(8.0 - elapsedMs);
                if (sleepMs > 0) Thread.Sleep(sleepMs);
            }
        }

        private void Run()
        {
            IntPtr screenDc = IntPtr.Zero;
            IntPtr monMemDc = IntPtr.Zero;
            IntPtr monOld = IntPtr.Zero;
            IntPtr cardMemDc = IntPtr.Zero;
            IntPtr cardOld = IntPtr.Zero;
            OverlayLayerForm scrim = null;
            OverlayLayerForm tint = null;
            OverlayLayerForm card = null;
            int zoomFrames = 0;
            int fadeFrames = 0;
            try
            {
                if (_cancelled)
                {
                    Stats.Cancelled = true;
                    return;
                }
                screenDc = NativeWin32.GetDC(IntPtr.Zero);
                if (screenDc != IntPtr.Zero && _spec.HbmMonitor != IntPtr.Zero)
                {
                    monMemDc = NativeWin32.CreateCompatibleDC(screenDc);
                    if (monMemDc != IntPtr.Zero) monOld = NativeWin32.SelectObject(monMemDc, _spec.HbmMonitor);
                }
                if (screenDc != IntPtr.Zero && _spec.HbmCard != IntPtr.Zero)
                {
                    if (_spec.HbmCard == _spec.HbmMonitor && monMemDc != IntPtr.Zero)
                    {
                        cardMemDc = monMemDc;
                    }
                    else
                    {
                        cardMemDc = NativeWin32.CreateCompatibleDC(screenDc);
                        if (cardMemDc != IntPtr.Zero) cardOld = NativeWin32.SelectObject(cardMemDc, _spec.HbmCard);
                    }
                }

                Rectangle mon = _spec.MonitorRect;
                Rectangle src = _spec.SrcCardRect;
                Rectangle dst = _spec.DstCardRect;
                bool hasCard = cardMemDc != IntPtr.Zero && src.Width >= 32 && src.Height >= 32 && dst.Width >= 32 && dst.Height >= 32;
                bool geometryMoves =
                    Math.Abs(src.X - dst.X) >= 6 ||
                    Math.Abs(src.Y - dst.Y) >= 6 ||
                    Math.Abs(src.Width - dst.Width) >= 6 ||
                    Math.Abs(src.Height - dst.Height) >= 6 ||
                    Math.Abs(_spec.SrcRadius - _spec.DstRadius) >= 2;
                bool doZoom = hasCard && geometryMoves;

                if (_cancelled) return;
                scrim = new OverlayLayerForm(_spec.TintColor, monMemDc == IntPtr.Zero);
                if (monMemDc != IntPtr.Zero)
                {
                    scrim.SetSourceDc(monMemDc, 0, 0, mon.Width, mon.Height);
                }
                IntPtr hScrim = scrim.Handle;
                scrim.SetAlpha(255);
                if (_cancelled) return;
                NativeWin32.SetWindowPos(
                    hScrim, NativeWin32.HWND_TOPMOST, mon.X, mon.Y, mon.Width, mon.Height,
                    NativeWin32.SWP_NOACTIVATE | NativeWin32.SWP_SHOWWINDOW | NativeWin32.SWP_NOREDRAW
                );
                scrim.BlitDirect(mon.Width, mon.Height, false);

                if (_spec.Entering && doZoom)
                {
                    if (_cancelled) return;
                    tint = new OverlayLayerForm(_spec.TintColor, true);
                    IntPtr hTint = tint.Handle;
                    tint.SetAlpha(0);
                    if (_cancelled) return;
                    NativeWin32.SetWindowPos(
                        hTint, NativeWin32.HWND_TOPMOST, mon.X, mon.Y, mon.Width, mon.Height,
                        NativeWin32.SWP_NOACTIVATE | NativeWin32.SWP_SHOWWINDOW | NativeWin32.SWP_NOREDRAW
                    );
                    tint.BlitDirect(mon.Width, mon.Height, false);
                }

                if (doZoom)
                {
                    if (_cancelled) return;
                    card = new OverlayLayerForm(_spec.TintColor, false);
                    card.SetSourceDc(cardMemDc, _spec.CardSrcX, _spec.CardSrcY, _spec.CardBitmapWidth, _spec.CardBitmapHeight);
                    IntPtr hCard = card.Handle;
                    card.SetAlpha(255);
                    card.ApplyRoundRegion(src.Width, src.Height, _spec.SrcRadius);
                    if (_cancelled) return;
                    NativeWin32.SetWindowPos(
                        hCard, NativeWin32.HWND_TOPMOST, src.X, src.Y, src.Width, src.Height,
                        NativeWin32.SWP_NOACTIVATE | NativeWin32.SWP_SHOWWINDOW | NativeWin32.SWP_NOREDRAW
                    );
                    card.BlitDirect(src.Width, src.Height, false);
                }

                // Frame 0 is now visibly covering the pre-swap window; release the main UI thread to swap underneath.
                _frame0Ready.Set();

                const double enterZoomMs = 300.0;
                const double exitZoomMs = 280.0;
                const double exitScrimFadeMs = 185.0;
                const double exitScrimMaxDelayMs = 95.0;
                const double fadeRevealMs = 135.0;
                const double maxSettleMs = 230.0;
                const double postContentSettleMs = 60.0;
                const double hardCapMs = 900.0;

                Stopwatch animSw = Stopwatch.StartNew();
                if (doZoom)
                {
                    double zoomDur = _spec.Entering ? enterZoomMs : exitZoomMs;
                    double scrimFadeStart = -1.0;
                    bool scrimHidden = false;
                    while (!_cancelled && _clock.ElapsedMilliseconds < hardCapMs)
                    {
                        long tickStart = animSw.ElapsedTicks;
                        double elapsed = animSw.Elapsed.TotalMilliseconds;
                        double progress = elapsed / zoomDur;
                        if (progress > 1.0) progress = 1.0;
                        double eased = EaseSpringSmooth(progress);

                        int cx = LerpInt(src.X, dst.X, eased);
                        int cy = LerpInt(src.Y, dst.Y, eased);
                        int cw = Math.Max(16, LerpInt(src.Width, dst.Width, eased));
                        int ch = Math.Max(16, LerpInt(src.Height, dst.Height, eased));
                        int cr = LerpInt(_spec.SrcRadius, _spec.DstRadius, eased);

                        if (_spec.Entering && tint != null)
                        {
                            byte ta = (byte)Math.Round(244.0 * eased);
                            tint.SetAlpha(ta);
                        }
                        else if (!_spec.Entering && !scrimHidden)
                        {
                            if (scrimFadeStart < 0.0 && (_layoutReadyMs >= 0 || elapsed >= exitScrimMaxDelayMs))
                            {
                                scrimFadeStart = elapsed;
                            }
                            if (scrimFadeStart >= 0.0)
                            {
                                double su = (elapsed - scrimFadeStart) / exitScrimFadeMs;
                                if (su >= 1.0)
                                {
                                    scrim.SetAlpha(0);
                                    NativeWin32.ShowWindow(scrim.Handle, 0);
                                    scrimHidden = true;
                                }
                                else
                                {
                                    scrim.SetAlpha((byte)Math.Round(255.0 * (1.0 - EaseOutQuad(su))));
                                }
                            }
                        }

                        bool isFinalFrame = progress >= 1.0;
                        card.ApplyRoundRegion(cw, ch, cr);
                        NativeWin32.SetWindowPos(
                            card.Handle, NativeWin32.HWND_TOPMOST, cx, cy, cw, ch,
                            NativeWin32.SWP_NOACTIVATE | NativeWin32.SWP_NOREDRAW | NativeWin32.SWP_NOCOPYBITS
                        );
                        card.BlitDirect(cw, ch, isFinalFrame);
                        zoomFrames++;
                        Application.DoEvents();

                        if (isFinalFrame) break;
                        WaitNextFrame(animSw, tickStart);
                    }

                    // Ensure exit scrim finishes clearing behind the landed card before final settle.
                    if (!_spec.Entering && !scrimHidden && scrim != null)
                    {
                        scrim.SetAlpha(0);
                        NativeWin32.ShowWindow(scrim.Handle, 0);
                    }
                }
                else
                {
                    // Fade-only fallback when card rect didn't change or capture unavailable.
                    double holdMs = _spec.ExpectRdpResize ? 140.0 : 90.0;
                    while (!_cancelled && animSw.Elapsed.TotalMilliseconds < holdMs && _clock.ElapsedMilliseconds < hardCapMs)
                    {
                        long tickStart = animSw.ElapsedTicks;
                        Application.DoEvents();
                        WaitNextFrame(animSw, tickStart);
                    }
                }

                // Settle window: hold the crisp landed snapshot briefly while mstscax paints the resized desktop.
                Stopwatch settleSw = Stopwatch.StartNew();
                double settleBudget = _spec.ExpectRdpResize ? maxSettleMs : 60.0;
                while (!_cancelled && settleSw.Elapsed.TotalMilliseconds < settleBudget && _clock.ElapsedMilliseconds < hardCapMs - fadeRevealMs)
                {
                    int readyAt = _spec.ExpectRdpResize ? _contentReadyMs : _layoutReadyMs;
                    if (readyAt >= 0)
                    {
                        double sinceReady = _clock.ElapsedMilliseconds - readyAt;
                        double minWait = _spec.ExpectRdpResize ? postContentSettleMs : 16.0;
                        if (sinceReady >= minWait) break;
                    }
                    long tickStart = settleSw.ElapsedTicks;
                    Application.DoEvents();
                    WaitNextFrame(settleSw, tickStart);
                }

                // Before cross-fading on ENTER, eliminate multi-layer alpha stacking (which would look milky):
                // hide scrim completely and crop tint strictly to the top bar strip above the landed card,
                // so card performs a pure 1:1 optical dissolve directly into the crisp live RDP viewport.
                if (_cancelled) return;
                bool tintBarOnly = false;
                if (_spec.Entering && doZoom)
                {
                    if (scrim != null)
                    {
                        scrim.SetAlpha(0);
                        NativeWin32.ShowWindow(scrim.Handle, 0);
                    }
                    if (tint != null)
                    {
                        int topStripH = Math.Max(0, dst.Y - mon.Y);
                        if (topStripH > 0)
                        {
                            if (_cancelled) return;
                            NativeWin32.SetWindowPos(
                                tint.Handle, NativeWin32.HWND_TOPMOST, mon.X, mon.Y, mon.Width, topStripH,
                                NativeWin32.SWP_NOACTIVATE | NativeWin32.SWP_NOREDRAW | NativeWin32.SWP_NOCOPYBITS
                            );
                            if (_cancelled) return;
                            tint.BlitDirect(mon.Width, topStripH, false);
                            tintBarOnly = true;
                        }
                        else
                        {
                            tint.SetAlpha(0);
                            NativeWin32.ShowWindow(tint.Handle, 0);
                        }
                    }
                }

                // GPU-composited VSync alpha cross-fade reveal into the crisp live window underneath.
                Stopwatch fadeSw = Stopwatch.StartNew();
                while (!_cancelled && _clock.ElapsedMilliseconds < hardCapMs + 120.0)
                {
                    long tickStart = fadeSw.ElapsedTicks;
                    double u = fadeSw.Elapsed.TotalMilliseconds / fadeRevealMs;
                    if (u > 1.0) u = 1.0;
                    double inv = 1.0 - EaseOutQuad(u);
                    byte a = (byte)Math.Round(255.0 * inv);
                    if (card != null) card.SetAlpha(a);
                    if (tintBarOnly && tint != null)
                    {
                        tint.SetAlpha((byte)Math.Round(244.0 * inv));
                    }
                    else if (!doZoom && scrim != null)
                    {
                        scrim.SetAlpha(a);
                    }
                    fadeFrames++;
                    Application.DoEvents();
                    if (u >= 1.0) break;
                    WaitNextFrame(fadeSw, tickStart);
                }

                Stats.Completed = !_cancelled;
                Stats.Cancelled = _cancelled;
            }
            catch
            {
                Stats.Completed = false;
            }
            finally
            {
                if (!_frame0Ready.IsSet) _frame0Ready.Set();
                Stats.Cancelled = _cancelled;
                Stats.ZoomFrames = zoomFrames;
                Stats.FadeFrames = fadeFrames;
                Stats.LayoutReadyMs = _layoutReadyMs;
                Stats.ContentReadyMs = _contentReadyMs;
                Stats.TotalMs = (int)_clock.ElapsedMilliseconds;

                if (card != null) { try { card.Dispose(); } catch { } }
                if (tint != null) { try { tint.Dispose(); } catch { } }
                if (scrim != null) { try { scrim.Dispose(); } catch { } }

                if (cardMemDc != IntPtr.Zero && cardMemDc != monMemDc)
                {
                    if (cardOld != IntPtr.Zero) NativeWin32.SelectObject(cardMemDc, cardOld);
                    NativeWin32.DeleteDC(cardMemDc);
                }
                if (monMemDc != IntPtr.Zero)
                {
                    if (monOld != IntPtr.Zero) NativeWin32.SelectObject(monMemDc, monOld);
                    NativeWin32.DeleteDC(monMemDc);
                }
                if (screenDc != IntPtr.Zero)
                {
                    NativeWin32.ReleaseDC(IntPtr.Zero, screenDc);
                }
                ReleaseSpecBitmaps();
                if (_onFinished != null)
                {
                    try { _onFinished(); } catch { }
                }
                _exited.Set();
            }
        }
    }

    public static class WindowHelper
    {
        private sealed class SavedWindowState
        {
            public long Style;
            public long ExStyle;
            public bool WasMaximized;
            public NativeWin32.WINDOWPLACEMENT Placement;
            public Rectangle WindowRect;
            public Rectangle WorkRect;
            public Rectangle MonitorRect;
            public Rectangle RdpScreenRect;
            public int RdpCornerRadius;
            public bool HasRdpRect;
        }

        private sealed class SavedIcons
        {
            public IntPtr Small;
            public IntPtr Big;
        }

        private static readonly object _stateLock = new object();
        private static readonly object TransitionLock = new object();
        private static readonly Dictionary<long, SavedWindowState> FullscreenStates = new Dictionary<long, SavedWindowState>();
        private static readonly Dictionary<long, SavedIcons> IconHandles = new Dictionary<long, SavedIcons>();
        private static readonly Dictionary<long, FullscreenTransitionSession> ActiveTransitions = new Dictionary<long, FullscreenTransitionSession>();
        private static string _lastDiagnosticsJson = "{}";
        private static FullscreenTransitionSession _lastSession;

        public static void SetAppUserModelId(string appId)
        {
            if (!string.IsNullOrWhiteSpace(appId))
            {
                try { NativeWin32.SetCurrentProcessExplicitAppUserModelID(appId); } catch { }
            }
        }

        public static bool SetWindowIcon(IntPtr hwnd, string icoPath)
        {
            if (hwnd == IntPtr.Zero || string.IsNullOrWhiteSpace(icoPath)) return false;
            int smW = NativeWin32.GetSystemMetrics(NativeWin32.SM_CXSMICON);
            int smH = NativeWin32.GetSystemMetrics(NativeWin32.SM_CYSMICON);
            int lgW = NativeWin32.GetSystemMetrics(NativeWin32.SM_CXICON);
            int lgH = NativeWin32.GetSystemMetrics(NativeWin32.SM_CYICON);

            IntPtr hSmall = NativeWin32.LoadImage(IntPtr.Zero, icoPath, NativeWin32.IMAGE_ICON, smW, smH, NativeWin32.LR_LOADFROMFILE);
            IntPtr hBig = NativeWin32.LoadImage(IntPtr.Zero, icoPath, NativeWin32.IMAGE_ICON, lgW, lgH, NativeWin32.LR_LOADFROMFILE);
            if (hSmall == IntPtr.Zero && hBig == IntPtr.Zero) return false;

            lock (_stateLock)
            {
                long key = hwnd.ToInt64();
                SavedIcons icons;
                if (!IconHandles.TryGetValue(key, out icons)) icons = new SavedIcons();
                if (hSmall != IntPtr.Zero)
                {
                    NativeWin32.SendMessage(hwnd, NativeWin32.WM_SETICON, new IntPtr(NativeWin32.ICON_SMALL), hSmall);
                    if (icons.Small != IntPtr.Zero && icons.Small != hSmall) NativeWin32.DestroyIcon(icons.Small);
                    icons.Small = hSmall;
                }
                if (hBig != IntPtr.Zero)
                {
                    NativeWin32.SendMessage(hwnd, NativeWin32.WM_SETICON, new IntPtr(NativeWin32.ICON_BIG), hBig);
                    if (icons.Big != IntPtr.Zero && icons.Big != hBig) NativeWin32.DestroyIcon(icons.Big);
                    icons.Big = hBig;
                }
                IconHandles[key] = icons;
            }
            return true;
        }

        public static void CleanupWindow(long hwndId)
        {
            CancelActiveTransition(hwndId);
            lock (_stateLock)
            {
                FullscreenStates.Remove(hwndId);
                SavedIcons icons;
                if (!IconHandles.TryGetValue(hwndId, out icons)) return;
                IconHandles.Remove(hwndId);
                IntPtr hwnd = new IntPtr(hwndId);
                if (icons.Small != IntPtr.Zero)
                {
                    NativeWin32.SendMessage(hwnd, NativeWin32.WM_SETICON, new IntPtr(NativeWin32.ICON_SMALL), IntPtr.Zero);
                    NativeWin32.DestroyIcon(icons.Small);
                }
                if (icons.Big != IntPtr.Zero)
                {
                    NativeWin32.SendMessage(hwnd, NativeWin32.WM_SETICON, new IntPtr(NativeWin32.ICON_BIG), IntPtr.Zero);
                    NativeWin32.DestroyIcon(icons.Big);
                }
            }
        }

        public static void SetDarkTitleBar(IntPtr hwnd, bool dark)
        {
            if (hwnd == IntPtr.Zero) return;
            NativeWin32.SetDwmInt(hwnd, NativeWin32.DWMWA_USE_IMMERSIVE_DARK_MODE, dark ? 1 : 0);
        }

        public static string GetLastFullscreenDiagnostics()
        {
            return _lastDiagnosticsJson;
        }

        public static string GetLastTransitionStatsJson()
        {
            FullscreenTransitionSession s;
            lock (TransitionLock)
            {
                s = _lastSession;
            }
            if (s == null || s.Stats == null) return "{}";
            FullscreenTransitionStats st = s.Stats;
            return string.Format(
                CultureInfo.InvariantCulture,
                "{{\"capture_mode\":\"{0}\",\"completed\":{1},\"cancelled\":{2},\"zoom_frames\":{3},\"fade_frames\":{4},\"layout_ready_ms\":{5},\"content_ready_ms\":{6},\"total_ms\":{7}}}",
                st.CaptureMode ?? "none",
                st.Completed ? "true" : "false",
                st.Cancelled ? "true" : "false",
                st.ZoomFrames,
                st.FadeFrames,
                st.LayoutReadyMs,
                st.ContentReadyMs,
                st.TotalMs
            );
        }

        public static void WaitForLastTransition(int timeoutMs)
        {
            FullscreenTransitionSession s;
            lock (TransitionLock)
            {
                s = _lastSession;
            }
            if (s != null) s.WaitExit(timeoutMs);
        }

        public static void NotifyTransitionLayoutReady(IntPtr hwnd)
        {
            if (hwnd == IntPtr.Zero) return;
            NotifyTransitionLayoutReadyById(hwnd.ToInt64());
        }

        public static void NotifyTransitionContentReady(IntPtr hwnd)
        {
            if (hwnd == IntPtr.Zero) return;
            NotifyTransitionContentReadyById(hwnd.ToInt64());
        }

        public static void NotifyTransitionLayoutReadyById(long hwndKey)
        {
            if (hwndKey == 0L) return;
            FullscreenTransitionSession s;
            lock (TransitionLock)
            {
                ActiveTransitions.TryGetValue(hwndKey, out s);
            }
            if (s != null) s.NotifyLayoutReady();
        }

        public static void NotifyTransitionContentReadyById(long hwndKey)
        {
            if (hwndKey == 0L) return;
            FullscreenTransitionSession s;
            lock (TransitionLock)
            {
                ActiveTransitions.TryGetValue(hwndKey, out s);
            }
            if (s != null) s.NotifyContentReady();
        }

        public static void CancelActiveTransition(long key)
        {
            FullscreenTransitionSession prev = null;
            lock (TransitionLock)
            {
                if (ActiveTransitions.TryGetValue(key, out prev))
                {
                    ActiveTransitions.Remove(key);
                }
            }
            if (prev != null)
            {
                prev.Cancel();
                prev.WaitExit(180);
            }
        }

        private static string FormatRect(NativeWin32.RECT r)
        {
            return string.Format(
                CultureInfo.InvariantCulture,
                "[{0},{1},{2},{3}]",
                r.Left, r.Top, r.Right - r.Left, r.Bottom - r.Top
            );
        }

        private static FullscreenTransitionSpec BuildTransitionSpec(
            IntPtr hwnd,
            bool enable,
            Rectangle monRect,
            Rectangle beforeWinRect,
            IntPtr rdpHostHwnd,
            int barHeightPx,
            int windowedRadiusPx,
            bool darkTheme,
            bool rdpConnected,
            bool wasMaximized,
            SavedWindowState savedForExit)
        {
            int safeBar = Math.Max(0, Math.Min(barHeightPx, monRect.Height / 4));
            Rectangle fsRdpRect = new Rectangle(monRect.X, monRect.Y + safeBar, monRect.Width, Math.Max(1, monRect.Height - safeBar));

            Rectangle srcCard = Rectangle.Empty;
            Rectangle dstCard = Rectangle.Empty;
            int srcR = 0;
            int dstR = 0;
            bool useRdpCard = false;

            if (enable)
            {
                if (rdpHostHwnd != IntPtr.Zero && rdpConnected)
                {
                    NativeWin32.RECT rr;
                    if (NativeWin32.GetWindowRect(rdpHostHwnd, out rr))
                    {
                        Rectangle rRect = NativeWin32.ToRectangle(rr);
                        if (rRect.Width >= 32 && rRect.Height >= 32)
                        {
                            srcCard = rRect;
                            dstCard = fsRdpRect;
                            srcR = Math.Max(0, windowedRadiusPx);
                            dstR = 0;
                            useRdpCard = true;
                        }
                    }
                }
                if (!useRdpCard)
                {
                    srcCard = beforeWinRect;
                    dstCard = monRect;
                    srcR = wasMaximized ? 0 : 8;
                    dstR = 0;
                }
            }
            else if (savedForExit != null)
            {
                if (rdpConnected && savedForExit.HasRdpRect && savedForExit.MonitorRect == monRect &&
                    savedForExit.RdpScreenRect.Width >= 32 && savedForExit.RdpScreenRect.Height >= 32)
                {
                    srcCard = fsRdpRect;
                    dstCard = savedForExit.RdpScreenRect;
                    srcR = 0;
                    dstR = Math.Max(0, savedForExit.RdpCornerRadius);
                    useRdpCard = true;
                }
                else if (savedForExit.WindowRect.Width >= 32 && savedForExit.WindowRect.Height >= 32 &&
                    savedForExit.MonitorRect == monRect)
                {
                    srcCard = monRect;
                    dstCard = savedForExit.WasMaximized && savedForExit.WorkRect.Width >= 32 && savedForExit.WorkRect.Height >= 32
                        ? savedForExit.WorkRect
                        : savedForExit.WindowRect;
                    srcR = 0;
                    dstR = savedForExit.WasMaximized ? 0 : 8;
                }
            }

            // Clamp card rects into monitor bounds so sub-rect BitBlt never reads outside hbmMonitor.
            Rectangle clippedSrc = Rectangle.Intersect(srcCard, monRect);
            if (clippedSrc.Width < 32 || clippedSrc.Height < 32) clippedSrc = Rectangle.Empty;

            Rectangle windowCapture = new Rectangle(
                clippedSrc.X - srcCard.X, clippedSrc.Y - srcCard.Y, clippedSrc.Width, clippedSrc.Height);
            IntPtr hbmMon = NativeWin32.CaptureScreenRegion(monRect);
            IntPtr hbmCard = IntPtr.Zero;
            int cardSrcX = 0;
            int cardSrcY = 0;
            int cardW = 0;
            int cardH = 0;
            string captureMode = "fade_only";

            if (hbmMon != IntPtr.Zero && !clippedSrc.IsEmpty)
            {
                hbmCard = hbmMon;
                cardSrcX = clippedSrc.X - monRect.X;
                cardSrcY = clippedSrc.Y - monRect.Y;
                cardW = clippedSrc.Width;
                cardH = clippedSrc.Height;
                captureMode = useRdpCard ? "screen_rdp" : "screen_window";

                // If desktop BitBlt returned pure black (e.g. restricted virtual session), fall back to direct HWND capture.
                if (!NativeWin32.BitmapHasNonBlackSample(hbmMon, monRect.Width, monRect.Height))
                {
                    IntPtr targetHwnd = useRdpCard ? rdpHostHwnd : hwnd;
                    IntPtr alt = NativeWin32.CaptureWindowRegion(targetHwnd, windowCapture, useRdpCard);
                    if (alt != IntPtr.Zero && NativeWin32.BitmapHasNonBlackSample(alt, clippedSrc.Width, clippedSrc.Height))
                    {
                        NativeWin32.DeleteObject(hbmMon);
                        hbmMon = IntPtr.Zero;
                        hbmCard = alt;
                        cardSrcX = 0;
                        cardSrcY = 0;
                        captureMode = useRdpCard ? "hwnd_rdp" : "printwindow_window";
                    }
                    else if (alt != IntPtr.Zero)
                    {
                        NativeWin32.DeleteObject(alt);
                    }
                }
            }
            else if (!clippedSrc.IsEmpty)
            {
                IntPtr targetHwnd = useRdpCard ? rdpHostHwnd : hwnd;
                IntPtr alt = NativeWin32.CaptureWindowRegion(targetHwnd, windowCapture, useRdpCard);
                if (alt != IntPtr.Zero)
                {
                    hbmCard = alt;
                    cardW = clippedSrc.Width;
                    cardH = clippedSrc.Height;
                    captureMode = useRdpCard ? "hwnd_rdp" : "printwindow_window";
                }
            }

            return new FullscreenTransitionSpec
            {
                Entering = enable,
                MonitorRect = monRect,
                SrcCardRect = clippedSrc.IsEmpty ? srcCard : clippedSrc,
                DstCardRect = dstCard,
                SrcRadius = srcR,
                DstRadius = dstR,
                TintColor = darkTheme ? Color.FromArgb(13, 20, 36) : Color.FromArgb(230, 237, 248),
                ExpectRdpResize = rdpConnected && useRdpCard,
                HbmMonitor = hbmMon,
                HbmCard = hbmCard,
                CardBitmapWidth = cardW,
                CardBitmapHeight = cardH,
                CardSrcX = cardSrcX,
                CardSrcY = cardSrcY,
                CaptureMode = captureMode
            };
        }

        /// <summary>
        /// Instant borderless fullscreen toggle without visual overlay (kept for backward compatibility).
        /// </summary>
        public static bool SetFullscreen(IntPtr hwnd, bool enable)
        {
            return SetFullscreenInternal(hwnd, enable, false, IntPtr.Zero, 0, 0, false, false);
        }

        /// <summary>
        /// Smooth VSync-locked native zoom + cross-fade fullscreen toggle running on a dedicated STA thread,
        /// masking Win32 frame swap, WebView2 reflow, and RDP DISP resolution-change flicker.
        /// </summary>
        public static bool SetFullscreenAnimated(
            IntPtr hwnd,
            bool enable,
            IntPtr rdpHostHwnd,
            int barHeightPx,
            int windowedRadiusPx,
            bool darkTheme,
            bool rdpConnected)
        {
            return SetFullscreenInternal(hwnd, enable, true, rdpHostHwnd, barHeightPx, windowedRadiusPx, darkTheme, rdpConnected);
        }

        private static bool SetFullscreenInternal(
            IntPtr hwnd,
            bool enable,
            bool animate,
            IntPtr rdpHostHwnd,
            int barHeightPx,
            int windowedRadiusPx,
            bool darkTheme,
            bool rdpConnected)
        {
            if (hwnd == IntPtr.Zero) return enable;
            long key = hwnd.ToInt64();
            SavedWindowState savedForExit;
            bool currently;
            lock (_stateLock)
            {
                currently = FullscreenStates.TryGetValue(key, out savedForExit);
            }
            if (enable == currently) return currently;

            CancelActiveTransition(key);
            if (enable && NativeWin32.IsIconic(hwnd))
            {
                NativeWin32.ShowWindow(hwnd, NativeWin32.SW_RESTORE);
            }
            bool wasMaximized = enable && (NativeWin32.GetWindowLongAuto(hwnd, NativeWin32.GWL_STYLE) & NativeWin32.WS_MAXIMIZE) != 0;

            NativeWin32.RECT beforeRect;
            NativeWin32.GetWindowRect(hwnd, out beforeRect);
            IntPtr mon = NativeWin32.MonitorFromWindow(hwnd, NativeWin32.MONITOR_DEFAULTTONEAREST);
            NativeWin32.MONITORINFO mi = new NativeWin32.MONITORINFO();
            mi.cbSize = Marshal.SizeOf(typeof(NativeWin32.MONITORINFO));
            bool hasMon = NativeWin32.GetMonitorInfo(mon, ref mi);
            if (enable && !hasMon)
            {
                return false;
            }
            Rectangle monRect = hasMon ? NativeWin32.ToRectangle(mi.rcMonitor) : NativeWin32.ToRectangle(beforeRect);
            uint dpi = NativeWin32.SafeGetDpiForWindow(hwnd);

            bool overlayStarted = false;
            string captureMode = "disabled";
            if (animate && monRect.Width >= 320 && monRect.Height >= 240)
            {
                int resolvedBar = barHeightPx > 0 ? barHeightPx : (int)Math.Round(38.0 * dpi / 96.0);
                FullscreenTransitionSpec spec = BuildTransitionSpec(
                    hwnd, enable, monRect, NativeWin32.ToRectangle(beforeRect),
                    rdpHostHwnd, resolvedBar, windowedRadiusPx, darkTheme, rdpConnected, wasMaximized, savedForExit
                );
                captureMode = spec.CaptureMode;
                FullscreenTransitionSession session = null;
                session = new FullscreenTransitionSession(spec, delegate
                {
                    lock (TransitionLock)
                    {
                        FullscreenTransitionSession cur;
                        if (ActiveTransitions.TryGetValue(key, out cur) && object.ReferenceEquals(cur, session))
                        {
                            ActiveTransitions.Remove(key);
                        }
                    }
                });
                lock (TransitionLock)
                {
                    ActiveTransitions[key] = session;
                    _lastSession = session;
                }
                overlayStarted = session.StartAndAwaitFrame0(220);
            }

            int swpPasses = 0;
            int cornersHr = 0;
            int taskbarHr = 0;

            NativeWin32.SetDwmInt(hwnd, NativeWin32.DWMWA_TRANSITIONS_FORCEDISABLED, 1);
            try
            {
                if (enable)
                {
                    NativeWin32.WINDOWPLACEMENT wp = new NativeWin32.WINDOWPLACEMENT();
                    wp.length = Marshal.SizeOf(typeof(NativeWin32.WINDOWPLACEMENT));
                    NativeWin32.GetWindowPlacement(hwnd, ref wp);

                    long style = NativeWin32.GetWindowLongAuto(hwnd, NativeWin32.GWL_STYLE);
                    long exStyle = NativeWin32.GetWindowLongAuto(hwnd, NativeWin32.GWL_EXSTYLE);
                    wasMaximized = (style & NativeWin32.WS_MAXIMIZE) != 0 || wp.showCmd == NativeWin32.SW_SHOWMAXIMIZED;

                    SavedWindowState saved = new SavedWindowState
                    {
                        Style = style,
                        ExStyle = exStyle,
                        WasMaximized = wasMaximized,
                        Placement = wp,
                        WindowRect = NativeWin32.ToRectangle(beforeRect),
                        WorkRect = NativeWin32.ToRectangle(mi.rcWork),
                        MonitorRect = monRect,
                        RdpCornerRadius = Math.Max(0, windowedRadiusPx)
                    };
                    if (rdpHostHwnd != IntPtr.Zero)
                    {
                        NativeWin32.RECT rr;
                        if (NativeWin32.GetWindowRect(rdpHostHwnd, out rr))
                        {
                            Rectangle rRect = NativeWin32.ToRectangle(rr);
                            if (rRect.Width >= 32 && rRect.Height >= 32)
                            {
                                saved.RdpScreenRect = rRect;
                                saved.HasRdpRect = true;
                            }
                        }
                    }
                    lock (_stateLock) { FullscreenStates[key] = saved; }

                    long fsStyle = style & ~(
                        NativeWin32.WS_CAPTION |
                        NativeWin32.WS_THICKFRAME |
                        NativeWin32.WS_MINIMIZEBOX |
                        NativeWin32.WS_MAXIMIZEBOX |
                        NativeWin32.WS_SYSMENU |
                        NativeWin32.WS_BORDER |
                        NativeWin32.WS_DLGFRAME |
                        NativeWin32.WS_MAXIMIZE |
                        NativeWin32.WS_MINIMIZE
                    );
                    long fsExStyle = exStyle & ~(
                        NativeWin32.WS_EX_DLGMODALFRAME |
                        NativeWin32.WS_EX_WINDOWEDGE |
                        NativeWin32.WS_EX_CLIENTEDGE |
                        NativeWin32.WS_EX_STATICEDGE
                    );

                    NativeWin32.SetWindowLongAuto(hwnd, NativeWin32.GWL_STYLE, fsStyle);
                    NativeWin32.SetWindowLongAuto(hwnd, NativeWin32.GWL_EXSTYLE, fsExStyle);

                    int w = mi.rcMonitor.Right - mi.rcMonitor.Left;
                    int h = mi.rcMonitor.Bottom - mi.rcMonitor.Top;
                    const uint swpFlags = NativeWin32.SWP_NOOWNERZORDER | NativeWin32.SWP_FRAMECHANGED | NativeWin32.SWP_SHOWWINDOW;

                    // Clearing WS_MAXIMIZE causes WinForms/USER32 inside the first SWP_FRAMECHANGED to
                    // snap the window back to rcNormalPosition; verify GetWindowRect and re-apply if needed.
                    NativeWin32.RECT afterCheck;
                    for (int pass = 1; pass <= 3; pass++)
                    {
                        swpPasses = pass;
                        NativeWin32.SetWindowPos(hwnd, NativeWin32.HWND_TOP, mi.rcMonitor.Left, mi.rcMonitor.Top, w, h, swpFlags);
                        NativeWin32.GetWindowRect(hwnd, out afterCheck);
                        if (NativeWin32.RectEquals(afterCheck, mi.rcMonitor))
                        {
                            break;
                        }
                    }

                    NativeWin32.GetWindowRect(hwnd, out afterCheck);
                    if (!NativeWin32.RectEquals(afterCheck, mi.rcMonitor))
                    {
                        Form managedForm = Control.FromHandle(hwnd) as Form;
                        if (managedForm != null && !managedForm.IsDisposed)
                        {
                            managedForm.Bounds = monRect;
                            NativeWin32.SetWindowPos(hwnd, NativeWin32.HWND_TOP, mi.rcMonitor.Left, mi.rcMonitor.Top, w, h, swpFlags);
                            swpPasses++;
                        }
                    }

                    // Apply Win11 DWM borderless/square-corner attributes AFTER the frame swap commits.
                    NativeWin32.SetDwmFrameMargins(hwnd, 0);
                    cornersHr = NativeWin32.SetDwmInt(hwnd, NativeWin32.DWMWA_WINDOW_CORNER_PREFERENCE, NativeWin32.DWMWCP_DONOTROUND);
                    NativeWin32.SetDwmInt(hwnd, NativeWin32.DWMWA_BORDER_COLOR, NativeWin32.DWMWA_COLOR_NONE);
                    taskbarHr = NativeWin32.MarkTaskbarFullscreen(hwnd, true);

                    RecordDiagnostics(true, wasMaximized, swpPasses, dpi, beforeRect, mi.rcMonitor, mi.rcWork, hwnd, cornersHr, taskbarHr, overlayStarted, captureMode);
                    return true;
                }

                SavedWindowState restore = savedForExit;
                lock (_stateLock) { FullscreenStates.Remove(key); }
                wasMaximized = restore.WasMaximized;

                long restoredStyle = restore.Style & ~NativeWin32.WS_MAXIMIZE;
                NativeWin32.SetWindowLongAuto(hwnd, NativeWin32.GWL_STYLE, restoredStyle);
                NativeWin32.SetWindowLongAuto(hwnd, NativeWin32.GWL_EXSTYLE, restore.ExStyle);
                NativeWin32.SetDwmFrameMargins(hwnd, 0);
                cornersHr = NativeWin32.SetDwmInt(hwnd, NativeWin32.DWMWA_WINDOW_CORNER_PREFERENCE, NativeWin32.DWMWCP_DEFAULT);
                NativeWin32.SetDwmInt(hwnd, NativeWin32.DWMWA_BORDER_COLOR, NativeWin32.DWMWA_COLOR_DEFAULT);
                taskbarHr = NativeWin32.MarkTaskbarFullscreen(hwnd, false);

                NativeWin32.WINDOWPLACEMENT restoreWp = restore.Placement;
                restoreWp.length = Marshal.SizeOf(typeof(NativeWin32.WINDOWPLACEMENT));
                NativeWin32.SetWindowPlacement(hwnd, ref restoreWp);
                NativeWin32.SetWindowPos(
                    hwnd, NativeWin32.HWND_TOP, 0, 0, 0, 0,
                    NativeWin32.SWP_NOMOVE | NativeWin32.SWP_NOSIZE | NativeWin32.SWP_NOZORDER |
                    NativeWin32.SWP_NOOWNERZORDER | NativeWin32.SWP_FRAMECHANGED
                );
                swpPasses = 1;

                if (wasMaximized && (NativeWin32.GetWindowLongAuto(hwnd, NativeWin32.GWL_STYLE) & NativeWin32.WS_MAXIMIZE) == 0)
                {
                    NativeWin32.ShowWindow(hwnd, NativeWin32.SW_SHOWMAXIMIZED);
                    swpPasses = 2;
                }

                RecordDiagnostics(false, wasMaximized, swpPasses, dpi, beforeRect, mi.rcMonitor, mi.rcWork, hwnd, cornersHr, taskbarHr, overlayStarted, captureMode);
                return false;
            }
            finally
            {
                NativeWin32.SetDwmInt(hwnd, NativeWin32.DWMWA_TRANSITIONS_FORCEDISABLED, 0);
            }
        }

        private static void RecordDiagnostics(
            bool entering,
            bool wasMaximized,
            int swpPasses,
            uint dpi,
            NativeWin32.RECT beforeRect,
            NativeWin32.RECT monRect,
            NativeWin32.RECT workRect,
            IntPtr hwnd,
            int cornersHr,
            int taskbarHr,
            bool overlayStarted,
            string captureMode)
        {
            NativeWin32.RECT afterRect;
            NativeWin32.GetWindowRect(hwnd, out afterRect);
            long style = NativeWin32.GetWindowLongAuto(hwnd, NativeWin32.GWL_STYLE);
            Form f = Control.FromHandle(hwnd) as Form;
            string client = f != null && !f.IsDisposed
                ? string.Format(CultureInfo.InvariantCulture, "[{0},{1}]", f.ClientSize.Width, f.ClientSize.Height)
                : "[0,0]";
            _lastDiagnosticsJson = string.Format(
                CultureInfo.InvariantCulture,
                "{{\"entering\":{0},\"was_maximized\":{1},\"swp_passes\":{2},\"dpi\":{3},\"before\":{4},\"monitor\":{5},\"work\":{6},\"after\":{7},\"client\":{8},\"style\":\"0x{9:X8}\",\"corners_hr\":{10},\"taskbar_hr\":{11},\"overlay_started\":{12},\"capture_mode\":\"{13}\"}}",
                entering ? "true" : "false",
                wasMaximized ? "true" : "false",
                swpPasses,
                dpi,
                FormatRect(beforeRect),
                FormatRect(monRect),
                FormatRect(workRect),
                FormatRect(afterRect),
                client,
                unchecked((uint)style),
                cornersHr,
                taskbarHr,
                overlayStarted ? "true" : "false",
                captureMode ?? "none"
            );
        }
    }

    /// <summary>
    /// Plain WinForms clipping Panel that hosts the inner mstscax AxHost.
    /// Because mstscax does not own the Panel HWND, ATL IOleInPlaceObject::SetObjectRects
    /// cannot reset our rounded SetWindowRgn or expose white/gray square border corners.
    /// </summary>
    public class NativeRdpHost : Panel, ISupportInitialize
    {
        private sealed class InnerRdpAxHost : AxHost
        {
            private readonly NativeRdpHost _owner;
            private IMsTscAxEvents_Event _events;
            private IMsTscAxEvents_OnConnectedEventHandler _onConnected;
            private IMsTscAxEvents_OnLoginCompleteEventHandler _onLoginComplete;
            private IMsTscAxEvents_OnAutoReconnectedEventHandler _onAutoReconnected;
            private IMsTscAxEvents_OnRemoteDesktopSizeChangeEventHandler _onDesktopSizeChange;
            private IMsTscAxEvents_OnDisconnectedEventHandler _onDisconnected;

            public InnerRdpAxHost(NativeRdpHost owner)
                : base("A0C63C30-F08D-4AB4-907C-34905D770C7D")
            {
                _owner = owner;
            }

            protected override void CreateSink()
            {
                try
                {
                    _events = GetOcx() as IMsTscAxEvents_Event;
                    if (_events == null) return;
                    _onConnected = new IMsTscAxEvents_OnConnectedEventHandler(_owner.HandleConnected);
                    _onLoginComplete = new IMsTscAxEvents_OnLoginCompleteEventHandler(_owner.HandleLoginComplete);
                    _onAutoReconnected = new IMsTscAxEvents_OnAutoReconnectedEventHandler(_owner.HandleAutoReconnected);
                    _onDesktopSizeChange = new IMsTscAxEvents_OnRemoteDesktopSizeChangeEventHandler(_owner.HandleDesktopSizeChange);
                    _onDisconnected = new IMsTscAxEvents_OnDisconnectedEventHandler(_owner.HandleDisconnected);
                    _events.OnConnected += _onConnected;
                    _events.OnLoginComplete += _onLoginComplete;
                    _events.OnAutoReconnected += _onAutoReconnected;
                    _events.OnRemoteDesktopSizeChange += _onDesktopSizeChange;
                    _events.OnDisconnected += _onDisconnected;
                }
                catch
                {
                    _events = null;
                }
            }

            protected override void DetachSink()
            {
                if (_events != null)
                {
                    try
                    {
                        if (_onConnected != null) _events.OnConnected -= _onConnected;
                        if (_onLoginComplete != null) _events.OnLoginComplete -= _onLoginComplete;
                        if (_onAutoReconnected != null) _events.OnAutoReconnected -= _onAutoReconnected;
                        if (_onDesktopSizeChange != null) _events.OnRemoteDesktopSizeChange -= _onDesktopSizeChange;
                        if (_onDisconnected != null) _events.OnDisconnected -= _onDisconnected;
                    }
                    catch { }
                    _events = null;
                }
                _onConnected = null;
                _onLoginComplete = null;
                _onAutoReconnected = null;
                _onDesktopSizeChange = null;
                _onDisconnected = null;
            }
        }

        private readonly InnerRdpAxHost _ax;
        private IMsRdpClient10 _client;
        private int _displayGeneration = 0;
        private int _cornerRadius = 0;
        private int _appliedWidth = -1;
        private int _appliedHeight = -1;
        private int _appliedRadius = -1;
        private bool _dynamicResize = true;
        private int _fixedWidth = 1920;
        private int _fixedHeight = 1080;
        private int _sessionWidth = 0;
        private int _sessionHeight = 0;
        private uint _initialScale = 100;

        public NativeRdpHost()
        {
            BorderStyle = BorderStyle.None;
            Margin = Padding.Empty;
            Padding = Padding.Empty;
            BackColor = Color.FromArgb(230, 237, 248);

            _ax = new InnerRdpAxHost(this);
            _ax.Margin = Padding.Empty;
            _ax.Dock = DockStyle.Fill;
            _ax.BeginInit();
            Controls.Add(_ax);
            _ax.EndInit();
        }

        protected override CreateParams CreateParams
        {
            get
            {
                CreateParams cp = base.CreateParams;
                cp.Style |= (int)(NativeWin32.WS_CLIPCHILDREN | NativeWin32.WS_CLIPSIBLINGS);
                cp.Style &= ~(int)(NativeWin32.WS_BORDER | NativeWin32.WS_DLGFRAME | NativeWin32.WS_THICKFRAME);
                cp.ExStyle &= ~(int)(
                    NativeWin32.WS_EX_CLIENTEDGE |
                    NativeWin32.WS_EX_STATICEDGE |
                    NativeWin32.WS_EX_WINDOWEDGE |
                    NativeWin32.WS_EX_DLGMODALFRAME
                );
                return cp;
            }
        }

        public void BeginInit()
        {
            SuspendLayout();
        }

        public void EndInit()
        {
            ResumeLayout(false);
        }

        private void EnsureAxReady()
        {
            if (!IsHandleCreated) CreateControl();
            IntPtr _ = Handle;
            if (!_ax.IsHandleCreated) _ax.CreateControl();
            IntPtr __ = _ax.Handle;
            SyncInnerBounds();
        }

        private void SyncInnerBounds()
        {
            if (_ax == null || _ax.IsDisposed) return;
            // Expand inner AxHost by 1px only? Keep exact 0,0,Width,Height and strip any Win32 border styles.
            // If Width/Height are positive, dock keeps it synced immediately.
            int w = Width;
            int h = Height;
            if (w > 0 && h > 0 && (_ax.Width != w || _ax.Height != h || _ax.Left != 0 || _ax.Top != 0))
            {
                _ax.SetBounds(0, 0, w, h);
            }
        }

        internal void HandleConnected()
        {
            _displayGeneration++;
            StripChildBordersAndClip(true);
            ScheduleReclip();
        }

        internal void HandleLoginComplete()
        {
            _displayGeneration++;
            StripChildBordersAndClip(true);
            ScheduleReclip();
        }

        internal void HandleAutoReconnected()
        {
            _displayGeneration++;
            StripChildBordersAndClip(true);
            ScheduleReclip();
        }

        internal void HandleDesktopSizeChange(int width, int height)
        {
            if (width > 0 && height > 0)
            {
                _sessionWidth = width;
                _sessionHeight = height;
            }
            _displayGeneration++;
            StripChildBordersAndClip(true);
            NotifyParentTransitionReady();
        }

        private void NotifyParentTransitionReady()
        {
            try
            {
                Form top = FindForm();
                if (top != null && top.IsHandleCreated && !top.IsDisposed)
                {
                    WindowHelper.NotifyTransitionContentReady(top.Handle);
                }
            }
            catch { }
        }

        private bool _disconnected;
        private bool _detaching;
        private TaskCompletionSource<bool> _detachCompletion;
        private System.Windows.Forms.Timer _detachTimer;

        internal void HandleDisconnected(int discReason)
        {
            ClearPassword();
            _disconnected = true;
            _sessionWidth = 0;
            _sessionHeight = 0;
            _displayGeneration++;
            if (_detachCompletion != null)
            {
                StopDetachTimer();
                // Let ActiveX finish raising OnDisconnected before destroying its window.
                try { BeginInvoke(new MethodInvoker(delegate { FinishDetach(true); })); }
                catch (InvalidOperationException) { FinishDetach(true); }
            }
        }

        private void ScheduleReclip()
        {
            if (!IsHandleCreated || IsDisposed) return;
            try
            {
                BeginInvoke(new MethodInvoker(delegate { StripChildBordersAndClip(true); }));
            }
            catch { }
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == NativeWin32.WM_ERASEBKGND)
            {
                try
                {
                    // Suppress white background flashes while the session is connected.
                    if (_client != null && _client.Connected == 1)
                    {
                        m.Result = new IntPtr(1);
                        return;
                    }
                }
                catch (COMException) { }
                catch (InvalidComObjectException) { }
            }
            base.WndProc(ref m);
            if (m.Msg == NativeWin32.WM_WINDOWPOSCHANGED)
            {
                SyncInnerBounds();
                ApplyPanelRegion(false);
            }
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            _appliedWidth = -1;
            _appliedHeight = -1;
            _appliedRadius = -1;
            NativeWin32.StripFrameBorders(Handle);
            ApplyPanelRegion(true);
        }

        protected override void OnSizeChanged(EventArgs e)
        {
            base.OnSizeChanged(e);
            SyncInnerBounds();
            ApplyPanelRegion(false);
        }

        protected override void OnVisibleChanged(EventArgs e)
        {
            base.OnVisibleChanged(e);
            if (Visible)
            {
                SyncInnerBounds();
                StripChildBordersAndClip(true);
                ScheduleReclip();
            }
        }

        public void SetInitialScale(uint scaleFactorPercent)
        {
            _initialScale = (scaleFactorPercent >= 100 && scaleFactorPercent <= 500) ? scaleFactorPercent : 100u;
        }

        public void SetSizingMode(bool dynamicResize, string fixedResolution)
        {
            if (_client != null && _client.Connected != 0) return;
            if (!dynamicResize && fixedResolution != "1920x1080" && fixedResolution != "1600x900")
                throw new ArgumentException("Unsupported fixed RDP resolution.");
            _dynamicResize = dynamicResize;
            _fixedWidth = fixedResolution == "1600x900" ? 1600 : 1920;
            _fixedHeight = fixedResolution == "1600x900" ? 900 : 1080;
        }

        private const bool RedirectDrivesEnabled = false;
        private const bool RedirectAudioCaptureEnabled = false;
        private const bool RedirectDevicesEnabled = false;

        public static bool HasLockedRedirectionPolicy()
        {
            return !RedirectDrivesEnabled && !RedirectAudioCaptureEnabled && !RedirectDevicesEnabled;
        }

        public void Open(
            string server,
            int port,
            string domain,
            string user,
            string password,
            bool redirectClipboard,
            bool redirectDrives,
            string allowedDriveLetter)
        {
            EnsureAxReady();
            _client = (IMsRdpClient10)_ax.GetOcx();
            if (_client.Connected != 0) return;

            int initW = _dynamicResize ? Math.Max(800, Width) : _fixedWidth;
            int initH = _dynamicResize ? Math.Max(600, Height) : _fixedHeight;
            _sessionWidth = initW;
            _sessionHeight = initH;

            _client.Server = string.IsNullOrWhiteSpace(server) ? "127.0.0.1" : server;
            _client.UserName = user ?? "";
            _client.Domain = domain ?? "";
            _client.DesktopWidth = initW;
            _client.DesktopHeight = initH;
            _client.ColorDepth = 32;

            var adv = _client.AdvancedSettings9;
            adv.RDPPort = port > 0 ? port : 3389;
            adv.EnableCredSspSupport = true;
            adv.AuthenticationLevel = 2;
            adv.SmartSizing = !_dynamicResize;
            adv.DisplayConnectionBar = false;
            adv.PinConnectionBar = false;
            adv.ContainerHandledFullScreen = 1;
            adv.RedirectClipboard = redirectClipboard;
            adv.RedirectDrives = RedirectDrivesEnabled;
            adv.RedirectPrinters = false;
            adv.RedirectPorts = false;
            adv.RedirectSmartCards = false;
            adv.RedirectDevices = RedirectDevicesEnabled;
            adv.RedirectPOSDevices = RedirectDevicesEnabled;
            adv.AudioCaptureRedirectionMode = RedirectAudioCaptureEnabled;

            var ext = _ax.GetOcx() as IMsRdpExtendedSettings;
            if (ext != null)
            {
                // Disable DirectComposition bypass so the parent Panel's SetWindowRgn cleanly clips
                // all mstscax child surfaces and preserves sharp ClearType text over loopback RDP.
                try
                {
                    object hwMode = false;
                    ext.set_Property("EnableHardwareMode", ref hwMode);
                }
                catch { }
                try
                {
                    object deskScale = _initialScale;
                    ext.set_Property("DesktopScaleFactor", ref deskScale);
                    object devScale = 100u;
                    ext.set_Property("DeviceScaleFactor", ref devScale);
                }
                catch { }
            }

            var ns = (IMsRdpClientNonScriptable5)_ax.GetOcx();
            ns.RedirectDynamicDrives = RedirectDrivesEnabled;
            ns.RedirectDynamicDevices = RedirectDevicesEnabled;
            try
            {
                ns.ClearTextPassword = password ?? "";
                _disconnected = false;
                _displayGeneration++;
                _client.Connect();
            }
            finally
            {
                ClearPassword();
            }
            StripChildBordersAndClip(true);
        }

        public void Disconnect()
        {
            try
            {
                ClearPassword();
                if (_client != null && _client.Connected != 0)
                {
                    _client.Disconnect();
                    _sessionWidth = 0;
                    _sessionHeight = 0;
                    _displayGeneration++;
                }
            }
            catch { }
            finally { ClearPassword(); }
        }

        private void ClearPassword()
        {
            try
            {
                IMsRdpClientNonScriptable5 session = _client as IMsRdpClientNonScriptable5;
                if (session != null) session.ClearTextPassword = "";
            }
            catch { }
        }

        public Task<bool> DetachAndDispose(int timeoutMs)
        {
            if (_detachCompletion != null) return _detachCompletion.Task;
            if (IsDisposed || Disposing) return Task.FromResult(true);
            if (InvokeRequired) throw new InvalidOperationException("Detach must run on the owning STA.");

            var completion = new TaskCompletionSource<bool>();
            _detachCompletion = completion;
            _detaching = true;
            try
            {
                Hide();
                if (IsDisposed || Disposing) return completion.Task;
                ClearPassword();
                if (_disconnected || _client == null || _client.Connected == 0)
                {
                    FinishDetach(true);
                    return completion.Task;
                }

                _detachTimer = new System.Windows.Forms.Timer();
                _detachTimer.Interval = Math.Max(1, timeoutMs);
                _detachTimer.Tick += delegate
                {
                    if (IsDisposed || Disposing) return;
                    FinishDetach(_disconnected);
                };
                _detachTimer.Start();
                _client.Disconnect();
            }
            catch (Exception error)
            {
                _detachCompletion = null;
                StopDetachTimer();
                try { Dispose(); }
                catch { }
                completion.TrySetException(error);
            }
            return completion.Task;
        }

        private void StopDetachTimer()
        {
            if (_detachTimer == null) return;
            _detachTimer.Dispose();
            _detachTimer = null;
        }

        private void FinishDetach(bool disconnected)
        {
            var completion = _detachCompletion;
            if (completion == null) return;
            _detachCompletion = null;
            StopDetachTimer();
            try
            {
                Dispose();
                completion.TrySetResult(disconnected);
            }
            catch (Exception error) { completion.TrySetException(error); }
        }

        protected override void Dispose(bool disposing)
        {
            if (!disposing)
            {
                base.Dispose(false);
                return;
            }

            var completion = _detachCompletion;
            _detachCompletion = null;
            StopDetachTimer();
            if (!_detaching && _client != null)
            {
                try { Disconnect(); } catch { }
                ClearPassword();
            }
            _client = null;
            try
            {
                base.Dispose(true);
                if (completion != null) completion.TrySetResult(true);
            }
            catch (Exception error)
            {
                if (completion != null) completion.TrySetException(error);
                throw;
            }
        }

        public int ConnectionState
        {
            get { return _client == null ? 0 : _client.Connected; }
        }

        public int DisplayGeneration
        {
            get { return _displayGeneration; }
        }

        public string Status
        {
            get
            {
                if (_client == null) return "Disconnected";
                if (_client.Connected == 1) return _dynamicResize ? "Connected · 1:1" : "Connected · Auto-fit";
                if (_client.Connected == 2) return "Connecting...";
                return "Disconnected";
            }
        }

        public string Resolution
        {
            get
            {
                if (_client == null) return "";
                if (_client.Connected == 1 && _sessionWidth > 0 && _sessionHeight > 0)
                {
                    return _sessionWidth + "x" + _sessionHeight;
                }
                return _client.DesktopWidth + "x" + _client.DesktopHeight;
            }
        }

        public bool ResizeSession(int width, int height, uint scaleFactorPercent)
        {
            if (!_dynamicResize || _client == null || _client.Connected != 1) return false;
            int w = Math.Max(800, width);
            int h = Math.Max(600, height);
            uint scale = scaleFactorPercent >= 100 && scaleFactorPercent <= 500 ? scaleFactorPercent : 100u;
            try
            {
                _client.UpdateSessionDisplaySettings((uint)w, (uint)h, 0, 0, 0, scale, 100u);
                _sessionWidth = w;
                _sessionHeight = h;
                StripChildBordersAndClip(true);
                return true;
            }
            catch (COMException)
            {
                return false;
            }
        }

        public void RefreshSurface(bool forceInvalidate)
        {
            if (!IsHandleCreated || IsDisposed || !Visible) return;
            SyncInnerBounds();
            StripChildBordersAndClip(true);
            if (forceInvalidate)
            {
                NativeWin32.RedrawWindow(Handle, IntPtr.Zero, IntPtr.Zero,
                    NativeWin32.RDW_INVALIDATE | NativeWin32.RDW_ALLCHILDREN | NativeWin32.RDW_UPDATENOW);
            }
        }

        public void RoundCorners(int radius)
        {
            _cornerRadius = radius > 0 ? radius : 0;
            ApplyPanelRegion(true);
        }

        public int GetRootRegionKind()
        {
            if (!IsHandleCreated || IsDisposed) return 0;
            IntPtr tmp = NativeWin32.CreateRectRgn(0, 0, 1, 1);
            if (tmp == IntPtr.Zero) return 0;
            int kind = NativeWin32.GetWindowRgn(Handle, tmp);
            NativeWin32.DeleteObject(tmp);
            return kind;
        }

        private void StripChildBordersAndClip(bool forceRegion)
        {
            if (!IsHandleCreated || IsDisposed) return;
            IntPtr root = Handle;
            NativeWin32.StripFrameBorders(root);
            // Strip any WS_BORDER/WS_EX_CLIENTEDGE on ATL / mstscax children AND clear any stale
            // per-child regions so ONLY the outer Panel HWND clips cleanly without exposing ATL white corners.
            NativeWin32.EnumChildWindows(root, delegate(IntPtr child, IntPtr lParam)
            {
                NativeWin32.StripFrameBorders(child);
                NativeWin32.SetWindowRgn(child, IntPtr.Zero, false);
                return true;
            }, IntPtr.Zero);
            ApplyPanelRegion(forceRegion);
        }

        private void ApplyPanelRegion(bool force)
        {
            if (!IsHandleCreated || IsDisposed) return;
            int w = Width;
            int h = Height;
            if (w <= 0 || h <= 0) return;

            int r = _cornerRadius > 0 ? Math.Min(_cornerRadius, Math.Min(w / 2, h / 2)) : 0;
            if (!force && w == _appliedWidth && h == _appliedHeight && r == _appliedRadius)
            {
                return;
            }
            if (!NativeWin32.ApplyRoundedWindowRegion(Handle, w, h, r, true)) return;
            _appliedWidth = w;
            _appliedHeight = h;
            _appliedRadius = r;
        }
    }
}
