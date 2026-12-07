param([switch]$NoOpen)
# 启动本目录服务；安装路径和解释器均不写死。
. (Join-Path $PSScriptRoot 'common.ps1')
try {
    $values = Read-Config
    $port = Get-Port $values
    $listener = Get-Listener $port
    $runLog = Join-Path $logDir 'noticehub.log'
    $origin = "http://127.0.0.1:$port"
    if ($listener) {
        $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
        if (!(Test-ProjectProcess $owner)) { throw "端口 $port 已被其他程序占用。未停止它，请修改 NOTICEHUB_PORT 后重试。" }
    } else {
        $qqEnabled = !($values.ContainsKey('NOTICEHUB_QQ_ENABLED') -and $values['NOTICEHUB_QQ_ENABLED'] -eq '0')
        if ($qqEnabled) {
            foreach ($name in 'NOTICEHUB_TOKEN', 'NOTICEHUB_GROUPS') {
                if (!$values[$name] -or $values[$name] -match '^请填写|^换成') { throw "请复制 start-noticehub.cmd.example 为 start-noticehub.cmd，填写 $name 后重新启动。" }
            }
        }
        foreach ($name in $values.Keys) { [Environment]::SetEnvironmentVariable($name, $values[$name], 'Process') }
        $python = Get-Python $values
        $main = Join-Path $root 'main.py'
        $arguments = (($python.Prefix + ' -X utf8 "' + $main + '" run').Trim())
        $process = Start-Process -FilePath $python.File -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logDir 'stdout.log') -RedirectStandardError $runLog -PassThru
        # 只等待本机短启动窗口；最终仍以进程身份和真实应答验证，不将 Start-Process 当成功。
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            $listener = Get-Listener $port
            if ($listener) { break }
            if ($process.HasExited) { throw '服务在启动时退出，请检查 logs/noticehub.log。' }
            Start-Sleep -Milliseconds 300
        }
        if (!$listener) { throw '服务没有开始监听，请检查 logs/noticehub.log 后重试。' }
        $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
        if (!(Test-ProjectProcess $owner)) { throw '监听端口不属于本目录的服务，未报告启动成功。' }
    }
    $health = Invoke-RestMethod -Uri "$origin/health" -TimeoutSec 5
    if (!$health.ok) { throw '服务未返回有效健康状态，请检查日志。' }
    $hit = Select-String -LiteralPath $runLog -Pattern ("http://127\.0\.0\.1:{0}/\?token=\S+" -f $port) -Encoding UTF8 | Select-Object -Last 1
    if (!$hit) { throw '服务在运行，但未找到登录网址。请检查 logs/noticehub.log。' }
    $url = $hit.Matches[0].Value
    $page = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5
    if ($page.StatusCode -ne 200 -or $page.Content -notmatch '/static/app.js') { throw '网页未加载成功，请检查日志。' }
    if (!$NoOpen) { Start-Process $url }
    Write-Launcher "noticehub 已通过健康和网页检查：$origin/（PID $($owner.ProcessId)）。"
    exit 0
} catch {
    Write-Launcher $_.Exception.Message
    exit 1
}
