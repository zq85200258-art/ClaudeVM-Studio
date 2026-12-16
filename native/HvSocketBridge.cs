// ClaudeVM Studio - native AF_HYPERV (Hyper-V Socket) transport + guest workspace agent.
//
// One source file, two build outputs (see Build-HvSocket.ps1):
//   * ClaudeVMHvSock.dll       /target:library                       -> HvSocketClient for pythonnet / CLI
//   * ClaudeVMGuestAgent.exe   /target:winexe /define:BUILD_AGENT    -> guest daemon (AF_HYPERV or --loopback-test)
//
// C# 5 / .NET Framework 4.x only, no external dependencies.
// Wire protocol: 4-byte big-endian uint32 length + UTF-8 JSON object, max 8 MiB per frame.
// See docs/WORKSPACE_PROTOCOL.md for the full message schema.

using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using Microsoft.Win32.SafeHandles;

[assembly: System.Reflection.AssemblyVersion("2.2.0.0")]
[assembly: System.Reflection.AssemblyFileVersion("2.2.0.0")]
[assembly: System.Reflection.AssemblyProduct("ClaudeVM Studio")]
[assembly: ComVisible(false)]

namespace ClaudeVMNative.HvSocket
{
    // ------------------------------------------------------------------------------------------
    // Constants
    // ------------------------------------------------------------------------------------------
    public static class HvConstants
    {
        public const int AF_HYPERV = 34;
        public const int SOCK_STREAM = 1;
        public const int HV_PROTOCOL_RAW = 1;
        public const int HVSOCKET_CONNECT_TIMEOUT = 1;
        public const int SockaddrHvSize = 36;

        public const string HvGuidParentText = "a42e7cda-d03f-480c-9cc2-a4de20abb878";
        public const string HvGuidLoopbackText = "e0e16197-dd56-4a10-9195-5ee7a155a838";
        public const string DefaultServiceIdText = "a8d4c7f1-6b2e-4e9a-9c5d-3f7e1a2b4c80";

        public static readonly Guid HV_GUID_PARENT = new Guid(HvGuidParentText);
        public static readonly Guid HV_GUID_WILDCARD = Guid.Empty;
        public static readonly Guid HV_GUID_LOOPBACK = new Guid(HvGuidLoopbackText);
        public static readonly Guid DefaultServiceId = new Guid(DefaultServiceIdText);

        public const int MaxFrameBytes = 8 * 1024 * 1024;
        public const int MaxFileBytes = 4 * 1024 * 1024;
        public const int InlineContentBudgetBytes = 5 * 1024 * 1024;
        public const long TotalChangedCapBytes = 16L * 1024 * 1024 - 1;
        public const string AgentVersion = "2.2.0";
        public const int ProtocolVersion = 1;
        public const int DefaultFrameTimeoutMs = 60000;
    }

    // Winsock SOCKADDR_HV (hvsocket.h): 2 + 2 + 16 + 16 = 36 bytes.
    [StructLayout(LayoutKind.Sequential)]
    public struct SOCKADDR_HV
    {
        public ushort Family;
        public ushort Reserved;
        public Guid VmId;
        public Guid ServiceId;
    }

    // ------------------------------------------------------------------------------------------
    // AF_HYPERV endpoint for System.Net.Sockets.Socket
    // ------------------------------------------------------------------------------------------
    public sealed class HvSocketEndPoint : EndPoint
    {
        private readonly Guid _vmId;
        private readonly Guid _serviceId;

        public HvSocketEndPoint(Guid vmId, Guid serviceId)
        {
            _vmId = vmId;
            _serviceId = serviceId;
        }

        public Guid VmId { get { return _vmId; } }
        public Guid ServiceId { get { return _serviceId; } }

        public override AddressFamily AddressFamily
        {
            get { return (AddressFamily)HvConstants.AF_HYPERV; }
        }

        public override SocketAddress Serialize()
        {
            SOCKADDR_HV addr = new SOCKADDR_HV();
            addr.Family = (ushort)HvConstants.AF_HYPERV;
            addr.Reserved = 0;
            addr.VmId = _vmId;
            addr.ServiceId = _serviceId;
            byte[] raw = ToBytes(addr);
            SocketAddress sa = new SocketAddress(AddressFamily, raw.Length);
            for (int i = 2; i < raw.Length; i++) sa[i] = raw[i];
            return sa;
        }

        public override EndPoint Create(SocketAddress socketAddress)
        {
            if (socketAddress == null || socketAddress.Size < HvConstants.SockaddrHvSize)
                throw new ArgumentException("Not a SOCKADDR_HV address.", "socketAddress");
            byte[] raw = new byte[HvConstants.SockaddrHvSize];
            for (int i = 0; i < raw.Length; i++) raw[i] = socketAddress[i];
            SOCKADDR_HV addr = FromBytes(raw);
            return new HvSocketEndPoint(addr.VmId, addr.ServiceId);
        }

        public static byte[] ToBytes(SOCKADDR_HV addr)
        {
            int size = Marshal.SizeOf(typeof(SOCKADDR_HV));
            IntPtr p = Marshal.AllocHGlobal(size);
            try
            {
                Marshal.StructureToPtr(addr, p, false);
                byte[] raw = new byte[size];
                Marshal.Copy(p, raw, 0, size);
                return raw;
            }
            finally
            {
                Marshal.FreeHGlobal(p);
            }
        }

        public static SOCKADDR_HV FromBytes(byte[] raw)
        {
            int size = Marshal.SizeOf(typeof(SOCKADDR_HV));
            if (raw == null || raw.Length < size) throw new ArgumentException("SOCKADDR_HV buffer too small.");
            IntPtr p = Marshal.AllocHGlobal(size);
            try
            {
                Marshal.Copy(raw, 0, p, size);
                return (SOCKADDR_HV)Marshal.PtrToStructure(p, typeof(SOCKADDR_HV));
            }
            finally
            {
                Marshal.FreeHGlobal(p);
            }
        }

        public override string ToString()
        {
            return "hv:" + _vmId.ToString("D") + "/" + _serviceId.ToString("D");
        }
    }

    // ------------------------------------------------------------------------------------------
    // Length-prefixed framing (shared by client and agent)
    // ------------------------------------------------------------------------------------------
    public sealed class FramedConnection : IDisposable
    {
        private static readonly UTF8Encoding StrictUtf8 = new UTF8Encoding(false, true);
        private readonly Socket _socket;
        private readonly object _writeLock = new object();
        private readonly object _readLock = new object();
        private volatile bool _closed;

        public FramedConnection(Socket socket, int frameTimeoutMs)
        {
            if (socket == null) throw new ArgumentNullException("socket");
            _socket = socket;
            int t = frameTimeoutMs <= 0 ? HvConstants.DefaultFrameTimeoutMs : frameTimeoutMs;
            try
            {
                if (socket.AddressFamily == AddressFamily.InterNetwork || socket.AddressFamily == AddressFamily.InterNetworkV6)
                    socket.NoDelay = true;
            }
            catch (SocketException) { }
            socket.ReceiveTimeout = t;
            socket.SendTimeout = t;
        }

        public bool IsClosed { get { return _closed; } }

        public EndPoint RemoteEndPoint
        {
            get { try { return _socket.RemoteEndPoint; } catch (Exception) { return null; } }
        }

        public static byte[] Encode(string json)
        {
            if (json == null) throw new ArgumentNullException("json");
            byte[] payload = StrictUtf8.GetBytes(json);
            if (payload.Length > HvConstants.MaxFrameBytes)
                throw new InvalidDataException("Frame exceeds 8 MiB limit (" + payload.Length + " bytes).");
            byte[] buffer = new byte[4 + payload.Length];
            uint n = (uint)payload.Length;
            buffer[0] = (byte)(n >> 24);
            buffer[1] = (byte)(n >> 16);
            buffer[2] = (byte)(n >> 8);
            buffer[3] = (byte)n;
            Buffer.BlockCopy(payload, 0, buffer, 4, payload.Length);
            return buffer;
        }

        public void WriteFrame(string json)
        {
            byte[] buffer = Encode(json);
            lock (_writeLock)
            {
                if (_closed) throw new ObjectDisposedException("FramedConnection");
                int offset = 0;
                try
                {
                    while (offset < buffer.Length)
                    {
                        int sent = _socket.Send(buffer, offset, buffer.Length - offset, SocketFlags.None);
                        if (sent <= 0) throw new IOException("Socket send returned 0.");
                        offset += sent;
                    }
                }
                catch (Exception)
                {
                    Close();
                    throw;
                }
            }
        }

        // Returns null when no frame started within idleTimeoutMs (idleTimeoutMs < 0 waits forever).
        // Throws EndOfStreamException on orderly close, InvalidDataException on protocol violation.
        public string ReadFrame(int idleTimeoutMs)
        {
            lock (_readLock)
            {
                if (_closed) throw new EndOfStreamException("Connection closed.");
                if (!WaitReadable(idleTimeoutMs)) return null;
                try
                {
                    byte[] header = new byte[4];
                    int first = _socket.Receive(header, 0, 4, SocketFlags.None);
                    if (first == 0) throw new EndOfStreamException("Peer closed the connection.");
                    ReceiveExact(header, first, 4 - first);
                    uint length = ((uint)header[0] << 24) | ((uint)header[1] << 16) | ((uint)header[2] << 8) | header[3];
                    if (length > HvConstants.MaxFrameBytes)
                        throw new InvalidDataException("Frame length " + length + " exceeds 8 MiB limit.");
                    byte[] payload = new byte[length];
                    ReceiveExact(payload, 0, (int)length);
                    try
                    {
                        return StrictUtf8.GetString(payload);
                    }
                    catch (DecoderFallbackException)
                    {
                        throw new InvalidDataException("Frame payload is not valid UTF-8.");
                    }
                }
                catch (InvalidDataException)
                {
                    // Leave the socket open so the caller can report FRAME_INVALID before closing.
                    throw;
                }
                catch (Exception)
                {
                    Close();
                    throw;
                }
            }
        }

        private bool WaitReadable(int idleTimeoutMs)
        {
            DateTime start = DateTime.UtcNow;
            while (true)
            {
                if (_closed) throw new EndOfStreamException("Connection closed.");
                int sliceMs = 500;
                if (idleTimeoutMs >= 0)
                {
                    int left = idleTimeoutMs - (int)(DateTime.UtcNow - start).TotalMilliseconds;
                    if (left <= 0) sliceMs = 0;
                    else if (left < sliceMs) sliceMs = left;
                }
                bool readable;
                try
                {
                    readable = _socket.Poll(sliceMs * 1000, SelectMode.SelectRead);
                }
                catch (ObjectDisposedException)
                {
                    throw new EndOfStreamException("Connection closed.");
                }
                if (readable) return true;
                if (idleTimeoutMs >= 0 && (DateTime.UtcNow - start).TotalMilliseconds >= idleTimeoutMs) return false;
            }
        }

        private void ReceiveExact(byte[] buffer, int offset, int count)
        {
            while (count > 0)
            {
                int got;
                try
                {
                    got = _socket.Receive(buffer, offset, count, SocketFlags.None);
                }
                catch (SocketException ex)
                {
                    if (ex.SocketErrorCode == SocketError.TimedOut)
                        throw new TimeoutException("Timed out in the middle of a frame.");
                    throw;
                }
                if (got == 0) throw new EndOfStreamException("Peer closed the connection mid-frame.");
                offset += got;
                count -= got;
            }
        }

        public void Close()
        {
            if (_closed) return;
            _closed = true;
            try { _socket.Shutdown(SocketShutdown.Both); } catch (Exception) { }
            try { _socket.Close(); } catch (Exception) { }
        }

        public void Dispose()
        {
            Close();
        }
    }

    // ------------------------------------------------------------------------------------------
    // Public client (host side; pythonnet friendly)
    // ------------------------------------------------------------------------------------------
    public sealed class HvSocketClient : IDisposable
    {
        private readonly object _gate = new object();
        private FramedConnection _connection;
        private string _transport = "";
        private int _frameTimeoutMs = HvConstants.DefaultFrameTimeoutMs;

        public string Transport { get { return _transport; } }

        public bool IsConnected
        {
            get
            {
                FramedConnection c = _connection;
                return c != null && !c.IsClosed;
            }
        }

        public int FrameTimeoutMs
        {
            get { return _frameTimeoutMs; }
            set { _frameTimeoutMs = value <= 0 ? HvConstants.DefaultFrameTimeoutMs : value; }
        }

        public static string DefaultServiceGuid { get { return HvConstants.DefaultServiceIdText; } }
        public static string ParentVmGuid { get { return HvConstants.HvGuidParentText; } }
        public static int MaxFrameBytes { get { return HvConstants.MaxFrameBytes; } }

        public static Guid ParseVmId(string vmId)
        {
            if (string.IsNullOrEmpty(vmId)) throw new ArgumentException("vmId is required.", "vmId");
            string v = vmId.Trim();
            if (string.Equals(v, "parent", StringComparison.OrdinalIgnoreCase)) return HvConstants.HV_GUID_PARENT;
            if (string.Equals(v, "loopback", StringComparison.OrdinalIgnoreCase)) return HvConstants.HV_GUID_LOOPBACK;
            Guid g;
            if (!Guid.TryParse(v, out g) || g == Guid.Empty) throw new ArgumentException("vmId must be a VM GUID, 'parent' or 'loopback'.", "vmId");
            return g;
        }

        public static Guid ParseServiceId(string serviceGuid)
        {
            if (string.IsNullOrEmpty(serviceGuid)) return HvConstants.DefaultServiceId;
            Guid g;
            if (!Guid.TryParse(serviceGuid.Trim(), out g) || g == Guid.Empty) throw new ArgumentException("serviceGuid must be a GUID.", "serviceGuid");
            return g;
        }

        public void ConnectHv(string vmId, string serviceGuid, int timeoutMs)
        {
            Guid vm = ParseVmId(vmId);
            Guid svc = ParseServiceId(serviceGuid);
            int timeout = timeoutMs <= 0 ? 10000 : timeoutMs;
            Socket socket;
            try
            {
                socket = new Socket((AddressFamily)HvConstants.AF_HYPERV, SocketType.Stream, (ProtocolType)HvConstants.HV_PROTOCOL_RAW);
            }
            catch (SocketException ex)
            {
                throw new IOException("AF_HYPERV sockets are unavailable on this system (" + ex.SocketErrorCode + "). Is Hyper-V enabled?", ex);
            }
            try
            {
                socket.SetSocketOption((SocketOptionLevel)HvConstants.HV_PROTOCOL_RAW, (SocketOptionName)HvConstants.HVSOCKET_CONNECT_TIMEOUT, timeout);
            }
            catch (SocketException) { }
            ConnectWithTimeout(socket, new HvSocketEndPoint(vm, svc), timeout);
            Attach(socket, "af_hyperv");
        }

        public void ConnectLoopback(string host, int port, int timeoutMs)
        {
            if (port <= 0 || port > 65535) throw new ArgumentOutOfRangeException("port");
            IPAddress address;
            if (string.IsNullOrEmpty(host) || string.Equals(host, "localhost", StringComparison.OrdinalIgnoreCase)) address = IPAddress.Loopback;
            else if (!IPAddress.TryParse(host, out address)) throw new ArgumentException("host must be a literal loopback address.", "host");
            if (!IPAddress.IsLoopback(address)) throw new ArgumentException("Loopback transport only accepts loopback addresses.", "host");
            Socket socket = new Socket(address.AddressFamily, SocketType.Stream, ProtocolType.Tcp);
            ConnectWithTimeout(socket, new IPEndPoint(address, port), timeoutMs <= 0 ? 10000 : timeoutMs);
            Attach(socket, "loopback");
        }

        private static void ConnectWithTimeout(Socket socket, EndPoint endPoint, int timeoutMs)
        {
            Exception failure = null;
            ManualResetEvent done = new ManualResetEvent(false);
            Thread worker = new Thread(delegate()
            {
                try { socket.Connect(endPoint); }
                catch (Exception ex) { failure = ex; }
                finally { done.Set(); }
            });
            worker.IsBackground = true;
            worker.Name = "hvsock-connect";
            worker.Start();
            if (!done.WaitOne(timeoutMs))
            {
                try { socket.Close(); } catch (Exception) { }
                throw new TimeoutException("Connect to " + endPoint + " timed out after " + timeoutMs + " ms.");
            }
            if (failure != null)
            {
                try { socket.Close(); } catch (Exception) { }
                SocketException se = failure as SocketException;
                string detail = se != null ? se.SocketErrorCode.ToString() : failure.Message;
                throw new IOException("Connect to " + endPoint + " failed: " + detail, failure);
            }
        }

        private void Attach(Socket socket, string transport)
        {
            lock (_gate)
            {
                if (_connection != null) _connection.Close();
                _connection = new FramedConnection(socket, _frameTimeoutMs);
                _transport = transport;
            }
        }

        private FramedConnection Require()
        {
            FramedConnection c = _connection;
            if (c == null || c.IsClosed) throw new InvalidOperationException("HvSocketClient is not connected.");
            return c;
        }

        public void SendFrame(string json)
        {
            object parsed = MiniJson.Parse(json);
            if (!(parsed is Dictionary<string, object>)) throw new ArgumentException("Frame must be a JSON object.", "json");
            Require().WriteFrame(json);
        }

        // Returns the next frame JSON, or null if none arrived within timeoutMs (< 0 waits forever).
        public string ReadFrame(int timeoutMs)
        {
            return Require().ReadFrame(timeoutMs);
        }

        // Sends a request and returns the first reply frame whose "id" matches.
        public string Request(string json, int timeoutMs)
        {
            Dictionary<string, object> req = MiniJson.Parse(json) as Dictionary<string, object>;
            if (req == null) throw new ArgumentException("Frame must be a JSON object.", "json");
            string id = Json.Str(req, "id", "");
            FramedConnection c = Require();
            c.WriteFrame(json);
            DateTime deadline = DateTime.UtcNow.AddMilliseconds(timeoutMs <= 0 ? 30000 : timeoutMs);
            while (true)
            {
                int left = (int)(deadline - DateTime.UtcNow).TotalMilliseconds;
                if (left <= 0) throw new TimeoutException("No reply for request id '" + id + "'.");
                string reply = c.ReadFrame(left);
                if (reply == null) continue;
                Dictionary<string, object> d = MiniJson.Parse(reply) as Dictionary<string, object>;
                if (d != null && Json.Str(d, "id", "") == id) return reply;
            }
        }

        public void Close()
        {
            lock (_gate)
            {
                if (_connection != null) _connection.Close();
                _connection = null;
            }
        }

        public void Dispose()
        {
            Close();
        }

        public static string PingHv(string vmId, string serviceGuid, int timeoutMs)
        {
            using (HvSocketClient client = new HvSocketClient())
            {
                client.ConnectHv(vmId, serviceGuid, timeoutMs);
                return client.Request(PingJson(), timeoutMs);
            }
        }

        public static string PingLoopback(string host, int port, int timeoutMs)
        {
            using (HvSocketClient client = new HvSocketClient())
            {
                client.ConnectLoopback(host, port, timeoutMs);
                return client.Request(PingJson(), timeoutMs);
            }
        }

        private static string PingJson()
        {
            Dictionary<string, object> ping = new Dictionary<string, object>();
            ping["type"] = "ping";
            ping["id"] = "ping-" + Guid.NewGuid().ToString("N");
            return MiniJson.Serialize(ping);
        }
    }

    // ------------------------------------------------------------------------------------------
    // Minimal strict JSON (RFC 8259) reader/writer. Output is pure ASCII (\uXXXX escapes).
    // ------------------------------------------------------------------------------------------
    public static class MiniJson
    {
        private const int MaxDepth = 64;

        public static object Parse(string text)
        {
            if (text == null) throw new FormatException("JSON text is null.");
            Parser p = new Parser(text);
            p.SkipWs();
            object value = p.ReadValue(0);
            p.SkipWs();
            if (p.Pos != text.Length) throw new FormatException("Trailing characters after JSON value.");
            return value;
        }

        private sealed class Parser
        {
            private readonly string _s;
            public int Pos;

            public Parser(string s) { _s = s; Pos = 0; }

            public void SkipWs()
            {
                while (Pos < _s.Length)
                {
                    char c = _s[Pos];
                    if (c == ' ' || c == '\t' || c == '\r' || c == '\n') Pos++;
                    else break;
                }
            }

            private FormatException Error(string message)
            {
                return new FormatException(message + " at offset " + Pos + ".");
            }

            public object ReadValue(int depth)
            {
                if (depth > MaxDepth) throw Error("JSON nesting too deep");
                if (Pos >= _s.Length) throw Error("Unexpected end of JSON");
                char c = _s[Pos];
                if (c == '{') return ReadObject(depth + 1);
                if (c == '[') return ReadArray(depth + 1);
                if (c == '"') return ReadString();
                if (c == 't') { Expect("true"); return true; }
                if (c == 'f') { Expect("false"); return false; }
                if (c == 'n') { Expect("null"); return null; }
                if (c == '-' || (c >= '0' && c <= '9')) return ReadNumber();
                throw Error("Unexpected character");
            }

            private void Expect(string word)
            {
                if (string.CompareOrdinal(_s, Pos, word, 0, word.Length) != 0) throw Error("Invalid literal");
                Pos += word.Length;
            }

            private Dictionary<string, object> ReadObject(int depth)
            {
                Dictionary<string, object> result = new Dictionary<string, object>(StringComparer.Ordinal);
                Pos++;
                SkipWs();
                if (Pos < _s.Length && _s[Pos] == '}') { Pos++; return result; }
                while (true)
                {
                    SkipWs();
                    if (Pos >= _s.Length || _s[Pos] != '"') throw Error("Expected object key");
                    string key = ReadString();
                    SkipWs();
                    if (Pos >= _s.Length || _s[Pos] != ':') throw Error("Expected ':'");
                    Pos++;
                    SkipWs();
                    object value = ReadValue(depth);
                    if (result.ContainsKey(key)) throw Error("Duplicate object key");
                    result[key] = value;
                    SkipWs();
                    if (Pos >= _s.Length) throw Error("Unterminated object");
                    char c = _s[Pos++];
                    if (c == ',') continue;
                    if (c == '}') return result;
                    throw Error("Expected ',' or '}'");
                }
            }

            private List<object> ReadArray(int depth)
            {
                List<object> result = new List<object>();
                Pos++;
                SkipWs();
                if (Pos < _s.Length && _s[Pos] == ']') { Pos++; return result; }
                while (true)
                {
                    SkipWs();
                    result.Add(ReadValue(depth));
                    SkipWs();
                    if (Pos >= _s.Length) throw Error("Unterminated array");
                    char c = _s[Pos++];
                    if (c == ',') continue;
                    if (c == ']') return result;
                    throw Error("Expected ',' or ']'");
                }
            }

            private string ReadString()
            {
                Pos++;
                StringBuilder sb = null;
                int runStart = Pos;
                while (true)
                {
                    if (Pos >= _s.Length) throw Error("Unterminated string");
                    char c = _s[Pos];
                    if (c == '"')
                    {
                        string tail = _s.Substring(runStart, Pos - runStart);
                        Pos++;
                        if (sb == null) return tail;
                        sb.Append(tail);
                        return sb.ToString();
                    }
                    if (c < 0x20) throw Error("Control character in string");
                    if (c != '\\') { Pos++; continue; }
                    if (sb == null) sb = new StringBuilder();
                    sb.Append(_s, runStart, Pos - runStart);
                    Pos++;
                    if (Pos >= _s.Length) throw Error("Bad escape");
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
                            if (Pos + 4 > _s.Length) throw Error("Bad unicode escape");
                            int code;
                            if (!int.TryParse(_s.Substring(Pos, 4), NumberStyles.AllowHexSpecifier, CultureInfo.InvariantCulture, out code))
                                throw Error("Bad unicode escape");
                            sb.Append((char)code);
                            Pos += 4;
                            break;
                        default:
                            throw Error("Bad escape");
                    }
                    runStart = Pos;
                }
            }

            private object ReadNumber()
            {
                int start = Pos;
                if (_s[Pos] == '-') Pos++;
                if (Pos >= _s.Length) throw Error("Bad number");
                if (_s[Pos] == '0') Pos++;
                else if (_s[Pos] >= '1' && _s[Pos] <= '9') { while (Pos < _s.Length && char.IsDigit(_s[Pos]) && _s[Pos] < 128) Pos++; }
                else throw Error("Bad number");
                bool isFloat = false;
                if (Pos < _s.Length && _s[Pos] == '.')
                {
                    isFloat = true;
                    Pos++;
                    int digits = Pos;
                    while (Pos < _s.Length && _s[Pos] >= '0' && _s[Pos] <= '9') Pos++;
                    if (Pos == digits) throw Error("Bad number");
                }
                if (Pos < _s.Length && (_s[Pos] == 'e' || _s[Pos] == 'E'))
                {
                    isFloat = true;
                    Pos++;
                    if (Pos < _s.Length && (_s[Pos] == '+' || _s[Pos] == '-')) Pos++;
                    int digits = Pos;
                    while (Pos < _s.Length && _s[Pos] >= '0' && _s[Pos] <= '9') Pos++;
                    if (Pos == digits) throw Error("Bad number");
                }
                string token = _s.Substring(start, Pos - start);
                if (!isFloat)
                {
                    long l;
                    if (long.TryParse(token, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out l)) return l;
                }
                double d;
                if (!double.TryParse(token, NumberStyles.Float, CultureInfo.InvariantCulture, out d)) throw Error("Bad number");
                return d;
            }
        }

        public static string Serialize(object value)
        {
            StringBuilder sb = new StringBuilder(256);
            Write(sb, value, 0);
            return sb.ToString();
        }

        private static void Write(StringBuilder sb, object value, int depth)
        {
            if (depth > MaxDepth) throw new InvalidOperationException("JSON nesting too deep.");
            if (value == null) { sb.Append("null"); return; }
            string s = value as string;
            if (s != null) { WriteString(sb, s); return; }
            if (value is bool) { sb.Append((bool)value ? "true" : "false"); return; }
            if (value is int || value is long || value is uint || value is short || value is ushort || value is byte || value is sbyte)
            {
                sb.Append(Convert.ToInt64(value, CultureInfo.InvariantCulture).ToString(CultureInfo.InvariantCulture));
                return;
            }
            if (value is ulong) { sb.Append(((ulong)value).ToString(CultureInfo.InvariantCulture)); return; }
            if (value is double || value is float || value is decimal)
            {
                double d = Convert.ToDouble(value, CultureInfo.InvariantCulture);
                if (double.IsNaN(d) || double.IsInfinity(d)) sb.Append("null");
                else sb.Append(d.ToString("R", CultureInfo.InvariantCulture));
                return;
            }
            IDictionary dict = value as IDictionary;
            if (dict != null)
            {
                sb.Append('{');
                bool first = true;
                foreach (DictionaryEntry entry in dict)
                {
                    if (!first) sb.Append(',');
                    first = false;
                    WriteString(sb, Convert.ToString(entry.Key, CultureInfo.InvariantCulture));
                    sb.Append(':');
                    Write(sb, entry.Value, depth + 1);
                }
                sb.Append('}');
                return;
            }
            IEnumerable list = value as IEnumerable;
            if (list != null)
            {
                sb.Append('[');
                bool first = true;
                foreach (object item in list)
                {
                    if (!first) sb.Append(',');
                    first = false;
                    Write(sb, item, depth + 1);
                }
                sb.Append(']');
                return;
            }
            WriteString(sb, Convert.ToString(value, CultureInfo.InvariantCulture));
        }

        public static string ClipUtf16(string s, int maxChars)
        {
            if (string.IsNullOrEmpty(s) || maxChars <= 0) return "";
            if (s.Length <= maxChars) return s;
            int cut = maxChars;
            if (cut > 0 && char.IsHighSurrogate(s[cut - 1])) cut--;
            return cut <= 0 ? "" : s.Substring(0, cut);
        }

        private static void WriteString(StringBuilder sb, string s)
        {
            sb.Append('"');
            for (int i = 0; i < s.Length; i++)
            {
                char c = s[i];
                if (char.IsHighSurrogate(c))
                {
                    if (i + 1 < s.Length && char.IsLowSurrogate(s[i + 1]))
                    {
                        sb.Append("\\u");
                        sb.Append(((int)c).ToString("x4", CultureInfo.InvariantCulture));
                        sb.Append("\\u");
                        sb.Append(((int)s[i + 1]).ToString("x4", CultureInfo.InvariantCulture));
                        i++;
                    }
                    else
                    {
                        sb.Append("\\ufffd");
                    }
                    continue;
                }
                if (char.IsLowSurrogate(c))
                {
                    sb.Append("\\ufffd");
                    continue;
                }
                switch (c)
                {
                    case '"': sb.Append("\\\""); break;
                    case '\\': sb.Append("\\\\"); break;
                    case '\n': sb.Append("\\n"); break;
                    case '\r': sb.Append("\\r"); break;
                    case '\t': sb.Append("\\t"); break;
                    case '\b': sb.Append("\\b"); break;
                    case '\f': sb.Append("\\f"); break;
                    default:
                        if (c < 0x20 || c > 0x7e)
                        {
                            sb.Append("\\u");
                            sb.Append(((int)c).ToString("x4", CultureInfo.InvariantCulture));
                        }
                        else sb.Append(c);
                        break;
                }
            }
            sb.Append('"');
        }
    }

    internal static class Json
    {
        public static string Str(Dictionary<string, object> d, string key, string fallback)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v) || v == null) return fallback;
            string s = v as string;
            return s ?? fallback;
        }

        public static bool HasNonString(Dictionary<string, object> d, string key)
        {
            object v;
            return d != null && d.TryGetValue(key, out v) && v != null && !(v is string);
        }

        public static long Long(Dictionary<string, object> d, string key, long fallback)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v) || v == null) return fallback;
            if (v is long) return (long)v;
            if (v is double)
            {
                double x = (double)v;
                if (x >= long.MinValue && x <= long.MaxValue && Math.Floor(x) == x) return (long)x;
            }
            return fallback;
        }

        public static bool Bool(Dictionary<string, object> d, string key, bool fallback)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v) || !(v is bool)) return fallback;
            return (bool)v;
        }

        public static Dictionary<string, object> Obj(Dictionary<string, object> d, string key)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v)) return null;
            return v as Dictionary<string, object>;
        }

        public static List<object> Arr(Dictionary<string, object> d, string key)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v)) return null;
            return v as List<object>;
        }

        public static object Raw(Dictionary<string, object> d, string key)
        {
            object v;
            if (d == null || !d.TryGetValue(key, out v)) return null;
            return v;
        }
    }

#if BUILD_AGENT
    // ==========================================================================================
    // Guest agent
    // ==========================================================================================

    internal sealed class ProtocolException : Exception
    {
        public readonly string Code;
        public ProtocolException(string code, string message) : base(message) { Code = code; }
    }

    internal static class Native
    {
        public const uint INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF;
        public const uint FILE_ATTRIBUTE_DIRECTORY = 0x10;
        public const uint FILE_ATTRIBUTE_REPARSE_POINT = 0x400;

        public const int JobObjectExtendedLimitInformation = 9;
        public const uint JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400;
        public const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;

        public const uint CREATE_SUSPENDED = 0x00000004;
        public const uint CREATE_NO_WINDOW = 0x08000000;
        public const uint EXTENDED_STARTUPINFO_PRESENT = 0x00080000;
        public const int STARTF_USESTDHANDLES = 0x00000100;
        public const uint HANDLE_FLAG_INHERIT = 0x00000001;
        public static readonly IntPtr PROC_THREAD_ATTRIBUTE_HANDLE_LIST = (IntPtr)0x00020002;

#pragma warning disable 0649
        [StructLayout(LayoutKind.Sequential)]
        public struct JOBOBJECT_BASIC_LIMIT_INFORMATION
        {
            public long PerProcessUserTimeLimit;
            public long PerJobUserTimeLimit;
            public uint LimitFlags;
            public UIntPtr MinimumWorkingSetSize;
            public UIntPtr MaximumWorkingSetSize;
            public uint ActiveProcessLimit;
            public UIntPtr Affinity;
            public uint PriorityClass;
            public uint SchedulingClass;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct IO_COUNTERS
        {
            public ulong ReadOperationCount;
            public ulong WriteOperationCount;
            public ulong OtherOperationCount;
            public ulong ReadTransferCount;
            public ulong WriteTransferCount;
            public ulong OtherTransferCount;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        {
            public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
            public IO_COUNTERS IoInfo;
            public UIntPtr ProcessMemoryLimit;
            public UIntPtr JobMemoryLimit;
            public UIntPtr PeakProcessMemoryUsed;
            public UIntPtr PeakJobMemoryUsed;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct SECURITY_ATTRIBUTES
        {
            public int nLength;
            public IntPtr lpSecurityDescriptor;
            public int bInheritHandle;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct STARTUPINFO
        {
            public int cb;
            public IntPtr lpReserved;
            public IntPtr lpDesktop;
            public IntPtr lpTitle;
            public int dwX;
            public int dwY;
            public int dwXSize;
            public int dwYSize;
            public int dwXCountChars;
            public int dwYCountChars;
            public int dwFillAttribute;
            public int dwFlags;
            public short wShowWindow;
            public short cbReserved2;
            public IntPtr lpReserved2;
            public IntPtr hStdInput;
            public IntPtr hStdOutput;
            public IntPtr hStdError;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct STARTUPINFOEX
        {
            public STARTUPINFO StartupInfo;
            public IntPtr lpAttributeList;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct PROCESS_INFORMATION
        {
            public IntPtr hProcess;
            public IntPtr hThread;
            public int dwProcessId;
            public int dwThreadId;
        }
#pragma warning restore 0649

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern uint GetFileAttributesW(string lpFileName);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr CreateJobObjectW(IntPtr lpJobAttributes, string lpName);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool SetInformationJobObject(IntPtr hJob, int infoClass, ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION info, uint cbInfo);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool TerminateJobObject(IntPtr hJob, uint uExitCode);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool CreatePipe(out SafeFileHandle hReadPipe, out SafeFileHandle hWritePipe, ref SECURITY_ATTRIBUTES lpPipeAttributes, int nSize);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool SetHandleInformation(SafeHandle hObject, uint dwMask, uint dwFlags);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool InitializeProcThreadAttributeList(IntPtr lpAttributeList, int dwAttributeCount, int dwFlags, ref IntPtr lpSize);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool UpdateProcThreadAttribute(IntPtr lpAttributeList, uint dwFlags, IntPtr attribute, IntPtr lpValue, IntPtr cbSize, IntPtr lpPreviousValue, IntPtr lpReturnSize);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern void DeleteProcThreadAttributeList(IntPtr lpAttributeList);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool CreateProcessW(string lpApplicationName, StringBuilder lpCommandLine, IntPtr lpProcessAttributes,
            IntPtr lpThreadAttributes, [MarshalAs(UnmanagedType.Bool)] bool bInheritHandles, uint dwCreationFlags, IntPtr lpEnvironment,
            string lpCurrentDirectory, ref STARTUPINFOEX lpStartupInfo, out PROCESS_INFORMATION lpProcessInformation);

        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern uint ResumeThread(IntPtr hThread);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool CloseHandle(IntPtr hObject);
    }

    // ------------------------------------------------------------------------------------------
    // Path safety
    // ------------------------------------------------------------------------------------------
    internal static class PathSafety
    {
        private static readonly string[] DeviceNames = { "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$" };

        public static bool IsDeviceName(string segment)
        {
            string stem = segment;
            int dot = stem.IndexOf('.');
            if (dot >= 0) stem = stem.Substring(0, dot);
            stem = stem.TrimEnd(' ').ToUpperInvariant();
            foreach (string d in DeviceNames) if (stem == d) return true;
            if (stem.Length == 4 && (stem.StartsWith("COM", StringComparison.Ordinal) || stem.StartsWith("LPT", StringComparison.Ordinal)))
            {
                char n = stem[3];
                if ((n >= '0' && n <= '9') || n == '\u00b9' || n == '\u00b2' || n == '\u00b3') return true;
            }
            return false;
        }

        public static bool IsValidSlug(string slug)
        {
            if (string.IsNullOrEmpty(slug) || slug.Length > 64) return false;
            for (int i = 0; i < slug.Length; i++)
            {
                char c = slug[i];
                bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
                          (i > 0 && (c == '-' || c == '_' || c == '.'));
                if (!ok) return false;
            }
            if (slug.EndsWith(".", StringComparison.Ordinal) || IsDeviceName(slug) || IsForbiddenSegment(slug)) return false;
            return true;
        }

        public static bool IsForbiddenSegment(string segment)
        {
            if (string.Equals(segment, ".git", StringComparison.OrdinalIgnoreCase)) return true;
            if (string.Equals(segment, ".claude", StringComparison.OrdinalIgnoreCase)) return true;
            if (string.Equals(segment, ".mcp.json", StringComparison.OrdinalIgnoreCase)) return true;
            if (segment.StartsWith(".env", StringComparison.OrdinalIgnoreCase)) return true;
            return false;
        }

        public static bool IsForbidden(string normalizedRel)
        {
            foreach (string seg in normalizedRel.Split('/')) if (IsForbiddenSegment(seg)) return true;
            return false;
        }

        public static bool IsAgentTemp(string name)
        {
            return name.StartsWith(".cvm-", StringComparison.OrdinalIgnoreCase) && name.EndsWith(".tmp", StringComparison.OrdinalIgnoreCase);
        }

        // Normalizes a wire path to "a/b/c" or throws PATH_REJECTED.
        public static string Normalize(string rel)
        {
            if (string.IsNullOrEmpty(rel)) throw new ProtocolException("PATH_REJECTED", "Empty path.");
            if (rel.Length > 1024) throw new ProtocolException("PATH_REJECTED", "Path too long.");
            string p = rel.Replace('\\', '/');
            if (p[0] == '/') throw new ProtocolException("PATH_REJECTED", "Rooted or UNC paths are not allowed.");
            foreach (char c in p)
            {
                if (c < 0x20 || c == 0x7f || c == '<' || c == '>' || c == ':' || c == '"' || c == '|' || c == '?' || c == '*')
                    throw new ProtocolException("PATH_REJECTED", "Path contains a forbidden character (drive, stream or wildcard).");
            }
            string[] segments = p.Split('/');
            if (segments.Length > 64) throw new ProtocolException("PATH_REJECTED", "Path too deep.");
            foreach (string seg in segments)
            {
                if (seg.Length == 0) throw new ProtocolException("PATH_REJECTED", "Empty path segment.");
                if (seg == "." || seg == "..") throw new ProtocolException("PATH_REJECTED", "Relative traversal segments are not allowed.");
                if (seg.Length > 255) throw new ProtocolException("PATH_REJECTED", "Path segment too long.");
                if (seg.EndsWith(".", StringComparison.Ordinal) || seg.EndsWith(" ", StringComparison.Ordinal))
                    throw new ProtocolException("PATH_REJECTED", "Path segments may not end with '.' or space.");
                if (IsDeviceName(seg)) throw new ProtocolException("PATH_REJECTED", "Reserved Windows device name.");
                int tilde = seg.IndexOf('~');
                if (tilde >= 0 && tilde + 1 < seg.Length && seg[tilde + 1] >= '0' && seg[tilde + 1] <= '9')
                    throw new ProtocolException("PATH_REJECTED", "8.3 short-name aliases are not allowed.");
            }
            return string.Join("/", segments);
        }

        public static string NormalizeAllowed(string rel)
        {
            string n = Normalize(rel);
            if (IsForbidden(n)) throw new ProtocolException("PATH_FORBIDDEN", "Path targets a protected location (.git, .claude, .env*, .mcp.json).");
            return n;
        }

        public static string Resolve(string baseDir, string normalizedRel)
        {
            string full = Path.GetFullPath(Path.Combine(baseDir, normalizedRel.Replace('/', '\\')));
            string prefix = baseDir.TrimEnd('\\') + "\\";
            if (!full.StartsWith(prefix, StringComparison.OrdinalIgnoreCase) || full.Length <= prefix.Length)
                throw new ProtocolException("PATH_REJECTED", "Path escapes the workspace.");
            return full;
        }

        // Returns attributes or INVALID_FILE_ATTRIBUTES when absent. Does not follow reparse points.
        public static uint Attributes(string fullPath)
        {
            return Native.GetFileAttributesW(fullPath);
        }

        public static bool IsReparse(uint attrs)
        {
            return attrs != Native.INVALID_FILE_ATTRIBUTES && (attrs & Native.FILE_ATTRIBUTE_REPARSE_POINT) != 0;
        }

        // Rejects reparse points on baseDir itself and every existing component down to fullPath.
        public static void AssertNoReparse(string baseDir, string fullPath)
        {
            if (IsReparse(Attributes(baseDir))) throw new ProtocolException("REPARSE_POINT", "Workspace directory is a reparse point.");
            string prefix = baseDir.TrimEnd('\\');
            if (fullPath.Length <= prefix.Length) return;
            string[] parts = fullPath.Substring(prefix.Length + 1).Split('\\');
            string current = prefix;
            foreach (string part in parts)
            {
                current = current + "\\" + part;
                uint attrs = Attributes(current);
                if (attrs == Native.INVALID_FILE_ATTRIBUTES) return;
                if ((attrs & Native.FILE_ATTRIBUTE_REPARSE_POINT) != 0)
                    throw new ProtocolException("REPARSE_POINT", "Symlink/junction rejected in path ancestry.");
            }
        }

        public static void AssertNoReparseChainToRoot(string path)
        {
            string current = Path.GetFullPath(path);
            while (!string.IsNullOrEmpty(current))
            {
                if (IsReparse(Attributes(current))) throw new IOException("Reparse point rejected in workspace root ancestry: " + current);
                current = Path.GetDirectoryName(current);
            }
        }
    }

    // ------------------------------------------------------------------------------------------
    // Workspace file store
    // ------------------------------------------------------------------------------------------
    internal sealed class FileEntry
    {
        public string Rel;
        public string Sha256;
        public long Size;
    }

    internal struct HashCacheEntry
    {
        public long LastWriteTicks;
        public long CreationTicks;
        public long Length;
        public string Sha256;
    }

    internal sealed class WorkspaceStore
    {
        private const int MaxFiles = 200000;
        public readonly string Root;
        private readonly object _cacheLock = new object();
        private readonly Dictionary<string, HashCacheEntry> _hashCache =
            new Dictionary<string, HashCacheEntry>(StringComparer.OrdinalIgnoreCase);

        public WorkspaceStore(string root)
        {
            string full = Path.GetFullPath(root).TrimEnd('\\');
            if (full.Length < 4 || full.StartsWith("\\\\", StringComparison.Ordinal))
                throw new IOException("Workspace root must be a local, non-root directory.");
            Directory.CreateDirectory(full);
            PathSafety.AssertNoReparseChainToRoot(full);
            Root = full;
        }

        public string SlugDir(string slug, bool create)
        {
            if (!PathSafety.IsValidSlug(slug)) throw new ProtocolException("BAD_SLUG", "Invalid workspace slug.");
            string dir = Path.Combine(Root, slug);
            PathSafety.AssertNoReparseChainToRoot(Root);
            PathSafety.AssertNoReparse(Root, dir);
            if (create && !Directory.Exists(dir))
            {
                Directory.CreateDirectory(dir);
                PathSafety.AssertNoReparse(Root, dir);
            }
            return dir;
        }

        public static string Sha256Hex(byte[] data)
        {
            using (SHA256CryptoServiceProvider sha = new SHA256CryptoServiceProvider())
            {
                return Hex(sha.ComputeHash(data));
            }
        }

        public static string Hex(byte[] hash)
        {
            StringBuilder sb = new StringBuilder(hash.Length * 2);
            foreach (byte b in hash) sb.Append(b.ToString("x2", CultureInfo.InvariantCulture));
            return sb.ToString();
        }

        public static bool IsSha256Hex(string s)
        {
            if (s == null || s.Length != 64) return false;
            foreach (char c in s)
                if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'))) return false;
            return true;
        }

        private void InvalidateCache(string fullPath)
        {
            if (string.IsNullOrEmpty(fullPath)) return;
            lock (_cacheLock)
            {
                _hashCache.Remove(fullPath);
            }
        }

        public string HashFile(FileInfo fi)
        {
            return HashFile(fi, true);
        }

        public string HashFile(FileInfo fi, bool useCache)
        {
            long writeTicks = fi.LastWriteTimeUtc.Ticks;
            long createTicks = fi.CreationTimeUtc.Ticks;
            long length = fi.Length;
            if (useCache)
            {
                lock (_cacheLock)
                {
                    HashCacheEntry cached;
                    if (_hashCache.TryGetValue(fi.FullName, out cached) &&
                        cached.LastWriteTicks == writeTicks &&
                        cached.CreationTicks == createTicks &&
                        cached.Length == length)
                    {
                        return cached.Sha256;
                    }
                }
            }
            string hex;
            using (FileStream fs = new FileStream(fi.FullName, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete, 65536, FileOptions.SequentialScan))
            using (SHA256CryptoServiceProvider sha = new SHA256CryptoServiceProvider())
            {
                hex = Hex(sha.ComputeHash(fs));
            }
            lock (_cacheLock)
            {
                if (_hashCache.Count > MaxFiles) _hashCache.Clear();
                HashCacheEntry entry = new HashCacheEntry();
                entry.LastWriteTicks = writeTicks;
                entry.CreationTicks = createTicks;
                entry.Length = length;
                entry.Sha256 = hex;
                _hashCache[fi.FullName] = entry;
            }
            return hex;
        }

        // Regular files only; skips reparse points, forbidden paths, agent temp files and unsyncable names.
        // strictReparse=true throws on the first reparse point instead of skipping it.
        public Dictionary<string, FileEntry> Snapshot(string slugDir, bool strictReparse)
        {
            return Snapshot(slugDir, strictReparse, true);
        }

        public Dictionary<string, FileEntry> Snapshot(string slugDir, bool strictReparse, bool useCache)
        {
            Dictionary<string, FileEntry> result = new Dictionary<string, FileEntry>(StringComparer.OrdinalIgnoreCase);
            PathSafety.AssertNoReparse(Root, slugDir);
            if (Directory.Exists(slugDir)) Walk(new DirectoryInfo(slugDir), "", result, 0, strictReparse, useCache);
            return result;
        }

        private void Walk(DirectoryInfo dir, string prefix, Dictionary<string, FileEntry> into, int depth, bool strictReparse, bool useCache)
        {
            if (depth > 64) throw new ProtocolException("WORKSPACE_TOO_DEEP", "Workspace nesting exceeds 64 levels.");
            foreach (FileSystemInfo fsi in dir.EnumerateFileSystemInfos())
            {
                string name = fsi.Name;
                string rel = prefix.Length == 0 ? name : prefix + "/" + name;
                if (PathSafety.IsForbiddenSegment(name)) continue;
                if ((fsi.Attributes & FileAttributes.ReparsePoint) != 0)
                {
                    if (strictReparse) throw new ProtocolException("REPARSE_POINT", "Workspace contains a symlink/junction: " + rel);
                    continue;
                }
                string normalized;
                try { normalized = PathSafety.Normalize(rel); }
                catch (ProtocolException) { continue; }
                DirectoryInfo sub = fsi as DirectoryInfo;
                if (sub != null)
                {
                    Walk(sub, normalized, into, depth + 1, strictReparse, useCache);
                    continue;
                }
                FileInfo fi = fsi as FileInfo;
                if (fi == null || PathSafety.IsAgentTemp(name)) continue;
                if (into.Count >= MaxFiles) throw new ProtocolException("WORKSPACE_TOO_LARGE", "Workspace exceeds " + MaxFiles + " files.");
                FileEntry e = new FileEntry();
                e.Rel = normalized;
                e.Size = fi.Length;
                e.Sha256 = HashFile(fi, useCache);
                into[normalized] = e;
            }
        }

        public void WriteAtomic(string slugDir, string normalizedRel, byte[] content)
        {
            string full = PathSafety.Resolve(slugDir, normalizedRel);
            string parent = Path.GetDirectoryName(full);
            EnsureDirectories(slugDir, parent);
            PathSafety.AssertNoReparse(slugDir, full);
            uint attrs = PathSafety.Attributes(full);
            if (attrs != Native.INVALID_FILE_ATTRIBUTES)
            {
                if ((attrs & Native.FILE_ATTRIBUTE_DIRECTORY) != 0) throw new ProtocolException("PATH_REJECTED", "Target is a directory.");
                if ((attrs & (uint)FileAttributes.ReadOnly) != 0) File.SetAttributes(full, (FileAttributes)(attrs & ~(uint)FileAttributes.ReadOnly));
            }
            string tmp = Path.Combine(parent, ".cvm-" + Guid.NewGuid().ToString("N") + ".tmp");
            try
            {
                using (FileStream fs = new FileStream(tmp, FileMode.CreateNew, FileAccess.Write, FileShare.None, 65536, FileOptions.WriteThrough))
                {
                    fs.Write(content, 0, content.Length);
                    fs.Flush(true);
                }
                if (attrs != Native.INVALID_FILE_ATTRIBUTES) File.Replace(tmp, full, null, true);
                else File.Move(tmp, full);
            }
            finally
            {
                InvalidateCache(full);
                try { if (File.Exists(tmp)) File.Delete(tmp); } catch (IOException) { } catch (UnauthorizedAccessException) { }
            }
        }

        private static void EnsureDirectories(string slugDir, string targetDir)
        {
            string prefix = slugDir.TrimEnd('\\');
            PathSafety.AssertNoReparse(slugDir, targetDir);
            if (targetDir.Length <= prefix.Length) return;
            string current = prefix;
            foreach (string part in targetDir.Substring(prefix.Length + 1).Split('\\'))
            {
                current = current + "\\" + part;
                uint attrs = PathSafety.Attributes(current);
                if (attrs == Native.INVALID_FILE_ATTRIBUTES)
                {
                    Directory.CreateDirectory(current);
                    attrs = PathSafety.Attributes(current);
                }
                if (PathSafety.IsReparse(attrs)) throw new ProtocolException("REPARSE_POINT", "Symlink/junction rejected in path ancestry.");
                if ((attrs & Native.FILE_ATTRIBUTE_DIRECTORY) == 0) throw new ProtocolException("PATH_REJECTED", "A path component is a file.");
            }
        }

        // Returns true if deleted, false if missing.
        public bool DeleteRegular(string slugDir, string normalizedRel)
        {
            string full = PathSafety.Resolve(slugDir, normalizedRel);
            PathSafety.AssertNoReparse(slugDir, full);
            uint attrs = PathSafety.Attributes(full);
            if (attrs == Native.INVALID_FILE_ATTRIBUTES) return false;
            if ((attrs & (Native.FILE_ATTRIBUTE_DIRECTORY | Native.FILE_ATTRIBUTE_REPARSE_POINT)) != 0)
                throw new ProtocolException("PATH_REJECTED", "Only regular files can be deleted.");
            if ((attrs & (uint)FileAttributes.ReadOnly) != 0) File.SetAttributes(full, FileAttributes.Normal);
            try
            {
                File.Delete(full);
            }
            finally
            {
                InvalidateCache(full);
            }
            string prefix = slugDir.TrimEnd('\\');
            string dir = Path.GetDirectoryName(full);
            while (dir != null && dir.Length > prefix.Length && dir.StartsWith(prefix + "\\", StringComparison.OrdinalIgnoreCase))
            {
                uint da = PathSafety.Attributes(dir);
                if (da == Native.INVALID_FILE_ATTRIBUTES || PathSafety.IsReparse(da)) break;
                bool empty;
                using (IEnumerator<string> it = Directory.EnumerateFileSystemEntries(dir).GetEnumerator()) empty = !it.MoveNext();
                if (!empty) break;
                Directory.Delete(dir, false);
                dir = Path.GetDirectoryName(dir);
            }
            return true;
        }

        public byte[] ReadRegular(string slugDir, string normalizedRel, long maxBytes)
        {
            string full = PathSafety.Resolve(slugDir, normalizedRel);
            PathSafety.AssertNoReparse(slugDir, full);
            uint attrs = PathSafety.Attributes(full);
            if (attrs == Native.INVALID_FILE_ATTRIBUTES) throw new ProtocolException("NOT_FOUND", "File not found.");
            if ((attrs & (Native.FILE_ATTRIBUTE_DIRECTORY | Native.FILE_ATTRIBUTE_REPARSE_POINT)) != 0)
                throw new ProtocolException("PATH_REJECTED", "Not a regular file.");
            using (FileStream fs = new FileStream(full, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
            {
                if (fs.Length > maxBytes) throw new ProtocolException("TOO_LARGE", "File exceeds the 4 MiB transfer limit.");
                byte[] data = new byte[fs.Length];
                int offset = 0;
                while (offset < data.Length)
                {
                    int n = fs.Read(data, offset, data.Length - offset);
                    if (n <= 0) break;
                    offset += n;
                }
                if (offset != data.Length) Array.Resize(ref data, offset);
                return data;
            }
        }
    }

    // ------------------------------------------------------------------------------------------
    // Job-object child process with redirected stdio
    // ------------------------------------------------------------------------------------------
    internal sealed class ProcessWaitHandle : WaitHandle
    {
        public ProcessWaitHandle(IntPtr processHandle)
        {
            SafeWaitHandle = new SafeWaitHandle(processHandle, false);
        }
    }

    internal sealed class JobProcess : IDisposable
    {
        private static readonly object SpawnLock = new object();
        private IntPtr _job;
        private IntPtr _process;
        private readonly object _stateLock = new object();
        public int Pid;
        public FileStream StdIn;
        public FileStream StdOut;
        public FileStream StdErr;

        public static string QuoteArg(string arg)
        {
            if (arg.Length > 0 && arg.IndexOfAny(new char[] { ' ', '\t', '\n', '\v', '"' }) < 0) return arg;
            StringBuilder sb = new StringBuilder();
            sb.Append('"');
            int backslashes = 0;
            foreach (char c in arg)
            {
                if (c == '\\') { backslashes++; continue; }
                if (c == '"') { sb.Append('\\', backslashes * 2 + 1); sb.Append('"'); backslashes = 0; continue; }
                sb.Append('\\', backslashes);
                backslashes = 0;
                sb.Append(c);
            }
            sb.Append('\\', backslashes * 2);
            sb.Append('"');
            return sb.ToString();
        }

        public static JobProcess Start(string application, IList<string> argv, string workingDirectory)
        {
            StringBuilder cmd = new StringBuilder();
            foreach (string a in argv)
            {
                if (cmd.Length > 0) cmd.Append(' ');
                cmd.Append(QuoteArg(a));
            }
            if (cmd.Length >= 32000) throw new ProtocolException("BAD_REQUEST", "Command line too long.");

            JobProcess jp = new JobProcess();
            SafeFileHandle inRead = null, inWrite = null, outRead = null, outWrite = null, errRead = null, errWrite = null;
            IntPtr attrList = IntPtr.Zero;
            IntPtr handleArray = IntPtr.Zero;
            bool success = false;
            lock (SpawnLock)
            {
                try
                {
                    jp._job = Native.CreateJobObjectW(IntPtr.Zero, null);
                    if (jp._job == IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error(), "CreateJobObject failed");
                    Native.JOBOBJECT_EXTENDED_LIMIT_INFORMATION info = new Native.JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
                    info.BasicLimitInformation.LimitFlags = Native.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | Native.JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION;
                    if (!Native.SetInformationJobObject(jp._job, Native.JobObjectExtendedLimitInformation, ref info,
                        (uint)Marshal.SizeOf(typeof(Native.JOBOBJECT_EXTENDED_LIMIT_INFORMATION))))
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "SetInformationJobObject failed");

                    Native.SECURITY_ATTRIBUTES sa = new Native.SECURITY_ATTRIBUTES();
                    sa.nLength = Marshal.SizeOf(typeof(Native.SECURITY_ATTRIBUTES));
                    sa.bInheritHandle = 1;
                    if (!Native.CreatePipe(out inRead, out inWrite, ref sa, 0) ||
                        !Native.CreatePipe(out outRead, out outWrite, ref sa, 0) ||
                        !Native.CreatePipe(out errRead, out errWrite, ref sa, 0))
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "CreatePipe failed");
                    if (!Native.SetHandleInformation(inWrite, Native.HANDLE_FLAG_INHERIT, 0) ||
                        !Native.SetHandleInformation(outRead, Native.HANDLE_FLAG_INHERIT, 0) ||
                        !Native.SetHandleInformation(errRead, Native.HANDLE_FLAG_INHERIT, 0))
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "SetHandleInformation failed");

                    // Only the three child pipe ends are inheritable by the child (PROC_THREAD_ATTRIBUTE_HANDLE_LIST).
                    IntPtr size = IntPtr.Zero;
                    Native.InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref size);
                    attrList = Marshal.AllocHGlobal(size);
                    if (!Native.InitializeProcThreadAttributeList(attrList, 1, 0, ref size))
                    {
                        Marshal.FreeHGlobal(attrList);
                        attrList = IntPtr.Zero;
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "InitializeProcThreadAttributeList failed");
                    }
                    handleArray = Marshal.AllocHGlobal(IntPtr.Size * 3);
                    Marshal.WriteIntPtr(handleArray, 0, inRead.DangerousGetHandle());
                    Marshal.WriteIntPtr(handleArray, IntPtr.Size, outWrite.DangerousGetHandle());
                    Marshal.WriteIntPtr(handleArray, IntPtr.Size * 2, errWrite.DangerousGetHandle());
                    if (!Native.UpdateProcThreadAttribute(attrList, 0, Native.PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handleArray,
                        (IntPtr)(IntPtr.Size * 3), IntPtr.Zero, IntPtr.Zero))
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "UpdateProcThreadAttribute failed");

                    Native.STARTUPINFOEX si = new Native.STARTUPINFOEX();
                    si.StartupInfo.cb = Marshal.SizeOf(typeof(Native.STARTUPINFOEX));
                    si.StartupInfo.dwFlags = Native.STARTF_USESTDHANDLES;
                    si.StartupInfo.hStdInput = inRead.DangerousGetHandle();
                    si.StartupInfo.hStdOutput = outWrite.DangerousGetHandle();
                    si.StartupInfo.hStdError = errWrite.DangerousGetHandle();
                    si.lpAttributeList = attrList;

                    Native.PROCESS_INFORMATION pi;
                    uint flags = Native.CREATE_SUSPENDED | Native.CREATE_NO_WINDOW | Native.EXTENDED_STARTUPINFO_PRESENT;
                    if (!Native.CreateProcessW(application, cmd, IntPtr.Zero, IntPtr.Zero, true, flags, IntPtr.Zero, workingDirectory, ref si, out pi))
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "CreateProcess failed");
                    jp._process = pi.hProcess;
                    jp.Pid = pi.dwProcessId;
                    if (!Native.AssignProcessToJobObject(jp._job, pi.hProcess))
                    {
                        int err = Marshal.GetLastWin32Error();
                        Native.TerminateProcess(pi.hProcess, 1);
                        Native.CloseHandle(pi.hThread);
                        throw new Win32Exception(err, "AssignProcessToJobObject failed");
                    }
                    Native.ResumeThread(pi.hThread);
                    Native.CloseHandle(pi.hThread);

                    jp.StdIn = new FileStream(inWrite, FileAccess.Write, 4096, false);
                    jp.StdOut = new FileStream(outRead, FileAccess.Read, 65536, false);
                    jp.StdErr = new FileStream(errRead, FileAccess.Read, 4096, false);
                    success = true;
                }
                finally
                {
                    if (attrList != IntPtr.Zero)
                    {
                        Native.DeleteProcThreadAttributeList(attrList);
                        Marshal.FreeHGlobal(attrList);
                    }
                    if (handleArray != IntPtr.Zero) Marshal.FreeHGlobal(handleArray);
                    if (inRead != null) inRead.Dispose();
                    if (outWrite != null) outWrite.Dispose();
                    if (errWrite != null) errWrite.Dispose();
                    if (!success)
                    {
                        if (inWrite != null) inWrite.Dispose();
                        if (outRead != null) outRead.Dispose();
                        if (errRead != null) errRead.Dispose();
                        jp.Dispose();
                    }
                }
            }
            return jp;
        }

        public void TerminateJob(uint exitCode)
        {
            lock (_stateLock)
            {
                if (_job != IntPtr.Zero) Native.TerminateJobObject(_job, exitCode);
            }
        }

        // 0 = exited, 1 = cancel signalled, 2 = timeout
        public int Wait(WaitHandle cancel, int timeoutMs)
        {
            using (ProcessWaitHandle pw = new ProcessWaitHandle(_process))
            {
                int idx = WaitHandle.WaitAny(new WaitHandle[] { pw, cancel }, timeoutMs < 0 ? Timeout.Infinite : timeoutMs);
                if (idx == 0) return 0;
                if (idx == 1) return 1;
                return 2;
            }
        }

        public bool WaitExited(int timeoutMs)
        {
            using (ProcessWaitHandle pw = new ProcessWaitHandle(_process))
            {
                return pw.WaitOne(timeoutMs);
            }
        }

        public int ExitCode
        {
            get
            {
                uint code;
                if (_process != IntPtr.Zero && Native.GetExitCodeProcess(_process, out code)) return unchecked((int)code);
                return -1;
            }
        }

        public void Dispose()
        {
            if (StdIn != null) { try { StdIn.Dispose(); } catch (IOException) { } }
            if (StdOut != null) { try { StdOut.Dispose(); } catch (IOException) { } }
            if (StdErr != null) { try { StdErr.Dispose(); } catch (IOException) { } }
            lock (_stateLock)
            {
                if (_process != IntPtr.Zero) { Native.CloseHandle(_process); _process = IntPtr.Zero; }
                if (_job != IntPtr.Zero)
                {
                    Native.TerminateJobObject(_job, 1);
                    Native.CloseHandle(_job);
                    _job = IntPtr.Zero;
                }
            }
        }
    }

    // ------------------------------------------------------------------------------------------
    // Runs
    // ------------------------------------------------------------------------------------------
    internal sealed class RunRequest
    {
        public string RunId;
        public string Slug;
        public string Prompt;
        public string Model;
        public string Effort;
        public bool AllowBash;
        public string ResumeSessionId;
        public int MaxTurns;
        public int TimeoutSec;
    }

    internal sealed class RunContext
    {
        public readonly RunRequest Request;
        public readonly ManualResetEvent CancelEvent = new ManualResetEvent(false);
        public readonly ManualResetEvent CancelAckSent = new ManualResetEvent(false);
        public readonly object EmitLock = new object();
        private readonly object _procLock = new object();
        private JobProcess _process;
        private volatile bool _cancelRequested;
        public volatile bool ConnectionLost;
        public volatile bool TimedOut;
        public long Seq;
        public string SessionId = "";
        public bool ResultSeen;
        public bool ResultIsError;
        public string ResultSubtype = "";
        public int StderrEvents;
        public bool PendingTextDelta;
        public char PendingDeltaHighSurrogate;
        public readonly Dictionary<string, string> ToolNames = new Dictionary<string, string>(StringComparer.Ordinal);

        public RunContext(RunRequest request) { Request = request; }

        public bool CancelRequested { get { return _cancelRequested; } }

        public void AttachProcess(JobProcess p)
        {
            lock (_procLock)
            {
                _process = p;
                if (_cancelRequested) p.TerminateJob(1);
            }
        }

        public void RequestCancel()
        {
            lock (_procLock)
            {
                _cancelRequested = true;
                CancelEvent.Set();
                if (_process != null) _process.TerminateJob(1);
            }
        }
    }

    internal sealed class RunManager
    {
        private readonly object _lock = new object();
        private RunContext _active;

        public bool TryBegin(RunContext ctx)
        {
            lock (_lock)
            {
                if (_active != null) return false;
                _active = ctx;
                return true;
            }
        }

        public void End(RunContext ctx)
        {
            lock (_lock)
            {
                if (_active == ctx) _active = null;
            }
        }

        public bool IsActive
        {
            get { lock (_lock) { return _active != null; } }
        }

        public RunContext Find(string runId)
        {
            lock (_lock)
            {
                if (_active != null && _active.Request.RunId == runId) return _active;
                return null;
            }
        }
    }

    internal sealed class AgentOptions
    {
        public bool Loopback;
        public int Port;
        public string MockCli;
        public string MockPython;
        public string ClaudePath;
        public string WorkspaceRoot;
        public Guid ServiceId = HvConstants.DefaultServiceId;
        public int MaxConnections = 8;

        public string EffectiveExecutable
        {
            get
            {
                if (!string.IsNullOrEmpty(MockCli))
                {
                    if (MockCli.EndsWith(".py", StringComparison.OrdinalIgnoreCase)) return MockPython ?? "";
                    return MockCli;
                }
                return ClaudePath;
            }
        }

        public bool ClaudeFound
        {
            get
            {
                string exe = EffectiveExecutable;
                if (string.IsNullOrEmpty(exe) || !File.Exists(exe)) return false;
                if (!string.IsNullOrEmpty(MockCli) && !File.Exists(MockCli)) return false;
                return true;
            }
        }
    }

    // ------------------------------------------------------------------------------------------
    // Per-connection protocol session
    // ------------------------------------------------------------------------------------------
    internal sealed class ConnectionSession
    {
        private static readonly string[] Efforts = { "auto", "low", "medium", "high", "xhigh", "max" };
        private readonly FramedConnection _conn;
        private readonly WorkspaceStore _store;
        private readonly RunManager _runs;
        private readonly AgentOptions _opt;
        private readonly List<RunContext> _ownedRuns = new List<RunContext>();

        public ConnectionSession(FramedConnection conn, WorkspaceStore store, RunManager runs, AgentOptions opt)
        {
            _conn = conn;
            _store = store;
            _runs = runs;
            _opt = opt;
        }

        private static Dictionary<string, object> Msg(string type, string id)
        {
            Dictionary<string, object> d = new Dictionary<string, object>();
            d["type"] = type;
            if (id != null) d["id"] = id;
            return d;
        }

        private bool Send(Dictionary<string, object> frame)
        {
            try
            {
                _conn.WriteFrame(MiniJson.Serialize(frame));
                return true;
            }
            catch (Exception ex)
            {
                Program.Log("send failed: " + ex.GetType().Name + ": " + ex.Message);
                return false;
            }
        }

        private void SendError(string id, string code, string message)
        {
            Dictionary<string, object> d = Msg("error", id ?? "");
            d["code"] = code;
            d["error"] = message;
            Send(d);
        }

        private void SendFail(string type, string id, string code, string message)
        {
            Dictionary<string, object> d = Msg(type, id);
            d["ok"] = false;
            d["code"] = code;
            d["error"] = message;
            Send(d);
        }

        public void Loop()
        {
            while (true)
            {
                string text;
                try
                {
                    text = _conn.ReadFrame(-1);
                }
                catch (InvalidDataException ex)
                {
                    // The stream cannot be resynchronised after a framing violation; report and drop.
                    Program.Log("framing violation: " + ex.Message);
                    SendError("", "FRAME_INVALID", ex.Message);
                    return;
                }
                catch (EndOfStreamException) { return; }
                catch (TimeoutException) { return; }
                catch (SocketException) { return; }
                catch (ObjectDisposedException) { return; }
                catch (IOException) { return; }
                if (text == null) continue;

                Dictionary<string, object> msg;
                try
                {
                    msg = MiniJson.Parse(text) as Dictionary<string, object>;
                }
                catch (FormatException ex)
                {
                    SendError("", "BAD_JSON", "Invalid JSON: " + ex.Message);
                    continue;
                }
                if (msg == null)
                {
                    SendError("", "BAD_MESSAGE", "Frame must be a JSON object.");
                    continue;
                }
                string type = Json.Str(msg, "type", "");
                string id = Json.Str(msg, "id", "");
                if (id.Length > 128) id = MiniJson.ClipUtf16(id, 128);
                Dispatch(type, id, msg);
            }
        }

        private void Dispatch(string type, string id, Dictionary<string, object> msg)
        {
            string replyType;
            switch (type)
            {
                case "ping": replyType = "pong"; break;
                case "sync_manifest": replyType = "sync_plan"; break;
                case "sync_put": replyType = "sync_ack"; break;
                case "sync_delete": replyType = "sync_ack"; break;
                case "run_cancel": replyType = "cancel_ack"; break;
                case "file_get": replyType = "file_data"; break;
                case "run_start": replyType = "run_done"; break;
                default:
                    SendError(id, "UNKNOWN_TYPE", "Unknown message type '" + (type.Length > 40 ? MiniJson.ClipUtf16(type, 40) : type) + "'.");
                    return;
            }
            try
            {
                switch (type)
                {
                    case "ping": HandlePing(id); break;
                    case "sync_manifest": HandleManifest(id, msg); break;
                    case "sync_put": HandlePut(id, msg); break;
                    case "sync_delete": HandleDelete(id, msg); break;
                    case "run_cancel": HandleCancel(id, msg); break;
                    case "file_get": HandleFileGet(id, msg); break;
                    case "run_start": HandleRunStart(id, msg); break;
                }
            }
            catch (ProtocolException ex)
            {
                if (type == "run_start") SendRunRejected(msg, ex.Code, ex.Message);
                else SendFail(replyType, id, ex.Code, ex.Message);
            }
            catch (Exception ex)
            {
                string message = ex.GetType().Name + ": " + ex.Message;
                if (type == "run_start") SendRunRejected(msg, "INTERNAL", message);
                else SendFail(replyType, id, ex is UnauthorizedAccessException ? "ACCESS_DENIED" : (ex is IOException ? "IO_ERROR" : "INTERNAL"), message);
            }
        }

        private void HandlePing(string id)
        {
            Dictionary<string, object> d = Msg("pong", id);
            d["agent_version"] = HvConstants.AgentVersion;
            d["protocol_version"] = HvConstants.ProtocolVersion;
            d["workspace_root"] = _store.Root;
            d["claude_found"] = _opt.ClaudeFound;
            d["transport"] = _opt.Loopback ? "loopback" : "af_hyperv";
            d["run_active"] = _runs.IsActive;
            Send(d);
        }

        private void RequireIdle()
        {
            if (_runs.IsActive) throw new ProtocolException("RUN_ACTIVE", "A run is active; workspace sync is locked.");
        }

        private void HandleManifest(string id, Dictionary<string, object> msg)
        {
            RequireIdle();
            string slug = Json.Str(msg, "slug", "");
            Dictionary<string, object> files = Json.Obj(msg, "files");
            if (files == null) throw new ProtocolException("BAD_REQUEST", "'files' must be an object.");
            if (files.Count > 200000) throw new ProtocolException("WORKSPACE_TOO_LARGE", "Manifest too large.");
            string dir = _store.SlugDir(slug, true);
            Dictionary<string, FileEntry> local = _store.Snapshot(dir, false);
            List<object> need = new List<object>();
            List<object> rejected = new List<object>();
            HashSet<string> wanted = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (KeyValuePair<string, object> kv in files)
            {
                string norm;
                try { norm = PathSafety.NormalizeAllowed(kv.Key); }
                catch (ProtocolException) { rejected.Add(kv.Key); continue; }
                Dictionary<string, object> meta = kv.Value as Dictionary<string, object>;
                string sha = Json.Str(meta, "sha256", "");
                long size = Json.Long(meta, "size", -1);
                if (!WorkspaceStore.IsSha256Hex(sha) || size < 0 || size > HvConstants.MaxFileBytes || !wanted.Add(norm))
                {
                    rejected.Add(kv.Key);
                    continue;
                }
                FileEntry existing;
                if (!local.TryGetValue(norm, out existing) || !string.Equals(existing.Sha256, sha, StringComparison.OrdinalIgnoreCase) ||
                    existing.Size != size)
                    need.Add(norm);
            }
            List<string> extra = new List<string>();
            foreach (KeyValuePair<string, FileEntry> kv in local)
                if (!wanted.Contains(kv.Key)) extra.Add(kv.Value.Rel);
            extra.Sort(StringComparer.Ordinal);
            Dictionary<string, object> d = Msg("sync_plan", id);
            d["ok"] = true;
            d["need"] = need;
            d["extra"] = extra;
            d["rejected"] = rejected;
            Send(d);
        }

        private void HandlePut(string id, Dictionary<string, object> msg)
        {
            RequireIdle();
            string slug = Json.Str(msg, "slug", "");
            string norm = PathSafety.NormalizeAllowed(Json.Str(msg, "path", ""));
            string b64 = Json.Str(msg, "content_b64", null);
            string sha = Json.Str(msg, "sha256", "");
            if (b64 == null) throw new ProtocolException("BAD_CONTENT", "'content_b64' is required.");
            if (!WorkspaceStore.IsSha256Hex(sha)) throw new ProtocolException("BAD_REQUEST", "'sha256' must be 64 hex characters.");
            if (b64.Length > (HvConstants.MaxFileBytes + 2) / 3 * 4) throw new ProtocolException("TOO_LARGE", "File exceeds the 4 MiB limit.");
            byte[] content;
            try { content = Convert.FromBase64String(b64); }
            catch (FormatException) { throw new ProtocolException("BAD_CONTENT", "'content_b64' is not valid base64."); }
            if (content.Length > HvConstants.MaxFileBytes) throw new ProtocolException("TOO_LARGE", "File exceeds the 4 MiB limit.");
            string actual = WorkspaceStore.Sha256Hex(content);
            if (!string.Equals(actual, sha, StringComparison.OrdinalIgnoreCase))
                throw new ProtocolException("SHA_MISMATCH", "SHA-256 mismatch.");
            string dir = _store.SlugDir(slug, true);
            _store.WriteAtomic(dir, norm, content);
            Dictionary<string, object> d = Msg("sync_ack", id);
            d["ok"] = true;
            d["path"] = norm;
            d["sha256"] = actual;
            d["size"] = (long)content.Length;
            Send(d);
        }

        private void HandleDelete(string id, Dictionary<string, object> msg)
        {
            RequireIdle();
            string slug = Json.Str(msg, "slug", "");
            List<object> paths = Json.Arr(msg, "paths");
            if (paths == null) throw new ProtocolException("BAD_REQUEST", "'paths' must be an array.");
            if (paths.Count > 200000) throw new ProtocolException("BAD_REQUEST", "Too many paths.");
            List<string> normalized = new List<string>();
            List<object> rejected = new List<object>();
            foreach (object p in paths)
            {
                string s = p as string;
                try { normalized.Add(PathSafety.NormalizeAllowed(s)); }
                catch (ProtocolException) { rejected.Add(s ?? ""); }
            }
            if (rejected.Count > 0)
            {
                Dictionary<string, object> f = Msg("sync_ack", id);
                f["ok"] = false;
                f["code"] = "PATH_REJECTED";
                f["error"] = "One or more paths are unsafe; nothing was deleted.";
                f["rejected"] = rejected;
                Send(f);
                return;
            }
            string dir = _store.SlugDir(slug, true);
            foreach (string n in normalized) PathSafety.AssertNoReparse(dir, PathSafety.Resolve(dir, n));
            List<object> deleted = new List<object>();
            List<object> missing = new List<object>();
            foreach (string n in normalized)
            {
                if (_store.DeleteRegular(dir, n)) deleted.Add(n);
                else missing.Add(n);
            }
            Dictionary<string, object> d = Msg("sync_ack", id);
            d["ok"] = true;
            d["deleted"] = deleted;
            d["missing"] = missing;
            Send(d);
        }

        private void HandleFileGet(string id, Dictionary<string, object> msg)
        {
            string slug = Json.Str(msg, "slug", "");
            string norm = PathSafety.NormalizeAllowed(Json.Str(msg, "path", ""));
            string dir = _store.SlugDir(slug, false);
            byte[] data = _store.ReadRegular(dir, norm, HvConstants.MaxFileBytes);
            Dictionary<string, object> d = Msg("file_data", id);
            d["ok"] = true;
            d["path"] = norm;
            d["sha256"] = WorkspaceStore.Sha256Hex(data);
            d["size"] = (long)data.Length;
            d["content_b64"] = Convert.ToBase64String(data);
            Send(d);
        }

        private void HandleCancel(string id, Dictionary<string, object> msg)
        {
            string runId = Json.Str(msg, "run_id", "");
            RunContext ctx = _runs.Find(runId);
            if (ctx == null)
            {
                Dictionary<string, object> nf = Msg("cancel_ack", id);
                nf["ok"] = false;
                nf["run_id"] = runId;
                nf["code"] = "RUN_NOT_FOUND";
                nf["error"] = "No active run with that run_id.";
                Send(nf);
                return;
            }
            ctx.RequestCancel();
            Dictionary<string, object> d = Msg("cancel_ack", id);
            d["ok"] = true;
            d["run_id"] = runId;
            Send(d);
            ctx.CancelAckSent.Set();
        }

        private void SendRunRejected(Dictionary<string, object> msg, string code, string message)
        {
            Dictionary<string, object> d = Msg("run_done", null);
            d["run_id"] = Json.Str(msg, "run_id", "");
            d["status"] = "error";
            d["session_id"] = "";
            d["exit_code"] = -1;
            d["code"] = code;
            d["error"] = message;
            d["changed"] = new List<object>();
            Send(d);
        }

        private static bool IsSafeToken(string s, int max)
        {
            if (string.IsNullOrEmpty(s) || s.Length > max) return false;
            foreach (char c in s)
                if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.')) return false;
            return true;
        }

        private static bool IsAllowedModel(string model)
        {
            if (model == "opus" || model == "sonnet" || model == "haiku") return true;
            return model.StartsWith("claude-", StringComparison.Ordinal) && IsSafeToken(model, 64);
        }

        private void HandleRunStart(string id, Dictionary<string, object> msg)
        {
            RunRequest r = new RunRequest();
            r.RunId = Json.Str(msg, "run_id", "");
            if (!IsSafeToken(r.RunId, 64)) throw new ProtocolException("BAD_REQUEST", "Invalid run_id.");
            r.Slug = Json.Str(msg, "slug", "");
            if (!PathSafety.IsValidSlug(r.Slug)) throw new ProtocolException("BAD_SLUG", "Invalid workspace slug.");
            r.Prompt = Json.Str(msg, "prompt", "");
            if (r.Prompt.Trim().Length == 0) throw new ProtocolException("BAD_REQUEST", "Prompt is empty.");
            r.Model = Json.Str(msg, "model", "opus");
            if (!IsAllowedModel(r.Model)) throw new ProtocolException("BAD_REQUEST", "Unsupported model.");
            r.Effort = Json.Str(msg, "effort", "auto");
            if (Array.IndexOf(Efforts, r.Effort) < 0) throw new ProtocolException("BAD_REQUEST", "Unsupported effort.");
            r.AllowBash = Json.Bool(msg, "allow_bash", false);
            r.ResumeSessionId = Json.Str(msg, "resume_session_id", "");
            Guid resume;
            if (r.ResumeSessionId.Length > 0 && !Guid.TryParseExact(r.ResumeSessionId, "D", out resume))
                throw new ProtocolException("BAD_REQUEST", "resume_session_id must be a UUID.");
            object rawTurns = Json.Raw(msg, "max_turns");
            if (rawTurns != null && !(rawTurns is long))
                throw new ProtocolException("BAD_REQUEST", "max_turns must be an integer.");
            long turns = Json.Long(msg, "max_turns", 15);
            if (turns < 1 || turns > 500) throw new ProtocolException("BAD_REQUEST", "max_turns must be 1..500.");

            object rawTimeout = Json.Raw(msg, "timeout_sec");
            if (rawTimeout != null && !(rawTimeout is long))
                throw new ProtocolException("BAD_REQUEST", "timeout_sec must be an integer.");
            long timeout = Json.Long(msg, "timeout_sec", 0);
            if (timeout != 0 && (timeout < 30 || timeout > 86400))
                throw new ProtocolException("BAD_REQUEST", "timeout_sec must be 0 (unlimited) or 30..86400.");
            r.MaxTurns = (int)turns;
            r.TimeoutSec = (int)timeout;

            RunContext ctx = new RunContext(r);
            if (!_runs.TryBegin(ctx)) throw new ProtocolException("RUN_BUSY", "Another run is already active.");
            lock (_ownedRuns) _ownedRuns.Add(ctx);
            Thread t = new Thread(delegate()
            {
                try
                {
                    new RunExecutor(ctx, _conn, _store, _opt).Execute();
                }
                finally
                {
                    _runs.End(ctx);
                    lock (_ownedRuns) _ownedRuns.Remove(ctx);
                }
            });
            t.IsBackground = true;
            t.Name = "run-" + r.RunId;
            t.Start();
        }

        public void CancelOwnedRuns()
        {
            List<RunContext> owned;
            lock (_ownedRuns) owned = new List<RunContext>(_ownedRuns);
            foreach (RunContext ctx in owned)
            {
                ctx.ConnectionLost = true;
                ctx.RequestCancel();
                ctx.CancelAckSent.Set();
            }
        }
    }

    // ------------------------------------------------------------------------------------------
    // Run execution: snapshot -> job-object child -> stream-json mapping -> diff -> run_done
    // ------------------------------------------------------------------------------------------
    internal sealed class RunExecutor
    {
        private const int MaxEventText = 16000;
        private const int MaxStderrEvents = 2000;
        private const int MaxLineChars = 4 * 1024 * 1024;
        private const int MaxChangedEntries = 10000;
        private readonly RunContext _ctx;
        private readonly FramedConnection _conn;
        private readonly WorkspaceStore _store;
        private readonly AgentOptions _opt;

        public RunExecutor(RunContext ctx, FramedConnection conn, WorkspaceStore store, AgentOptions opt)
        {
            _ctx = ctx;
            _conn = conn;
            _store = store;
            _opt = opt;
        }

        private static string Now()
        {
            return DateTime.UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'", CultureInfo.InvariantCulture);
        }

        private static string Truncate(string s, int max)
        {
            if (s == null) return "";
            if (s.Length <= max) return s;
            string head = MiniJson.ClipUtf16(s, max);
            return head + "\n...[truncated " + (s.Length - head.Length) + " chars]";
        }

        public void Emit(string kind, string title, string text, Dictionary<string, object> meta)
        {
            if (_ctx.ConnectionLost) return;
            lock (_ctx.EmitLock)
            {
                Dictionary<string, object> d = new Dictionary<string, object>();
                d["type"] = "run_event";
                d["run_id"] = _ctx.Request.RunId;
                d["seq"] = ++_ctx.Seq;
                d["ts"] = Now();
                d["kind"] = kind;
                d["title"] = Truncate(title, 200);
                d["text"] = Truncate(text, MaxEventText);
                d["meta"] = meta ?? new Dictionary<string, object>();
                try
                {
                    _conn.WriteFrame(MiniJson.Serialize(d));
                }
                catch (Exception)
                {
                    _ctx.ConnectionLost = true;
                    _ctx.RequestCancel();
                }
            }
        }

        private List<string> BuildArgs(out string application)
        {
            RunRequest r = _ctx.Request;
            List<string> argv = new List<string>();
            if (!string.IsNullOrEmpty(_opt.MockCli) && _opt.MockCli.EndsWith(".py", StringComparison.OrdinalIgnoreCase))
            {
                application = _opt.MockPython;
                argv.Add(_opt.MockPython);
                argv.Add(_opt.MockCli);
            }
            else
            {
                application = _opt.EffectiveExecutable;
                argv.Add(application);
            }
            argv.Add("-p");
            argv.Add("--output-format");
            argv.Add("stream-json");
            argv.Add("--verbose");
            argv.Add("--include-partial-messages");
            argv.Add("--model");
            argv.Add(r.Model);
            argv.Add("--max-turns");
            argv.Add(r.MaxTurns.ToString(CultureInfo.InvariantCulture));
            if (r.Effort != "auto")
            {
                argv.Add("--effort");
                argv.Add(r.Effort);
            }
            if (r.ResumeSessionId.Length > 0)
            {
                argv.Add("--resume");
                argv.Add(r.ResumeSessionId);
            }
            argv.Add("--allowedTools");
            argv.Add(r.AllowBash ? "Read,Grep,Glob,Edit,Write,Bash" : "Read,Grep,Glob,Edit,Write");
            return argv;
        }

        public void Execute()
        {
            RunRequest r = _ctx.Request;
            string status = "error";
            string error = "";
            string code = "";
            int exitCode = -1;
            List<object> changed = new List<object>();
            bool changedTruncated = false;
            try
            {
                Dictionary<string, object> acceptedMeta = new Dictionary<string, object>();
                acceptedMeta["model"] = r.Model;
                acceptedMeta["effort"] = r.Effort;
                acceptedMeta["allow_bash"] = r.AllowBash;
                acceptedMeta["max_turns"] = r.MaxTurns;
                acceptedMeta["timeout_sec"] = r.TimeoutSec;
                acceptedMeta["resume"] = r.ResumeSessionId.Length > 0;
                Emit("status", "accepted", "Run accepted by guest agent.", acceptedMeta);

                string dir = _store.SlugDir(r.Slug, true);
                Dictionary<string, FileEntry> before = _store.Snapshot(dir, true, false);
                Dictionary<string, object> snapMeta = new Dictionary<string, object>();
                snapMeta["files"] = before.Count;
                Emit("status", "snapshot", "Pre-run snapshot captured (" + before.Count + " files).", snapMeta);

                if (!_opt.ClaudeFound) throw new ProtocolException("CLAUDE_NOT_FOUND", "Claude Code CLI not found at " + _opt.EffectiveExecutable);
                string application;
                List<string> argv = BuildArgs(out application);

                Dictionary<string, object> launchMeta = new Dictionary<string, object>();
                launchMeta["allowed_tools"] = argv[argv.Count - 1];
                bool cancelled = false;
                bool timedOut = false;
                using (JobProcess proc = JobProcess.Start(application, argv, dir))
                {
                    _ctx.AttachProcess(proc);
                    launchMeta["pid"] = proc.Pid;
                    Emit("status", "launch", "Claude Code started.", launchMeta);

                    byte[] promptBytes = new UTF8Encoding(false).GetBytes(r.Prompt);
                    FileStream stdin = proc.StdIn;
                    Thread writer = new Thread(delegate()
                    {
                        try { stdin.Write(promptBytes, 0, promptBytes.Length); stdin.Flush(); }
                        catch (IOException) { }
                        catch (ObjectDisposedException) { }
                        finally { try { stdin.Dispose(); } catch (IOException) { } }
                    });
                    writer.IsBackground = true;
                    writer.Start();

                    Thread outReader = StartReader(proc.StdOut, false);
                    Thread errReader = StartReader(proc.StdErr, true);

                    int waitMs = r.TimeoutSec <= 0 ? Timeout.Infinite : checked(r.TimeoutSec * 1000);
                    int outcome = proc.Wait(_ctx.CancelEvent, waitMs);
                    if (outcome == 1) { cancelled = true; proc.TerminateJob(1); }
                    else if (outcome == 2) { timedOut = true; _ctx.TimedOut = true; proc.TerminateJob(1); }
                    else proc.TerminateJob(0); // reap leftover descendants holding the pipes
                    proc.WaitExited(5000);
                    outReader.Join(5000);
                    errReader.Join(2000);
                    writer.Join(1000);
                    exitCode = proc.ExitCode;
                    if (_ctx.CancelRequested && !timedOut) cancelled = true;
                }

                if (_ctx.ConnectionLost) return;
                if (cancelled) { status = "cancelled"; error = "Cancelled by request."; }
                else if (timedOut) { status = "timeout"; error = "Run exceeded timeout_sec=" + r.TimeoutSec + "."; }
                else if (exitCode == 0 && !(_ctx.ResultSeen && _ctx.ResultIsError)) status = "ok";
                else
                {
                    status = "error";
                    error = _ctx.ResultIsError ? "Claude reported an error result (" + _ctx.ResultSubtype + ")." : "Claude exited with code " + exitCode + ".";
                }

                Dictionary<string, FileEntry> after = _store.Snapshot(dir, false, false);
                changed = BuildChanged(dir, before, after, out changedTruncated);
                Dictionary<string, object> diffMeta = new Dictionary<string, object>();
                diffMeta["changed"] = changed.Count;
                Emit("status", "diff", "Post-run diff: " + changed.Count + " changed file(s).", diffMeta);
            }
            catch (ProtocolException ex)
            {
                status = "error";
                code = ex.Code;
                error = ex.Message;
            }
            catch (Exception ex)
            {
                status = "error";
                code = "INTERNAL";
                error = ex.GetType().Name + ": " + ex.Message;
            }

            if (_ctx.ConnectionLost) return;
            if (_ctx.CancelRequested) _ctx.CancelAckSent.WaitOne(2000);

            Dictionary<string, object> done = new Dictionary<string, object>();
            done["type"] = "run_done";
            done["run_id"] = r.RunId;
            done["status"] = status;
            done["session_id"] = _ctx.SessionId ?? "";
            done["exit_code"] = exitCode;
            done["error"] = error;
            if (code.Length > 0) done["code"] = code;
            done["changed"] = changed;
            if (changedTruncated) done["changed_truncated"] = true;
            string json = MiniJson.Serialize(done);
            while (Encoding.UTF8.GetByteCount(json) > HvConstants.MaxFrameBytes - 1024 && StripLargestContent(changed))
                json = MiniJson.Serialize(done);
            lock (_ctx.EmitLock)
            {
                try { _conn.WriteFrame(json); }
                catch (Exception ex) { Program.Log("run_done send failed: " + ex.Message); }
            }
        }

        private static bool StripLargestContent(List<object> changed)
        {
            Dictionary<string, object> best = null;
            int bestLen = 0;
            foreach (object o in changed)
            {
                Dictionary<string, object> e = (Dictionary<string, object>)o;
                string c = Json.Str(e, "content_b64", "");
                if (c.Length > bestLen) { bestLen = c.Length; best = e; }
            }
            if (best == null) return false;
            best["content_b64"] = "";
            best["content_omitted"] = true;
            return true;
        }

        private List<object> BuildChanged(string dir, Dictionary<string, FileEntry> before, Dictionary<string, FileEntry> after, out bool truncated)
        {
            List<KeyValuePair<string, Dictionary<string, object>>> entries = new List<KeyValuePair<string, Dictionary<string, object>>>();
            foreach (KeyValuePair<string, FileEntry> kv in after)
            {
                FileEntry old;
                string op = null;
                if (!before.TryGetValue(kv.Key, out old)) op = "added";
                else if (!string.Equals(old.Sha256, kv.Value.Sha256, StringComparison.OrdinalIgnoreCase)) op = "modified";
                if (op == null) continue;
                Dictionary<string, object> e = new Dictionary<string, object>();
                e["path"] = kv.Value.Rel;
                e["op"] = op;
                e["sha256"] = kv.Value.Sha256;
                e["size"] = kv.Value.Size;
                e["content_b64"] = "";
                entries.Add(new KeyValuePair<string, Dictionary<string, object>>(kv.Value.Rel, e));
            }
            foreach (KeyValuePair<string, FileEntry> kv in before)
            {
                if (after.ContainsKey(kv.Key)) continue;
                Dictionary<string, object> e = new Dictionary<string, object>();
                e["path"] = kv.Value.Rel;
                e["op"] = "deleted";
                e["sha256"] = "";
                e["size"] = 0L;
                e["content_b64"] = "";
                e["base_sha256"] = kv.Value.Sha256;
                entries.Add(new KeyValuePair<string, Dictionary<string, object>>(kv.Value.Rel, e));
            }
            entries.Sort(delegate(KeyValuePair<string, Dictionary<string, object>> a, KeyValuePair<string, Dictionary<string, object>> b)
            {
                return string.CompareOrdinal(a.Key, b.Key);
            });
            truncated = entries.Count > MaxChangedEntries;
            if (truncated) entries.RemoveRange(MaxChangedEntries, entries.Count - MaxChangedEntries);

            long inlineUsed = 0;
            long totalUsed = 0;
            List<object> result = new List<object>();
            foreach (KeyValuePair<string, Dictionary<string, object>> kv in entries)
            {
                Dictionary<string, object> e = kv.Value;
                result.Add(e);
                if ((string)e["op"] == "deleted") continue;
                long size = (long)e["size"];
                if (size > HvConstants.MaxFileBytes || totalUsed + size > HvConstants.TotalChangedCapBytes)
                {
                    e["too_large"] = true;
                    continue;
                }
                totalUsed += size;
                if (inlineUsed + size > HvConstants.InlineContentBudgetBytes)
                {
                    e["content_omitted"] = true;
                    continue;
                }
                try
                {
                    byte[] data = _store.ReadRegular(dir, kv.Key, HvConstants.MaxFileBytes);
                    e["sha256"] = WorkspaceStore.Sha256Hex(data);
                    e["size"] = (long)data.Length;
                    e["content_b64"] = Convert.ToBase64String(data);
                    inlineUsed += data.Length;
                }
                catch (Exception ex)
                {
                    e["content_omitted"] = true;
                    e["read_error"] = ex.Message;
                }
            }
            return result;
        }

        private Thread StartReader(FileStream stream, bool isStderr)
        {
            Thread t = new Thread(delegate()
            {
                try
                {
                    using (StreamReader reader = new StreamReader(stream, new UTF8Encoding(false, false), false, 65536))
                    {
                        StringBuilder line = new StringBuilder();
                        bool overflow = false;
                        char[] buf = new char[8192];
                        int n;
                        while ((n = reader.Read(buf, 0, buf.Length)) > 0)
                        {
                            for (int i = 0; i < n; i++)
                            {
                                char c = buf[i];
                                if (c == '\n')
                                {
                                    if (line.Length > 0 && char.IsHighSurrogate(line[line.Length - 1]))
                                        line[line.Length - 1] = '\ufffd';
                                    HandleLine(line.ToString(), overflow, isStderr);
                                    line.Length = 0;
                                    overflow = false;
                                }
                                else if (!overflow)
                                {
                                    if (line.Length < MaxLineChars)
                                    {
                                        line.Append(c);
                                    }
                                    else
                                    {
                                        if (line.Length > 0 && char.IsHighSurrogate(line[line.Length - 1]))
                                            line.Length--;
                                        overflow = true;
                                    }
                                }
                            }
                        }
                        if (line.Length > 0)
                        {
                            if (char.IsHighSurrogate(line[line.Length - 1]))
                                line[line.Length - 1] = '\ufffd';
                            HandleLine(line.ToString(), overflow, isStderr);
                        }
                        if (!isStderr)
                        {
                            FlushPendingDeltaSurrogate();
                        }
                    }
                }
                catch (IOException) { }
                catch (ObjectDisposedException) { }
                catch (Exception ex) { Program.Log("reader failed: " + ex.Message); }
            });
            t.IsBackground = true;
            t.Name = isStderr ? "run-stderr" : "run-stdout";
            t.Start();
            return t;
        }

        private void HandleLine(string raw, bool overflow, bool isStderr)
        {
            string line = raw.TrimEnd('\r');
            if (line.Trim().Length == 0) return;
            if (isStderr)
            {
                _ctx.StderrEvents++;
                if (_ctx.StderrEvents > MaxStderrEvents)
                {
                    if (_ctx.StderrEvents == MaxStderrEvents + 1) Emit("stderr", "stderr", "[further stderr output suppressed]", null);
                    return;
                }
                Emit("stderr", "stderr", Truncate(line, 4000), null);
                return;
            }
            if (overflow)
            {
                Emit("stderr", "stdout", "[oversized stdout line dropped]", null);
                return;
            }
            Dictionary<string, object> obj = null;
            try { obj = MiniJson.Parse(line) as Dictionary<string, object>; }
            catch (FormatException) { }
            if (obj == null)
            {
                Emit("stderr", "stdout", Truncate(line, 4000), null);
                return;
            }
            MapStreamJson(obj);
        }

        private static Dictionary<string, object> Meta(params object[] kv)
        {
            Dictionary<string, object> d = new Dictionary<string, object>();
            for (int i = 0; i + 1 < kv.Length; i += 2) d[(string)kv[i]] = kv[i + 1];
            return d;
        }

        private static string FlattenContent(object content)
        {
            string s = content as string;
            if (s != null) return s;
            List<object> list = content as List<object>;
            if (list == null) return content == null ? "" : MiniJson.Serialize(content);
            StringBuilder sb = new StringBuilder();
            foreach (object item in list)
            {
                Dictionary<string, object> block = item as Dictionary<string, object>;
                if (block == null) continue;
                string t = Json.Str(block, "type", "");
                if (t == "text")
                {
                    if (sb.Length > 0) sb.Append('\n');
                    sb.Append(Json.Str(block, "text", ""));
                }
                else
                {
                    if (sb.Length > 0) sb.Append('\n');
                    sb.Append("[" + t + "]");
                }
            }
            return sb.ToString();
        }

        private void EmitTextDelta(string chunk)
        {
            if (string.IsNullOrEmpty(chunk)) return;
            if (_ctx.PendingDeltaHighSurrogate != '\0')
            {
                chunk = _ctx.PendingDeltaHighSurrogate.ToString() + chunk;
                _ctx.PendingDeltaHighSurrogate = '\0';
            }
            if (char.IsHighSurrogate(chunk[chunk.Length - 1]))
            {
                _ctx.PendingDeltaHighSurrogate = chunk[chunk.Length - 1];
                chunk = chunk.Substring(0, chunk.Length - 1);
            }
            if (chunk.Length > 0)
            {
                _ctx.PendingTextDelta = true;
                Emit("text_delta", "delta", chunk, null);
            }
        }

        private void FlushPendingDeltaSurrogate()
        {
            if (_ctx.PendingDeltaHighSurrogate != '\0')
            {
                _ctx.PendingDeltaHighSurrogate = '\0';
                _ctx.PendingTextDelta = true;
                Emit("text_delta", "delta", "\ufffd", null);
            }
        }

        private void CaptureSessionId(Dictionary<string, object> d)
        {
            if (d == null) return;
            string sid = Json.Str(d, "session_id", "");
            if (sid.Length > 0 && sid.Length <= 128) _ctx.SessionId = sid;
        }

        private void MapStreamJson(Dictionary<string, object> obj)
        {
            string type = Json.Str(obj, "type", "");
            CaptureSessionId(obj);
            switch (type)
            {
                case "system":
                {
                    string subtype = Json.Str(obj, "subtype", "");
                    if (subtype == "init")
                    {
                        List<object> tools = Json.Arr(obj, "tools");
                        Emit("status", "init", "Session " + _ctx.SessionId + " initialised.",
                            Meta("session_id", _ctx.SessionId, "model", Json.Str(obj, "model", ""), "tools", tools == null ? 0 : tools.Count));
                    }
                    else Emit("status", "system:" + subtype, "", Meta("subtype", subtype));
                    break;
                }
                case "stream_event":
                {
                    Dictionary<string, object> ev = Json.Obj(obj, "event");
                    if (ev == null) break;
                    CaptureSessionId(ev);
                    CaptureSessionId(Json.Obj(ev, "message"));
                    string evType = Json.Str(ev, "type", "");
                    if (evType == "message_start")
                    {
                        FlushPendingDeltaSurrogate();
                        _ctx.PendingTextDelta = false;
                    }
                    else if (evType == "content_block_stop" || evType == "message_stop")
                    {
                        FlushPendingDeltaSurrogate();
                    }
                    else if (evType == "content_block_delta")
                    {
                        Dictionary<string, object> delta = Json.Obj(ev, "delta");
                        if (delta != null && Json.Str(delta, "type", "") == "text_delta")
                        {
                            string chunk = Json.Str(delta, "text", "");
                            if (chunk.Length > 0) EmitTextDelta(chunk);
                        }
                    }
                    break;
                }
                case "assistant":
                {
                    FlushPendingDeltaSurrogate();
                    Dictionary<string, object> message = Json.Obj(obj, "message");
                    CaptureSessionId(message);
                    List<object> content = Json.Arr(message, "content");
                    if (content == null) break;
                    foreach (object item in content)
                    {
                        Dictionary<string, object> block = item as Dictionary<string, object>;
                        if (block == null) continue;
                        string bt = Json.Str(block, "type", "");
                        if (bt == "text")
                        {
                            Dictionary<string, object> textMeta = _ctx.PendingTextDelta ? Meta("from_final", true) : null;
                            _ctx.PendingTextDelta = false;
                            Emit("text", "assistant", Json.Str(block, "text", ""), textMeta);
                        }
                        else if (bt == "thinking")
                        {
                            Emit("status", "thinking", Truncate(Json.Str(block, "thinking", ""), 2000), null);
                        }
                        else if (bt == "tool_use")
                        {
                            string toolId = Json.Str(block, "id", "");
                            string name = Json.Str(block, "name", "tool");
                            if (toolId.Length > 0 && _ctx.ToolNames.Count < 10000) _ctx.ToolNames[toolId] = name;
                            object input = Json.Raw(block, "input");
                            Emit("tool_use", name, input == null ? "" : MiniJson.Serialize(input), Meta("tool_use_id", toolId, "name", name));
                        }
                    }
                    break;
                }
                case "user":
                {
                    FlushPendingDeltaSurrogate();
                    _ctx.PendingTextDelta = false;
                    Dictionary<string, object> message = Json.Obj(obj, "message");
                    List<object> content = Json.Arr(message, "content");
                    if (content == null) break;
                    foreach (object item in content)
                    {
                        Dictionary<string, object> block = item as Dictionary<string, object>;
                        if (block == null || Json.Str(block, "type", "") != "tool_result") continue;
                        string toolId = Json.Str(block, "tool_use_id", "");
                        string name;
                        if (!_ctx.ToolNames.TryGetValue(toolId, out name)) name = "tool";
                        bool isError = Json.Bool(block, "is_error", false);
                        Emit("tool_result", name, FlattenContent(Json.Raw(block, "content")),
                            Meta("tool_use_id", toolId, "is_error", isError, "name", name));
                    }
                    break;
                }
                case "result":
                {
                    FlushPendingDeltaSurrogate();
                    _ctx.PendingTextDelta = false;
                    _ctx.ResultSeen = true;
                    _ctx.ResultIsError = Json.Bool(obj, "is_error", false);
                    _ctx.ResultSubtype = Json.Str(obj, "subtype", "");
                    Emit("status", "result", Json.Str(obj, "result", ""),
                        Meta("subtype", _ctx.ResultSubtype, "is_error", _ctx.ResultIsError, "session_id", _ctx.SessionId,
                             "num_turns", Json.Raw(obj, "num_turns"), "duration_ms", Json.Raw(obj, "duration_ms"),
                             "total_cost_usd", Json.Raw(obj, "total_cost_usd")));
                    break;
                }
                default:
                    Emit("status", type.Length == 0 ? "event" : type, "", null);
                    break;
            }
        }
    }

    // ------------------------------------------------------------------------------------------
    // Server + entry point
    // ------------------------------------------------------------------------------------------
    internal sealed class AgentServer
    {
        private readonly AgentOptions _opt;
        private readonly WorkspaceStore _store;
        private readonly RunManager _runs = new RunManager();
        private int _active;

        public AgentServer(AgentOptions opt, WorkspaceStore store)
        {
            _opt = opt;
            _store = store;
        }

        public void ServeLoopback()
        {
            Socket listener = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
            listener.ExclusiveAddressUse = true;
            listener.Bind(new IPEndPoint(IPAddress.Loopback, _opt.Port));
            listener.Listen(8);
            int port = ((IPEndPoint)listener.LocalEndPoint).Port;
            Console.Out.WriteLine("[agent] listening loopback 127.0.0.1:" + port.ToString(CultureInfo.InvariantCulture));
            Console.Out.Flush();
            AcceptLoop(listener);
        }

        public void ServeHv()
        {
            while (true)
            {
                Socket listener = null;
                try
                {
                    listener = new Socket((AddressFamily)HvConstants.AF_HYPERV, SocketType.Stream, (ProtocolType)HvConstants.HV_PROTOCOL_RAW);
                    listener.Bind(new HvSocketEndPoint(HvConstants.HV_GUID_WILDCARD, _opt.ServiceId));
                    listener.Listen(4);
                    Program.Log("listening af_hyperv service " + _opt.ServiceId.ToString("D"));
                    AcceptLoop(listener);
                }
                catch (SocketException ex)
                {
                    Program.Log("AF_HYPERV listener unavailable (" + ex.SocketErrorCode + "); retrying in 10s");
                }
                finally
                {
                    if (listener != null) { try { listener.Close(); } catch (Exception) { } }
                }
                Thread.Sleep(10000);
            }
        }

        private void AcceptLoop(Socket listener)
        {
            while (true)
            {
                Socket client = listener.Accept();
                if (Interlocked.Increment(ref _active) > _opt.MaxConnections)
                {
                    Interlocked.Decrement(ref _active);
                    try { client.Close(); } catch (Exception) { }
                    continue;
                }
                Thread t = new Thread(delegate() { Handle(client); });
                t.IsBackground = true;
                t.Name = "conn";
                t.Start();
            }
        }

        private void Handle(Socket client)
        {
            FramedConnection conn = null;
            ConnectionSession session = null;
            try
            {
                conn = new FramedConnection(client, HvConstants.DefaultFrameTimeoutMs);
                session = new ConnectionSession(conn, _store, _runs, _opt);
                session.Loop();
            }
            catch (Exception ex)
            {
                Program.Log("connection error: " + ex.GetType().Name + ": " + ex.Message);
            }
            finally
            {
                if (session != null) session.CancelOwnedRuns();
                if (conn != null) conn.Close();
                else { try { client.Close(); } catch (Exception) { } }
                Interlocked.Decrement(ref _active);
            }
        }
    }

    internal static class Program
    {
        private static readonly object LogLock = new object();

        public static void Log(string message)
        {
            lock (LogLock)
            {
                try
                {
                    Console.Error.WriteLine("[agent] " + message);
                    Console.Error.Flush();
                }
                catch (IOException) { }
            }
        }

        private static void Usage()
        {
            Console.Out.WriteLine("ClaudeVMGuestAgent " + HvConstants.AgentVersion + " (protocol " + HvConstants.ProtocolVersion + ")");
            Console.Out.WriteLine("  (no args)                      listen on AF_HYPERV, service " + HvConstants.DefaultServiceIdText);
            Console.Out.WriteLine("  --service-id <guid>            AF_HYPERV service GUID");
            Console.Out.WriteLine("  --loopback-test <port>         listen on TCP 127.0.0.1:<port> (0 = ephemeral) with the same framing");
            Console.Out.WriteLine("  --workspace-root <dir>         workspace root (default %USERPROFILE%\\Workspaces)");
            Console.Out.WriteLine("  --claude-path <exe>            Claude Code CLI (default %USERPROFILE%\\.local\\bin\\claude.exe)");
            Console.Out.WriteLine("  --mock-cli <path> [--mock-python <python.exe>]   offline test CLI (.py needs --mock-python)");
            Console.Out.WriteLine("  --ping-loopback <port>         client: ping a loopback agent and print the pong");
            Console.Out.WriteLine("  --ping-hv <vmid|parent>        client: ping an AF_HYPERV agent and print the pong");
        }

        private static string Next(string[] args, ref int i)
        {
            if (i + 1 >= args.Length) throw new ArgumentException("Missing value for " + args[i]);
            i++;
            return args[i];
        }

        private static int ParsePort(string s)
        {
            int port;
            if (!int.TryParse(s, NumberStyles.None, CultureInfo.InvariantCulture, out port) || port < 0 || port > 65535)
                throw new ArgumentException("Invalid port: " + s);
            return port;
        }

        [MTAThread]
        public static int Main(string[] args)
        {
            // Deterministic UTF-8 on redirected stdio regardless of the guest's OEM/ANSI code page.
            try
            {
                UTF8Encoding utf8 = new UTF8Encoding(false);
                StreamWriter stdout = new StreamWriter(Console.OpenStandardOutput(), utf8);
                stdout.AutoFlush = true;
                Console.SetOut(stdout);
                StreamWriter stderr = new StreamWriter(Console.OpenStandardError(), utf8);
                stderr.AutoFlush = true;
                Console.SetError(stderr);
            }
            catch (IOException) { }
            AgentOptions opt = new AgentOptions();
            string pingHv = null;
            int pingLoopback = -1;
            string profile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            try
            {
                for (int i = 0; i < args.Length; i++)
                {
                    switch (args[i])
                    {
                        case "--help":
                        case "-h":
                        case "/?":
                            Usage();
                            return 0;
                        case "--version":
                            Console.Out.WriteLine(HvConstants.AgentVersion);
                            return 0;
                        case "--loopback-test": opt.Loopback = true; opt.Port = ParsePort(Next(args, ref i)); break;
                        case "--workspace-root": opt.WorkspaceRoot = Next(args, ref i); break;
                        case "--mock-cli": opt.MockCli = Path.GetFullPath(Next(args, ref i)); break;
                        case "--mock-python": opt.MockPython = Path.GetFullPath(Next(args, ref i)); break;
                        case "--claude-path": opt.ClaudePath = Path.GetFullPath(Next(args, ref i)); break;
                        case "--service-id": opt.ServiceId = HvSocketClient.ParseServiceId(Next(args, ref i)); break;
                        case "--ping-hv": pingHv = Next(args, ref i); break;
                        case "--ping-loopback": pingLoopback = ParsePort(Next(args, ref i)); break;
                        default: throw new ArgumentException("Unknown argument: " + args[i]);
                    }
                }
                if (!string.IsNullOrEmpty(opt.MockCli) && !opt.Loopback)
                    throw new ArgumentException("--mock-cli is only allowed together with --loopback-test.");
            }
            catch (ArgumentException ex)
            {
                Console.Error.WriteLine("error: " + ex.Message);
                return 2;
            }

            if (pingHv != null || pingLoopback >= 0)
            {
                try
                {
                    string pong = pingHv != null
                        ? HvSocketClient.PingHv(pingHv, opt.ServiceId.ToString("D"), 5000)
                        : HvSocketClient.PingLoopback("127.0.0.1", pingLoopback, 5000);
                    Console.Out.WriteLine(pong);
                    return 0;
                }
                catch (Exception ex)
                {
                    Console.Error.WriteLine("ping failed: " + ex.Message);
                    return 3;
                }
            }

            if (string.IsNullOrEmpty(opt.ClaudePath)) opt.ClaudePath = Path.Combine(profile, ".local", "bin", "claude.exe");
            if (string.IsNullOrEmpty(opt.WorkspaceRoot)) opt.WorkspaceRoot = Path.Combine(profile, "Workspaces");

            Mutex single = null;
            try
            {
                WorkspaceStore store = new WorkspaceStore(opt.WorkspaceRoot);
                AgentServer server = new AgentServer(opt, store);
                if (opt.Loopback)
                {
                    server.ServeLoopback();
                }
                else
                {
                    bool created;
                    single = new Mutex(true, "Local\\ClaudeVMGuestAgent-" + opt.ServiceId.ToString("N"), out created);
                    if (!created)
                    {
                        Log("another agent instance is already serving this service id");
                        return 0;
                    }
                    server.ServeHv();
                }
                return 0;
            }
            catch (Exception ex)
            {
                Log("fatal: " + ex.GetType().Name + ": " + ex.Message);
                return 1;
            }
            finally
            {
                if (single != null) single.Dispose();
            }
        }
    }
#endif
}
