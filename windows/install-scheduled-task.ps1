<#
.SYNOPSIS
    Register (or remove) the scheduled task that keeps a watchdog daemon
    running on Windows.

.DESCRIPTION
    Creates a task whose action is

        pythonw.exe <InstallDir>\<DaemonFile> --ensure

    It uses TWO triggers on purpose:

      * AtLogOn                      - start promptly when a user logs on
      * time-based, every N minutes  - keep-alive, restart the daemon if it died

    A task with only an AtLogOn trigger does NOT start its repetition while a
    user is already logged on, which would silently leave the keep-alive dead.
    The time-based trigger is what actually keeps it running.

    Works for either component in this repository; pick with -DaemonFile:

      * derp_home_daemon.py  DERP home region watchdog  (default)
      * ts_health_guard.py   Tailscale service self-heal guard

    Must be run from an elevated PowerShell session.

.PARAMETER TaskName
    Scheduled task name. Default: derp-watchdog

.PARAMETER InstallDir
    Folder holding the scripts. Default: C:\ProgramData\derp-watchdog

.PARAMETER DaemonFile
    Daemon script inside InstallDir. Default: derp_home_daemon.py

.PARAMETER LogFile
    Log file inside InstallDir, printed by the install summary.
    Default: watchdog.log

.PARAMETER Pythonw
    Full path to pythonw.exe. Auto-detected when omitted.

.PARAMETER EnsureMinutes
    Keep-alive interval in minutes. Default: 5

.PARAMETER Uninstall
    Remove the task instead of creating it.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install-scheduled-task.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install-scheduled-task.ps1 `
        -TaskName tailscale-guard -InstallDir C:\ProgramData\tailscale-guard `
        -DaemonFile ts_health_guard.py -LogFile guard.log

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install-scheduled-task.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [string]$TaskName = 'derp-watchdog',
    [string]$InstallDir = 'C:\ProgramData\derp-watchdog',
    [string]$DaemonFile = 'derp_home_daemon.py',
    [string]$LogFile = 'watchdog.log',
    [string]$Pythonw = '',
    [int]$EnsureMinutes = 5,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'

function Assert-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($id)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'This script must be run from an elevated PowerShell session.'
    }
}

function Resolve-Pythonw {
    param([string]$Explicit)
    if ($Explicit) {
        if (-not (Test-Path $Explicit)) { throw "pythonw.exe not found: $Explicit" }
        return (Resolve-Path $Explicit).Path
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) {
        $candidate = Join-Path (Split-Path $cmd.Source) 'pythonw.exe'
        if (Test-Path $candidate) { return $candidate }
    }
    foreach ($c in @(
            (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\pythonw.exe'),
            'C:\Program Files\Python312\pythonw.exe',
            'C:\Python312\pythonw.exe')) {
        if (Test-Path $c) { return $c }
    }
    throw 'pythonw.exe not found. Install Python, or pass -Pythonw <path>.'
}

Assert-Admin

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'."
        Write-Host 'A daemon already running keeps running; log off or kill pythonw.exe to stop it.'
    } else {
        Write-Host "Task '$TaskName' does not exist."
    }
    return
}

$daemon = Join-Path $InstallDir $DaemonFile
if (-not (Test-Path $daemon)) {
    throw "Daemon not found: $daemon (copy the scripts there first)"
}
$py = Resolve-Pythonw -Explicit $Pythonw

$action = New-ScheduledTaskAction -Execute $py -Argument ('"{0}" --ensure' -f $daemon)

$tLogon = New-ScheduledTaskTrigger -AtLogOn
$tRepeat = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1)) `
    -RepetitionInterval (New-TimeSpan -Minutes $EnsureMinutes)

$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" `
    -LogonType Interactive -RunLevel Highest

$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask -TaskName $TaskName -Action $action `
    -Trigger $tLogon, $tRepeat -Principal $principal -Settings $settings -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3

$info = Get-ScheduledTaskInfo -TaskName $TaskName
Write-Host "Registered scheduled task '$TaskName'."
Write-Host ("  pythonw    : {0}" -f $py)
Write-Host ("  daemon     : {0}" -f $daemon)
Write-Host ("  keep-alive : every {0} min (plus at logon)" -f $EnsureMinutes)
Write-Host ("  last run   : {0} (result {1})" -f $info.LastRunTime, $info.LastTaskResult)
Write-Host ''
Write-Host 'Verify with:'
Write-Host ("  log : {0}" -f (Join-Path $InstallDir $LogFile))
Write-Host '  (README.md documents the diagnostic command for each component)'
