@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=E:\antigravity\枝江数据库\.venv\Scripts\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"

echo [1/2] 正在以只读模式扫描《枝江数据库》...
"%PY_EXE%" run.py mine --tiers tier1,tier2,tier3 --min-priority 70
echo.
echo [2/2] 正在导出新的 Gemini 网页版待处理批次...
"%PY_EXE%" run.py export-gemini --batch-size 25 --max-batches 10 --min-priority 75
echo.
echo 完成！请查看 exports\gemini_batches\ 目录，或打开 http://127.0.0.1:8010/admin 一键复制。
pause
