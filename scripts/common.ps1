# 启动脚本共用函数：只读取配置键，不执行配置文件里的其他命令。
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$launchLog = Join-Path $logDir 'launcher.log'

function Write-Launcher([string]$message) {
    Add-Content -LiteralPath $launchLog -Encoding UTF8 -Value ('{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $message)
    Write-Host $message
}

function Read-Config {
    $values = @{}
    $file = Join-Path $root 'start-noticehub.cmd'
    if (Test-Path -LiteralPath $file) {
        foreach ($line in Get-Content -LiteralPath $file -Encoding UTF8) {
            if ($line -match '^\s*set\s+"(NOTICEHUB_[A-Z_]+)=(.*)"\s*$') { $values[$matches[1]] = $matches[2] }
        }
    }
    return $values
}

function Get-Port($values) {
    if ($values.ContainsKey('NOTICEHUB_PORT')) { return [int]$values['NOTICEHUB_PORT'] }
    return 9765
}

function Get-Listener([int]$port) {
    return Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
}

function Test-ProjectProcess($process) {
    if (!$process -or !$process.CommandLine) { return $false }
    # 路径完整匹配，不按进程名或解释器路径认领别人的服务。
    $command = $process.CommandLine.Replace('\', '/').ToLowerInvariant()
    $main = (Join-Path $root 'main.py').Replace('\', '/').ToLowerInvariant()
    return $command -match ('(?:^|[\s"''])' + [regex]::Escape($main) + '(?:[\s"'']|$)') -and $command -match '\brun\b'
}

function Stop-VerifiedProcess($owner) {
    if (!(Test-ProjectProcess $owner)) { throw '进程不属于本安装目录，未停止。' }
    $process = Get-Process -Id $owner.ProcessId -ErrorAction Stop
    Stop-Process -InputObject $process -Force -ErrorAction Stop
    # Stop-Process 返回后进程句柄可能仍短暂存在，等待退出信号而不是立即误报失败。
    if (!$process.WaitForExit(5000)) { throw '服务进程未在五秒内退出，请检查后重试。' }
}

function Get-Python($values) {
    $candidates = @()
    $specified = if ($values['NOTICEHUB_PYTHON']) { $values['NOTICEHUB_PYTHON'] } else { $env:NOTICEHUB_PYTHON }
    if ($specified) { $candidates += @{ File = $specified; Prefix = '' } }
    $venv = Join-Path $root '.venv/Scripts/python.exe'
    if (Test-Path $venv) { $candidates += @{ File = $venv; Prefix = '' } }
    if (Get-Command py.exe -ErrorAction SilentlyContinue) { $candidates += @{ File = 'py.exe'; Prefix = '-3' } }
    if (Get-Command python.exe -ErrorAction SilentlyContinue) { $candidates += @{ File = 'python.exe'; Prefix = '' } }
    foreach ($candidate in $candidates) {
        try {
            $arguments = @()
            if ($candidate.Prefix) { $arguments += $candidate.Prefix }
            $arguments += @('-c', 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)')
            & $candidate.File @arguments 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) { return $candidate }
        } catch { continue }
    }
    throw '未找到 Python 3.10 或以上版本。请先安装 Python，或在配置里填写 NOTICEHUB_PYTHON。'
}
