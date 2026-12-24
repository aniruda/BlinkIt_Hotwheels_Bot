@echo off
cd /d "%~dp0"
if not exist "bot.pid" (
    echo No bot.pid found. Bot does not appear to be running.
    exit /b 0
)
set /p BOTPID=<bot.pid
echo Stopping HotWheels Bot (PID %BOTPID%)...
taskkill /PID %BOTPID% /T /F
if %errorlevel%==0 (
    del /q "bot.pid" >nul 2>&1
    echo Bot stopped.
) else (
    echo Could not stop PID %BOTPID% (it may already have exited). Removing stale bot.pid.
    del /q "bot.pid" >nul 2>&1
)
