using System;
using System.Reflection;
using System.Reflection.Emit;
using System.Runtime.InteropServices;

class ImportRdp : ITypeLibImporterNotifySink
{
    [DllImport("oleaut32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
    static extern void LoadTypeLibEx(string file, int kind, [MarshalAs(UnmanagedType.Interface)] out object lib);

    public void ReportEvent(ImporterEventKind kind, int code, string message) { }
    public Assembly ResolveRef(object lib) { return null; }

    static void Main(string[] args)
    {
        string outPath = args.Length > 0 ? args[0] : "MSTSCLib.dll";
        object lib;
        LoadTypeLibEx(Environment.GetFolderPath(Environment.SpecialFolder.System) + "\\mstscax.dll", 2, out lib);
        var asm = new TypeLibConverter().ConvertTypeLibToAssembly(lib, outPath, 0, new ImportRdp(), null, null, null, null);
        asm.Save(System.IO.Path.GetFileName(outPath));
    }
}
