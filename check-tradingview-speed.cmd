@echo off
setlocal
pushd "%~dp0ai-human-trader" || exit /b 1
echo TradingView timing check - no order will be sent.
echo Keep AI BOT in front, Orders - All, no ticket open. Do not arm during this check.
".venv\Scripts\python.exe" "scripts\start_tradingview.py" --check-ticket-once
set "launch_status=%errorlevel%"
popd
if not "%launch_status%"=="0" pause
exit /b %launch_status%
