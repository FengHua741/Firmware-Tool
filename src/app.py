#!/usr/bin/env python3
"""
Firmware-Tool 主入口
Flask 应用初始化 + 蓝图注册 + 启动

交付产物的正式入口是仓库根目录的 ``launcher.py``（双击即起、自动开浏览器、
局域网开关、托盘）。本文件保留直接运行能力，便于开发调试：

    python src/app.py
"""

import os
import sys

# 确保 src 目录在 Python 路径中
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from shared import app, config, logger, BASE_DIR, PORT

# 导入蓝图
from routes_system import system_bp
from routes_firmware import firmware_bp
from routes_config import board_config_bp
from routes_settings import settings_bp
from routes_klipper import klipper_bp
from routes_update import firmware_update_bp
from routes_tools import tools_bp
from routes_backup import backup_bp
from routes_notifications import notifications_bp
from routes_firmware_history import firmware_history_bp
from routes_meta import meta_bp

# 注册蓝图
app.register_blueprint(system_bp)
app.register_blueprint(firmware_bp)
app.register_blueprint(board_config_bp)
app.register_blueprint(settings_bp)
app.register_blueprint(klipper_bp)
app.register_blueprint(firmware_update_bp)
app.register_blueprint(tools_bp)
app.register_blueprint(backup_bp)
app.register_blueprint(notifications_bp)
app.register_blueprint(firmware_history_bp)
app.register_blueprint(meta_bp)


def run_standalone():
    """开发用启动方式：优先 waitress，没装则退回 Flask 内置服务器。"""
    os.chdir(BASE_DIR)
    lan_access = bool(config.get('lan_access', False))
    bind_host = (os.environ.get('FIRMWARE_TOOL_HOST')
                 or ('0.0.0.0' if lan_access else config.get('bind_host', '127.0.0.1')))
    try:
        from server_control import ServerController, set_controller
        controller = set_controller(ServerController(app))
        host, port = controller.start(
            lan_access=(bind_host == '0.0.0.0'),
            preferred_port=config.get('port', PORT))
        snapshot = controller.addresses()
        logger.info(f'Firmware-Tool 启动在 {host}:{port}')
        print(f'本机地址: {snapshot["local"]}')
        for url in snapshot['lan']:
            print(f'局域网地址: {url}')
        try:
            while controller.is_running():
                import time
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            controller.stop()
    except ImportError:
        logger.warning('waitress 未安装，退回 Flask 内置服务器（仅供调试）')
        logger.info(f'Firmware-Tool 启动在 {bind_host}:{PORT}')
        app.run(host=bind_host, port=PORT, debug=False, threaded=True)


if __name__ == '__main__':
    run_standalone()
