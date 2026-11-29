import json
import os
import re
import subprocess
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[3]
TASK_NAME = "InterviewBankDailyCollection"
STATUS_SCRIPT = """
$task = Get-ScheduledTask -TaskName InterviewBankDailyCollection -ErrorAction SilentlyContinue
if ($null -eq $task) {
    @{ installed = $false; enabled = $false; daily_at = $null; next_run = $null } | ConvertTo-Json -Compress
    exit 0
}
$daily = $task.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskDailyTrigger' } | Select-Object -First 1
$info = Get-ScheduledTaskInfo -TaskName InterviewBankDailyCollection
@{
    installed = $true
    enabled = ($task.State -ne 'Disabled')
    daily_at = if ($daily) { $daily.StartBoundary.Substring(11, 5) } else { $null }
    next_run = if ($info.NextRunTime.Year -gt 2000) { $info.NextRunTime.ToString('yyyy-MM-ddTHH:mm:ss') } else { $null }
} | ConvertTo-Json -Compress
"""


def _powershell(*args: str) -> str:
    if os.name != "nt":
        raise RuntimeError("Windows Task Scheduler is required")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", *args],
        cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip()[-500:] or "Task Scheduler failed")
    return result.stdout


def schedule_status() -> dict:
    return json.loads(_powershell("-Command", STATUS_SCRIPT))


def install_schedule(daily_at: str) -> dict:
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", daily_at):
        raise ValueError("Invalid daily time")
    _powershell("-File", str(PROJECT_ROOT / "scripts" / "install-daily-task.ps1"), "-At", daily_at)
    return schedule_status()
