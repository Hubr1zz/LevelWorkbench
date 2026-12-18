# 工作台快速启动：准备虚拟环境、找 Blender、选场景、启动服务并打开浏览器。
# 用法：双击仓库根目录的「启动工作台.cmd」，或把 scene.json 拖到它上面。
param([string]$Scene, [int]$Port = 8765)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root

function Test-PortOpen([int]$port) {
    $client = [Net.Sockets.TcpClient]::new()
    try {
        return $client.ConnectAsync('127.0.0.1', $port).Wait(300)
    } catch {
        return $false
    } finally {
        $client.Dispose()
    }
}

$url = "http://127.0.0.1:$Port/"
if (Test-PortOpen $Port) {
    Write-Host "端口 $Port 上已有服务在运行，直接打开 $url"
    Start-Process $url
    exit 0
}

$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    Write-Host '首次运行：创建虚拟环境并安装依赖…'
    python -m venv .venv
    if ($LASTEXITCODE -ne 0)
        { Write-Host '创建虚拟环境失败：请确认已安装 Python 并在 PATH 上。'; exit 1 }
    & $python -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0)
        { Write-Host '安装依赖失败。'; exit 1 }
}

if (-not $Scene) {
    $scenes = @(Get-ChildItem -Path examples, trials -Recurse -Depth 1 -Filter scene.json -ErrorAction SilentlyContinue | ForEach-Object { Resolve-Path -Relative -LiteralPath $_.FullName })
    if ($scenes.Count -eq 0)
        { Write-Host '没有找到场景：把 scene.json 拖到「启动工作台.cmd」上。'; exit 1 }
    $Scene = $scenes[0]
    if ($scenes.Count -gt 1) {
        Write-Host '选择场景：'
        for ($i = 0; $i -lt $scenes.Count; $i++)
            { Write-Host "  [$($i + 1)] $($scenes[$i])" }
        $answer = Read-Host '输入序号（直接回车选 1）'
        if ($answer -match '^\d+$' -and [int]$answer -ge 1 -and [int]$answer -le $scenes.Count)
            { $Scene = $scenes[[int]$answer - 1] }
    }
}

$blender = $env:ARTPIPELINE_BLENDER
if (-not $blender)
    { $blender = (Get-Command blender -ErrorAction SilentlyContinue).Source }
if (-not $blender) {
    $candidates = @('D:\Blender\blender.exe') + @(Get-ChildItem "$env:ProgramFiles\Blender Foundation\*\blender.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object FullName)
    $blender = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}

# 服务起来后再打开浏览器
$null = Start-ThreadJob -ArgumentList $Port, $url -ScriptBlock {
    param($port, $url)
    for ($i = 0; $i -lt 100; $i++) {
        $client = [Net.Sockets.TcpClient]::new()
        try {
            if ($client.ConnectAsync('127.0.0.1', $port).Wait(300)) {
                Start-Process $url
                return
            }
        } catch {
        } finally {
            $client.Dispose()
        }
        Start-Sleep -Milliseconds 300
    }
}

Write-Host "场景：$Scene"
$arguments = @('-m', 'workbench', $Scene, '--port', $Port)
if ($blender)
    { $arguments += @('--blender', $blender) }
Write-Host '关闭此窗口或按 Ctrl+C 停止工作台。'
& $python @arguments
exit $LASTEXITCODE
