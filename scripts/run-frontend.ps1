# Start the Vue3 dev server on port 5273 with /api proxied to the backend.
#
# Usage:
#   .\scripts\run-frontend.ps1
param(
    [int]$Port = 5273
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Push-Location (Join-Path $root 'frontend')
try {
    if (-not (Test-Path 'node_modules')) {
        Write-Host '首次运行：安装前端依赖…' -ForegroundColor Yellow
        npm install
    }
    npm run dev -- --port $Port
}
finally {
    Pop-Location
}
