param(
    [ValidatePattern('^([01][0-9]|2[0-3]):[0-5][0-9]$')]
    [string]$At = '09:00',
    [switch]$Preview
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$taskName = 'InterviewBankDailyCollection'
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$launcher = Join-Path $projectRoot 'scripts\run-local.ps1'
$execute = 'powershell.exe'
$workerArguments = '-NoProfile -ExecutionPolicy Bypass -File "' + $launcher + '" -Mode WorkerOnce'

if ($Preview) {
    [ordered]@{
        task_name = $taskName
        execute = $execute
        arguments = $workerArguments
        working_directory = $projectRoot
        daily_at = $At
        at_logon = $true
        interactive = $true
        multiple_instances = 'IgnoreNew'
        start_when_available = $true
    } | ConvertTo-Json -Compress
    return
}

$userId = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $execute -Argument $workerArguments -WorkingDirectory $projectRoot
$daily = New-ScheduledTaskTrigger -Daily -At $At
$logon = New-ScheduledTaskTrigger -AtLogOn -User $userId
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($daily, $logon) -Principal $principal -Settings $settings -Force | Out-Null
Write-Output "Installed $taskName for $userId at $At and at logon."
