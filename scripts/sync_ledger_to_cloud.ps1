<#
.SYNOPSIS
    一键将本地已审校的 data/ledger.db（及可选代码）同步到云服务器并热重启只读服务。
.EXAMPLE
    .\scripts\sync_ledger_to_cloud.ps1
    .\scripts\sync_ledger_to_cloud.ps1 -IncludeCode
#>
param(
    [string]$Server = "",
    [string]$RemoteDir = "",
    [string]$ServiceName = "zhijiang-ledger",
    [switch]$IncludeCode
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$ConfFile = Join-Path $ProjectRoot ".cloud_sync.env"
$Conf = @{
    CLOUD_HOST    = ""
    CLOUD_APP_DIR = "/opt/zhijiang-ledger"
    PUBLIC_URL    = "https://zjdb.mprlzy.top/ledger"
}
if (Test-Path $ConfFile) {
    Get-Content $ConfFile -Encoding UTF8 | ForEach-Object {
        if ($_ -match '^\s*([^#=]+?)\s*=\s*(.*)\s*$') {
            $Conf[$matches[1].Trim()] = $matches[2].Trim()
        }
    }
}

if (-not $Server) { $Server = $Conf["CLOUD_HOST"] }
if (-not $RemoteDir) { $RemoteDir = $Conf["CLOUD_APP_DIR"] }
if (-not $Server) {
    throw "请传入 -Server root@IP 或在本地 .cloud_sync.env 中配置 CLOUD_HOST。"
}

$LocalDb = Join-Path $ProjectRoot "data\ledger.db"
if (-not (Test-Path $LocalDb)) {
    throw "找不到本地数据库: $LocalDb"
}

Write-Host "[1/4] 正在安全执行 SQLite WAL checkpoint 并刷新静态快照..." -ForegroundColor Cyan
$PyExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PyExe)) { $PyExe = "E:\antigravity\枝江数据库\.venv\Scripts\python.exe" }
& $PyExe -c "import sqlite3; c=sqlite3.connect(r'$LocalDb'); c.execute('PRAGMA wal_checkpoint(TRUNCATE);'); c.close(); print('WAL checkpoint OK')"
Set-Location $ProjectRoot
& $PyExe run.py export-static

Write-Host "[2/4] 正在上传 ledger.db 到 ${Server}:${RemoteDir}/data/ ..." -ForegroundColor Cyan
ssh $Server "mkdir -p $RemoteDir/data"
scp $LocalDb "${Server}:${RemoteDir}/data/ledger.db.new"
ssh $Server "mv -f $RemoteDir/data/ledger.db.new $RemoteDir/data/ledger.db && rm -f $RemoteDir/data/ledger.db-wal $RemoteDir/data/ledger.db-shm"

if ($IncludeCode) {
    Write-Host "[3/4] 正在拉取远端最新 GitHub 代码..." -ForegroundColor Cyan
    ssh $Server "cd $RemoteDir && git pull --ff-only origin main"
} else {
    Write-Host "[3/4] 同步静态快照文件..." -ForegroundColor Cyan
    scp (Join-Path $ProjectRoot "frontend\data\ledger_snapshot.json") "${Server}:${RemoteDir}/frontend/data/ledger_snapshot.json"
}

Write-Host "[4/4] 正在重启云端只读服务 $ServiceName ..." -ForegroundColor Cyan
ssh $Server "systemctl restart $ServiceName && systemctl is-active $ServiceName"
Write-Host "[DONE] 同步完成！线上地址: $($Conf['PUBLIC_URL'])/" -ForegroundColor Green
