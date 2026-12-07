@echo off
setlocal
set "SHEETMATE_START_FILE=%~f0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$source = Get-Content -LiteralPath $env:SHEETMATE_START_FILE -Raw -Encoding UTF8; & ([scriptblock]::Create(($source -split '(?m)^# SHEETMATE_POWERSHELL\r?$', 2)[1]))"
set "SHEETMATE_EXIT=%errorlevel%"
if not "%SHEETMATE_EXIT%"=="0" pause
exit /b %SHEETMATE_EXIT%
# SHEETMATE_POWERSHELL
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding
$OutputEncoding = [Console]::OutputEncoding

function Invoke-Step([string]$Command, [string[]]$Arguments) {
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Command failed (exit $LASTEXITCODE)." }
}

function Test-StaticFrontend([string]$Dir) {
    if ([string]::IsNullOrWhiteSpace($Dir)) { return $false }
    try {
        $index = Join-Path $Dir 'index.html'
        $assets = Join-Path $Dir 'assets'
        if (-not (Test-Path -LiteralPath $index -PathType Leaf)) { return $false }
        if ((Get-Item -LiteralPath $index).Length -le 0) { return $false }
        if (-not (Test-Path -LiteralPath $assets -PathType Container)) { return $false }
        return @(Get-ChildItem -LiteralPath $assets -Force -ErrorAction SilentlyContinue | Select-Object -First 1).Count -gt 0
    } catch {
        return $false
    }
}

try {
    $root = Split-Path -Parent $env:SHEETMATE_START_FILE
    Set-Location -LiteralPath $root
    Write-Host '=== SheetMate ==='
    if (-not (Test-Path -LiteralPath '.env')) {
        Copy-Item -LiteralPath '.env.example' -Destination '.env'
        Write-Host '已生成 .env；模型服务请在登录后的设置页配置。'
    }

    # 与后端一致：环境变量 > 根目录 .env > backend/.env；PORT 空值使用 8000。
    function Get-EnvSetting([string]$Name) {
        $envVal = [System.Environment]::GetEnvironmentVariable($Name)
        if ($null -ne $envVal) {
            $value = $envVal.Trim()
            if ($value -match '^"([^"]*)"$' -or $value -match '^''([^'']*)''$') {
                $value = $Matches[1].Trim()
            }
            return $value
        }
        $found = $false
        $value = ''
        $pattern = '^\s*(?:export\s+)?' + [regex]::Escape($Name) + '\s*=\s*(.*?)\s*$'
        foreach ($file in @((Join-Path $root '.env'), (Join-Path $root 'backend\.env'))) {
            if ($found -or -not (Test-Path -LiteralPath $file)) { continue }
            foreach ($line in Get-Content -LiteralPath $file -Encoding UTF8) {
                if ($null -eq $line) { continue }
                if ($line -match $pattern) {
                    $found = $true
                    $value = $Matches[1]
                }
            }
        }
        if (-not $found) { return '' }
        if ($value -match '^"([^"]*)"\s*(?:#.*)?$' -or $value -match '^''([^'']*)''\s*(?:#.*)?$') {
            $value = $Matches[1]
        } else {
            $value = ([string]$value -replace '(?:^|\s)#.*$', '').Trim()
        }
        return ([string]$value).Trim()
    }

    $portText = Get-EnvSetting 'PORT'
    $port = 8000
    if (-not [string]::IsNullOrWhiteSpace($portText)) {
        if ($portText -notmatch '^\d+$' -or -not [int]::TryParse($portText, [ref]$port) -or $port -lt 1 -or $port -gt 65535) {
            throw 'PORT 必须是 1 到 65535 的整数。'
        }
    }
    $env:PORT = [string]$port
    $ports = @($port, 5173) | Sort-Object -Unique
    function Get-StartupListeners {
        @(Get-NetTCPConnection -ErrorAction Stop | Where-Object { $_.State -eq 'Listen' -and $ports -contains $_.LocalPort })
    }
    $taskkill = Join-Path $env:SystemRoot 'System32\taskkill.exe'
    Write-Host "清理启动端口：$($ports -join ', ')"
    foreach ($processId in @(Get-StartupListeners | Select-Object -ExpandProperty OwningProcess -Unique)) {
        & $taskkill /PID $processId /T /F
    }
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        $remaining = @(Get-StartupListeners)
        if ($remaining.Count -eq 0) { break }
        Start-Sleep -Milliseconds 100
    }
    if ($remaining.Count -gt 0) {
        throw "端口仍被占用：$($remaining.LocalPort -join ', ')。请关闭对应程序，或以管理员身份重试。"
    }

    $backend = Join-Path $root 'backend'
    $python = Join-Path $backend '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw "未找到项目虚拟环境 Python：$python"
    }
    Invoke-Step $python @('-c', 'import sys; assert sys.version_info >= (3, 10), sys.version')
    Set-Location -LiteralPath $backend
    Write-Host '安装后端依赖…'
    $pipReady = $false
    try { & $python -m pip --version *> $null; $pipReady = $LASTEXITCODE -eq 0 } catch {}
    if (-not $pipReady) { Invoke-Step $python @('-m', 'ensurepip', '--upgrade') }
    Invoke-Step $python @('-m', 'pip', 'install', '--disable-pip-version-check', '-r', (Join-Path $backend 'requirements.txt'))
    # 优先使用已编译的前端静态文件；没有时才安装依赖并自行编译前端。
    $defaultFrontendDist = [System.IO.Path]::GetFullPath((Join-Path $root 'frontend\dist'))
    $configuredFrontendDist = Get-EnvSetting 'FRONTEND_DIST'
    $resolvedFrontendDist = ''
    if (-not [string]::IsNullOrWhiteSpace($configuredFrontendDist)) {
        try {
            if ([System.IO.Path]::IsPathRooted($configuredFrontendDist)) {
                $absCandidate = [System.IO.Path]::GetFullPath($configuredFrontendDist)
                if (Test-StaticFrontend $absCandidate) {
                    $resolvedFrontendDist = $absCandidate
                }
            } else {
                $backendCandidate = [System.IO.Path]::GetFullPath((Join-Path $backend $configuredFrontendDist))
                $rootCandidate = [System.IO.Path]::GetFullPath((Join-Path $root $configuredFrontendDist))
                if (Test-StaticFrontend $backendCandidate) {
                    $resolvedFrontendDist = $backendCandidate
                } elseif (Test-StaticFrontend $rootCandidate) {
                    $resolvedFrontendDist = $rootCandidate
                }
            }
        } catch {
            $resolvedFrontendDist = ''
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($resolvedFrontendDist)) {
        Write-Host "检测到已编译的前端静态文件（$($resolvedFrontendDist)），直接使用静态文件启动（跳过前端编译）。"
        $env:FRONTEND_DIST = $resolvedFrontendDist
    } elseif (Test-StaticFrontend $defaultFrontendDist) {
        if (-not [string]::IsNullOrWhiteSpace($configuredFrontendDist)) {
            Write-Host "未在 FRONTEND_DIST（$($configuredFrontendDist)）找到已编译的前端静态文件，改用 $($defaultFrontendDist) 启动（跳过前端编译）。"
        } else {
            Write-Host "检测到已编译的前端静态文件（$($defaultFrontendDist)），直接使用静态文件启动（跳过前端编译）。"
        }
        $env:FRONTEND_DIST = $defaultFrontendDist
    } else {
        if (-not [string]::IsNullOrWhiteSpace($configuredFrontendDist)) {
            Write-Host "未在 FRONTEND_DIST（$($configuredFrontendDist)）或 frontend\dist 找到已编译的前端静态文件，开始自行编译前端…"
        } else {
            Write-Host "未找到已编译的前端静态文件（$($defaultFrontendDist)），开始自行编译前端…"
        }
        $nodeCmd = Get-Command node -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $nodeCmd) { throw '请先安装 Node.js 20+。' }
        $npmCmd = Get-Command npm.cmd -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $npmCmd) {
            $npmCmd = Get-Command npm -CommandType Application -ErrorAction SilentlyContinue | Where-Object { $_.Extension -in @('.cmd', '.exe', '.bat') } | Select-Object -First 1
        }
        if (-not $npmCmd) { throw '未找到 npm，请检查 Node.js 安装。' }
        Set-Location -LiteralPath (Join-Path $root 'frontend')
        Write-Host '安装前端依赖…'
        Invoke-Step $npmCmd.Source @('install', '--no-audit', '--no-fund')
        Write-Host '构建前端…'
        Invoke-Step $npmCmd.Source @('run', 'build')
        if (-not (Test-StaticFrontend $defaultFrontendDist)) {
            throw "前端构建完成，但未在 $($defaultFrontendDist) 找到有效的静态文件（index.html 和 assets）。"
        }
        $env:FRONTEND_DIST = $defaultFrontendDist
    }
    Set-Location -LiteralPath $backend
    Write-Host "打开 http://127.0.0.1:$port   默认管理员 admin / admin123   (Ctrl+C 停止)"
    Invoke-Step $python @('-m', 'sheetmate')
    exit 0
} catch {
    Write-Host "启动失败：$($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
