# 只停止当前安装目录中监听配置端口的服务，绝不按 Python 进程名批量结束。
. (Join-Path $PSScriptRoot 'common.ps1')
try {
    $port = Get-Port (Read-Config)
    $listener = Get-Listener $port
    if (!$listener) { Write-Launcher 'noticehub 没有在运行，无需停止。'; exit 0 }
    $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
    if (!(Test-ProjectProcess $owner)) { throw "端口 $port 不属于本目录的 noticehub，未停止任何进程。" }
    Stop-VerifiedProcess $owner
    if (Get-Listener $port) { throw '端口仍有监听，请检查占用状态；未结束其他程序。' }
    Write-Launcher "noticehub 已停止（PID $($owner.ProcessId)）。"
    exit 0
} catch {
    Write-Launcher $_.Exception.Message
    exit 1
}
