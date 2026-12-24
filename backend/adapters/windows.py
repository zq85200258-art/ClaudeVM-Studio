"""Windows PowerShell and scheduled task helpers."""

import base64
import os
import subprocess
from contextlib import suppress
from pathlib import Path
from threading import Thread
from time import monotonic

from ..common import BackendError, scheduler_task_parts


WINDOWS_ENV = ("SystemRoot", "SystemDrive", "WINDIR", "ProgramData", "COMPUTERNAME", "TEMP", "TMP")
CALL_ENV = frozenset({
    "STUDIO_TASK", "STUDIO_TASK_PATH", "STUDIO_VM_NAME", "STUDIO_VM_ID", "STUDIO_COMPUTER",
    "STUDIO_GPU_QUOTA", "STUDIO_GPU_PROBE", "STUDIO_CPU_COUNT", "STUDIO_MIN_MB", "STUDIO_STARTUP_MB", "STUDIO_MAX_MB",
    "STUDIO_CREDENTIAL_FILE", "STUDIO_AUDIT_INPUT", "STUDIO_NATIVE_DLL",
})


POWERSHELL_SETUP = (
    "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; "
    "$WarningPreference = 'SilentlyContinue'; "
    "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
)


def _powershell_command(script, values, *, bypass_execution_policy=False):
    if os.name != "nt":
        raise BackendError("PLATFORM_UNSUPPORTED", "This action requires Windows.")
    encoded = base64.b64encode((POWERSHELL_SETUP + script).encode("utf-16-le")).decode("ascii")
    executable = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    values = values or {}
    if any(key not in CALL_ENV or not isinstance(value, str) or "\0" in value for key, value in values.items()):
        raise BackendError("CONFIG_INVALID", "Invalid PowerShell parameter.")
    env = {key: os.environ[key] for key in WINDOWS_ENV if key in os.environ}
    env.update(values, SystemRoot=str(executable.parents[3]), PSModulePath=str(executable.parent / "Modules"))
    command = [str(executable), "-NoLogo", "-NoProfile", "-NonInteractive"]
    if bypass_execution_policy:
        command.extend(["-ExecutionPolicy", "Bypass"])
    return [*command, "-EncodedCommand", encoded], env


def powershell(script, values=None, *, timeout=10, bypass_execution_policy=False):
    command, env = _powershell_command(script, values, bypass_execution_policy=bypass_execution_policy)
    try:
        result = subprocess.run(
            command,
            shell=False, timeout=timeout, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
            env=env, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackendError("COMMAND_FAILED", "Windows PowerShell could not complete the action.") from exc
    if result.returncode:
        raise BackendError("COMMAND_FAILED", "Windows rejected the action. Check the configuration and permissions.")
    return result.stdout


class WindowsJob:
    """Assign a suspended child before it can spawn descendants."""

    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w

        self.kernel = kernel = c.WinDLL("kernel32", use_last_error=True)

        class BasicLimits(c.Structure):
            _fields_ = [
                ("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
                ("min_working_set", c.c_size_t), ("max_working_set", c.c_size_t),
                ("active_processes", w.DWORD), ("affinity", c.c_size_t),
                ("priority", w.DWORD), ("scheduling", w.DWORD),
            ]

        class ExtendedLimits(c.Structure):
            _fields_ = [("basic", BasicLimits), ("io", c.c_uint64 * 6), ("memory", c.c_size_t * 4)]

        kernel.CreateJobObjectW.argtypes = (c.c_void_p, w.LPCWSTR)
        kernel.CreateJobObjectW.restype = w.HANDLE
        kernel.SetInformationJobObject.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
        kernel.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
        kernel.CloseHandle.argtypes = (w.HANDLE,)
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, c.byref(limits), c.sizeof(limits)):
            error = c.WinError(c.get_last_error())
            self.close()
            raise error

    def assign(self, process):
        import ctypes as c

        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise c.WinError(c.get_last_error())

    def resume(self, process):
        import ctypes as c
        from ctypes import wintypes as w

        class ThreadEntry(c.Structure):
            _fields_ = [(field, w.DWORD) for field in (
                "size", "usage", "thread_id", "process_id", "base_priority", "delta_priority", "flags",
            )]

        kernel = self.kernel
        # Popen retains the process handle and closes the primary thread handle.
        kernel.CreateToolhelp32Snapshot.argtypes = (w.DWORD, w.DWORD)
        kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
        kernel.Thread32First.argtypes = kernel.Thread32Next.argtypes = (w.HANDLE, c.POINTER(ThreadEntry))
        kernel.OpenThread.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        kernel.OpenThread.restype = w.HANDLE
        kernel.ResumeThread.argtypes = (w.HANDLE,)
        kernel.ResumeThread.restype = w.DWORD
        snapshot = kernel.CreateToolhelp32Snapshot(4, 0)  # TH32CS_SNAPTHREAD
        if snapshot in (None, c.c_void_p(-1).value):
            raise c.WinError(c.get_last_error())
        try:
            entry = ThreadEntry()
            entry.size = c.sizeof(entry)
            found = kernel.Thread32First(snapshot, c.byref(entry))
            while found:
                if entry.process_id == process.pid:
                    thread = kernel.OpenThread(2, False, entry.thread_id)  # THREAD_SUSPEND_RESUME
                    if thread:
                        try:
                            previous = kernel.ResumeThread(thread)
                            if previous == 1:
                                return
                            if previous == 0xFFFFFFFF:
                                raise c.WinError(c.get_last_error())
                        finally:
                            kernel.CloseHandle(thread)
                entry.size = c.sizeof(entry)
                found = kernel.Thread32Next(snapshot, c.byref(entry))
            raise OSError("Audit process has no primary thread")
        finally:
            kernel.CloseHandle(snapshot)

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def run_job(command, env, *, operation, deadline, input_data=None):
    job = WindowsJob()
    process = reader = writer = None
    output = []
    try:
        if operation() or monotonic() >= deadline:
            raise TimeoutError
        process = subprocess.Popen(
            command, env=env, stdout=subprocess.PIPE,
            stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW | 0x00000004,  # CREATE_SUSPENDED
        )
        with operation.lock:
            if operation() or monotonic() >= deadline:
                raise TimeoutError
            job.assign(process)
            operation.job = job
        job.resume(process)

        def read_output():
            with process.stdout as pipe, suppress(OSError):
                output.append(pipe.read(262145))

        reader = Thread(target=read_output, name="studio-audit-output", daemon=True)
        reader.start()
        if input_data is not None:
            def write_input():
                with suppress(OSError), process.stdin as pipe:
                    pipe.write(input_data)

            writer = Thread(target=write_input, name="studio-audit-input", daemon=True)
            writer.start()
        reader.join(timeout=max(0, deadline - monotonic()))
        if reader.is_alive() or operation() or monotonic() >= deadline:
            raise TimeoutError
        if not output or len(output[0]) > 262144:
            raise OSError("Invalid audit command output")
        if process.wait(timeout=max(0, deadline - monotonic())):
            raise OSError("Audit command failed")
        if operation() or monotonic() >= deadline:
            raise TimeoutError
        return output[0].decode("utf-8")
    finally:
        with operation.lock:
            job.close()
            if operation.job is job:
                operation.job = None
        if process is not None:
            # Handles failures before assignment as well as attached children.
            with suppress(OSError):
                if process.poll() is None:
                    process.kill()
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=1.0)
            if reader is None:
                process.stdout.close()
            if writer is None and process.stdin is not None:
                process.stdin.close()


def audit_powershell(script, values=None, *, operation, deadline):
    # Feed the fixed script over a pipe to stay below the Win32 command-line limit.
    launcher = (
        "[Console]::InputEncoding = [Text.UTF8Encoding]::new($false); "
        "& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))"
    )
    command, env = _powershell_command(launcher, values)
    return run_job(command, env, operation=operation, deadline=deadline, input_data=script.encode("utf-8"))


def restart_task(name):
    try:
        task_path, task_name = scheduler_task_parts(name)
    except ValueError:
        raise BackendError("CONFIG_INVALID", "Configure an exact scheduled task name first.") from None
    powershell(
        """
        $task = Get-ScheduledTask -TaskName $env:STUDIO_TASK -TaskPath $env:STUDIO_TASK_PATH
        if ($task.State -eq 'Running') {
            Stop-ScheduledTask -InputObject $task
            $deadline = [DateTime]::UtcNow.AddSeconds(6)
            do {
                Start-Sleep -Milliseconds 150
                $task = Get-ScheduledTask -TaskName $env:STUDIO_TASK -TaskPath $env:STUDIO_TASK_PATH
            } while ($task.State -eq 'Running' -and [DateTime]::UtcNow -lt $deadline)
            if ($task.State -eq 'Running') { throw 'Task is still running' }
        }
        Start-ScheduledTask -InputObject $task
        """,
        {"STUDIO_TASK": task_name, "STUDIO_TASK_PATH": task_path},
        timeout=12,
    )
