# 演示使用临时数据，不导入真实群配置或模型密钥。
. (Join-Path $PSScriptRoot 'common.ps1')
try {
    $python = Get-Python (Read-Config)
    $arguments = @()
    if ($python.Prefix) { $arguments += $python.Prefix }
    $arguments += @('-X', 'utf8', (Join-Path $root 'demo.py'))
    & $python.File @arguments
    exit $LASTEXITCODE
} catch {
    Write-Host $_.Exception.Message
    exit 1
}
