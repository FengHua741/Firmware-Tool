<#
.SYNOPSIS
    Firmware-Tool Windows 一键打包脚本（R1 交付物 2）

.DESCRIPTION
    在 Windows 上把源码打成免安装绿色目录，目标机器无需安装 Python。

    流程：
      1. 检查 Python 3.10+ 与架构（x64）
      2. 建立独立虚拟环境 .venv-build（不污染系统 Python）
      3. 安装运行依赖与 PyInstaller
      4. 可选：下载随包外部工具（dfu-util / rp2040_flash）
      5. 运行测试（可用 -SkipTests 跳过）
      6. PyInstaller 打包 → dist\Firmware-Tool\
      7. 可选：打成 zip 便于分发

.PARAMETER SkipTests
    跳过打包前的测试。

.PARAMETER SkipTools
    跳过下载外部工具（DFU 会退回内置 pyusb 实现）。

.PARAMETER Zip
    打包完成后额外产出 dist\Firmware-Tool-<版本>-win64.zip。

.PARAMETER Clean
    打包前清掉 build/ 与 dist/。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1 -Zip

.NOTES
    产物位置：dist\Firmware-Tool\Firmware-Tool.exe（双击即用）
    用户运行时数据在 %LOCALAPPDATA%\Firmware-Tool，升级覆盖程序目录不会丢配置。
#>

[CmdletBinding()]
param(
    [switch]$SkipTests,
    [switch]$SkipTools,
    [switch]$Zip,
    [switch]$Clean
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvDir     = Join-Path $ProjectRoot '.venv-build'
$VenvPython  = Join-Path $VenvDir 'Scripts\python.exe'
$DistDir     = Join-Path $ProjectRoot 'dist'
$BuildDir    = Join-Path $ProjectRoot 'build'
$SpecFile    = Join-Path $ProjectRoot 'packaging\firmware-tool.spec'

function Write-Step([string]$Message) {
    Write-Host ''
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-Ok([string]$Message) {
    Write-Host "    [OK] $Message" -ForegroundColor Green
}

function Write-Warn([string]$Message) {
    Write-Host "    [!]  $Message" -ForegroundColor Yellow
}

function Invoke-Checked([string]$Exe, [string[]]$Arguments, [string]$What) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$What 失败（退出码 $LASTEXITCODE）"
    }
}

# ---------------------------------------------------------------- 环境检查
Write-Step '检查 Python 环境'

$pythonCmd = $null
foreach ($candidate in @('python', 'python3', 'py')) {
    $found = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($found) { $pythonCmd = $found.Source; break }
}
if (-not $pythonCmd) {
    throw '未找到 Python。请先安装 Python 3.10 及以上版本（勾选 Add to PATH）：https://www.python.org/downloads/windows/'
}

$versionText = & $pythonCmd -c "import sys; print('%d.%d' % sys.version_info[:2])"
$bitness     = & $pythonCmd -c "import struct; print(struct.calcsize('P') * 8)"
Write-Ok "Python $versionText ($bitness-bit) @ $pythonCmd"

$versionParts = $versionText.Split('.')
if ([int]$versionParts[0] -lt 3 -or ([int]$versionParts[0] -eq 3 -and [int]$versionParts[1] -lt 10)) {
    throw "Python 版本过低（$versionText），需要 3.10 及以上"
}
if ($bitness -ne '64') {
    Write-Warn "当前是 $bitness 位 Python，产物也会是 $bitness 位；交付 Windows x64 请改用 64 位 Python"
}

# ---------------------------------------------------------------- 清理
if ($Clean) {
    Write-Step '清理旧的构建产物'
    foreach ($dir in @($BuildDir, $DistDir)) {
        if (Test-Path $dir) {
            Remove-Item -Recurse -Force $dir
            Write-Ok "已删除 $dir"
        }
    }
}

# ---------------------------------------------------------------- 虚拟环境
Write-Step '准备构建用虚拟环境'
if (-not (Test-Path $VenvPython)) {
    Invoke-Checked $pythonCmd @('-m', 'venv', $VenvDir) '创建虚拟环境'
    Write-Ok "已创建 $VenvDir"
} else {
    Write-Ok "复用已有虚拟环境 $VenvDir"
}

Write-Step '安装依赖'
Invoke-Checked $VenvPython @('-m', 'pip', 'install', '--upgrade', 'pip', '--quiet') '升级 pip'
Invoke-Checked $VenvPython @('-m', 'pip', 'install', '-r',
    (Join-Path $ProjectRoot 'requirements.txt'), '--quiet') '安装运行依赖'
Invoke-Checked $VenvPython @('-m', 'pip', 'install', '-r',
    (Join-Path $ProjectRoot 'requirements-windows.txt'), '--quiet') '安装 Windows 平台依赖'
Invoke-Checked $VenvPython @('-m', 'pip', 'install', 'pyinstaller>=6.0', '--quiet') '安装 PyInstaller'
Write-Ok '依赖安装完成'

# ---------------------------------------------------------------- 外部工具
if (-not $SkipTools) {
    Write-Step '准备随包外部工具（dfu-util / rp2040_flash）'
    $fetchScript = Join-Path $PSScriptRoot 'fetch_tools.ps1'
    if (Test-Path $fetchScript) {
        try {
            & $fetchScript
            Write-Ok '外部工具已就位'
        } catch {
            Write-Warn "下载外部工具失败：$($_.Exception.Message)"
            Write-Warn 'DFU 将退回内置 pyusb 实现（需用 Zadig 安装 WinUSB 驱动）'
        }
    } else {
        Write-Warn "找不到 $fetchScript，跳过"
    }
} else {
    Write-Step '按参数跳过外部工具下载'
}

# ---------------------------------------------------------------- 测试
if (-not $SkipTests) {
    Write-Step '运行测试'
    Invoke-Checked $VenvPython @('-m', 'pip', 'install', 'pytest', '--quiet') '安装 pytest'
    & $VenvPython -m pytest (Join-Path $ProjectRoot 'tests') -q
    if ($LASTEXITCODE -ne 0) {
        throw '测试未通过，已中止打包（确认无妨可加 -SkipTests）'
    }
    Write-Ok '测试通过'

    Write-Step '检查语言包一致性'
    & $VenvPython (Join-Path $PSScriptRoot 'i18n_check.py')
    if ($LASTEXITCODE -ne 0) { throw '语言包存在缺键或占位符不一致' }
    Write-Ok '语言包一致'
} else {
    Write-Step '按参数跳过测试'
}

# ---------------------------------------------------------------- 打包
Write-Step 'PyInstaller 打包'
Push-Location $ProjectRoot
try {
    Invoke-Checked $VenvPython @('-m', 'PyInstaller', $SpecFile, '--noconfirm',
                                 '--log-level', 'WARN') 'PyInstaller 打包'
} finally {
    Pop-Location
}

$outputDir = Join-Path $DistDir 'Firmware-Tool'
$outputExe = Join-Path $outputDir 'Firmware-Tool.exe'
if (-not (Test-Path $outputExe)) {
    throw "打包结束但未找到产物：$outputExe"
}
$sizeMb = [math]::Round(((Get-ChildItem $outputDir -Recurse -File |
    Measure-Object -Property Length -Sum).Sum / 1MB), 1)
Write-Ok "产物已生成：$outputDir（$sizeMb MB）"

# 附一份使用说明到产物目录，方便直接分发
$readmeTarget = Join-Path $outputDir '使用说明.txt'
@"
Firmware-Tool（Windows 版）

启动
  双击 Firmware-Tool.exe，程序会在后台启动 Web 服务并自动打开默认浏览器。
  控制台窗口里会显示「本机地址」和「局域网地址」。关闭该窗口即退出服务。

局域网访问
  默认只有本机可以访问。需要用手机或同事的电脑访问时，
  打开页面的「系统设置 → 访问方式 → 局域网访问」开关，
  然后用窗口里显示的局域网地址访问。注意该开关不带登录认证，请只在可信网络中开启。

端口
  默认端口 9999；被占用时会自动改用下一个空闲端口，实际地址见控制台窗口。

数据位置
  配置、日志、SSH 凭据、通知都在：%LOCALAPPDATA%\Firmware-Tool
  升级时直接覆盖本目录即可，不会丢配置。

卸载
  删除本目录即可。如需同时清理个人数据，再删除上面那个 %LOCALAPPDATA%\Firmware-Tool 目录。
"@ | Set-Content -Path $readmeTarget -Encoding UTF8
Write-Ok "已写入 $readmeTarget"

# ---------------------------------------------------------------- 打 zip
if ($Zip) {
    Write-Step '打包为 zip'
    $version = 'dev'
    $changelog = Join-Path $ProjectRoot 'CHANGELOG.md'
    if (Test-Path $changelog) {
        $match = Select-String -Path $changelog -Pattern '^##\s*\[?v?([0-9]+\.[0-9]+\.[0-9]+)' |
            Select-Object -First 1
        if ($match) { $version = $match.Matches[0].Groups[1].Value }
    }
    $zipPath = Join-Path $DistDir "Firmware-Tool-$version-win64.zip"
    if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
    Compress-Archive -Path $outputDir -DestinationPath $zipPath
    Write-Ok "已生成 $zipPath"
}

Write-Host ''
Write-Host '打包完成。' -ForegroundColor Green
Write-Host "  运行： $outputExe" -ForegroundColor Green
Write-Host ''
