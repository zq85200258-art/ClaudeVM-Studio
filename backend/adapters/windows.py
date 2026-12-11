"""Windows PowerShell and scheduled task helpers."""

import base64
import os
import subprocess
from pathlib import Path

from ..common import BackendError, scheduler_task_parts


WINDOWS_ENV = ("SystemRoot", "SystemDrive", "WINDIR", "ProgramData", "COMPUTERNAME", "TEMP", "TMP")
CALL_ENV = frozenset({
    "STUDIO_TASK", "STUDIO_TASK_PATH", "STUDIO_VM_NAME", "STUDIO_VM_ID", "STUDIO_COMPUTER",
    "STUDIO_ALLOW_RESTART", "STUDIO_MIN_MB", "STUDIO_STARTUP_MB", "STUDIO_MAX_MB",
    "STUDIO_CREDENTIAL_FILE",
})


def powershell(script, values=None, *, timeout=10):
    if os.name != "nt":
        raise BackendError("PLATFORM_UNSUPPORTED", "This action requires Windows.")
    script = (
        "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; "
        "$WarningPreference = 'SilentlyContinue'; "
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); " + script
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    executable = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    values = values or {}
    if any(key not in CALL_ENV or not isinstance(value, str) or "\0" in value for key, value in values.items()):
        raise BackendError("CONFIG_INVALID", "Invalid PowerShell parameter.")
    env = {key: os.environ[key] for key in WINDOWS_ENV if key in os.environ}
    env.update(values, SystemRoot=str(executable.parents[3]), PSModulePath=str(executable.parent / "Modules"))
    try:
        result = subprocess.run(
            [str(executable), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            shell=False, timeout=timeout, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
            env=env, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackendError("COMMAND_FAILED", "Windows PowerShell could not complete the action.") from exc
    if result.returncode:
        raise BackendError("COMMAND_FAILED", "Windows rejected the action. Check the configuration and permissions.")
    return result.stdout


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
