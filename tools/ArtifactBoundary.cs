using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using Microsoft.Win32.SafeHandles;

public static class ArtifactBoundary
{
    public const int ChunkSize = 524288;
    public const long DefaultLimit = 1073741824L;
    private const uint FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000;
    private const uint FILE_FLAG_BACKUP_SEMANTICS = 0x02000000;
    private const uint FILE_TYPE_DISK = 1;
    private const int FileStreamInfo = 7;

    [StructLayout(LayoutKind.Sequential)]
    private struct Info {
        public uint Attributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME Creation, Access, Write;
        public uint Volume, SizeHigh, SizeLow, NumberOfLinks, IndexHigh, IndexLow;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern SafeFileHandle CreateFileW(string path, uint access, FileShare share,
        IntPtr security, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern uint GetFinalPathNameByHandleW(SafeFileHandle file, StringBuilder path, uint length, uint flags);
    [DllImport("kernel32.dll")]
    private static extern uint GetFileType(SafeFileHandle file);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetFileInformationByHandle(SafeFileHandle file, out Info info);
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetFileInformationByHandleEx(SafeFileHandle file, int kind, [Out] byte[] data, uint length);

    private static void CheckComponent(string name) {
        if (String.IsNullOrEmpty(name) || name.Length > 255 || name.Contains("..") ||
            name.EndsWith(".") || name.EndsWith(" ") ||
            Regex.IsMatch(name, @"[<>:""/\\|?*\[\]\x00-\x1f]") ||
            Regex.IsMatch(name.Split('.')[0].TrimEnd().ToUpperInvariant(),
                @"\A(CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|COM[1-9]|LPT[1-9])\z"))
            throw new ArgumentException("Invalid path component.");
    }

    public static string ValidateName(string name) {
        CheckComponent(name);
        if (Regex.IsMatch(name, @"[^\x20-\x7e]") || name.LastIndexOf('.') < 1)
            throw new ArgumentException("Expected a single ASCII filename.");
        string extension = Path.GetExtension(name).ToLowerInvariant();
        if (!Regex.IsMatch(extension, @"\A\.(png|jpg|jpeg|webp|exr|tif|mp4|mov|webm|wav|flac|blend|glb|obj|zip)\z"))
            throw new ArgumentException("Unsupported extension.");
        return extension;
    }

    public static string ValidateRoot(string path) {
        if (path == null || !Regex.IsMatch(path, @"\A[A-Za-z]:\\"))
            throw new ArgumentException("Expected an absolute drive path.");
        if (path.Length > 3 && path.EndsWith(@"\")) path = path.Substring(0, path.Length - 1);
        if (path.Length > 3)
            foreach (string part in path.Substring(3).Split('\\')) CheckComponent(part);
        if (!String.Equals(Path.GetFullPath(path), path, StringComparison.OrdinalIgnoreCase))
            throw new ArgumentException("Expected a canonical path.");
        return path;
    }

    private static SafeFileHandle Pin(string path, bool directory, out Info info) {
        SafeFileHandle handle = CreateFileW(path, directory ? 0x80u : 0x80000000u, FileShare.Read,
            IntPtr.Zero, 3, FILE_FLAG_OPEN_REPARSE_POINT | (directory ? FILE_FLAG_BACKUP_SEMANTICS : 0u), IntPtr.Zero);
        try {
            if (handle.IsInvalid || !GetFileInformationByHandle(handle, out info))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            if ((info.Attributes & 0x400) != 0) throw new IOException("Reparse point rejected.");
            var final = new StringBuilder(32768);
            uint n = GetFinalPathNameByHandleW(handle, final, (uint)final.Capacity, 0);
            if (n == 0 || n >= final.Capacity ||
                !String.Equals(final.ToString(), @"\\?\" + path, StringComparison.OrdinalIgnoreCase) ||
                GetFileType(handle) != FILE_TYPE_DISK ||
                (info.Attributes & 0x450) != (directory ? 0x10 : 0))
                throw new IOException("Unexpected path or file type.");
            return handle;
        } catch { handle.Dispose(); throw; }
    }

    public sealed class DirectoryPins : IDisposable {
        private readonly Stack<SafeFileHandle> pins = new Stack<SafeFileHandle>();
        public DirectoryPins(string root) {
            string path = ValidateRoot(root);
            var parents = new Stack<string>();
            while (path != null) {
                parents.Push(path);
                path = Path.GetDirectoryName(path);
            }
            try {
                Info ignored;
                foreach (string parent in parents) pins.Push(Pin(parent, true, out ignored));
            } catch { Dispose(); throw; }
        }
        public void Dispose() {
            while (pins.Count > 0) pins.Pop().Dispose();
        }
    }

    private static void CheckStreams(SafeFileHandle file) {
        // FILE_STREAM_INFO has a 24-byte header. Overflow also fails closed.
        byte[] data = new byte[4096];
        if (!GetFileInformationByHandleEx(file, FileStreamInfo, data, (uint)data.Length))
            throw new Win32Exception(Marshal.GetLastWin32Error());
        if (BitConverter.ToUInt32(data, 0) != 0 || BitConverter.ToUInt32(data, 4) != 14 ||
            Encoding.Unicode.GetString(data, 24, 14) != "::$DATA")
            throw new IOException("Unexpected alternate data stream.");
    }

    public sealed class Reader : IDisposable {
        private readonly DirectoryPins pins;
        private readonly FileStream input;
        public long Length { get; private set; }
        public Reader(string root, string name, long maxBytes = DefaultLimit) {
            ValidateName(name);
            root = ValidateRoot(root);
            pins = new DirectoryPins(root);
            try {
                Info info;
                SafeFileHandle file = Pin(Path.Combine(root, name), false, out info);
                try {
                    Length = ((long)info.SizeHigh << 32) | info.SizeLow;
                    if (info.NumberOfLinks != 1) throw new IOException("Invalid link count.");
                    if (Length < 0 || Length > maxBytes) throw new IOException("Invalid size.");
                    CheckStreams(file);
                    input = new FileStream(file, FileAccess.Read, ChunkSize, false);
                } catch { file.Dispose(); throw; }
            } catch { pins.Dispose(); throw; }
        }
        public byte[] ReadChunk() {
            int count = (int)Math.Min(ChunkSize, Length - input.Position);
            if (count == 0) {
                if (input.ReadByte() >= 0) throw new IOException("File grew.");
                CheckStreams(input.SafeFileHandle);
                return null;
            }
            byte[] buffer = new byte[count];
            int offset = 0;
            while (offset < count) {
                int n = input.Read(buffer, offset, count - offset);
                if (n == 0) throw new EndOfStreamException();
                offset += n;
            }
            return buffer;
        }
        public void Dispose() {
            try { input.Dispose(); } finally { pins.Dispose(); }
        }
    }

    private static FileStream CreatePrivate(string path) {
        var acl = new FileSecurity();
        acl.SetAccessRuleProtection(true, false);
        using (var identity = WindowsIdentity.GetCurrent()) {
            acl.AddAccessRule(new FileSystemAccessRule(identity.User, FileSystemRights.FullControl, AccessControlType.Allow));
        }
        var admins = new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null);
        acl.AddAccessRule(new FileSystemAccessRule(admins, FileSystemRights.FullControl, AccessControlType.Allow));
        return new FileStream(path, FileMode.CreateNew, FileSystemRights.Write, FileShare.None,
            4096, FileOptions.None, acl);
    }

    public static void Audit(string root, Guid id, string json) {
        using (var pins = new DirectoryPins(root))
        using (var output = new StreamWriter(CreatePrivate(Path.Combine(root, id.ToString("N") + ".json"))))
            output.WriteLine(json);
    }

    public sealed class Writer : IDisposable {
        private readonly DirectoryPins pins;
        private readonly string temp, destination;
        private FileStream output;
        private long remaining, next;
        public Writer(string root, Guid id, string extension, long length, long maxBytes = DefaultLimit) {
            if (length < 0 || length > maxBytes || ValidateName("x" + extension) != extension)
                throw new ArgumentException("Invalid transfer declaration.");
            remaining = length;
            root = ValidateRoot(root);
            destination = Path.Combine(root, id.ToString("N") + extension);
            temp = Path.Combine(root, Guid.NewGuid().ToString("N") + ".part");
            pins = new DirectoryPins(root);
            try { output = CreatePrivate(temp); }
            catch { pins.Dispose(); throw; }
        }
        public void WriteChunk(long sequence, byte[] data) {
            try {
                if (output == null || sequence != next || data == null || data.Length == 0 ||
                    data.Length > ChunkSize || data.Length > remaining)
                    throw new IOException("Invalid chunk sequence or length.");
                output.Write(data, 0, data.Length);
                remaining -= data.Length;
                next++;
            } catch { Dispose(); throw; }
        }
        public void Complete() {
            try {
                if (output == null || remaining != 0) throw new IOException("Incomplete transfer.");
                output.Dispose();
                File.Move(temp, destination);
                output = null;
            } finally { Dispose(); }
        }
        public void Dispose() {
            try {
                if (output != null) {
                    try { output.Dispose(); }
                    finally { output = null; File.Delete(temp); }
                }
            } finally { pins.Dispose(); }
        }
    }
}
