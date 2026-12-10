<#
.SYNOPSIS
    下载随包携带的外部工具（dfu-util / libusb / Katapult）

.DESCRIPTION
    这些工具因为许可或体积原因不放进 Git 仓库，由本脚本在打包前下载到 tools\。
    下载失败不致命：
      * 没有 dfu-util → DFU 烧录自动退回内置 pyusb 实现（需 WinUSB 驱动）
      * 没有 Katapult → Katapult 烧录不可用，页面会提示去哪里取

.PARAMETER Force
    即使目标文件已存在也重新下载。

.PARAMETER SkipKatapult
    不克隆 Katapult 源码。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\fetch_tools.ps1
#>

[CmdletBinding()]
param(
    [switch]$Force,
    [switch]$SkipKatapult
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$ToolsDir    = Join-Path $ProjectRoot 'tools'

# dfu-util 官方 Windows 构建。版本写死，避免上游改动导致产物不可复现。
$DfuUtilVersion = '0.11'
$DfuUtilUrl     = "https://dfu-util.sourceforge.net/releases/dfu-util-$DfuUtilVersion-binaries.tar.xz"
$KatapultRepo   = 'https://github.com/Arksine/katapult.git'

New-Item -ItemType Directory -Force -Path $ToolsDir | Out-Null

function Write-Step([string]$Message) { Write-Host "==> $Message" -ForegroundColor Cyan }
function Write-Ok([string]$Message)   { Write-Host "    [OK] $Message" -ForegroundColor Green }
function Write-Warn([string]$Message) { Write-Host "    [!]  $Message" -ForegroundColor Yellow }

# ------------------------------------------------------------------ dfu-util
$dfuExe = Join-Path $ToolsDir 'dfu-util.exe'
if ((Test-Path $dfuExe) -and -not $Force) {
    Write-Ok "dfu-util 已存在：$dfuExe"
} else {
    Write-Step "下载 dfu-util $DfuUtilVersion"
    $temp = Join-Path $env:TEMP "dfu-util-$DfuUtilVersion"
    $archive = "$temp.tar.xz"
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $DfuUtilUrl -OutFile $archive -UseBasicParsing

        if (Test-Path $temp) { Remove-Item -Recurse -Force $temp }
        New-Item -ItemType Directory -Force -Path $temp | Out-Null
        # Windows 10 1803+ 自带 bsdtar，可直接解 .tar.xz
        & tar -xf $archive -C $temp
        if ($LASTEXITCODE -ne 0) { throw 'tar 解压失败（需要 Windows 10 1803 及以上自带的 bsdtar）' }

        $found = Get-ChildItem -Path $temp -Recurse -Filter 'dfu-util.exe' |
            Where-Object { $_.FullName -match 'win64|x64' } | Select-Object -First 1
        if (-not $found) {
            $found = Get-ChildItem -Path $temp -Recurse -Filter 'dfu-util.exe' | Select-Object -First 1
        }
        if (-not $found) { throw '压缩包里没有找到 dfu-util.exe' }

        Copy-Item $found.FullName $dfuExe -Force
        # 同目录的 libusb-1.0.dll 一并带走：pyusb 兜底实现也需要它
        $dll = Get-ChildItem -Path $found.DirectoryName -Filter 'libusb-1.0.dll' -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($dll) {
            Copy-Item $dll.FullName (Join-Path $ToolsDir 'libusb-1.0.dll') -Force
            Write-Ok 'libusb-1.0.dll 已就位'
        }
        Write-Ok "dfu-util 已就位：$dfuExe"
    } catch {
        Write-Warn "下载 dfu-util 失败：$($_.Exception.Message)"
        Write-Warn "可手动从 $DfuUtilUrl 下载，把 dfu-util.exe 与 libusb-1.0.dll 放进 $ToolsDir"
    } finally {
        if (Test-Path $archive) { Remove-Item -Force $archive -ErrorAction SilentlyContinue }
        if (Test-Path $temp) { Remove-Item -Recurse -Force $temp -ErrorAction SilentlyContinue }
    }
}

# ------------------------------------------------------------------ Katapult
if (-not $SkipKatapult) {
    $katapultDir = Join-Path $ToolsDir 'katapult'
    $flashtool = Join-Path $katapultDir 'scripts\flashtool.py'
    if ((Test-Path $flashtool) -and -not $Force) {
        Write-Ok "Katapult 已存在：$katapultDir"
    } else {
        Write-Step '获取 Katapult（提供 flashtool.py，用于 Katapult/CAN 烧录）'
        $git = Get-Command git -ErrorAction SilentlyContinue
        if (-not $git) {
            Write-Warn '未找到 git，跳过 Katapult。可手动 clone 到 tools\katapult，或在页面「路径设置」里指向已有的 Katapult 目录'
        } else {
            try {
                if (Test-Path $katapultDir) { Remove-Item -Recurse -Force $katapultDir }
                & git clone --depth 1 $KatapultRepo $katapultDir 2>&1 | Out-Null
                if ($LASTEXITCODE -ne 0) { throw "git clone 退出码 $LASTEXITCODE" }
                Write-Ok "Katapult 已就位：$katapultDir"
                Write-Host '    提示：Katapult 为 GPLv3，按源码形式随包分发，未与本项目代码混编。' -ForegroundColor DarkGray
            } catch {
                Write-Warn "获取 Katapult 失败：$($_.Exception.Message)"
            }
        }
    }
}

# ------------------------------------------------------- Font Awesome（离线图标）
$VendorDir = Join-Path $ProjectRoot 'static\vendor\fontawesome'
$FaVersion = '6.4.0'
$FaUrl = "https://github.com/FortAwesome/Font-Awesome/releases/download/$FaVersion/fontawesome-free-$FaVersion-web.zip"
$faCss = Join-Path $VendorDir 'css\all.min.css'

if ((Test-Path $faCss) -and -not $Force) {
    Write-Ok "Font Awesome 已存在：$VendorDir"
} else {
    Write-Step "下载 Font Awesome $FaVersion（让离线环境也能显示图标）"
    $zip = Join-Path $env:TEMP "fontawesome-$FaVersion.zip"
    $tmp = Join-Path $env:TEMP "fontawesome-$FaVersion"
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $FaUrl -OutFile $zip -UseBasicParsing
        if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp }
        Expand-Archive -Path $zip -DestinationPath $tmp -Force
        $root = Get-ChildItem -Path $tmp -Directory | Select-Object -First 1
        if (-not $root) { throw '压缩包结构异常' }
        New-Item -ItemType Directory -Force -Path $VendorDir | Out-Null
        Copy-Item (Join-Path $root.FullName 'css') $VendorDir -Recurse -Force
        Copy-Item (Join-Path $root.FullName 'webfonts') $VendorDir -Recurse -Force
        Write-Ok "Font Awesome 已就位：$VendorDir"
    } catch {
        Write-Warn "下载 Font Awesome 失败：$($_.Exception.Message)"
        Write-Warn '页面会自动回退到 cdnjs；离线环境下图标将不显示（不影响功能）'
    } finally {
        if (Test-Path $zip) { Remove-Item -Force $zip -ErrorAction SilentlyContinue }
        if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue }
    }
}

Write-Host ''
Write-Host "tools 目录内容：" -ForegroundColor Cyan
Get-ChildItem $ToolsDir -ErrorAction SilentlyContinue |
    Select-Object Name, Length | Format-Table -AutoSize
