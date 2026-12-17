<#
.SYNOPSIS
    一键将本地已审校的账本数据增量热同步到云服务器（SQLite WAL 零停服、不重启服务）；
    传入 -IncludeCode 可同时拉取云端 GitHub 最新代码并重启服务；
    传入 -FullOverwrite 可回退执行整库覆盖重建。
.EXAMPLE
    .\scripts\sync_ledger_to_cloud.ps1
    .\scripts\sync_ledger_to_cloud.ps1 -IncludeCode
    .\scripts\sync_ledger_to_cloud.ps1 -FullOverwrite
#>
param(
    [string]$Server = "",
    [string]$RemoteDir = "",
    [string]$ServiceName = "zhijiang-ledger",
    [int]$ChunkItems = 400,
    [switch]$IncludeCode,
    [switch]$FullOverwrite
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$ConfFile = Join-Path $ProjectRoot ".cloud_sync.env"
$Conf = @{
    CLOUD_HOST    = ""
    CLOUD_APP_DIR = "/opt/zhijiang-ledger"
    PUBLIC_URL    = "https://zjdb.mprlzy.top/ledger"
    SERVICE_NAME  = "zhijiang-ledger"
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
if (-not $PSBoundParameters.ContainsKey("ServiceName") -and $Conf["SERVICE_NAME"]) {
    $ServiceName = $Conf["SERVICE_NAME"]
}
if (-not $Server) {
    throw "请传入 -Server root@IP 或在本地 .cloud_sync.env 中配置 CLOUD_HOST。"
}

$PublicUrl = $Conf["PUBLIC_URL"].TrimEnd("/")
$LocalDb = Join-Path $ProjectRoot "data\ledger.db"
if (-not (Test-Path $LocalDb)) {
    throw "找不到本地数据库: $LocalDb"
}

$PyExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PyExe)) { $PyExe = "E:\antigravity\枝江数据库\.venv\Scripts\python.exe" }
if (-not (Test-Path $PyExe)) { $PyExe = "python" }

Set-Location $ProjectRoot

if ($FullOverwrite) {
    Write-Host "[1/4] 兜底全量覆盖模式：执行 SQLite WAL checkpoint 并刷新静态快照..." -ForegroundColor Cyan
    & $PyExe -c "import sqlite3; c=sqlite3.connect(r'$LocalDb'); c.execute('PRAGMA wal_checkpoint(TRUNCATE);'); c.close(); print('WAL checkpoint OK')"
    & $PyExe run.py export-static

    Write-Host "[2/4] 正在全量上传 ledger.db 到 ${Server}:${RemoteDir}/data/ ..." -ForegroundColor Cyan
    ssh $Server "mkdir -p '$RemoteDir/data'"
    scp $LocalDb "${Server}:${RemoteDir}/data/ledger.db.new"
    ssh $Server "mv -f '$RemoteDir/data/ledger.db.new' '$RemoteDir/data/ledger.db' && rm -f '$RemoteDir/data/ledger.db-wal' '$RemoteDir/data/ledger.db-shm'"

    if ($IncludeCode) {
        Write-Host "[3/4] 正在拉取远端最新 GitHub 代码..." -ForegroundColor Cyan
        ssh $Server "cd '$RemoteDir' && cp -f config/feedback.json /tmp/zj_ledger_feedback_bak.json 2>/dev/null || true && git checkout -- frontend/data/ledger_snapshot.json config/announcements.json config/feedback.json 2>/dev/null || true && git pull --ff-only origin main && if [ -f /tmp/zj_ledger_feedback_bak.json ]; then mv -f /tmp/zj_ledger_feedback_bak.json config/feedback.json; fi"
    }
    scp (Join-Path $ProjectRoot "frontend\data\ledger_snapshot.json") "${Server}:${RemoteDir}/frontend/data/ledger_snapshot.json"
    $AnnFile = Join-Path $ProjectRoot "config\announcements.json"
    if (Test-Path $AnnFile) {
        scp -q $AnnFile "${Server}:${RemoteDir}/config/announcements.json"
    }

    Write-Host "[4/4] 正在重启云端只读服务 $ServiceName ..." -ForegroundColor Cyan
    ssh $Server "systemctl restart '$ServiceName' && systemctl is-active '$ServiceName'"
    Write-Host "[DONE] 全量覆盖同步完成！线上地址: $PublicUrl/" -ForegroundColor Green
    exit 0
}

Write-Host "========================================================" -ForegroundColor Cyan
Write-Host " 枝江记账本 · 增量 WAL 热同步上云（零停服）" -ForegroundColor Cyan
Write-Host " 目标服务器: $Server ($RemoteDir)" -ForegroundColor Gray
Write-Host " 线上地址:   $PublicUrl/" -ForegroundColor Gray
Write-Host "========================================================" -ForegroundColor Cyan

# 同步前记录线上统计
$BeforeStats = $null
try {
    $BeforeStats = Invoke-RestMethod -Uri "$PublicUrl/api/v1/stats" -Headers @{ "Cache-Control" = "no-cache" } -TimeoutSec 10
    Write-Host ("[同步前线上] 公开账目: {0} 笔 | 综合履约率: {1}%" -f $BeforeStats.total_items, $BeforeStats.overall_fulfillment_rate) -ForegroundColor DarkGray
} catch {
    Write-Host "[提示] 暂未读取到同步前线上统计，继续执行同步..." -ForegroundColor Yellow
}

# 刷新本地静态快照保持一致
& $PyExe run.py export-static | Out-Null

if ($IncludeCode) {
    Write-Host "`n==> 正在拉取云端最新 GitHub 代码..." -ForegroundColor Cyan
    ssh $Server "set -e; cd '$RemoteDir'; cp -f config/feedback.json /tmp/zj_ledger_feedback_bak.json 2>/dev/null || true; git checkout -- frontend/data/ledger_snapshot.json config/announcements.json config/feedback.json 2>/dev/null || true; git pull --ff-only origin main; if [ -f /tmp/zj_ledger_feedback_bak.json ]; then mv -f /tmp/zj_ledger_feedback_bak.json config/feedback.json; fi; if [ -f data/ledger.db ]; then .venv/bin/python run.py export-static >/dev/null; fi"
    if ($LASTEXITCODE -ne 0) { throw "云端 git pull 失败。" }
}

# 同步本地站点公告
$AnnFile = Join-Path $ProjectRoot "config\announcements.json"
if (Test-Path $AnnFile) {
    $null = Get-Content $AnnFile -Raw -Encoding UTF8 | ConvertFrom-Json
    scp -q $AnnFile "${Server}:${RemoteDir}/config/announcements.json"
}

$TmpDir = Join-Path $ProjectRoot "data\tmp_sync"
New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null
$ManifestFile = Join-Path $TmpDir "remote_manifest.json"
$DeltaFile = Join-Path $TmpDir "ledger_delta.json.gz"
Remove-Item -Force -ErrorAction SilentlyContinue $ManifestFile, $DeltaFile

$TotalApplied = 0
$TotalDeleted = 0
$TotalMentions = 0
$TotalFulfillments = 0
$BatchRound = 0

try {
    while ($true) {
        $BatchRound++
        $RemoteManifestJson = & ssh $Server "cd '$RemoteDir' && .venv/bin/python run.py sync-manifest"
        if ($LASTEXITCODE -ne 0) {
            throw "SSH 拉取云端账本清单失败（请确认云端已更新至支持 sync-manifest 的代码，或加 -IncludeCode 重试）。"
        }
        [System.IO.File]::WriteAllText($ManifestFile, ($RemoteManifestJson -join "`n"), (New-Object System.Text.UTF8Encoding($false)))

        $ExportOut = & $PyExe run.py export-delta --remote-manifest $ManifestFile --out $DeltaFile --max-items $ChunkItems
        if ($LASTEXITCODE -ne 0) { throw "本地生成增量补丁失败。" }
        $ExportInfo = ($ExportOut -join "`n") | ConvertFrom-Json

        $ItemsChanged = [int]$ExportInfo.items_changed
        $ItemsDeleted = [int]$ExportInfo.items_deleted
        $ItemsRemaining = [int]$ExportInfo.items_remaining

        if ($BatchRound -eq 1) {
            Write-Host ("==> 差异比对完成：本地 {0} 笔 / 云端 {1} 笔 | 需同步 {2} 笔（新增 {3}，更新 {4}，删除 {5}）" -f `
                $ExportInfo.local_items, $ExportInfo.remote_items, $ExportInfo.items_total_changed, `
                $ExportInfo.items_new, $ExportInfo.items_updated, $ExportInfo.items_total_deleted) -ForegroundColor White
        }

        if ($ItemsChanged -le 0 -and $ItemsDeleted -le 0) {
            if ($BatchRound -eq 1) {
                Write-Host "    [OK] 云端账本已与本地 100% 一致，无需上传数据补丁。" -ForegroundColor Green
            }
            break
        }

        $BatchTag = if ($BatchRound -gt 1 -or $ItemsRemaining -gt 0) { "（第 $BatchRound 批，剩余 $ItemsRemaining 笔）" } else { "" }
        Write-Host ("    正在上传增量补丁{0}：{1} 笔变动 / {2} 笔删除 ({3} KB)..." -f `
            $BatchTag, $ItemsChanged, $ItemsDeleted, $ExportInfo.delta_size_kb) -ForegroundColor Cyan
        scp -q $DeltaFile "${Server}:/tmp/zhijiang_ledger_delta.json.gz"
        if ($LASTEXITCODE -ne 0) { throw "SCP 上传增量补丁失败。" }

        Write-Host "    正在云端 WAL 模式热写入账本并刷新静态快照${BatchTag}..." -ForegroundColor Cyan
        $ApplyOut = & ssh $Server "cd '$RemoteDir' && .venv/bin/python run.py apply-delta /tmp/zhijiang_ledger_delta.json.gz && rm -f /tmp/zhijiang_ledger_delta.json.gz"
        if ($LASTEXITCODE -ne 0) { throw "云端应用增量补丁失败。" }
        $CurApply = ($ApplyOut -join "`n") | ConvertFrom-Json
        $TotalApplied += [int]$CurApply.items_applied
        $TotalDeleted += [int]$CurApply.items_deleted
        $TotalMentions += [int]$CurApply.mentions_written
        $TotalFulfillments += [int]$CurApply.fulfillments_written

        if ($ItemsRemaining -le 0) {
            break
        }
    }
} finally {
    Remove-Item -Force -ErrorAction SilentlyContinue $ManifestFile, $DeltaFile
}

if ($IncludeCode) {
    Write-Host "`n==> 正在重启云端只读服务 $ServiceName 以加载最新代码..." -ForegroundColor Cyan
    ssh $Server "systemctl restart '$ServiceName' && sleep 1 && systemctl is-active '$ServiceName'"
    if ($LASTEXITCODE -ne 0) { throw "重启云端服务失败。" }
}

Write-Host "`n========================================================" -ForegroundColor Green
Write-Host (" 增量热同步成功！写入 {0} 笔账目（证据 {1} 条 / 还债 {2} 条 / 删除 {3} 笔）" -f `
    $TotalApplied, $TotalMentions, $TotalFulfillments, $TotalDeleted) -ForegroundColor Green
try {
    $AfterStats = Invoke-RestMethod -Uri "$PublicUrl/api/v1/stats" -Headers @{ "Cache-Control" = "no-cache" } -TimeoutSec 10
    $DiffTxt = if ($BeforeStats) { "（{0:+0;-0;0}）" -f ([int]$AfterStats.total_items - [int]$BeforeStats.total_items) } else { "" }
    Write-Host (" 线上核验 ($PublicUrl/)：公开账目 {0} 笔{1} | 综合履约率 {2}%" -f `
        $AfterStats.total_items, $DiffTxt, $AfterStats.overall_fulfillment_rate) -ForegroundColor White
} catch {
    Write-Host " 云端同步完成，请打开浏览器核对: $PublicUrl/" -ForegroundColor White
}
Write-Host "========================================================" -ForegroundColor Green
