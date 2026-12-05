# 1. 新聞回補：從 GDELT 原始檔抓歷史新聞（不花 Claude API 費用）。
# 中斷後重跑會跳過已完成的日子；預設抓到最早一則即時新聞那天為止。
# 用法：powershell -ExecutionPolicy Bypass -File scripts\backfill\1-news.ps1 [-Start 2024-07-01]

param([string] $Start = '2024-07-01')

. "$PSScriptRoot\common.ps1"

if (Test-Running 'news-backfill') {
    Write-Host '已經有 news-backfill 在跑，先停掉它再執行。' -ForegroundColor Yellow
    exit 1
}
$code = Invoke-Logged -Log 'news_backfill_dev.log' -Arguments @('news-backfill', '--start', $Start)
Write-Host "news-backfill 結束（exit $code）。有下載失敗的日子時再跑一次這支腳本即可。"
exit $code
