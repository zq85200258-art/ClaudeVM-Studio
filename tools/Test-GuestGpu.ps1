#Requires -Version 5.1
[CmdletBinding(DefaultParameterSetName = 'Local')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Direct')]$Session,
    [Parameter(Mandatory, ParameterSetName = 'Connect')][guid]$VmId,
    [Parameter(Mandatory, ParameterSetName = 'Connect')][string]$CredentialFile,
    [switch]$SkipBlender
)

$ErrorActionPreference = 'Stop'
$probe = {
    param($context, [bool]$skipRenders)
    $ErrorActionPreference = 'Stop'
    $checks = [ordered]@{}
    function Record-Check($name, $status, $detail) {
        $checks[$name] = @{ status = $status; detail = $detail }
    }
    function Test-Renderer($name) {
        return $name -and $name -notmatch 'Microsoft Basic|Hyper-V Video|GDI Generic|software|llvmpipe|lavapipe|SwiftShader|WARP|Remote Display'
    }
    try {
        $display = @(Get-CimInstance -ClassName Win32_PnPEntity -Filter "PNPClass='Display' OR PNPClass='ComputeAccelerator'" |
            Select-Object Name, PNPDeviceID, ConfigManagerErrorCode)
        $hardware = @($display | Where-Object {
            $_.PNPDeviceID -notlike 'PCI\VEN_1414&DEV_008C*' -and
            $_.PNPDeviceID -notlike 'ROOT\*' -and
            $_.PNPDeviceID -notlike 'SWD\REMOTEDISPLAYENUM\*' -and (Test-Renderer $_.Name)
        })
        $status = if ($hardware.Count) { 'pass' } else { 'fail' }
        Record-Check 'pnp' $status $display
        $status = if (!$hardware.Count -or @($hardware | Where-Object {
            $null -eq $_.ConfigManagerErrorCode -or $_.ConfigManagerErrorCode -ne 0
        }).Count) { 'fail' } else { 'pass' }
        Record-Check 'ConfigManagerErrorCode' $status @($hardware.ConfigManagerErrorCode)
    } catch {
        Record-Check 'pnp' 'fail' $_.Exception.Message
        Record-Check 'ConfigManagerErrorCode' 'skip' 'PnP unavailable'
    }

    try {
        if (!('GuestGpuNative' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class GuestGpuNative {
    [DllImport("d3d12.dll")]
    static extern int D3D12CreateDevice(IntPtr adapter, uint level, ref Guid iid, IntPtr output);
    [DllImport("dxgi.dll")]
    static extern int CreateDXGIFactory1(ref Guid iid, out IntPtr factory);
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct AdapterDesc1 {
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)]
        public string Description;
        public uint VendorId, DeviceId, SubSysId, Revision;
        public UIntPtr DedicatedVideoMemory, DedicatedSystemMemory, SharedSystemMemory;
        // Native LUID has two 4-byte halves, including on x86.
        public uint LuidLow;
        public int LuidHigh;
        public uint Flags;
    }
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int EnumAdapters1(IntPtr factory, uint index, out IntPtr adapter);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int GetDesc1(IntPtr adapter, out AdapterDesc1 desc);
    static Delegate Method(IntPtr obj, int slot, Type type) {
        IntPtr address = Marshal.ReadIntPtr(Marshal.ReadIntPtr(obj), slot * IntPtr.Size);
        return Marshal.GetDelegateForFunctionPointer(address, type);
    }
    public static string Dx12() {
        Guid factoryId = new Guid("770aae78-f26f-4dba-a829-253c83d1b387");
        Guid iid = new Guid("189819f1-1db6-4b57-be54-1821339b85f7");
        IntPtr factory;
        if (CreateDXGIFactory1(ref factoryId, out factory) < 0) return "";
        try {
            EnumAdapters1 next = (EnumAdapters1)Method(factory, 12, typeof(EnumAdapters1));
            for (uint index = 0; ; index++) {
                IntPtr adapter;
                if (next(factory, index, out adapter) < 0) return "";
                try {
                    GetDesc1 describe = (GetDesc1)Method(adapter, 10, typeof(GetDesc1));
                    AdapterDesc1 desc;
                    if (describe(adapter, out desc) < 0 || (desc.Flags & 2) != 0 ||
                        desc.VendorId == 0x1414 || String.IsNullOrWhiteSpace(desc.Description) ||
                        System.Text.RegularExpressions.Regex.IsMatch(desc.Description,
                            "(?i)Microsoft Basic|Hyper-V Video|GDI Generic|software|llvmpipe|lavapipe|SwiftShader|WARP|Remote Display|Virtual Display"))
                        continue;
                    // A null output requests a feature test, returning S_FALSE on success.
                    if (D3D12CreateDevice(adapter, 0xb000, ref iid, IntPtr.Zero) == 1)
                        return desc.Description;
                } finally { Marshal.Release(adapter); }
            }
        } finally { Marshal.Release(factory); }
    }
    [DllImport("nvcuda.dll")] static extern int cuInit(uint flags);
    [DllImport("nvcuda.dll")] static extern int cuDeviceGetCount(out int count);
    public static int Cuda() {
        int count;
        int rc = cuInit(0);
        if (rc != 0) throw new Exception("cuInit " + rc);
        rc = cuDeviceGetCount(out count);
        if (rc != 0) throw new Exception("cuDeviceGetCount " + rc);
        return count;
    }

    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern IntPtr CreateWindowExW(uint ex, string cls, string title, uint style,
        int x, int y, int w, int h, IntPtr parent, IntPtr menu, IntPtr instance, IntPtr param);
    [DllImport("user32.dll")] static extern bool DestroyWindow(IntPtr hwnd);
    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr hwnd);
    [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr hwnd, IntPtr dc);
    [DllImport("gdi32.dll")] static extern int ChoosePixelFormat(IntPtr dc, byte[] pfd);
    [DllImport("gdi32.dll")] static extern bool SetPixelFormat(IntPtr dc, int fmt, byte[] pfd);
    [DllImport("opengl32.dll")] static extern IntPtr wglCreateContext(IntPtr dc);
    [DllImport("opengl32.dll")] static extern bool wglMakeCurrent(IntPtr dc, IntPtr rc);
    [DllImport("opengl32.dll")] static extern bool wglDeleteContext(IntPtr rc);
    [DllImport("opengl32.dll")] static extern IntPtr glGetString(uint name);
    public static string OpenGL() {
        IntPtr z = IntPtr.Zero;
        IntPtr window = CreateWindowExW(0, "STATIC", "", 0, 0, 0, 8, 8, z, z, z, z);
        if (window == z) throw new Exception("No desktop");
        IntPtr dc = GetDC(window), rc = z;
        try {
            // PIXELFORMATDESCRIPTOR: size, version, DRAW_TO_WINDOW | SUPPORT_OPENGL, RGBA.
            byte[] pfd = new byte[40];
            pfd[0] = 40; pfd[2] = 1; pfd[4] = 36; pfd[9] = 24;
            int fmt = ChoosePixelFormat(dc, pfd);
            if (fmt == 0) throw new Exception("No pixel format");
            if (!SetPixelFormat(dc, fmt, pfd)) throw new Exception("Pixel format");
            rc = wglCreateContext(dc);
            if (rc == z) throw new Exception("WGL context");
            if (!wglMakeCurrent(dc, rc)) throw new Exception("WGL activation");
            return Marshal.PtrToStringAnsi(glGetString(0x1f01));
        } finally {
            if (rc != z) { wglMakeCurrent(z, z); wglDeleteContext(rc); }
            if (dc != z) ReleaseDC(window, dc);
            DestroyWindow(window);
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    struct InstanceInfo {
        public uint type;
        public IntPtr next;
        public uint flags;
        public IntPtr app;
        public uint layerCount;
        public IntPtr layers;
        public uint extensionCount;
        public IntPtr extensions;
    }
    [DllImport("vulkan-1.dll")] static extern int vkCreateInstance(ref InstanceInfo info, IntPtr allocator, out IntPtr instance);
    [DllImport("vulkan-1.dll")] static extern void vkDestroyInstance(IntPtr instance, IntPtr allocator);
    [DllImport("vulkan-1.dll")] static extern int vkEnumeratePhysicalDevices(IntPtr instance, ref uint count, [Out] IntPtr[] devices);
    [DllImport("vulkan-1.dll")] static extern void vkGetPhysicalDeviceProperties(IntPtr device, IntPtr properties);
    public static string Vulkan() {
        InstanceInfo info = new InstanceInfo();
        info.type = 1;
        IntPtr instance;
        int result = vkCreateInstance(ref info, IntPtr.Zero, out instance);
        if (result == -3) throw new Exception("VK_ERROR_INITIALIZATION_FAILED");
        if (result != 0) throw new Exception("vkCreateInstance returned " + result);
        IntPtr props = IntPtr.Zero;
        try {
            uint count = 0;
            if (vkEnumeratePhysicalDevices(instance, ref count, null) != 0) return "";
            if (count == 0) return "";
            IntPtr[] devices = new IntPtr[count];
            if (vkEnumeratePhysicalDevices(instance, ref count, devices) != 0) return "";
            string cpu = "";
            props = Marshal.AllocHGlobal(4096);
            for (int i = 0; i < count; i++) {
                vkGetPhysicalDeviceProperties(devices[i], props);
                // VkPhysicalDeviceProperties starts with five uint32 fields then deviceName.
                int type = Marshal.ReadInt32(props, 16);
                if (type >= 1 && type <= 3) return Marshal.PtrToStringAnsi(IntPtr.Add(props, 20));
                if (type == 4) cpu = "Software CPU: " + Marshal.PtrToStringAnsi(IntPtr.Add(props, 20));
            }
            return cpu;
        } finally {
            Marshal.FreeHGlobal(props);
            vkDestroyInstance(instance, IntPtr.Zero);
        }
    }
}
'@
        }
        $adapter = [GuestGpuNative]::Dx12()
        $dx = if ($adapter) { 'pass' } else { 'fail' }
        Record-Check 'dx12' $dx $adapter
    } catch { Record-Check 'dx12' 'fail' $_.Exception.GetBaseException().Message }
    try {
        $count = [GuestGpuNative]::Cuda()
        $status = if ($count -gt 0) { 'pass' } else { 'fail' }
        Record-Check 'cuda' $status $count
    } catch { Record-Check 'cuda' 'fail' $_.Exception.GetBaseException().Message }
    $sessionWarning = 'Unavailable in PSDirect Session 0; verify in interactive RDP'
    foreach ($api in 'OpenGL','Vulkan') {
        try {
            $renderer = [GuestGpuNative]::$api()
            $status = if (Test-Renderer $renderer) { 'pass' } else { 'fail' }
            if ($api -eq 'Vulkan' -and $context -eq 'PSDirect' -and !$renderer) {
                $status = 'warn'
                $renderer = $sessionWarning
            } elseif ($status -eq 'fail' -and $api -eq 'OpenGL' -and $context -eq 'PSDirect' -and $renderer -match '^GDI Generic$') {
                $status = 'warn'
                $renderer = "$renderer (PSDirect Session 0)"
            }
            Record-Check $api $status $renderer
        } catch {
            $status = if ($api -eq 'OpenGL' -and $context -eq 'PSDirect') { 'warn' } else { 'fail' }
            $detail = $_.Exception.GetBaseException().Message
            if ($api -eq 'Vulkan' -and $context -eq 'PSDirect' -and
                $detail -match 'vkEnumeratePhysicalDevices|ERROR_INITIALIZATION_FAILED|initialization (failed|error)|^vkCreateInstance$') {
                $status = 'warn'
                $detail = $sessionWarning
            }
            Record-Check $api $status $detail
        }
    }

    function Resolve-ProbeApplication($exe) {
        $app = Get-Command $exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        $path = if ($app) { $app.Source } else { $null }
        if ($path -and $exe -ieq 'blender.exe' -and
            ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint)) {
            $path = $null
        }
        if (!$path -and $exe -ieq 'blender.exe') {
            $candidates = foreach ($root in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
                if (!$root) { continue }
                $pattern = Join-Path $root 'Blender Foundation\Blender*\blender.exe'
                Get-ChildItem -Path $pattern -File -ErrorAction SilentlyContinue |
                    Where-Object { !($_.Attributes -band [IO.FileAttributes]::ReparsePoint) }
            }
            $path = $candidates | Sort-Object -Descending -Property {
                if ($_.Directory.Name -match '^Blender (\d+\.\d+(?:\.\d+){0,2})') { [version]$Matches[1] }
                else { [version]'0.0' }
            } | Select-Object -First 1 -ExpandProperty FullName
        }
        return $path
    }
    function Invoke-ProbeProcess($name, $exe, $options, $seconds) {
        $path = Resolve-ProbeApplication $exe
        if (!$path) { Record-Check $name 'skip' "$exe absent"; return }
        $process = [Diagnostics.Process]::new()
        try {
            $process.StartInfo = [Diagnostics.ProcessStartInfo]::new($path, $options)
            $process.StartInfo.UseShellExecute = $false
            $process.StartInfo.CreateNoWindow = $true
            $process.StartInfo.RedirectStandardOutput = $true
            $process.StartInfo.RedirectStandardError = $true
            $null = $process.Start()
            $stdout = $process.StandardOutput.ReadToEndAsync()
            $stderr = $process.StandardError.ReadToEndAsync()
            if (!$process.WaitForExit($seconds * 1000)) {
                $process.Kill()
                throw 'Process timeout'
            }
            $status = if ($process.ExitCode -eq 0) { 'pass' } else { 'fail' }
            $detail = "exit $($process.ExitCode)"
            if ($process.ExitCode -ne 0) {
                try {
                    if ($stderr.Wait(1000)) {
                        $line = ($stderr.Result.Trim() -split '[\r\n]', 2)[0].TrimEnd() -replace '\s+', ' '
                        if ($line) { $detail += ' ' + $line.Substring(0, [Math]::Min(160, $line.Length)) }
                    }
                } catch { } # Keep the exit code if the stream is unavailable.
            }
            Record-Check $name $status $detail
        } catch { Record-Check $name 'fail' $_.Exception.Message }
        finally { $process.Dispose() }
    }
    Invoke-ProbeProcess 'nvenc' 'ffmpeg.exe' '-nostdin -v error -f lavfi -i testsrc2=size=1280x720:rate=30 -frames:v 30 -c:v h264_nvenc -f null -' 30
    $python = @'
import bpy
mode = 'BACKEND'
scene = bpy.context.scene
scene.render.resolution_x = scene.render.resolution_y = 32
scene.render.resolution_percentage = 100
if mode == 'EEVEE':
    try:
        scene.render.engine = 'BLENDER_EEVEE_NEXT'
    except TypeError:
        scene.render.engine = 'BLENDER_EEVEE'
else:
    scene.render.engine = 'CYCLES'
    prefs = bpy.context.preferences.addons['cycles'].preferences
    prefs.compute_device_type = mode
    prefs.get_devices()
    for device in prefs.devices:
        device.use = device.type == mode
    if not any(d.use for d in prefs.devices):
        raise RuntimeError(mode)
    scene.cycles.device = 'GPU'
    scene.cycles.samples = 1
if 'FINISHED' not in bpy.ops.render.render():
    raise RuntimeError('render failed')
'@
    foreach ($mode in 'CUDA','OPTIX','EEVEE') {
        if ($skipRenders) {
            Record-Check "blender_$mode" 'skip' 'skipped (fast probe)'
            continue
        }
        $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($python.Replace('BACKEND', $mode)))
        $expression = "import base64;exec(base64.b64decode('$encoded'))"
        $options = '--background --factory-startup --python-exit-code 9 --python-expr "' + $expression + '"'
        Invoke-ProbeProcess "blender_$mode" 'blender.exe' $options 90
    }
    [pscustomobject]@{ session = $context; checks = $checks } | ConvertTo-Json -Depth 6 -Compress
}

if ($PSCmdlet.ParameterSetName -eq 'Local') {
    $context = if ($env:SESSIONNAME -like 'RDP-*') { 'RDP' } elseif (Get-Variable -Name PSSenderInfo -ValueOnly -ErrorAction SilentlyContinue) { 'PSDirect' } else { 'Local' }
    & $probe $context $SkipBlender.IsPresent
} else {
    Import-Module (Join-Path $PSScriptRoot 'VmDirect.psm1')
    $own = $PSCmdlet.ParameterSetName -eq 'Connect'
    if ($own) {
        $credential = Import-ProtectedVmCredential -CredentialFile $CredentialFile
        $Session = Open-BoundedVmSession -VmId $VmId -Credential $credential
    }
    try {
        Invoke-BoundedVmCommand -Session $Session -ScriptBlock $probe -ArgumentList @('PSDirect', $SkipBlender.IsPresent) -TimeoutSec 360
    } finally { if ($own) { Close-BoundedVmSession $Session } }
}
