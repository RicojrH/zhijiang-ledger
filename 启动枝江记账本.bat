@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=E:\antigravity\枝江数据库\.venv\Scripts\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"

echo ========================================================
echo   枝江记账本 (Zhijiang Ledger) 启动中...
echo   公开展示站: http://127.0.0.1:8010/
echo   本地运维台: http://127.0.0.1:8010/debug
echo ========================================================
"%PY_EXE%" run.py serve
pause
