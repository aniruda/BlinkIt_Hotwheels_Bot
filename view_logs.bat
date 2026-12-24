@echo off
powershell.exe -NoExit -Command "$host.UI.RawUI.WindowTitle = 'HotWheels Bot - Live Logs'; Write-Host 'Watching Blinkit Hot Wheels Bot live logs (Ctrl+C to close stream, bot keeps running)' -ForegroundColor Cyan; Get-Content '%~dp0bot.log' -Tail 30 -Wait"
