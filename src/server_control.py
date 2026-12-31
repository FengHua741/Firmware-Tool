#!/usr/bin/env python3
"""
Web 服务控制器（R6）
===================

职责：

* **端口自动让位**：配置端口被占用时自动改用下一个空闲端口，不允许启动失败；
* **局域网访问开关**：开 → 监听 ``0.0.0.0``；关 → 只监听 ``127.0.0.1``（默认关）。
  切换时**原地重绑**，不需要用户重启程序；
* **地址上报**：给出「本机地址」与「局域网地址」，供控制台 / 托盘 / 页面显示。

用 waitress 作为 WSGI 服务器：Flask 自带的开发服务器在 Windows 上并发表现差，
且不该用于交付产物。waitress 是纯 Python、跨平台、无需编译。
"""

import logging
import socket
import threading
import time

logger = logging.getLogger(__name__)

LOOPBACK_HOST = '127.0.0.1'
ALL_INTERFACES = '0.0.0.0'

# waitress 不支持 WebSocket 协议升级（握手会 500）。由本模块接管服务时，
# 把可用的事件传输标记成 SSE，前端据此直接走 SSE，不去盲试 WebSocket
# 而在控制台刷一串握手失败。
WEBSOCKET_SUPPORTED = True


def event_transport():
    """当前可用的事件总线传输：'websocket' 或 'sse'。"""
    return 'websocket' if WEBSOCKET_SUPPORTED else 'sse'

# 端口让位：从配置端口开始往后找这么多个
PORT_SCAN_RANGE = 25


def port_available(host, port):
    """该 host:port 当前是否可绑定。"""
    family = socket.AF_INET6 if ':' in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        # Windows 的 SO_REUSEADDR 允许绑定已被其他进程监听的端口。
        # 探测要用独占绑定，否则会把被占用的端口判为空闲。
        exclusive = getattr(socket, 'SO_EXCLUSIVEADDRUSE', None)
        option = exclusive if exclusive is not None else socket.SO_REUSEADDR
        probe.setsockopt(socket.SOL_SOCKET, option, 1)
        try:
            probe.bind((host, port))
            return True
        except OSError:
            return False


def find_free_port(host, preferred, scan_range=PORT_SCAN_RANGE):
    """返回可用端口：优先用 preferred，被占用则往后找，最后退回系统分配。

    R6 要求「端口被占用时自动改用空闲端口，不得启动失败」。
    """
    try:
        preferred = int(preferred)
    except (TypeError, ValueError):
        preferred = 9999
    if 1 <= preferred <= 65535 and port_available(host, preferred):
        return preferred
    for offset in range(1, scan_range + 1):
        candidate = preferred + offset
        if candidate > 65535:
            break
        if port_available(host, candidate):
            logger.info(f'端口 {preferred} 被占用，自动改用 {candidate}')
            return candidate
    # 全被占：让系统分配一个临时端口
    family = socket.AF_INET6 if ':' in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        candidate = probe.getsockname()[1]
    logger.info(f'端口 {preferred}~{preferred + scan_range} 均被占用，改用系统分配端口 {candidate}')
    return candidate


def local_ip_addresses():
    """本机局域网 IPv4 地址列表（排除回环）。"""
    addresses = []
    try:
        import psutil
        for iface_name, addrs in psutil.net_if_addrs().items():
            for addr in addrs:
                if addr.family != socket.AF_INET:
                    continue
                ip = addr.address
                if ip.startswith('127.') or ip == '0.0.0.0':
                    continue
                if ip.startswith('169.254.'):  # APIPA，没配到地址
                    continue
                addresses.append({'interface': iface_name, 'ip': ip})
    except Exception:
        try:
            hostname = socket.gethostname()
            for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
                ip = info[4][0]
                if not ip.startswith('127.'):
                    addresses.append({'interface': hostname, 'ip': ip})
        except Exception:
            pass
    # 去重
    seen = set()
    unique = []
    for item in addresses:
        if item['ip'] in seen:
            continue
        seen.add(item['ip'])
        unique.append(item)
    return unique


class ServerController:
    """管理 waitress 服务实例的生命周期，支持运行中重绑监听地址。"""

    def __init__(self, app, threads=8):
        self._app = app
        self._threads = threads
        self._server = None
        self._thread = None
        self._host = LOOPBACK_HOST
        self._port = 0
        self._lock = threading.RLock()
        self._listeners = []
        self._rebinding = False

    # ---- 状态 ----

    @property
    def host(self):
        return self._host

    @property
    def port(self):
        return self._port

    @property
    def lan_enabled(self):
        return self._host == ALL_INTERFACES

    def is_running(self):
        return bool(self._thread and self._thread.is_alive())

    @property
    def is_rebinding(self):
        """是否正在重绑监听地址（切换局域网开关的瞬间）。

        这段时间里 is_running() 会短暂为 False —— 启动器必须据此区分
        「正在重绑」和「服务真的停了」，否则一切换开关程序就退出了。
        """
        return self._rebinding

    def addresses(self):
        """本机地址 + 局域网地址。局域网开关关闭时 ``lan`` 为空列表。"""
        local_url = f'http://{LOOPBACK_HOST}:{self._port}'
        lan_urls = []
        if self.lan_enabled:
            lan_urls = [f'http://{item["ip"]}:{self._port}'
                        for item in local_ip_addresses()]
        return {
            'local': local_url,
            'lan': lan_urls,
            'lan_enabled': self.lan_enabled,
            'host': self._host,
            'port': self._port,
            'running': self.is_running(),
        }

    def on_change(self, callback):
        """注册地址变化回调（控制台 / 托盘用来刷新显示）。"""
        self._listeners.append(callback)

    def _notify(self):
        snapshot = self.addresses()
        for callback in list(self._listeners):
            try:
                callback(snapshot)
            except Exception as exc:
                logger.debug(f'地址变化回调失败: {exc}')

    # ---- 启停 ----

    def _create_server(self, host, port):
        global WEBSOCKET_SUPPORTED
        WEBSOCKET_SUPPORTED = False   # 走 waitress，事件总线用 SSE
        from waitress import create_server
        return create_server(self._app, host=host, port=port,
                             threads=self._threads,
                             # 不让慢客户端把线程占死
                             channel_timeout=120,
                             asyncore_use_poll=True,
                             ident='Firmware-Tool')

    def start(self, lan_access=False, preferred_port=9999):
        """启动服务。返回实际监听的 (host, port)。"""
        with self._lock:
            if self.is_running():
                return self._host, self._port
            host = ALL_INTERFACES if lan_access else LOOPBACK_HOST
            port = find_free_port(host, preferred_port)
            # 极少数情况下 0.0.0.0 可绑但具体网卡被占，再兜一层
            try:
                self._server = self._create_server(host, port)
            except OSError:
                port = find_free_port(host, port + 1)
                self._server = self._create_server(host, port)
            self._host, self._port = host, port
            self._thread = threading.Thread(
                target=self._serve, daemon=True, name='firmware-tool-http')
            self._thread.start()
            logger.info(f'Web 服务已启动: {host}:{port}（局域网访问'
                        f'{"开启" if lan_access else "关闭"}）')
            self._notify()
            return host, port

    def _serve(self):
        server = self._server
        try:
            server.run()
        except Exception as exc:
            if not self._rebinding:
                logger.error(f'Web 服务异常退出: {exc}')

    def stop(self, timeout=5):
        """停止服务。"""
        with self._lock:
            server, self._server = self._server, None
            thread, self._thread = self._thread, None
        if server is not None:
            try:
                server.close()
            except Exception as exc:
                logger.debug(f'关闭监听套接字失败: {exc}')
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        return True

    def set_lan_access(self, enabled, preferred_port=None):
        """切换局域网访问：原地重绑监听地址，无需重启程序。

        返回新的地址快照。
        """
        with self._lock:
            target_host = ALL_INTERFACES if enabled else LOOPBACK_HOST
            if self.is_running() and target_host == self._host:
                return self.addresses()

            keep_port = preferred_port or self._port or 9999
            self._rebinding = True
            try:
                self.stop()
                # 旧监听套接字关闭后给内核一点时间释放端口
                for _ in range(20):
                    if port_available(target_host, keep_port):
                        break
                    time.sleep(0.05)
                self.start(lan_access=enabled, preferred_port=keep_port)
            finally:
                self._rebinding = False
            return self.addresses()

    def restart(self):
        """用当前设置重启（端口变更后使用）。"""
        with self._lock:
            lan = self.lan_enabled
            port = self._port
            self._rebinding = True
            try:
                self.stop()
                self.start(lan_access=lan, preferred_port=port)
            finally:
                self._rebinding = False
            return self.addresses()


# 全局单例：由 launcher 创建并注册，供 routes_settings 的开关接口使用。
_controller = None
_controller_lock = threading.Lock()


def set_controller(controller):
    global _controller
    with _controller_lock:
        _controller = controller
    return controller


def get_controller():
    return _controller
