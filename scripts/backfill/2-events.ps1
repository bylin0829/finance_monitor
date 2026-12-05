# 2. 事件抽取：把回補的新聞用 Claude API（Message Batches）抽成事件。會花錢，受 .env 的預算限制：
#    預算用完時停止送批次，等到額度重置（LLM_BUDGET_RESET_AT）後自動接著做。
# 可以和 1-news.ps1 同時跑（只處理新聞回補已經連續完成的日子）；同一時間只能有一個在跑，
# 兩個同時跑可能把同一則新聞送兩次。中斷後重跑會接著做。
# 用法：powershell -ExecutionPolicy Bypass -File scripts\backfill\2-events.ps1 [-Model claude-haiku-5-5]

param([string] $Model = 'claude-haiku-5-5', [int] $Interval = 10)

. "$PSScriptRoot\common.ps1"

if (Test-Running 'events-backfill') {
    Write-Host '已經有 events-backfill 在跑，同時跑兩個會重複送批次，先停掉它再執行。' -ForegroundColor Yellow
    exit 1
}
$code = Invoke-Logged -Log 'events_backfill.log' -Arguments @(
    'events-backfill', '--model', $Model, '--wait', '--yes', '--interval', "$Interval"
)
Write-Host "events-backfill 結束（exit $code）。最後一行是「全部做完了」才可以跑 3-after.ps1。"
exit $code
