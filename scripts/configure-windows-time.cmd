@echo off
setlocal
set "system=%SystemRoot%\System32"
set "time_key=HKLM\SYSTEM\CurrentControlSet\Services\W32Time"
set "record_dir=%~dp0..\ai-human-trader\var"
set "log=%record_dir%\windows-time-setup.log"

call :configure >"%log%" 2>&1
exit /b %errorlevel%

:configure
echo Windows Time setup started at %date% %time%
"%system%\whoami.exe" /groups | "%system%\findstr.exe" /C:"S-1-16-12288" /C:"S-1-16-16384" >nul
if errorlevel 1 (
    echo Run this file as administrator.
    exit /b 1
)

if not exist "%record_dir%\windows-time-before.reg" (
    "%system%\reg.exe" export "%time_key%" "%record_dir%\windows-time-before.reg" /y || exit /b 1
)
"%system%\sc.exe" triggerinfo W32Time delete || exit /b 1
"%system%\sc.exe" config W32Time start= auto || exit /b 1
"%system%\reg.exe" add "%time_key%\Config" /v MinPollInterval /t REG_DWORD /d 7 /f || exit /b 1
"%system%\reg.exe" add "%time_key%\Config" /v MaxPollInterval /t REG_DWORD /d 8 /f || exit /b 1

"%system%\sc.exe" query W32Time | "%system%\findstr.exe" /C:"RUNNING" >nul
if errorlevel 1 (
    "%system%\net.exe" start W32Time || exit /b 1
)
"%system%\w32tm.exe" /config /manualpeerlist:time.windows.com,0x8 /syncfromflags:manual /update || exit /b 1
"%system%\w32tm.exe" /resync /rediscover
if errorlevel 1 (
    "%system%\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "Start-Sleep -Seconds 5"
    "%system%\w32tm.exe" /resync /rediscover || exit /b 1
)
"%system%\w32tm.exe" /query /status || exit /b 1
echo Windows Time configuration completed.
exit /b 0
