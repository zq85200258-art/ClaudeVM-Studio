"""Windows PowerShell and scheduled task helpers."""

import base64
import os
import subprocess
from pathlib import Path

from ..common import BackendError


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
    try:
        result = subprocess.run(
            [str(executable), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            shell=False, timeout=timeout, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
            env={**os.environ, **(values or {})}, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackendError("COMMAND_FAILED", "Windows PowerShell could not complete the action.") from exc
    if result.returncode:
        raise BackendError("COMMAND_FAILED", "Windows rejected the action. Check the configuration and permissions.")
    return result.stdout


def restart_task(name):
    task_path, separator, task_name = name.rpartition("\\")
    if not separator:
        task_path, task_name = "\\", name
    else:
        task_path = task_path.rstrip("\\") + "\\"
    if not task_name or any(char in name for char in "*?[]"):
        raise BackendError("CONFIG_INVALID", "Configure an exact scheduled task name first.")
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
