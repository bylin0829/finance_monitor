# 回補腳本共用的設定：切到專案根目錄、讓 Python 輸出 UTF-8，並提供邊顯示邊寫 log 的函式。
# 由其他腳本用「. $PSScriptRoot\common.ps1」載入，不要直接執行。

$ErrorActionPreference = 'Stop'
Set-Location (Resolve-Path "$PSScriptRoot\..\..")
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Invoke-Logged {
    # 執行 uv run finance-monitor <參數>，畫面照常顯示，同時附加到 data\<log>（UTF-8）。
    # 回傳結束代碼。
    param(
        [Parameter(Mandatory)] [string] $Log,
        [Parameter(Mandatory)] [string[]] $Arguments
    )
    $path = Join-Path (Get-Location) "data\$Log"
    $writer = [System.IO.StreamWriter]::new($path, $true, [System.Text.UTF8Encoding]::new($false))
    $writer.AutoFlush = $true
    try {
        $command = 'uv run finance-monitor ' + ($Arguments -join ' ') + ' 2>&1'
        cmd /c $command | ForEach-Object {
            Write-Host $_
            $writer.WriteLine($_)
        }
        return $LASTEXITCODE
    }
    finally {
        $writer.Dispose()
    }
}

function Test-Running {
    # 是否已經有同一個 finance-monitor 子指令在跑（例如 events-backfill）。
    param([Parameter(Mandatory)] [string] $Subcommand)
    $found = Get-CimInstance Win32_Process -Filter "Name='finance-monitor.exe'" |
        Where-Object { $_.CommandLine -like "*$Subcommand*" }
    return [bool]$found
}
