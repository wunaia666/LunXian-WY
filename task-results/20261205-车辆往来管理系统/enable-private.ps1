$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$exe = Get-Command tailscale.exe -ErrorAction SilentlyContinue
$cli = if ($exe) { $exe.Source } else { Join-Path $env:ProgramFiles 'Tailscale/tailscale.exe' }
if (!(Test-Path -LiteralPath $cli)) { throw '主机尚未安装私有组网客户端。请安装并登录已授权成员的组网账号。' }
$result = & $cli status --json
if ($LASTEXITCODE -ne 0) { throw '私有组网客户端当前不可用。' }
$status = $result | ConvertFrom-Json
if ($status.BackendState -ne 'Running') { throw '请先登录私有组网客户端。' }
$name = ([string]$status.Self.DNSName).TrimEnd('.').ToLowerInvariant()
if ($name -notmatch '^[a-z0-9-]+\.[a-z0-9-]+\.ts\.net$') { throw '请先在组网管理页启用内部名称与加密访问。' }
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
$env:PYTHONUTF8 = '1'
& $python manage.py shell -c 'from django.contrib.auth import get_user_model; import sys; sys.exit(0 if get_user_model().objects.filter(is_active=True,is_staff=True).exists() else 5)' | Out-Null
if ($LASTEXITCODE -ne 0) { throw '请先在本机网页设置管理员账号。' }
$private = Join-Path $PSScriptRoot '本地数据/专用地址'
& $cli serve --bg --https=443 'http://127.0.0.1:8876'
if ($LASTEXITCODE -ne 0) { throw '私有网页转发尚未配置成功。' }
[System.IO.File]::WriteAllText($private, $name, [System.Text.UTF8Encoding]::new($false))
Write-Output "专用访问地址为 https://$name"
Write-Output '请用启动入口重启本系统，再用受邀成员的异地设备验证。'
