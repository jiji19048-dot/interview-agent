param([switch]$Preview)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$taskName = 'InterviewBankDailyCollection'
if ($Preview) {
    @{ task_name = $taskName } | ConvertTo-Json -Compress
    return
}

if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Output "Removed $taskName."
} else {
    Write-Output "$taskName is not installed."
}
