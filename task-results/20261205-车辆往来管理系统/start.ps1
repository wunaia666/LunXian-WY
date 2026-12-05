$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:PYTHONUTF8 = '1'
$private = Join-Path $PSScriptRoot '本地数据/专用地址'
if (Test-Path -LiteralPath $private) { $env:LEDGER_PRIVATE_HOST = (Get-Content -LiteralPath $private -Raw).Trim() }
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $python)) { throw '本地运行环境缺失，请先根据使用说明安装依赖。' }
& $python manage.py migrate --noinput
if ($LASTEXITCODE -ne 0) { throw '账本初始化失败。' }
& $python serve.py
