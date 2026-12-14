@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "PY_EXE=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if exist "E:\antigravity\枝江数据库\.venv\Scripts\python.exe" set "PY_EXE=E:\antigravity\枝江数据库\.venv\Scripts\python.exe"

echo ============================================================
echo   枝江记账本 - 一键增量更新（增量挖掘 / 审校 / 还债匹配 / 快照）
echo ============================================================
echo 使用 Python: %PY_EXE%
echo.

"%PY_EXE%" run.py update-all
if errorlevel 1 (
    echo.
    echo [ERROR] 一键更新出现错误，请检查上方输出日志。
    pause
    exit /b 1
)

echo.
echo ============================================================
echo   更新完成！
echo   - 若有新导出的 Gemini 批次，可打开 http://127.0.0.1:8010/debug 一键复制粘贴
echo   - 如需同步到云服务器，运行 scripts\sync_ledger_to_cloud.ps1
echo ============================================================
pause
