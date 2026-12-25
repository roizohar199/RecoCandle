@echo off
setlocal
pushd "%~dp0ai-human-trader" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo AI HUMAN TRADER is not installed. Run the project installer first. 1>&2
    popd
    exit /b 1
)
".venv\Scripts\python.exe" "scripts\start_tradingview.py"
set "launch_status=%errorlevel%"
popd
exit /b %launch_status%
