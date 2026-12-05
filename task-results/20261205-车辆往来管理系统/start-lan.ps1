$project = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $project
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$python = Join-Path $project '.venv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $python)) { throw '本地运行环境缺失，请先运行普通启动入口完成初始化。' }
$addresses = Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred |
    Where-Object {
        $_.IPAddress -notmatch '^(127|169\.254|198\.18\.)' -and
        $_.InterfaceAlias -notmatch 'VMware|Virtual|Mihomo|Loopback|Tailscale'
    } |
    Sort-Object @{Expression={ if ($_.IPAddress -match '^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[0-1])\.)') { 0 } else { 1 } }}, InterfaceIndex
$ip = $addresses | Select-Object -First 1 -ExpandProperty IPAddress
if (!$ip) { throw '没有找到本机局域网地址，请确认电脑已连接公司无线网或网线。' }
$env:LEDGER_LAN_MODE = '1'
$env:LEDGER_LAN_IP = $ip
& $python manage.py migrate --noinput
if ($LASTEXITCODE -ne 0) { throw '账本初始化失败。' }
$port = 8876
$admin = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if ($admin.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $rule = Get-NetFirewallRule -DisplayName '车辆往来管理系统局域网' -ErrorAction SilentlyContinue
    if (!$rule) {
        New-NetFirewallRule -DisplayName '车辆往来管理系统局域网' -Direction Inbound -Protocol TCP -LocalPort $port -Action Allow -Profile Private | Out-Null
    }
} else {
    Write-Warning '当前未使用管理员权限。若同事访问不了，请右键此文件选择以管理员身份运行。'
}
$addressFile = Join-Path $project '本地数据/局域网地址.txt'
[System.IO.File]::WriteAllText($addressFile, "http://${ip}:${port}", [System.Text.UTF8Encoding]::new($false))
Write-Output "同公司网络访问地址为 http://${ip}:${port}"
Write-Output '请把这个地址发给同事。大家使用浏览器打开，不需要安装客户端。'
& $python serve.py --port $port
