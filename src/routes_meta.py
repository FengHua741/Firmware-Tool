#!/usr/bin/env python3
"""
元信息蓝图
=========

集中提供前端启动时需要的「环境说明」接口：

* ``/api/features``              —— 当前模式下启用的功能开关（R2，前端据此隐藏入口）
* ``/api/i18n/languages``        —— 可用语种清单（R5）
* ``/api/i18n/language``         —— 读取 / 设置界面语言（R5）
* ``/api/server/addresses``      —— 本机地址 + 局域网地址（R6）
* ``/api/server/lan-access``     —— 局域网访问开关（R6）
* ``/api/environment``           —— 平台、后端可用性、工具链检测结果
"""

import threading
import time

from flask import Blueprint, jsonify, request

import feature_flags
import shared
from i18n import (
    available_languages,
    error_payload,
    message_payload,
    normalize_language,
)
from platform_support import (
    IS_WINDOWS,
    find_executable,
    platform_label,
    tools_dir,
)
from shared import config, logger, save_config
from ssh_manager import credentials_storage_info, is_ssh_mode

meta_bp = Blueprint('meta', __name__)


# ==================== 功能开关（R2） ====================

@meta_bp.route('/api/features', methods=['GET'])
def get_features():
    """当前连接模式下启用的功能。

    前端在启动与模式切换后各取一次，按结果隐藏侧边栏入口和页面内的卡片，
    保证本地模式只暴露 R2 规定的四项能力，不留死链和空白面板。
    """
    from server_control import event_transport

    state = feature_flags.feature_state(config)
    state['success'] = True
    state['removed_in_local'] = sorted(feature_flags.LOCAL_MODE_REMOVED_FEATURES)
    # 顺带告知事件总线该用哪条传输，省掉前端盲试 WebSocket 的那轮失败
    state['event_transport'] = event_transport()
    return jsonify(state)


# ==================== 语言（R5） ====================

@meta_bp.route('/api/i18n/languages', methods=['GET'])
def get_languages():
    return jsonify({
        'success': True,
        'languages': available_languages(),
        'current': normalize_language(config.get('language')) or 'zh-CN',
    })


@meta_bp.route('/api/i18n/language', methods=['GET', 'POST'])
def handle_language():
    """读取 / 设置界面语言。

    前端自己也会把选择写进 localStorage（刷新后保持），这里持久化到
    config.json 的作用是：后端返回的提示信息、启动器控制台文案、
    托盘菜单都能用同一种语言。
    """
    if request.method == 'GET':
        return jsonify({
            'success': True,
            'language': normalize_language(config.get('language')) or 'zh-CN',
        })

    data = request.get_json(silent=True) or {}
    language = normalize_language(data.get('language'))
    if not language:
        return jsonify(error_payload('err.unsupported_language',
                                     language=data.get('language', ''))), 400
    config['language'] = language
    if not save_config(config):
        return jsonify(error_payload('err.save_config_failed')), 500
    payload = message_payload('msg.settings_saved', lang=language)
    payload['language'] = language
    return jsonify(payload)


# ==================== 服务地址与局域网开关（R6） ====================

def _controller():
    from server_control import get_controller
    return get_controller()


def _fallback_addresses():
    """没有通过 launcher 启动时（例如开发期 flask run）的地址信息。"""
    from server_control import local_ip_addresses
    port = config.get('port', 9999)
    lan_enabled = bool(config.get('lan_access', False)) or \
        config.get('bind_host') == '0.0.0.0'
    return {
        'local': f'http://127.0.0.1:{port}',
        'lan': [f'http://{item["ip"]}:{port}' for item in local_ip_addresses()]
        if lan_enabled else [],
        'lan_enabled': lan_enabled,
        'host': config.get('bind_host', '127.0.0.1'),
        'port': port,
        'running': True,
        'managed': False,
    }


@meta_bp.route('/api/server/addresses', methods=['GET'])
def get_server_addresses():
    controller = _controller()
    if controller is None:
        payload = _fallback_addresses()
    else:
        payload = controller.addresses()
        payload['managed'] = True
    payload['success'] = True
    return jsonify(payload)


@meta_bp.route('/api/server/lan-access', methods=['GET', 'POST'])
def handle_lan_access():
    """局域网访问开关。

    打开 → 监听 ``0.0.0.0``，同局域网设备可访问（按需求不做登录认证）；
    关闭 → 仅监听 ``127.0.0.1``（默认）。

    重绑在后台延迟执行：当前这条 HTTP 响应要先发出去，否则调用方会看到
    连接被切断而不是成功结果。页面在收到响应后按返回的新地址继续访问。
    """
    controller = _controller()

    if request.method == 'GET':
        enabled = controller.lan_enabled if controller else \
            bool(config.get('lan_access', False))
        return jsonify({'success': True, 'lan_access': enabled,
                        'requires_restart': controller is None})

    data = request.get_json(silent=True) or {}
    if 'enabled' not in data and 'lan_access' not in data:
        return jsonify(error_payload('err.missing_parameter', name='enabled')), 400
    enabled = bool(data.get('enabled', data.get('lan_access')))

    config['lan_access'] = enabled
    config['bind_host'] = '0.0.0.0' if enabled else '127.0.0.1'
    if not save_config(config):
        return jsonify(error_payload('err.save_config_failed')), 500

    if controller is None:
        # 非 launcher 启动（开发模式）：配置已保存，重启后生效
        payload = message_payload('msg.lan_access_saved_restart_required')
        payload.update(_fallback_addresses())
        payload['lan_access'] = enabled
        payload['requires_restart'] = True
        return jsonify(payload)

    port = controller.port or config.get('port', 9999)
    from server_control import local_ip_addresses
    expected = {
        'local': f'http://127.0.0.1:{port}',
        'lan': [f'http://{item["ip"]}:{port}' for item in local_ip_addresses()]
        if enabled else [],
        'lan_enabled': enabled,
        'port': port,
    }

    def _rebind():
        time.sleep(0.8)  # 让本次响应先完整发出
        try:
            snapshot = controller.set_lan_access(enabled, preferred_port=port)
            logger.info(f'局域网访问已{"开启" if enabled else "关闭"}，'
                        f'当前监听 {snapshot["host"]}:{snapshot["port"]}')
            # 只更新内存端口；不改用户配置的首选端口
            if snapshot['port'] != port:
                shared.PORT = snapshot['port']
            try:
                from websocket_manager import broadcast
                broadcast('server_rebound', snapshot)
            except Exception:
                pass
        except Exception as exc:
            logger.error(f'切换局域网访问失败: {exc}')

    threading.Thread(target=_rebind, daemon=True, name='lan-rebind').start()

    payload = message_payload(
        'msg.lan_access_enabled' if enabled else 'msg.lan_access_disabled')
    payload.update(expected)
    payload['lan_access'] = enabled
    payload['requires_restart'] = False
    return jsonify(payload)


# ==================== 环境自检 ====================

@meta_bp.route('/api/environment', methods=['GET'])
def get_environment():
    """平台与依赖自检：本地模式四项能力各自是否具备运行条件。

    页面用它在功能不可用时给出「缺什么、怎么装」的明确提示，
    而不是等到点了烧录才失败。
    """
    import dfu_backend
    import local_backend

    serial_ok, serial_error = True, ''
    try:
        local_backend.list_serial_devices()
    except local_backend.LocalBackendError as exc:
        serial_ok, serial_error = False, exc.message

    dfu_backends = dfu_backend.available_backends()
    can_ok = local_backend.can_available()

    payload = {
        'success': True,
        'platform': platform_label(),
        'is_windows': IS_WINDOWS,
        'mode': 'ssh' if is_ssh_mode() else 'local',
        'tools_dir': tools_dir(),
        'capabilities': {
            'serial': {'available': serial_ok, 'error': serial_error,
                       'requires': 'pyserial'},
            'dfu': {'available': bool(dfu_backends), 'backends': dfu_backends,
                    'requires': 'dfu-util 或 pyusb + WinUSB 驱动'},
            'can': {'available': can_ok, 'requires': 'python-can + CAN 适配器',
                    'adapters': local_backend.detect_can_adapters(
                        config.get('can_adapters') or ())},
            'uf2': {'available': True, 'requires': 'RP2040/RP2350 进入 BOOTSEL'},
        },
        'external_tools': {
            name: find_executable(name)
            for name in ('dfu-util', 'rp2040_flash', 'make', 'arm-none-eabi-gcc', 'python')
        },
        'toolchain_for_local_compile': feature_flags._detect_local_toolchain(),
        'credentials': credentials_storage_info(),
    }
    return jsonify(payload)
