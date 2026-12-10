"""
全局事件总线 —— 跨页面推送通知
=============================

两种传输，前端按可用性自动选择：

* **WebSocket**（``/ws``）—— 需要服务器支持协议升级（Flask 开发服务器、gunicorn
  + gevent/eventlet 等）；
* **SSE**（``/api/events``）—— 纯 HTTP 流，**任何 WSGI 服务器都能用**。

Windows 版用 waitress 作为 WSGI 服务器（纯 Python、跨平台），而 waitress
不支持 WebSocket 升级 —— 握手会直接 500。所以这里必须有 SSE 这条路：
否则通知、烧录结果、服务重绑这些事件在打包产物里全都收不到。

``broadcast()`` 同时向两种传输的订阅者投递，调用方不需要关心用的是哪条。
"""

import json
import queue
import threading
import time
import logging
from urllib.parse import urlsplit

from flask import Blueprint, Response, request

logger = logging.getLogger(__name__)

sock = None
_clients = []                 # WebSocket 连接
_clients_lock = threading.Lock()

_sse_subscribers = []         # SSE 订阅队列
_sse_lock = threading.Lock()

# 单个订阅者积压上限：慢客户端不该把内存吃光，超了就丢最旧的
SSE_QUEUE_MAXSIZE = 100
# 心跳间隔（秒）：让中间代理不要掐断空闲连接
SSE_HEARTBEAT_INTERVAL = 25

events_bp = Blueprint('events', __name__)


def _origin_allowed(environ):
    """校验握手 Origin 与 Host 同源；无 Origin（非浏览器客户端）拒绝。

    浏览器握手会自动携带 Origin，跨站页面无法伪造同源 Origin。
    """
    origin = environ.get('HTTP_ORIGIN', '')
    if not origin:
        return False
    host = environ.get('HTTP_HOST', '')
    try:
        parsed = urlsplit(origin)
        if parsed.hostname and parsed.netloc.lower() == host.lower():
            return True
    except ValueError:
        pass
    return False


def init_websocket(app):
    """注册 WebSocket 端点（可用时）与 SSE 蓝图（始终可用）。"""
    global sock
    app.register_blueprint(events_bp)

    try:
        from flask_sock import Sock
        sock = Sock(app)

        @sock.route('/ws')
        def ws_endpoint(ws):
            environ = getattr(ws, 'environ', {}) or {}
            if not _origin_allowed(environ):
                logger.warning('WebSocket 连接被拒绝（Origin 校验失败）')
                try:
                    ws.close()
                except Exception:
                    pass
                return
            with _clients_lock:
                _clients.append(ws)
            try:
                while True:
                    data = ws.receive(timeout=120)
                    if data is None:
                        break
            except Exception:
                pass
            finally:
                with _clients_lock:
                    if ws in _clients:
                        _clients.remove(ws)

        logger.info('事件总线已初始化（WebSocket + SSE）')
    except ImportError:
        logger.info('flask-sock 未安装，事件总线仅使用 SSE')


@events_bp.route('/api/events')
def sse_events():
    """SSE 事件流。WebSocket 不可用时前端会退到这里。"""
    if request.headers.get('Origin') and not _origin_allowed(request.environ):
        return Response('跨源请求被拒绝', status=403)

    subscriber = queue.Queue(maxsize=SSE_QUEUE_MAXSIZE)
    with _sse_lock:
        _sse_subscribers.append(subscriber)

    def _stream():
        try:
            # 先告诉前端通道已建立，它据此停止重试 WebSocket
            yield 'event: ready\ndata: {}\n\n'
            last_beat = time.time()
            while True:
                try:
                    message = subscriber.get(timeout=1.0)
                except queue.Empty:
                    if time.time() - last_beat >= SSE_HEARTBEAT_INTERVAL:
                        last_beat = time.time()
                        yield ': keep-alive\n\n'
                    continue
                last_beat = time.time()
                yield f'data: {message}\n\n'
        except GeneratorExit:
            pass
        finally:
            with _sse_lock:
                if subscriber in _sse_subscribers:
                    _sse_subscribers.remove(subscriber)

    # 注意不要设置 Connection 头：它是 PEP 3333 里的 hop-by-hop 头，
    # WSGI 应用不允许设置，waitress 会直接 AssertionError 变成 500。
    return Response(_stream(), mimetype='text/event-stream', headers={
        'Cache-Control': 'no-cache',
        'X-Accel-Buffering': 'no',
    })


def subscriber_count():
    """当前订阅者数量（WebSocket + SSE），便于排查。"""
    with _clients_lock:
        ws_count = len(_clients)
    with _sse_lock:
        sse_count = len(_sse_subscribers)
    return {'websocket': ws_count, 'sse': sse_count}


def broadcast(event_type, payload=None):
    """线程安全广播，可从任何路由或后台线程调用。"""
    msg = json.dumps({
        'type': event_type,
        'data': payload or {},
        'ts': time.time(),
    }, ensure_ascii=False)

    # WebSocket 订阅者
    dead = []
    with _clients_lock:
        for ws in _clients:
            try:
                ws.send(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            _clients.remove(ws)

    # SSE 订阅者
    broken = []
    with _sse_lock:
        for subscriber in list(_sse_subscribers):
            try:
                subscriber.put_nowait(msg)
            except queue.Full:
                # 慢客户端：丢掉最旧的一条，保证新事件能进去
                try:
                    subscriber.get_nowait()
                    subscriber.put_nowait(msg)
                except Exception:
                    pass
            except Exception as exc:
                # 一个坏订阅者不能影响其他订阅者，更不能把异常抛回调用方
                # （broadcast 是在烧录、编译这些流程里顺手调用的）。
                logger.debug(f'SSE 订阅者投递失败，已移除: {exc}')
                broken.append(subscriber)
        for subscriber in broken:
            if subscriber in _sse_subscribers:
                _sse_subscribers.remove(subscriber)
