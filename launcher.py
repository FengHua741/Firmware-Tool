#!/usr/bin/env python3
"""
Firmware-Tool Windows 启动器（R6）
=================================

双击即用：后台启动本地 Web 服务 → 自动打开默认浏览器 → 窗口/托盘显示地址。
不需要桌面 GUI，不需要先装 Python（打包产物自带运行时）。

行为
----
* 端口被占用时自动改用空闲端口，并提示实际地址（不会启动失败）。
* 「局域网访问」开关默认关闭，只监听 ``127.0.0.1``；在页面里打开后监听
  ``0.0.0.0``，同局域网的手机 / 同事电脑可访问（按需求不做登录认证）。
* 控制台显示「本机地址」与「局域网地址」；装了 pystray 时额外提供托盘菜单
  （打开页面 / 复制地址 / 局域网开关 / 退出）。
* 关闭控制台窗口即退出服务；托盘模式下关掉浏览器不会退出。

用法
----
    python launcher.py                # 正常启动
    python launcher.py --no-browser   # 不自动打开浏览器
    python launcher.py --lan          # 本次启动即开启局域网访问
    python launcher.py --port 8080    # 指定首选端口
    python launcher.py --no-tray      # 不使用托盘图标
"""

import argparse
import os
import signal
import sys
import threading
import time

# 让 src/ 可导入（源码运行与打包运行都成立）
_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (os.path.join(_HERE, 'src'), _HERE):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

BANNER_WIDTH = 64


def _print_banner(lines):
    print('')
    print('=' * BANNER_WIDTH)
    for line in lines:
        print(line)
    print('=' * BANNER_WIDTH)
    print('')
    sys.stdout.flush()


def _format_addresses(snapshot, lang_texts):
    lines = [lang_texts['title']]
    lines.append(f'  {lang_texts["local"]}: {snapshot["local"]}')
    if snapshot['lan_enabled']:
        if snapshot['lan']:
            for index, url in enumerate(snapshot['lan']):
                label = lang_texts['lan'] if index == 0 else ' ' * len(lang_texts['lan'])
                lines.append(f'  {label}: {url}')
        else:
            lines.append(f'  {lang_texts["lan"]}: {lang_texts["lan_no_address"]}')
    else:
        lines.append(f'  {lang_texts["lan"]}: {lang_texts["lan_disabled"]}')
    lines.append('')
    lines.append(f'  {lang_texts["quit_hint"]}')
    return lines


def _launcher_texts():
    """启动器文案也走语言包（R5）。"""
    try:
        from i18n import translate, set_language
        import shared
        set_language(shared.config.get('language') or 'zh-CN')
        return {
            'title': translate('launcher.title'),
            'local': translate('launcher.local_address'),
            'lan': translate('launcher.lan_address'),
            'lan_disabled': translate('launcher.lan_disabled'),
            'lan_no_address': translate('launcher.lan_no_address'),
            'quit_hint': translate('launcher.quit_hint'),
            'starting': translate('launcher.starting'),
            'browser_failed': translate('launcher.browser_failed'),
            'tray_open': translate('launcher.tray_open'),
            'tray_copy': translate('launcher.tray_copy'),
            'tray_lan': translate('launcher.tray_lan'),
            'tray_quit': translate('launcher.tray_quit'),
            'port_changed': translate('launcher.port_changed'),
        }
    except Exception:
        return {
            'title': 'Firmware-Tool 已启动',
            'local': '本机地址',
            'lan': '局域网地址',
            'lan_disabled': '已关闭（可在「系统设置 → 连接模式」开启）',
            'lan_no_address': '已开启，但未检测到局域网 IP',
            'quit_hint': '按 Ctrl+C 或关闭本窗口即退出服务',
            'starting': '正在启动 Firmware-Tool…',
            'browser_failed': '未能自动打开浏览器，请手动访问上面的地址',
            'tray_open': '打开页面',
            'tray_copy': '复制本机地址',
            'tray_lan': '局域网访问',
            'tray_quit': '退出',
            'port_changed': '首选端口被占用，已自动改用新端口',
        }


def _build_tray(controller, texts, stop_event):
    """创建托盘图标；pystray / Pillow 缺失时返回 None（降级为纯控制台）。"""
    try:
        import pystray
        from PIL import Image, ImageDraw
    except Exception:
        return None

    def _icon_image():
        image = Image.new('RGB', (64, 64), (26, 32, 44))
        draw = ImageDraw.Draw(image)
        draw.rectangle((14, 20, 50, 44), fill=(66, 153, 225))
        draw.rectangle((22, 12, 42, 20), fill=(99, 179, 237))
        draw.rectangle((26, 44, 38, 54), fill=(99, 179, 237))
        return image

    def _open(_icon=None, _item=None):
        from platform_support import open_browser
        open_browser(controller.addresses()['local'])

    def _copy(_icon=None, _item=None):
        url = controller.addresses()['local']
        try:
            import subprocess
            from platform_support import IS_WINDOWS, subprocess_kwargs
            if IS_WINDOWS:
                subprocess.run(['clip'], input=url.encode('utf-16-le'),
                               **subprocess_kwargs(check=False))
        except Exception:
            pass

    def _lan_state(_item=None):
        return controller.lan_enabled

    def _toggle_lan(_icon=None, _item=None):
        import shared
        new_state = not controller.lan_enabled
        shared.config['lan_access'] = new_state
        shared.config['bind_host'] = '0.0.0.0' if new_state else '127.0.0.1'
        shared.save_config(shared.config)
        controller.set_lan_access(new_state)

    def _quit(icon=None, _item=None):
        stop_event.set()
        if icon is not None:
            icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem(texts['tray_open'], _open, default=True),
        pystray.MenuItem(texts['tray_copy'], _copy),
        pystray.MenuItem(texts['tray_lan'], _toggle_lan, checked=_lan_state),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(texts['tray_quit'], _quit),
    )
    icon = pystray.Icon('firmware-tool', _icon_image(), 'Firmware-Tool', menu)

    def _refresh(snapshot):
        try:
            icon.title = f'Firmware-Tool — {snapshot["local"]}'
        except Exception:
            pass

    controller.on_change(_refresh)
    return icon


def main(argv=None):
    parser = argparse.ArgumentParser(description='Firmware-Tool 启动器')
    parser.add_argument('--port', type=int, default=None, help='首选端口')
    parser.add_argument('--lan', action='store_true',
                        help='本次启动即开启局域网访问（监听 0.0.0.0）')
    parser.add_argument('--no-lan', action='store_true',
                        help='本次启动强制只监听 127.0.0.1')
    parser.add_argument('--no-browser', action='store_true', help='不自动打开浏览器')
    parser.add_argument('--no-tray', action='store_true', help='不使用托盘图标')
    args = parser.parse_args(argv)

    texts = _launcher_texts()
    print(texts['starting'])
    sys.stdout.flush()

    # 导入会初始化 Flask app 与全部蓝图
    import shared
    import app as app_module  # noqa: F401  —— 注册蓝图的副作用
    from server_control import ServerController, set_controller
    from platform_support import open_browser

    config = shared.config

    lan_access = bool(config.get('lan_access', False))
    if args.lan:
        lan_access = True
    if args.no_lan:
        lan_access = False
    preferred_port = args.port or config.get('port', 9999)

    controller = ServerController(shared.app)
    set_controller(controller)
    host, port = controller.start(lan_access=lan_access,
                                  preferred_port=preferred_port)

    # 端口被占用时提示实际地址（R6 第 3 条验收）。
    # 这里只更新内存中的 PORT，不写回 config.json —— 用户配置的首选端口应保持不变，
    # 下次启动若该端口已空闲就会回到首选端口（否则多开一次就被永久改掉）。
    if port != preferred_port:
        print(f'{texts["port_changed"]}: {preferred_port} → {port}')
        shared.PORT = port
    # 同步 bind_host，让设置页显示的状态与实际监听一致
    if config.get('bind_host') != host or config.get('lan_access') != lan_access:
        config['bind_host'] = host
        config['lan_access'] = lan_access
        shared.save_config(config)

    snapshot = controller.addresses()
    _print_banner(_format_addresses(snapshot, texts))

    if not args.no_browser and config.get('auto_open_browser', True):
        if not open_browser(snapshot['local']):
            print(texts['browser_failed'])

    stop_event = threading.Event()

    def _handle_signal(_signum, _frame):
        stop_event.set()

    for sig_name in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                pass

    icon = None
    if not args.no_tray and config.get('tray_icon', True):
        try:
            icon = _build_tray(controller, texts, stop_event)
        except (PermissionError, OSError) as exc:
            print(f'无法创建托盘，继续使用控制台模式: {exc}')
            icon = None

    def _console_wait():
        # 切换「局域网访问」时服务会原地重绑，期间 is_running() 短暂为 False。
        # 必须排除这种情况，否则用户一拨开关程序就退出了。
        missing_checks = 0
        while not stop_event.is_set():
            stop_event.wait(0.5)
            if controller.is_running() or controller.is_rebinding:
                missing_checks = 0
                continue
            missing_checks += 1
            if missing_checks >= 6:      # 连续 3 秒确实没在跑
                print('Web 服务已停止')
                break

    try:
        if icon is not None:
            # pystray 的事件循环必须在主线程；服务已在后台线程里跑
            waiter = threading.Thread(
                target=lambda: (stop_event.wait(), icon.stop()),
                daemon=True, name='tray-waiter')
            waiter.start()
            try:
                icon.run()
            except (PermissionError, OSError) as exc:
                # 安全策略/会话限制可能禁止创建托盘窗口，降级为纯控制台模式，
                # Web 服务继续运行，不能让双击启动直接闪退
                print(f'无法启动托盘，继续使用控制台模式: {exc}')
                try:
                    icon.stop()
                except Exception:
                    pass
                _console_wait()
        else:
            _console_wait()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        controller.stop()
        print('Firmware-Tool 已退出')
    return 0


if __name__ == '__main__':
    sys.exit(main())
