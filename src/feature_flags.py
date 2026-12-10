#!/usr/bin/env python3
"""
功能开关（R2）
=============

本地模式（Windows 单机）只保留四项能力：

1. ``dfu_flash``        — DFU 烧录
2. ``device_search``    — CAN ID / 设备 UUID 搜索、USB ID 搜索
3. ``firmware_flash``   — 固件烧录（含烧写后回读校验）
4. ``config_generator`` — 配置生成器（板卡配置、引脚映射、热区）

远程 / SSH 模式保留全部原有能力，行为与 Linux 版一致 —— 两种模式共用同一套代码，
靠本模块的开关隔离，不改动远程模式的任何既有行为。

设计约定
--------
* 开关只控制「本地模式」，SSH 模式一律放开（``ALL_FEATURES``）。
* 后端用 :func:`feature_enabled` 守卫路由，禁用时返回 409 + ``feature_disabled``，
  前端据此隐藏入口，不留死链、不留空白面板。
* ``firmware_compile`` 在本地模式下默认关闭：Windows 原生没有 arm-none-eabi 工具链，
  打开也编译不了。检测到可用工具链（make + arm-none-eabi-gcc）时自动放开，
  也可在 config.json 用 ``local_features`` 手动覆盖。
"""

import os
import threading

from platform_support import IS_WINDOWS, find_executable

# 全部功能点。路由与前端都引用这些名字。
ALL_FEATURES = (
    'dfu_flash',
    'device_search',
    'firmware_flash',
    'config_generator',
    'firmware_compile',
    'board_config',
    'firmware_update',
    'resource_monitor',
    'service_control',
    'camera',
    'backup_restore',
    'can_interface_config',
    'klipper_parser',
    'notifications',
)

# R2：本地模式保留的四项能力。
LOCAL_MODE_FEATURES = frozenset({
    'dfu_flash',
    'device_search',
    'firmware_flash',
    'config_generator',
    # 通知中心是全局 UI 元素（烧录结果提示），不属于被裁剪的「模块」。
    'notifications',
})

# R2 明确要求在本地模式移除/隐藏的模块，列出来便于审查与测试断言。
LOCAL_MODE_REMOVED_FEATURES = frozenset({
    'resource_monitor',
    'service_control',
    'camera',
    'backup_restore',
    'can_interface_config',
    'firmware_update',
    'klipper_parser',
    'board_config',
    'firmware_compile',
})

_toolchain_lock = threading.Lock()
_toolchain_cache = None


def _detect_local_toolchain():
    """本机是否具备编译 Klipper 固件的最小工具链。"""
    global _toolchain_cache
    with _toolchain_lock:
        if _toolchain_cache is not None:
            return _toolchain_cache
        make = find_executable('make') or find_executable('mingw32-make')
        gcc = find_executable('arm-none-eabi-gcc')
        _toolchain_cache = bool(make and gcc)
        return _toolchain_cache


def reset_toolchain_cache():
    """测试与「刷新环境」用。"""
    global _toolchain_cache
    with _toolchain_lock:
        _toolchain_cache = None


def _config_overrides(config):
    """读取 config.json 的 ``local_features`` 覆盖项。

    形如 ``{"firmware_compile": true, "backup_restore": false}``。
    只接受已知功能名，未知键忽略，避免配置写错后出现无法解释的行为。
    """
    raw = (config or {}).get('local_features') or {}
    if not isinstance(raw, dict):
        return {}
    return {k: bool(v) for k, v in raw.items() if k in ALL_FEATURES}


def local_features(config=None):
    """当前本地模式实际启用的功能集合。"""
    enabled = set(LOCAL_MODE_FEATURES)

    # 本地模式检测到工具链时放开编译，让「编译 → 烧录」在本机也能跑通。
    if _detect_local_toolchain():
        enabled.add('firmware_compile')

    if os.environ.get('FIRMWARE_TOOL_LOCAL_COMPILE', '').strip().lower() in ('1', 'true', 'yes'):
        enabled.add('firmware_compile')

    for name, value in _config_overrides(config).items():
        if value:
            enabled.add(name)
        else:
            enabled.discard(name)
    return enabled


def active_features(config=None, ssh_mode=None):
    """当前连接模式下启用的功能集合。"""
    if ssh_mode is None:
        try:
            from ssh_manager import is_ssh_mode
            ssh_mode = is_ssh_mode()
        except Exception:
            ssh_mode = False
    if ssh_mode:
        return set(ALL_FEATURES)
    return local_features(config)


def feature_enabled(name, config=None, ssh_mode=None):
    """某功能在当前模式下是否可用。未知功能名按启用处理（不误伤新代码）。"""
    if name not in ALL_FEATURES:
        return True
    return name in active_features(config, ssh_mode)


def feature_state(config=None, ssh_mode=None):
    """给前端的完整开关状态。"""
    if ssh_mode is None:
        try:
            from ssh_manager import is_ssh_mode
            ssh_mode = is_ssh_mode()
        except Exception:
            ssh_mode = False
    enabled = active_features(config, ssh_mode)
    return {
        'mode': 'ssh' if ssh_mode else 'local',
        'platform': 'windows' if IS_WINDOWS else 'posix',
        'features': {name: (name in enabled) for name in ALL_FEATURES},
        'local_toolchain': _detect_local_toolchain(),
    }
