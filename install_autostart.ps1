$ErrorActionPreference = "Stop"
$TaskName = "BlinkitHotWheelsBot"
$BotDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = Join-Path $BotDir "venv\Scripts\python.exe"
$BotPy = Join-Path $BotDir "bot.py"

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$BotPy`"" -WorkingDirectory $BotDir
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 99 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Description "Blinkit Hot Wheels stock alert bot (auto-start on logon with auto-restart)" `
    -Force | Out-Null

Write-Host "Registered scheduled task '$TaskName'!" -ForegroundColor Green
Write-Host "Start now:    Start-ScheduledTask -TaskName $TaskName"
Write-Host "Stop:         Stop-ScheduledTask -TaskName $TaskName"
Write-Host "Remove:       .\uninstall_autostart.ps1"
