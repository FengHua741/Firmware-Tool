# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller 打包描述（R1 交付物 2：一键打包）
===========================================

产出：``dist/Firmware-Tool/``（免安装绿色目录），其中 ``Firmware-Tool.exe``
双击即起服务并自动打开浏览器，目标机器**不需要装 Python**。

打包进去的内容：
  * 代码（src/ + launcher.py）
  * 静态资源 static/（含 i18n 语言包）
  * 数据 data/（板卡索引、机型预设、Mainsail 基准、config.example.json）
  * 板卡与 BL 固件 board_configs/
  * 外部工具 tools/（dfu-util / rp2040_flash 等，若存在；见 tools/README.md）

不打包进去的：用户运行时数据（配置、日志、凭据、通知）—— 这些放在
``%LOCALAPPDATA%\\Firmware-Tool``，升级覆盖程序目录不会丢。

用法::

    pyinstaller packaging/firmware-tool.spec --noconfirm
"""

import os
import sys

from PyInstaller.utils.hooks import collect_submodules

# spec 文件执行时 __file__ 不一定可用，用 SPECPATH（PyInstaller 注入）
PROJECT_ROOT = os.path.abspath(os.path.join(SPECPATH, '..'))  # noqa: F821

block_cipher = None


def _tree(relative, optional=False):
    """把目录整体打进产物，保持相对路径不变。"""
    source = os.path.join(PROJECT_ROOT, relative)
    if not os.path.isdir(source):
        if optional:
            return []
        raise SystemExit(f'打包所需目录不存在: {source}')
    return [(source, relative)]


datas = []
datas += _tree('static')
datas += _tree('data')
datas += _tree('board_configs')
# tools/ 需要用户先运行 scripts/fetch_tools.ps1 下载；没有也能打包
# （DFU 会退回内置 pyusb 实现）
datas += _tree('tools', optional=True)

# CAN 扫描由外部系统 Python 以文件方式启动，必须作为数据文件带上
# （src 其余模块已编进 PYZ，唯独这个脚本不能只存在于 PYZ 里）
_canbus_script = os.path.join(PROJECT_ROOT, 'src', 'canbus_query.py')
if os.path.isfile(_canbus_script):
    datas.append((_canbus_script, 'src'))

# 这些模块是运行时按名字导入的，PyInstaller 静态分析发现不了
hiddenimports = [
    'waitress',
    'waitress.server',
    'flask_sock',
    'simple_websocket',
    'wsproto',
    'serial',
    'serial.tools',
    'serial.tools.list_ports',
    'usb',
    'usb.core',
    'usb.util',
    'usb.backend.libusb1',
    'can',
    'can.interfaces',
    'psutil',
    'paramiko',
    'cryptography',
    'requests',
    'pystray',
    'PIL',
    'PIL.Image',
    'PIL.ImageDraw',
    # pkg_resources 的运行时钩子需要 platformdirs / jaraco，
    # 静态分析抓不到；缺了会在启动时直接崩在 pyi_rth_pkgres 上。
    'platformdirs',
    'jaraco.text',
    'jaraco.functools',
    'jaraco.context',
    'more_itertools',
]
# python-can 的各适配器后端是按配置动态导入的
hiddenimports += collect_submodules('can.interfaces')

# 本项目的后端模块由 app.py 动态导入，统一声明一遍更稳
hiddenimports += [
    'app', 'shared', 'platform_support', 'feature_flags', 'i18n',
    'server_control', 'local_backend', 'dfu_backend', 'canbus_query',
    'ssh_manager', 'websocket_manager', 'board_config_loader',
    'kconfig_can_parser', 'kconfig_source', 'klipper_kconfig_parser',
    'routes_system', 'routes_firmware', 'routes_config', 'routes_settings',
    'routes_klipper', 'routes_update', 'routes_tools', 'routes_backup',
    'routes_notifications', 'routes_firmware_history', 'routes_meta',
]

excludes = [
    # 这些是打包体积大户，本项目用不到
    'tkinter', 'matplotlib', 'numpy', 'scipy', 'pandas',
    'PyQt5', 'PySide2', 'notebook', 'IPython', 'pytest',
]

analysis = Analysis(  # noqa: F821
    [os.path.join(PROJECT_ROOT, 'launcher.py')],
    pathex=[PROJECT_ROOT, os.path.join(PROJECT_ROOT, 'src')],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(analysis.pure, analysis.zipped_data, cipher=block_cipher)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name='Firmware-Tool',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # console=True：保留控制台窗口用于显示「本机地址 / 局域网地址」，
    # 这是 R6 要求的地址提示方式之一；关掉窗口即退出服务。
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=(os.path.join(PROJECT_ROOT, 'packaging', 'firmware-tool.ico')
          if os.path.exists(os.path.join(PROJECT_ROOT, 'packaging', 'firmware-tool.ico'))
          else None),
)

collection = COLLECT(  # noqa: F821
    exe,
    analysis.binaries,
    analysis.zipfiles,
    analysis.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='Firmware-Tool',
)
