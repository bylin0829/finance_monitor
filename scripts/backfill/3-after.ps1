# 3. 回補完成後：補抓失敗的日子、做完剩下的抽取、更新行情與係數，最後跑回測。
# 1-news.ps1 和 2-events.ps1 都結束後再執行。任何一步失敗就停下。
# 報告寫到 eval\backtest\。
# 用法：powershell -ExecutionPolicy Bypass -File scripts\backfill\3-after.ps1

param([string] $Model = 'claude-haiku-5-5')

. "$PSScriptRoot\common.ps1"

foreach ($name in 'news-backfill', 'events-backfill') {
    if (Test-Running $name) {
        Write-Host "$name 還在跑，等它結束再執行。" -ForegroundColor Yellow
        exit 1
    }
}

$steps = @(
    @{ Log = 'news_backfill_dev.log'; Arguments = @('news-backfill', '--start', '2024-07-01') },
    @{ Log = 'events_backfill.log'; Arguments = @('events-backfill', '--model', $Model, '--wait', '--yes') },
    @{ Log = 'after_backfill.log'; Arguments = @('tw-prices') },
    @{ Log = 'after_backfill.log'; Arguments = @('market-prices') },
    @{ Log = 'after_backfill.log'; Arguments = @('exposures') },
    @{ Log = 'after_backfill.log'; Arguments = @('backtest') }
)
foreach ($step in $steps) {
    Write-Host "`n== finance-monitor $($step.Arguments -join ' ') ==" -ForegroundColor Cyan
    $code = Invoke-Logged -Log $step.Log -Arguments $step.Arguments
    if ($code -ne 0) {
        Write-Host "這一步失敗（exit $code），停下來。" -ForegroundColor Red
        exit $code
    }
}
Write-Host "`n全部完成，回測報告在 eval\backtest\。" -ForegroundColor Green
