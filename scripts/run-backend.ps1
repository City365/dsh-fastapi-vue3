# Start the Python backend on port 8770.
#
# Usage:
#   .\scripts\run-backend.ps1              # mock adapter when no DEEPSEEK_API_KEY
#   $env:DEEPSEEK_API_KEY='sk-...'; .\scripts\run-backend.ps1
param(
    [int]$Port = 8770,
    [string]$Python = 'C:\Users\Mr.luo\AppData\Local\Programs\Python\Python311\python.exe'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Push-Location (Join-Path $root 'backend')
try {
    if (-not $env:DEEPSEEK_API_KEY) {
        Write-Host 'DEEPSEEK_API_KEY 未设置：后端将使用 mock 适配器（离线可跑通全链路）' -ForegroundColor Yellow
    }
    & $Python -m uvicorn dsh.server.app:app --host 127.0.0.1 --port $Port
}
finally {
    Pop-Location
}
