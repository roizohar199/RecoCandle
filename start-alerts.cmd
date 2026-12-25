@echo off
setlocal
title TradingView - AI BOT - Alert popups
pushd "%~dp0ai-human-trader" || exit /b 1
echo Alert popups only. Leave this window open and return to the AI BOT chart.
echo The helper exits when the current bot session ends. Ctrl+C stops only the helper.
".venv\Scripts\python.exe" -B -u "scripts\watch_tradingview_alerts.py"
set "launch_status=%errorlevel%"
popd
if not "%launch_status%"=="0" pause
exit /b %launch_status%
