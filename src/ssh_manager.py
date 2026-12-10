#!/usr/bin/env python3
"""
SSH 远程执行管理（R3 / R7）
==========================

对外接口与旧版保持一致（``run_cmd`` / ``run_cmd_stream`` / ``path_exists`` /
``SSHManager`` ...），远程模式行为不变；内部针对两类历史问题做了重写。

R3：解决「莫名卡住、不报错」
---------------------------
根因有四个，逐条处理：

1. **recv_exit_status() 无超时**：paramiko 的 ``exec_command(timeout=)`` 只影响
   读超时，``recv_exit_status()`` 等的是一个没有超时的 Event。远端进程挂住时
   请求线程永久阻塞。→ 改为 deadline 驱动的 :meth:`_collect_channel`，超时即
   关闭通道并抛出可读错误。
2. **锁无超时**：旧版 ``_conn_lock`` / ``_sftp_lock`` 用的是无超时 ``acquire()``。
   一个线程卡在建连里，其余线程全部静默堆在锁上 —— 页面表现就是「点了没反应、
   也不报错」。→ 所有锁改为带超时获取（:func:`_acquire`），超时抛
   ``ssh_lock_timeout``。
3. **存活探测会阻塞**：``transport.send_ignore()`` 在半开连接上可能阻塞。
   → 改为「is_active + 认证状态 + 距上次成功通信的时间」判断，必要时用带超时的
   通道打开做真实探测。
4. **默认无超时**：大量调用点 ``timeout=None``。→ 统一兜底
   :data:`DEFAULT_CMD_TIMEOUT`，任何命令都不可能无限等待。

另外：SFTP 会话串行化（paramiko ``SFTPClient`` 非线程安全，并发 stat/put 会
响应错配并永久阻塞），连接代数 ``generation`` 使模式切换能让在途操作尽快失败，
避免连续切换 50 次后线程与 ``CLOSE-WAIT`` 堆积。

R7：主机密钥与凭据
-----------------
* 密钥变化（设备重刷系统）→ 自动更新该设备的密钥记录并继续连接，不阻断、不要求
  交互确认，同时在页面/日志提示「该设备密钥已变化（疑似重刷系统）」。
* :func:`reset_device_credentials` 一键清除该设备的 known_hosts 条目与已保存
  密码/私钥缓存，无需重启工具。
* 失败原因分类见 :data:`ERROR_CODES`，不再统一报「连接失败」。
* 凭据存储：Windows 用 DPAPI（绑定当前用户账户），其他平台用 Fernet；
  存放位置与清理方式见 README「凭据存放与清理」。
"""

import functools
import json
import logging
import os
import posixpath
import re
import shlex
import subprocess
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

import paramiko

from platform_support import (
    IS_WINDOWS,
    cache_dir,
    config_file_path,
    credentials_dir,
    ensure_private_dir,
    harden_file,
    remote_join,
)

logger = logging.getLogger(__name__)

# ==================== 超时常量（R3：不允许任何无限等待） ====================

CONNECT_TIMEOUT = 8          # 单次 TCP/认证超时
CONNECT_RETRIES = 2          # 连接重试次数
CONNECT_RETRY_INTERVAL = 1   # 重试间隔
TCP_CONNECT_TIMEOUT = 5      # 自行完成 TCP 建连的超时（见 _open_tcp_socket）
HANDSHAKE_TIMEOUT = 8        # SSH 握手（读 banner + 认证）的 socket 读超时
HANDSHAKE_WATCHDOG = 10      # 握手看门狗：到点直接关掉 socket（见 _handshake_watchdog）
CONNECT_TOTAL_BUDGET = 6     # 单次 get_connection 的总预算（超出就不再重试）
                             # 取值小于 HANDSHAKE_WATCHDOG：一次慢握手之后就不再重试，
                             # 否则用户要等「慢 × 重试次数」
DEFAULT_CMD_TIMEOUT = 30     # 命令默认超时（调用方未指定时兜底）
MAX_CMD_TIMEOUT = 1800       # 命令超时上限（编译这类长任务用）
LOCK_TIMEOUT = 25            # 获取内部锁的最长等待
SFTP_TIMEOUT = 30            # SFTP 单次收发超时
CHANNEL_OPEN_TIMEOUT = 10    # 打开会话通道超时
POLL_INTERVAL = 0.05         # 通道轮询间隔
ALIVE_PROBE_INTERVAL = 5     # 两次真实存活探测的最小间隔

# ==================== 失败原因分类（R7 第 3 条） ====================

ERROR_CODES = (
    'host_key_mismatch',    # 主机密钥不匹配（设备重刷系统）
    'auth_failed',          # 用户名/密码错误
    'no_route',             # 目标不可达
    'connection_refused',   # 端口不通
    'timeout',              # 超时
    'connection_reset',     # 建连后被远端重置
    'not_configured',       # 未配置主机
    'ssh_lock_timeout',     # 内部锁等待超时（本工具侧繁忙）
    'circuit_open',         # 断路器保护中
    'command_timeout',      # 远端命令执行超时
    'unknown',
)


class SshFailure(ConnectionError):
    """带分类码的 SSH 失败。

    继承 ``ConnectionError`` 以兼容既有调用方的 ``except ConnectionError``。
    """

    def __init__(self, code, message, hint=''):
        super().__init__(message)
        self.code = code if code in ERROR_CODES else 'unknown'
        self.message = message
        self.hint = hint

    def to_dict(self):
        return {'error': self.message, 'error_type': self.code, 'hint': self.hint}


def classify_error(message):
    """从错误文本推断分类码（兼容来自 paramiko / 旧代码的裸字符串）。"""
    if isinstance(message, SshFailure):
        return message.code
    msg = str(message or '')
    lowered = msg.lower()
    if '主机密钥' in msg or 'host key' in lowered or 'bad host key' in lowered:
        return 'host_key_mismatch'
    if '认证失败' in msg or 'authentication' in lowered or 'password' in lowered:
        return 'auth_failed'
    # 下面的中文片段同时覆盖本模块产生的新文案与历史版本的旧文案，
    # 保证错误消息被转成字符串再传回来时仍能正确归类。
    if ('无法到达' in msg or '目标不可达' in msg or '无法解析主机名' in msg
            or 'no route to host' in lowered or 'errno 113' in lowered
            or 'unreachable' in lowered or 'getaddrinfo' in lowered):
        return 'no_route'
    if ('端口未开放' in msg or '端口不通' in msg or 'connection refused' in lowered
            or 'errno 111' in lowered
            # paramiko 的 NoValidConnectionsError 文案：TCP 根本没建起来
            or 'unable to connect to port' in lowered):
        return 'connection_refused'
    if ('被远端重置' in msg or 'protocol banner' in lowered
            or 'connection reset' in lowered
            # 端口上跑的不是 SSH 服务时 paramiko 抛的就是这句
            or 'no existing session' in lowered
            # 注意要在 lowered 上比对：原文里 SSH 是大写
            or '不是 ssh 服务' in lowered
            or '未收到 ssh 协议响应' in lowered):
        return 'connection_reset'
    if '超时' in msg or 'timed out' in lowered or 'timeout' in lowered:
        return 'timeout'
    if '未配置' in msg:
        return 'not_configured'
    if '断路器' in msg:
        return 'circuit_open'
    return 'unknown'


# ==================== 配置读取（避免循环导入） ====================

# 与 shared.CONFIG_PATH 必须是同一个文件：打包运行时它在用户数据目录，
# 不在（会被清掉的）解包目录里。
_CONFIG_FILE = config_file_path()


def _load_config_file():
    """直接读配置文件，避免 ``from shared import config`` 的循环导入。"""
    try:
        if os.path.exists(_CONFIG_FILE):
            with open(_CONFIG_FILE, 'r', encoding='utf-8') as handle:
                cfg = json.load(handle)
            # 兼容尚未由 shared.py 写回磁盘的旧版配置
            if cfg.get('connection_mode') == 'fast-ssh':
                cfg['connection_mode'] = 'ssh'
                cfg['ssh_user'] = (cfg.get('ssh_user')
                                   or os.environ.get('FAST_SSH_USER')
                                   or cfg.get('fast_ssh_user')
                                   or 'root')
            return cfg
    except Exception:
        pass
    return {}


def _normalize_host_value(value):
    raw = str(value or '').strip()
    if not raw:
        return ''
    parse_target = raw if re.match(r'^[A-Za-z][A-Za-z0-9+.-]*://', raw) else f'//{raw}'
    try:
        parsed = urlsplit(parse_target)
        if parsed.hostname:
            return parsed.hostname
    except ValueError:
        pass
    host = re.split(r'[/?#]', raw, 1)[0].strip()
    if host.startswith('[') and ']' in host:
        return host[1:host.index(']')]
    if host.count(':') == 1:
        host = host.split(':', 1)[0]
    return host


# ==================== 凭据存储 ====================

CREDENTIALS_DIR = credentials_dir()
CREDENTIALS_PATH = os.path.join(CREDENTIALS_DIR, 'ssh_credentials.enc')
DPAPI_CREDENTIALS_PATH = os.path.join(CREDENTIALS_DIR, 'ssh_credentials.dpapi')
KEY_PATH = os.path.join(CREDENTIALS_DIR, 'ssh_key')
KNOWN_HOSTS_PATH = os.path.join(CREDENTIALS_DIR, 'known_hosts')

# 旧版（Linux）路径，仅用于一次性迁移
_LEGACY_DIR = os.path.expanduser('~/.firmware-tool')
_LEGACY_PATHS = (
    os.path.join(_LEGACY_DIR, 'ssh_credentials.enc'),
    os.path.join(_LEGACY_DIR, 'ssh_credentials.json'),
)
_LEGACY_KEY_PATHS = ('/etc/firmware-tool/ssh_key', os.path.join(_LEGACY_DIR, 'ssh_key'))
_LEGACY_KNOWN_HOSTS = os.path.join(_LEGACY_DIR, 'known_hosts')

_DPAPI_ENTROPY = b'Firmware-Tool/ssh-credentials/v1'

_creds_lock = threading.RLock()
_fernet_instance = None


def _ensure_credentials_dir():
    ensure_private_dir(CREDENTIALS_DIR)
    for path in (CREDENTIALS_PATH, DPAPI_CREDENTIALS_PATH, KEY_PATH, KNOWN_HOSTS_PATH):
        if os.path.exists(path):
            harden_file(path)
    return CREDENTIALS_DIR


# ---- Windows DPAPI：把密码绑定到当前 Windows 用户账户 ----

def _dpapi_available():
    if not IS_WINDOWS:
        return False
    try:
        import ctypes  # noqa: F401
        return True
    except ImportError:
        return False


def _dpapi_crypt(data, protect=True):
    """调用 CryptProtectData / CryptUnprotectData。"""
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD),
                    ('pbData', ctypes.POINTER(ctypes.c_char))]

    def _blob(payload):
        buffer = ctypes.create_string_buffer(payload, len(payload))
        return DATA_BLOB(len(payload), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    in_blob, _in_buf = _blob(data)
    entropy_blob, _ent_buf = _blob(_DPAPI_ENTROPY)
    out_blob = DATA_BLOB()
    CRYPTPROTECT_UI_FORBIDDEN = 0x01

    func = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if protect:
        ok = func(ctypes.byref(in_blob), u'Firmware-Tool SSH',
                  ctypes.byref(entropy_blob), None, None,
                  CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob))
    else:
        ok = func(ctypes.byref(in_blob), None,
                  ctypes.byref(entropy_blob), None, None,
                  CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob))
    if not ok:
        raise OSError(f'DPAPI 调用失败 (GetLastError={kernel32.GetLastError()})')
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _get_fernet():
    """非 Windows 平台的加密实例。"""
    global _fernet_instance
    with _creds_lock:
        if _fernet_instance is not None:
            return _fernet_instance
        try:
            from cryptography.fernet import Fernet
        except ImportError:
            logger.error('cryptography 未安装，无法加密存储凭据')
            return None

        key = None
        if os.path.exists(KEY_PATH):
            try:
                with open(KEY_PATH, 'rb') as handle:
                    key = handle.read()
            except OSError:
                key = None
        if not key:
            for legacy in _LEGACY_KEY_PATHS:
                try:
                    if os.path.exists(legacy):
                        with open(legacy, 'rb') as handle:
                            key = handle.read()
                        break
                except OSError:
                    continue
        if not key:
            key = Fernet.generate_key()
        _ensure_credentials_dir()
        try:
            with open(KEY_PATH, 'wb') as handle:
                handle.write(key)
            harden_file(KEY_PATH)
        except OSError as exc:
            logger.warning(f'无法写入凭据密钥文件: {exc}')
        try:
            _fernet_instance = Fernet(key)
        except Exception as exc:
            logger.error(f'凭据密钥无效: {exc}')
            return None
        return _fernet_instance


def _read_all_credentials():
    """读出全部凭据字典（含一次性迁移旧文件）。"""
    with _creds_lock:
        if _dpapi_available() and os.path.exists(DPAPI_CREDENTIALS_PATH):
            try:
                with open(DPAPI_CREDENTIALS_PATH, 'rb') as handle:
                    raw = _dpapi_crypt(handle.read(), protect=False)
                return json.loads(raw.decode('utf-8'))
            except Exception as exc:
                logger.error(f'DPAPI 凭据解密失败: {exc}')
                return {}

        fernet = _get_fernet()
        for path in (CREDENTIALS_PATH,) + _LEGACY_PATHS:
            if not os.path.exists(path):
                continue
            try:
                if path.endswith('.json'):
                    with open(path, 'r', encoding='utf-8') as handle:
                        return json.load(handle)
                if fernet is None:
                    continue
                with open(path, 'rb') as handle:
                    return json.loads(fernet.decrypt(handle.read()).decode('utf-8'))
            except Exception:
                continue
        return {}


def _write_all_credentials(creds):
    with _creds_lock:
        _ensure_credentials_dir()
        payload = json.dumps(creds, ensure_ascii=False).encode('utf-8')
        if _dpapi_available():
            try:
                blob = _dpapi_crypt(payload, protect=True)
                with open(DPAPI_CREDENTIALS_PATH, 'wb') as handle:
                    handle.write(blob)
                harden_file(DPAPI_CREDENTIALS_PATH)
                # DPAPI 写入成功后，删除可能存在的 Fernet 副本，避免两份残留
                for path in (CREDENTIALS_PATH,) + _LEGACY_PATHS:
                    try:
                        if os.path.exists(path):
                            os.remove(path)
                    except OSError:
                        pass
                return True
            except Exception as exc:
                logger.warning(f'DPAPI 保存凭据失败，退回 Fernet: {exc}')

        fernet = _get_fernet()
        if fernet is None:
            logger.error('无法加密存储凭据：缺少 cryptography；本次不保存密码')
            return False
        with open(CREDENTIALS_PATH, 'wb') as handle:
            handle.write(fernet.encrypt(payload))
        harden_file(CREDENTIALS_PATH)
        # 清掉历史明文文件
        for path in _LEGACY_PATHS:
            if path.endswith('.json'):
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError:
                    pass
        return True


def save_credential(field, value):
    """加密保存单个凭据字段。"""
    creds = _read_all_credentials()
    creds[field] = value
    return _write_all_credentials(creds)


def load_credential(field):
    return _read_all_credentials().get(field, '')


def has_credential(field):
    return bool(load_credential(field))


def clear_credentials():
    """清除所有已保存凭据（含历史文件）。"""
    with _creds_lock:
        removed = []
        for path in (CREDENTIALS_PATH, DPAPI_CREDENTIALS_PATH) + _LEGACY_PATHS:
            try:
                if os.path.exists(path):
                    os.remove(path)
                    removed.append(path)
            except OSError as exc:
                logger.warning(f'删除凭据文件失败 {path}: {exc}')
        return removed


def credentials_storage_info():
    """凭据存放位置与保护方式，供设置页展示（R7 第 4 条「明确告知」）。"""
    if _dpapi_available():
        backend, path = 'dpapi', DPAPI_CREDENTIALS_PATH
        note = '使用 Windows DPAPI 加密，仅当前 Windows 用户账户可解密。'
    else:
        backend, path = 'fernet', CREDENTIALS_PATH
        note = f'使用 Fernet 对称加密，密钥文件位于 {KEY_PATH}（权限 600）。'
    return {
        'backend': backend,
        'path': path,
        'known_hosts': KNOWN_HOSTS_PATH,
        'note': note,
        'exists': os.path.exists(path),
    }


# ==================== 主机密钥（R7 第 1、2 条） ====================

_host_key_lock = threading.RLock()
_HOST_KEY_UPDATES = {}


def get_host_key_updates():
    """最近自动更新过主机密钥的主机及时间戳。"""
    with _host_key_lock:
        return dict(_HOST_KEY_UPDATES)


def _host_name_variants(host, port=22):
    """known_hosts 里同一主机可能出现的几种写法。"""
    variants = {str(host), f'[{host}]', f'[{host}]:{port}'}
    if str(port) != '22':
        variants.add(f'[{host}]:22')
    return variants


def _load_host_keys():
    host_keys = paramiko.HostKeys()
    for path in (KNOWN_HOSTS_PATH, _LEGACY_KNOWN_HOSTS):
        if os.path.exists(path):
            try:
                host_keys.load(path)
            except Exception:
                logger.warning(f'known_hosts 解析失败，忽略: {path}')
            if path == KNOWN_HOSTS_PATH:
                break
    return host_keys


def _save_host_keys(host_keys):
    _ensure_credentials_dir()
    host_keys.save(KNOWN_HOSTS_PATH)
    harden_file(KNOWN_HOSTS_PATH)


def remove_host_key(host, port=22):
    """只删除某台设备的 known_hosts 条目，不影响其他设备。"""
    with _host_key_lock:
        if not host:
            return False
        try:
            host_keys = _load_host_keys()
        except Exception:
            return False
        targets = _host_name_variants(host, port)
        removed = False
        for name in list(host_keys.keys()):
            names = {part.strip() for part in str(name).split(',')}
            if names & targets:
                del host_keys[name]
                removed = True
        if removed:
            try:
                _save_host_keys(host_keys)
            except Exception as exc:
                logger.warning(f'保存 known_hosts 失败: {exc}')
                return False
        return removed


def clear_host_keys():
    """清除全部主机密钥信任（兼容旧接口）。"""
    with _host_key_lock:
        errors = []
        for path in (KNOWN_HOSTS_PATH, KNOWN_HOSTS_PATH + '.bak', _LEGACY_KNOWN_HOSTS):
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError as exc:
                errors.append(str(exc))
        if errors:
            return False, '清除失败: ' + '; '.join(errors)
        return True, '主机密钥信任已清除'


def _update_host_key(host, key, port=22):
    """把该主机的旧密钥替换为新密钥（设备重刷系统后必然变化）。

    旧文件留一份 ``known_hosts.bak`` 便于回查。
    """
    with _host_key_lock:
        try:
            host_keys = _load_host_keys()
            if os.path.exists(KNOWN_HOSTS_PATH):
                try:
                    import shutil
                    shutil.copy2(KNOWN_HOSTS_PATH, KNOWN_HOSTS_PATH + '.bak')
                except Exception:
                    pass
            targets = _host_name_variants(host, port)
            for name in list(host_keys.keys()):
                names = {part.strip() for part in str(name).split(',')}
                if names & targets:
                    del host_keys[name]
            host_keys.add(str(host), key.get_name(), key)
            _save_host_keys(host_keys)
            _HOST_KEY_UPDATES[str(host)] = time.time()
            return True
        except Exception as exc:
            logger.warning(f'自动更新主机密钥失败 ({host}): {exc}')
            return False


class _TrustOnFirstUsePolicy(paramiko.MissingHostKeyPolicy):
    """首次连接信任并持久化；之后由 paramiko 严格校验（替代 AutoAddPolicy）。"""

    def missing_host_key(self, client, hostname, key):
        with _host_key_lock:
            try:
                host_keys = getattr(client, '_host_keys', None)
                if host_keys is None:
                    return
                host_keys.add(hostname, key.get_name(), key)
                try:
                    _ensure_credentials_dir()
                    host_keys.save(KNOWN_HOSTS_PATH)
                    harden_file(KNOWN_HOSTS_PATH)
                except Exception:
                    pass
            except Exception:
                pass


def _prepare_ssh_client():
    client = paramiko.SSHClient()
    if os.path.exists(KNOWN_HOSTS_PATH) or os.path.exists(_LEGACY_KNOWN_HOSTS):
        try:
            client.get_host_keys().update(_load_host_keys())
        except Exception:
            logger.warning('known_hosts 加载失败，将重新建立信任')
    client.set_missing_host_key_policy(_TrustOnFirstUsePolicy())
    return client


def _open_tcp_socket(host, port, timeout=TCP_CONNECT_TIMEOUT):
    """自己完成 TCP 建连，再把 socket 交给 paramiko。

    为什么不直接用 ``SSHClient.connect(hostname=...)``：

    * paramiko 的 ``timeout`` / ``banner_timeout`` 并不能可靠约束所有阶段。
      实测把 SSH 端口填成一个 **HTTP 服务**的端口时，``start_client()`` 会卡
      **51 秒**才报 ``No existing session`` —— 这正是需求里「莫名卡住、
      且不报错」的典型场景。
    * TCP 阶段的失败原因（端口不通 / 路由不可达 / DNS 解析失败 / 超时）
      在这里能分得干净，不必去猜 paramiko 的异常文案。

    返回已连接的 socket；失败时抛出带分类码的 :class:`SshFailure`。
    """
    import socket

    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise SshFailure(
            'no_route', f'无法解析主机名 {host}',
            hint='请填写 IP 地址，或确认该主机名可被解析。') from exc

    last_error = None
    for family, socktype, proto, _canonname, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        sock.settimeout(timeout)
        try:
            sock.connect(sockaddr)
        except socket.timeout as exc:
            sock.close()
            last_error = SshFailure(
                'timeout',
                f'连接超时：{host}:{port} 在 {timeout} 秒内无响应',
                hint='请检查目标设备是否在线、防火墙是否放行该端口。')
            continue
        except OSError as exc:
            sock.close()
            text = str(exc).lower()
            errno = getattr(exc, 'errno', None)
            if 'refused' in text or errno in (111, 10061):
                last_error = SshFailure(
                    'connection_refused',
                    f'{host}:{port} 端口不通（连接被拒绝）',
                    hint='请确认目标设备已开机、SSH 服务已启动、端口号正确。')
            elif 'unreachable' in text or errno in (113, 101, 10051, 10065):
                last_error = SshFailure(
                    'no_route', f'目标不可达：无法路由到 {host}',
                    hint='请检查 IP 地址与网络连通性（是否在同一网段）。')
            else:
                last_error = SshFailure(
                    'connection_refused',
                    f'无法连接到 {host}:{port}：{exc}',
                    hint='请确认地址、端口与网络连通性。')
            continue
        # 握手阶段同样不许无限等待：没有按 SSH 协议回应 banner 的对端
        # （例如端口上跑的是 HTTP 服务）会在这里按 socket 超时失败。
        sock.settimeout(HANDSHAKE_TIMEOUT)
        return sock

    raise last_error or SshFailure('unknown', f'无法连接到 {host}:{port}')


@contextmanager
def _handshake_watchdog(sock, timeout=HANDSHAKE_WATCHDOG):
    """握手看门狗：到点强行关闭 socket，让卡住的握手立刻失败。

    socket 超时只能约束**单次读写**；paramiko 内部还会在事件上等待，实测连到一个
    HTTP 端口时整体仍会卡 20 秒以上。这里不去猜第三方库的内部状态，直接在超时后
    关掉底层 socket —— 任何还在等待的读写都会立刻抛错，建连耗时因此有硬上限。
    """
    fired = threading.Event()

    def _fire():
        fired.set()
        try:
            sock.close()
        except Exception:
            pass

    timer = threading.Timer(timeout, _fire)
    timer.daemon = True
    timer.start()
    try:
        yield fired
    finally:
        timer.cancel()


def _auto_trust_host_key():
    """主机密钥变化时是否自动更新信任（R7 默认开启，可在 config.json 关闭）。"""
    try:
        return bool(_load_config_file().get('auto_trust_host_key', True))
    except Exception:
        return True


def reset_device_credentials(host=None, port=22, clear_passwords=True):
    """一键重置该设备的连接凭据（R7 第 2 条）。

    * 删除 known_hosts 中该主机的条目（host 为空时清整份文件）
    * 清除已保存的 SSH / sudo 密码与私钥缓存
    * 断开现有连接并重置断路器 —— 之后立即重连即可，无需重启工具

    返回 (成功, 明细 dict)。
    """
    detail = {'host': host or '', 'host_key_removed': False,
              'credentials_removed': [], 'disconnected': False}
    if host:
        detail['host_key_removed'] = remove_host_key(host, port)
    else:
        ok, _msg = clear_host_keys()
        detail['host_key_removed'] = ok

    if clear_passwords:
        detail['credentials_removed'] = clear_credentials()

    try:
        manager = SSHManager.get_instance()
        manager.disconnect()
        detail['disconnected'] = True
    except Exception as exc:
        logger.warning(f'重置凭据时断开连接失败: {exc}')

    with _host_key_lock:
        _HOST_KEY_UPDATES.pop(str(host), None)
    return True, detail


# ==================== 锁工具（R3 第 2 条） ====================

@contextmanager
def _acquire(lock, timeout, what):
    """带超时获取锁；超时抛出可读错误，绝不无限等待。"""
    acquired = lock.acquire(timeout=timeout)
    if not acquired:
        raise SshFailure(
            'ssh_lock_timeout',
            f'等待 {what} 超过 {timeout} 秒：当前有其他 SSH 操作长时间未完成',
            hint='请稍后重试；若反复出现，可在设置页点击「重新连接」重置 SSH 会话。'
        )
    try:
        yield
    finally:
        lock.release()


def _bounded_timeout(timeout):
    """把调用方给的超时规整到 (0, MAX_CMD_TIMEOUT]，None → 默认值。"""
    if timeout is None:
        return DEFAULT_CMD_TIMEOUT
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        return DEFAULT_CMD_TIMEOUT
    if value <= 0:
        return DEFAULT_CMD_TIMEOUT
    return min(value, MAX_CMD_TIMEOUT)


# ==================== CmdResult ====================

class CmdResult:
    """统一命令执行结果，兼容 subprocess.CompletedProcess 接口。"""

    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout if isinstance(stdout, str) else stdout.decode('utf-8', errors='replace')
        self.stderr = stderr if isinstance(stderr, str) else stderr.decode('utf-8', errors='replace')

    def check_returncode(self):
        if self.returncode != 0:
            raise subprocess.CalledProcessError(
                self.returncode, '', self.stdout, self.stderr)


# ==================== SSHManager ====================

class SSHManager:
    """SSH 连接管理器 —— 单连接复用、线程安全、自动重连、断路器保护。"""

    _instance = None
    _instance_lock = threading.Lock()

    # 断路器参数
    CIRCUIT_BREAKER_THRESHOLD = 2
    CIRCUIT_BREAKER_COOLDOWN_BASE = 15
    CIRCUIT_BREAKER_COOLDOWN_MAX = 300

    # 超时参数（暴露为类属性，便于测试覆盖）
    CONNECT_TIMEOUT = CONNECT_TIMEOUT
    CONNECT_RETRIES = CONNECT_RETRIES
    CONNECT_RETRY_INTERVAL = CONNECT_RETRY_INTERVAL
    CMD_RETRIES = 1
    KEEPALIVE_INTERVAL = 15
    SFTP_TIMEOUT = SFTP_TIMEOUT
    LOCK_TIMEOUT = LOCK_TIMEOUT

    def __init__(self):
        self._client = None
        self._sftp = None
        self._config_hash_value = None
        self._remote_system = 'unknown'
        self._cmd_lock = threading.Lock()
        self._conn_lock = threading.Lock()
        # paramiko 的 SFTPClient 非线程安全：并发 stat/put/get 会响应错配并永久阻塞
        self._sftp_lock = threading.RLock()
        self._consecutive_failures = 0
        self._circuit_open_until = 0
        self._circuit_cooldown_level = 0
        self._last_error = None
        self._last_error_code = None
        self._last_success_ts = 0
        self._last_probe_ts = 0
        # 连接代数：模式/配置切换时自增，让在途操作尽快失败而不是继续用旧连接
        self._generation = 0
        self._host_key_rotated = None

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    # ---- 配置 ----

    def _current_ssh_config(self):
        cfg = _load_config_file()
        return {
            'ssh_host': _normalize_host_value(cfg.get('ssh_host', '')),
            'ssh_port': cfg.get('ssh_port', 22),
            'ssh_user': cfg.get('ssh_user', ''),
            'sudo_mode': cfg.get('sudo_mode', 'password'),
        }

    def _config_hash(self, cfg):
        return hash(frozenset(cfg.items()))

    @property
    def generation(self):
        return self._generation

    # ---- 远端系统识别 ----

    @staticmethod
    def _detect_remote_system(client):
        """通过已认证的 SSH 连接识别远端系统类型。"""
        command = (
            "if grep -qi 'FlyOS-Fast' /etc/issue 2>/dev/null || "
            "command -v flyos-fast-ota >/dev/null 2>&1; "
            "then printf 'flyos-fast'; else printf 'linux'; fi"
        )
        try:
            _stdin, stdout, _stderr = client.exec_command(command, timeout=5)
            detected = stdout.read(64).decode('utf-8', errors='replace').strip()
            return 'flyos-fast' if detected == 'flyos-fast' else 'linux'
        except Exception as exc:
            logger.warning(f'远端系统类型检测失败，按普通 Linux 处理: {exc}')
            return 'linux'

    def get_remote_system(self, connect=True):
        if not is_ssh_mode():
            return 'local'
        if self._remote_system == 'unknown' and connect:
            try:
                self.get_connection()
            except Exception:
                return 'unknown'
        return self._remote_system

    def is_fast_remote(self, connect=True):
        return self.get_remote_system(connect=connect) == 'flyos-fast'

    # ---- 断路器 ----

    def _is_circuit_open(self):
        if self._circuit_open_until <= 0:
            return False
        if time.time() < self._circuit_open_until:
            return True
        self._circuit_open_until = 0
        return False

    def _circuit_error(self):
        remaining = max(0, int(self._circuit_open_until - time.time()))
        return SshFailure(
            'circuit_open',
            f'SSH 连接暂不可用（连续 {self._consecutive_failures} 次失败），'
            f'{remaining} 秒后自动重试',
            hint=(self._last_error or '')
        )

    def _mark_connection_success(self):
        self._consecutive_failures = 0
        self._circuit_open_until = 0
        self._circuit_cooldown_level = 0
        self._last_error = None
        self._last_error_code = None
        self._last_success_ts = time.time()

    def _mark_connection_failure(self, error=None):
        self._consecutive_failures += 1
        if error is not None:
            self._last_error = str(getattr(error, 'message', error))
            self._last_error_code = classify_error(error)
        if self._consecutive_failures >= self.CIRCUIT_BREAKER_THRESHOLD:
            cooldown = min(
                self.CIRCUIT_BREAKER_COOLDOWN_BASE * (2 ** self._circuit_cooldown_level),
                self.CIRCUIT_BREAKER_COOLDOWN_MAX)
            self._circuit_open_until = time.time() + cooldown
            self._circuit_cooldown_level += 1
            logger.warning(
                f'SSH 断路器打开: 连续 {self._consecutive_failures} 次失败，'
                f'冷却 {cooldown} 秒（退避级别 {self._circuit_cooldown_level}）')

    # ---- 存活检测（R3 第 3 条：不用会阻塞的 send_ignore） ----

    def _is_transport_alive(self, probe=False):
        """判断连接是否可用。

        默认只做非阻塞判断（对象存在 + is_active + 已认证 + 最近有成功通信）。
        ``probe=True`` 时才做一次带超时的真实探测，且两次探测至少间隔
        ``ALIVE_PROBE_INTERVAL`` 秒，避免高频轮询把连接拖死。
        """
        if self._client is None:
            return False
        try:
            transport = self._client.get_transport()
            if transport is None:
                return False
            if not (transport.is_active() and transport.is_authenticated()):
                return False
        except Exception:
            return False

        if not probe:
            return True
        now = time.time()
        if now - self._last_probe_ts < ALIVE_PROBE_INTERVAL:
            return True
        self._last_probe_ts = now
        try:
            channel = transport.open_session(timeout=CHANNEL_OPEN_TIMEOUT)
            channel.close()
            self._last_success_ts = now
            return True
        except Exception:
            return False

    # ---- 建连 ----

    def get_connection(self):
        """获取活跃连接，必要时建立或重建。"""
        if self._is_circuit_open():
            raise self._circuit_error()

        with _acquire(self._conn_lock, self.LOCK_TIMEOUT, 'SSH 连接锁'):
            # 等锁期间别的线程可能刚失败并打开了断路器；这里再判一次，
            # 免得排队的请求一个接一个地重复同一次必然失败的建连。
            if self._is_circuit_open():
                raise self._circuit_error()
            if self._client is not None:
                if self._is_transport_alive():
                    return self._client
                logger.info('SSH 传输层已失效，断开并准备重连')
                self._disconnect()

            cfg = self._current_ssh_config()
            cfg_hash = self._config_hash(cfg)
            if self._config_hash_value is not None and self._config_hash_value != cfg_hash:
                self._disconnect()

            host = cfg.get('ssh_host', '')
            if not host:
                raise SshFailure('not_configured', 'SSH 主机地址未配置',
                                 hint='请在「系统设置 → 连接模式」填写远程主机地址。')
            port = cfg.get('ssh_port', 22)

            # 注意：建连期间**不要**把半成品挂到 self._client 上。
            # disconnect() 为了不被卡死，拿不到锁也会强行作废 self._client；
            # 若此处提前挂上去，另一个线程的 disconnect 会把它置空，
            # 正在建连的线程随即崩在 "'NoneType' object has no attribute 'connect'"，
            # 而该异常会被归类成 unknown 并触发一次无谓重试（用户感知为耗时翻倍）。
            client = _prepare_ssh_client()
            password = load_credential('ssh_password')
            connect_kwargs = {
                'hostname': host,
                'port': port,
                'username': cfg.get('ssh_user', ''),
                'password': password or None,
                'timeout': self.CONNECT_TIMEOUT,
                'banner_timeout': self.CONNECT_TIMEOUT,
                'auth_timeout': self.CONNECT_TIMEOUT,
                'allow_agent': False,
                'look_for_keys': False,
            }

            last_error = None
            connect_started = time.time()
            for attempt in range(self.CONNECT_RETRIES):
                # 首次尝试已经把预算耗掉时不再重试，避免「慢 × 重试次数」
                if attempt and time.time() - connect_started > CONNECT_TOTAL_BUDGET:
                    logger.info('SSH 建连已超出总预算，不再重试')
                    break
                sock = None
                watchdog_fired = False
                try:
                    # TCP 阶段自己做：失败原因分得清，且超时可控
                    sock = _open_tcp_socket(host, port)
                    with _handshake_watchdog(sock) as fired:
                        try:
                            client.connect(sock=sock, **connect_kwargs)
                        finally:
                            watchdog_fired = fired.is_set()
                    if watchdog_fired:
                        raise SshFailure(
                            'timeout',
                            f'SSH 握手超时：{host}:{port} 在 {HANDSHAKE_WATCHDOG} 秒内'
                            f'未完成 SSH 协议协商',
                            hint='请确认端口号填写正确（SSH 默认 22），'
                                 '以及该端口上运行的确实是 SSH 服务。')
                    transport = client.get_transport()
                    if transport:
                        transport.set_keepalive(self.KEEPALIVE_INTERVAL)
                    # 握手与认证都过了，这才是可用连接，挂上去对外可见
                    self._client = client
                    self._config_hash_value = cfg_hash
                    self._remote_system = self._detect_remote_system(client)
                    self._mark_connection_success()
                    logger.info(
                        f'SSH 连接成功: {cfg["ssh_user"]}@{host}:{port} '
                        f'(远端系统: {self._remote_system})')
                    return self._client

                except SshFailure as exc:
                    # 来自 _open_tcp_socket 的已分类失败：直接用，别让下面的
                    # OSError 分支再猜一遍（SshFailure 本身就是 OSError 子类）
                    last_error = exc
                    break

                except paramiko.BadHostKeyException as exc:
                    # R7 第 1 条：设备重刷系统后密钥必然变化，自动接管并继续连接
                    if not _auto_trust_host_key():
                        last_error = SshFailure(
                            'host_key_mismatch',
                            f'主机密钥不匹配：设备 {host} 的密钥已变更',
                            hint='自动更新已在 config.json 中关闭，请点击「重置该设备连接凭据」后重连。')
                        logger.warning(f'SSH 主机密钥不匹配 {host}（自动更新已关闭）')
                        break
                    if not _update_host_key(host, exc.key, port):
                        last_error = SshFailure(
                            'host_key_mismatch',
                            '主机密钥已变更，且自动更新失败',
                            hint='请点击「重置该设备连接凭据」后重连。')
                        break
                    self._host_key_rotated = {'host': host, 'ts': time.time()}
                    logger.warning(
                        f'SSH 主机密钥已变化并自动更新信任: {host}'
                        f'（疑似重刷系统；旧密钥备份于 known_hosts.bak）')
                    self._notify_host_key_rotated(host)
                    client = _prepare_ssh_client()
                    continue

                except paramiko.AuthenticationException:
                    last_error = SshFailure(
                        'auth_failed',
                        f'SSH 认证失败：用户名或密码错误（{cfg.get("ssh_user", "")}@{host}）',
                        hint='请在「系统设置 → 连接模式」重新填写用户名与密码后再测试连接。')
                    break  # 认证错误重试无意义

                except paramiko.SSHException as exc:
                    text = str(exc)
                    if watchdog_fired:
                        last_error = SshFailure(
                            'timeout',
                            f'SSH 握手超时：{host}:{port} 在 {HANDSHAKE_WATCHDOG} 秒内'
                            f'未完成 SSH 协议协商',
                            hint='请确认端口号填写正确（SSH 默认 22），'
                                 '以及该端口上运行的确实是 SSH 服务。')
                        logger.warning(f'SSH 握手看门狗触发 {host}:{port}: {text}')
                        break
                    if 'No existing session' in text:
                        # 对端接受了 TCP 但没按 SSH 协议回应（典型：端口上跑的是
                        # HTTP 服务）。旧实现在这里会卡 ~51 秒才报错。
                        last_error = SshFailure(
                            'connection_reset',
                            f'{host}:{port} 上运行的不是 SSH 服务（未收到 SSH 协议响应）',
                            hint='请确认端口号填写正确（SSH 默认 22）。')
                        logger.warning(f'SSH 握手失败 {host}:{port}: {text}')
                        break
                    if 'Error reading SSH protocol banner' in text:
                        last_error = SshFailure(
                            'connection_reset',
                            f'与 {host}:{port} 建连后被远端重置 —— '
                            f'对端 SSH 服务可能过载、正在重启，或该端口上不是 SSH 服务',
                            hint='请稍后重试，或确认端口号填写正确。')
                        logger.warning(f'SSH banner 读取失败 {host}: {text}')
                    elif 'authentication' in text.lower():
                        last_error = SshFailure(
                            'auth_failed',
                            f'SSH 认证失败：用户名或密码错误（{cfg.get("ssh_user", "")}@{host}）',
                            hint='请重新填写用户名与密码。')
                        break
                    else:
                        last_error = SshFailure('unknown', f'SSH 协议错误: {text}')
                        logger.warning(f'SSH 连接尝试 {attempt + 1}/{self.CONNECT_RETRIES} 失败: {exc}')

                except paramiko.ssh_exception.NoValidConnectionsError as exc:
                    # TCP 层就没连上。exc.errors 是 {地址: 底层异常}，
                    # 从底层异常判断到底是端口不通还是路由不可达 ——
                    # 这两种给用户的处置建议完全不同（R7 第 3 条）。
                    underlying = ' '.join(str(err) for err in (exc.errors or {}).values()).lower()
                    if 'unreachable' in underlying or 'errno 113' in underlying:
                        last_error = SshFailure(
                            'no_route',
                            f'目标不可达：无法路由到 {host}',
                            hint='请检查 IP 地址与网络连通性（是否在同一网段）。')
                    elif 'timed out' in underlying:
                        last_error = SshFailure(
                            'timeout',
                            f'连接超时：{host}:{port} 在 {self.CONNECT_TIMEOUT} 秒内无响应',
                            hint='请检查目标设备是否在线、防火墙是否放行该端口。')
                    else:
                        last_error = SshFailure(
                            'connection_refused',
                            f'{host}:{port} 端口不通（无法建立 TCP 连接）',
                            hint='请确认目标设备已开机、SSH 服务已启动、端口号正确。')
                    logger.warning(f'SSH TCP 连接失败 {host}:{port}: {exc}')
                    break  # 重试无意义：对端没在听这个端口

                except (TimeoutError, OSError) as exc:
                    text = str(exc)
                    lowered = text.lower()
                    if 'refused' in lowered or 'errno 111' in lowered or '10061' in text:
                        last_error = SshFailure(
                            'connection_refused',
                            f'{host}:{port} 端口不通（连接被拒绝）',
                            hint='请确认目标设备已开机、SSH 服务已启动、端口号正确。')
                    elif 'no route' in lowered or 'errno 113' in lowered or 'unreachable' in lowered:
                        last_error = SshFailure(
                            'no_route',
                            f'目标不可达：无法路由到 {host}',
                            hint='请检查 IP 地址与网络连通性（是否在同一网段）。')
                    elif 'timed out' in lowered or 'timeout' in lowered or '10060' in text:
                        last_error = SshFailure(
                            'timeout',
                            f'连接超时：{host}:{port} 在 {self.CONNECT_TIMEOUT} 秒内无响应',
                            hint='请检查目标设备是否在线、防火墙是否放行该端口。')
                    elif 'getaddrinfo' in lowered or 'name or service' in lowered or '11001' in text:
                        last_error = SshFailure(
                            'no_route',
                            f'无法解析主机名 {host}',
                            hint='请填写 IP 地址，或确认该主机名可被解析。')
                    else:
                        last_error = SshFailure('unknown', f'SSH 连接失败: {text}')
                    logger.warning(f'SSH 连接尝试 {attempt + 1}/{self.CONNECT_RETRIES} 失败: {exc}')

                except Exception as exc:
                    last_error = SshFailure('unknown', f'SSH 连接失败: {exc}')
                    logger.warning(f'SSH 连接尝试 {attempt + 1}/{self.CONNECT_RETRIES} 失败: {exc}')

                # 本次尝试失败：关掉我们自己创建的 socket。
                # paramiko 失败时不保证关闭外部传入的 socket，不关就会留下
                # CLOSE-WAIT（历史上连续切换模式后 CLOSE-WAIT 堆积的原因之一）。
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
                    sock = None

                if attempt < self.CONNECT_RETRIES - 1:
                    time.sleep(self.CONNECT_RETRY_INTERVAL)

            try:
                client.close()
            except Exception:
                pass
            if self._client is client:
                self._client = None
            self._mark_connection_failure(last_error)
            if isinstance(last_error, SshFailure):
                raise last_error
            raise SshFailure('unknown', f'SSH 连接失败: {last_error}')

    def _notify_host_key_rotated(self, host):
        """在页面与日志提示「该设备密钥已变化（疑似重刷系统）」。"""
        try:
            from routes_notifications import push_notification
            push_notification(
                'ssh_host_key_rotated',
                '设备密钥已变化',
                f'{host} 的 SSH 主机密钥已变化（疑似重刷系统），已自动更新并继续连接。',
                'warning')
        except Exception:
            pass
        try:
            from websocket_manager import broadcast
            broadcast('ssh_host_key_rotated', {'host': host})
        except Exception:
            pass

    def consume_host_key_rotation(self):
        """取出并清空「密钥已轮换」标记，供接口一次性上报。"""
        rotated, self._host_key_rotated = self._host_key_rotated, None
        return rotated

    # ---- SFTP ----

    def get_sftp(self):
        """获取 SFTP 会话。

        注意：会话在所有线程间共享且 paramiko 的 SFTPClient 非线程安全，
        必须通过 :meth:`sftp_locked` 或 :func:`sftp_serialized` 使用。
        """
        with _acquire(self._sftp_lock, self.LOCK_TIMEOUT, 'SFTP 会话锁'):
            return self._open_sftp()

    def _open_sftp(self):
        if self._sftp is not None:
            return self._sftp
        client = self.get_connection()
        sftp = client.open_sftp()
        # paramiko 默认不给 SFTP channel 设超时，远端卡住会永久阻塞
        try:
            sftp.get_channel().settimeout(self.SFTP_TIMEOUT)
        except Exception:
            pass
        self._sftp = sftp
        return sftp

    def _drop_sftp(self):
        sftp, self._sftp = self._sftp, None
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass

    @contextmanager
    def sftp_locked(self):
        """串行化使用 SFTP；块内异常即作废会话，避免复用坏通道。"""
        with _acquire(self._sftp_lock, self.LOCK_TIMEOUT, 'SFTP 会话锁'):
            self._open_sftp()
            try:
                yield self._sftp
            except BaseException:
                self._drop_sftp()
                raise

    # ---- 断开 ----

    def _disconnect(self):
        self._drop_sftp()
        if self._client:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None
        self._config_hash_value = None
        self._remote_system = 'unknown'
        self._generation += 1

    def disconnect(self):
        """公开断开方法 —— 同时重置断路器。

        注意：这里不用 ``_conn_lock`` 的无限等待。拿不到锁说明有线程卡在建连里，
        直接强制作废客户端对象并自增代数，让那个线程的结果被丢弃。
        """
        self._consecutive_failures = 0
        self._circuit_open_until = 0
        self._circuit_cooldown_level = 0
        acquired = self._conn_lock.acquire(timeout=2)
        try:
            self._disconnect()
        finally:
            if acquired:
                self._conn_lock.release()

    def force_reconnect(self):
        """强制重连；返回 (成功, 消息)。"""
        self.disconnect()
        logger.info('SSH 强制重连: 已重置连接状态，尝试重新连接')
        try:
            self.get_connection()
            cfg = self._current_ssh_config()
            system_label = '，已识别 FlyOS-Fast' if self.is_fast_remote(connect=False) else ''
            return True, (f'重连成功: {cfg.get("ssh_user", "")}@{cfg.get("ssh_host", "")}'
                          f':{cfg.get("ssh_port", 22)}{system_label}')
        except SshFailure as exc:
            return False, exc.message
        except ConnectionError as exc:
            return False, f'重连失败: {exc}'
        except Exception as exc:
            return False, f'重连异常: {exc}'

    def get_connection_status(self):
        """当前连接状态。供设置页与资源页状态栏使用。"""
        cfg = self._current_ssh_config()
        circuit_open = self._circuit_open_until > 0 and time.time() < self._circuit_open_until
        return {
            'connected': self._is_transport_alive(),
            'circuit_open': circuit_open,
            'consecutive_failures': self._consecutive_failures,
            'cooldown_remaining': max(0, int(self._circuit_open_until - time.time())) if circuit_open else 0,
            'cooldown_level': self._circuit_cooldown_level,
            'host': cfg.get('ssh_host', ''),
            'port': cfg.get('ssh_port', 22),
            'user': cfg.get('ssh_user', ''),
            'remote_system': self._remote_system,
            'is_fast': self._remote_system == 'flyos-fast',
            'last_error': self._last_error,
            'last_error_type': self._last_error_code,
            'generation': self._generation,
            'host_key_updates': get_host_key_updates(),
        }

    # ---- sudo ----

    def wrap_sudo(self, cmd):
        cfg = _load_config_file()
        if cfg.get('sudo_mode', 'password') == 'nopasswd':
            return f'sudo {cmd}'
        return f"sudo -S -p '' {cmd}"

    def _inject_sudo_password(self, cmd):
        """把命令里的 sudo 换成 ``sudo -S -p ''``，密码经 stdin 传输。"""
        cfg = _load_config_file()
        if cfg.get('sudo_mode', 'password') == 'nopasswd':
            return cmd, None
        sudo_pwd = load_credential('sudo_password') or load_credential('ssh_password') or ''
        if not sudo_pwd:
            return cmd, None
        if 'sudo -S' in cmd:
            return cmd, None
        if not re.search(r'(^|\s)sudo(\s|$)', cmd):
            return cmd, None
        if 'sudo ' in cmd:
            cmd = cmd.replace('sudo ', "sudo -S -p '' ")
        return cmd, sudo_pwd

    # ---- 命令执行（R3 第 1、4 条） ----

    def _collect_channel(self, channel, deadline, sudo_password=None):
        """deadline 驱动地读完通道并取回退出码。

        ``recv_exit_status()`` 自身没有超时，这里用 ``exit_status_ready()`` +
        ``status_event.wait(remaining)`` 轮询，超时就关闭通道并抛
        ``command_timeout``，绝不无限等待。
        """
        stdout_chunks = []
        stderr_chunks = []

        if sudo_password:
            try:
                channel.sendall(sudo_password + '\n')
            except Exception:
                pass
        try:
            channel.shutdown_write()
        except Exception:
            pass

        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                try:
                    channel.close()
                except Exception:
                    pass
                raise SshFailure(
                    'command_timeout',
                    '远端命令执行超时，已中断',
                    hint='远端可能在等待输入或该操作本身耗时较长；可提高该操作的超时设置后重试。')

            got_data = False
            try:
                while channel.recv_ready():
                    chunk = channel.recv(32768)
                    if not chunk:
                        break
                    stdout_chunks.append(chunk)
                    got_data = True
                while channel.recv_stderr_ready():
                    chunk = channel.recv_stderr(32768)
                    if not chunk:
                        break
                    stderr_chunks.append(chunk)
                    got_data = True
            except Exception as exc:
                raise SshFailure('unknown', f'读取远端输出失败: {exc}')

            if channel.exit_status_ready() and not channel.recv_ready() \
                    and not channel.recv_stderr_ready():
                break
            if not got_data:
                channel.status_event.wait(min(POLL_INTERVAL, max(0.0, remaining)))

        # 读干残留数据
        try:
            while channel.recv_ready():
                chunk = channel.recv(32768)
                if not chunk:
                    break
                stdout_chunks.append(chunk)
            while channel.recv_stderr_ready():
                chunk = channel.recv_stderr(32768)
                if not chunk:
                    break
                stderr_chunks.append(chunk)
        except Exception:
            pass

        exit_code = channel.recv_exit_status()
        stdout = b''.join(stdout_chunks).decode('utf-8', errors='replace')
        stderr = b''.join(stderr_chunks).decode('utf-8', errors='replace')
        return exit_code, stdout, stderr

    @staticmethod
    def _strip_sudo_echo(text, sudo_password, is_stderr=False):
        if not sudo_password or not text:
            return text
        lines = []
        for line in text.split('\n'):
            if is_stderr and ('[sudo]' in line or 'password' in line.lower()):
                continue
            if line.strip() and line.strip() == sudo_password:
                continue
            lines.append(line)
        return '\n'.join(lines)

    def exec_command(self, cmd, timeout=None, sudo=False, inject_sudo=True,
                     sudo_password=None):
        """执行远程命令，返回 :class:`CmdResult`。

        ``timeout`` 为整条命令的墙钟上限（含建连），None 时用
        :data:`DEFAULT_CMD_TIMEOUT`。
        """
        if self._is_circuit_open():
            raise self._circuit_error()

        if inject_sudo:
            cmd, injected = self._inject_sudo_password(cmd)
            if sudo_password is None:
                sudo_password = injected

        budget = _bounded_timeout(timeout)
        last_error = None
        for attempt in range(self.CMD_RETRIES + 1):
            deadline = time.time() + budget
            try:
                client = self.get_connection()
                generation = self._generation
                transport = client.get_transport()
                if transport is None:
                    raise SshFailure('unknown', 'SSH 传输层不可用')

                with _acquire(self._cmd_lock, self.LOCK_TIMEOUT, 'SSH 命令锁'):
                    if generation != self._generation:
                        raise SshFailure(
                            'unknown', 'SSH 连接已在执行期间被重置，请重试')
                    channel = transport.open_session(timeout=CHANNEL_OPEN_TIMEOUT)
                    channel.settimeout(max(1.0, min(budget, deadline - time.time())))
                    channel.exec_command(cmd)
                    exit_code, stdout, stderr = self._collect_channel(
                        channel, deadline, sudo_password)

                self._last_success_ts = time.time()
                stderr = self._strip_sudo_echo(stderr, sudo_password, is_stderr=True)
                stdout = self._strip_sudo_echo(stdout, sudo_password)
                return CmdResult(returncode=exit_code, stdout=stdout, stderr=stderr)

            except SshFailure as exc:
                # 只有「连接本来是好的、这一次调用出了意外」才值得重试（code=unknown）。
                # 建连阶段的失败（端口不通 / 不可达 / 握手超时 / 认证失败）立刻重试
                # 不会有不同结果，只会把一次 12 秒变成 24 秒 —— 用户看到的就是「卡住」。
                if exc.code != 'unknown':
                    raise
                last_error = exc
                if attempt < self.CMD_RETRIES:
                    logger.warning(f'SSH 命令执行失败，重连后重试: {exc.message}')
                    self._disconnect()
                else:
                    raise
            except Exception as exc:
                last_error = exc
                if attempt < self.CMD_RETRIES:
                    logger.warning(f'SSH 命令执行异常，重试: {exc}')
                    self._disconnect()
                else:
                    raise SshFailure('unknown', f'SSH 命令执行失败: {exc}')

        raise SshFailure('unknown', f'SSH 命令执行失败: {last_error}')

    def test_connection(self):
        """测试连接，返回 (成功, 消息)。"""
        try:
            result = self.exec_command('echo OK', timeout=10)
            if result.returncode == 0 and 'OK' in result.stdout:
                cfg = self._current_ssh_config()
                system_label = '，已识别 FlyOS-Fast' if self.is_fast_remote(connect=False) else ''
                return True, (f'已连接 {cfg.get("ssh_user", "")}@{cfg.get("ssh_host", "")}'
                              f':{cfg.get("ssh_port", 22)}{system_label}')
            return False, f'连接测试失败: {result.stderr.strip() or "远端未返回预期结果"}'
        except SshFailure as exc:
            return False, exc.message
        except Exception as exc:
            return False, f'连接失败: {exc}'

    def exec_command_stream(self, cmd, timeout=None, sudo=False, inject_sudo=True,
                            sudo_password=None):
        """执行远程命令并逐行 yield 输出（SSE 用）。

        结尾固定产出 ``[DONE] exit_code=0`` 或 ``[ERROR] ...``，
        超时同样以 ``[ERROR]`` 结束，不会让前端的流永远挂着。
        """
        if self._is_circuit_open():
            yield f'[ERROR] {self._circuit_error().message}'
            return

        if inject_sudo:
            cmd, injected = self._inject_sudo_password(cmd)
            if sudo_password is None:
                sudo_password = injected

        budget = _bounded_timeout(timeout if timeout is not None else MAX_CMD_TIMEOUT)
        deadline = time.time() + budget
        channel = None
        try:
            client = self.get_connection()
            transport = client.get_transport()
            if transport is None:
                yield '[ERROR] SSH transport 不可用'
                return

            channel = transport.open_session(timeout=CHANNEL_OPEN_TIMEOUT)
            channel.settimeout(POLL_INTERVAL * 4)
            channel.set_combine_stderr(True)
            channel.exec_command(cmd)
            if sudo_password:
                try:
                    channel.sendall(sudo_password + '\n')
                except Exception:
                    pass
            try:
                channel.shutdown_write()
            except Exception:
                pass

            buf = ''
            while True:
                if time.time() > deadline:
                    yield f'[ERROR] 远端命令超时（超过 {int(budget)} 秒），已中断'
                    return

                progressed = False
                try:
                    while channel.recv_ready():
                        chunk = channel.recv(32768)
                        if not chunk:
                            break
                        buf += chunk.decode('utf-8', errors='replace')
                        progressed = True
                except Exception:
                    pass

                while '\n' in buf:
                    line, buf = buf.split('\n', 1)
                    if line.strip():
                        yield line.rstrip('\r')

                if channel.exit_status_ready() and not channel.recv_ready():
                    break
                if not progressed:
                    channel.status_event.wait(POLL_INTERVAL)

            try:
                while channel.recv_ready():
                    chunk = channel.recv(32768)
                    if not chunk:
                        break
                    buf += chunk.decode('utf-8', errors='replace')
            except Exception:
                pass
            if buf.strip():
                yield buf.strip()

            exit_code = channel.recv_exit_status()
            self._last_success_ts = time.time()
            if exit_code == 0:
                yield '[DONE] exit_code=0'
            else:
                yield f'[ERROR] exit_code={exit_code}'

        except SshFailure as exc:
            yield f'[ERROR] {exc.message}'
        except Exception as exc:
            logger.warning(f'SSH 流式命令执行失败: {exc}')
            self._disconnect()
            yield f'[ERROR] {exc}'
        finally:
            if channel is not None:
                try:
                    channel.close()
                except Exception:
                    pass


# ==================== 模式判断 ====================

def is_ssh_mode():
    """当前是否 SSH 远程模式。"""
    try:
        return _load_config_file().get('connection_mode') == 'ssh'
    except Exception:
        return False


def is_fast_remote():
    """SSH 建连后自动判断远端是否为 FlyOS-Fast。"""
    if not is_ssh_mode():
        return False
    return SSHManager.get_instance().is_fast_remote()


# ==================== 统一命令执行 ====================

def run_cmd(cmd, shell=False, capture_output=True, text=True,
            timeout=None, sudo=False, env=None, check=False):
    """统一命令执行 —— 按 connection_mode 路由到本地或远程。

    参数与 ``subprocess.run`` 兼容。``timeout=None`` 在两种模式下都会套用
    :data:`DEFAULT_CMD_TIMEOUT`，不存在无限等待的本地命令。
    """
    effective_timeout = _bounded_timeout(timeout)

    if not is_ssh_mode():
        from platform_support import subprocess_kwargs
        kwargs = subprocess_kwargs(
            capture_output=capture_output, text=text, timeout=effective_timeout)
        if env is not None:
            kwargs['env'] = env
        if text:
            kwargs['errors'] = 'replace'
        if isinstance(cmd, list) and not shell:
            return subprocess.run(cmd, **kwargs)
        kwargs['shell'] = True
        return subprocess.run(cmd, **kwargs)

    manager = SSHManager.get_instance()
    if isinstance(cmd, list):
        remote_cmd = ' '.join(shlex.quote(c) for c in cmd)
    else:
        remote_cmd = cmd
    if env:
        env_prefix = ' '.join(f'{k}={shlex.quote(v)}' for k, v in env.items())
        remote_cmd = f'env {env_prefix} {remote_cmd}'
    return manager.exec_command(remote_cmd, timeout=effective_timeout, sudo=sudo)


def run_cmd_stream(cmd, shell=False, timeout=None, sudo=False):
    """统一流式命令执行（SSE 用）。"""
    if not is_ssh_mode():
        from platform_support import subprocess_kwargs
        budget = _bounded_timeout(timeout if timeout is not None else MAX_CMD_TIMEOUT)
        proc = None
        try:
            kwargs = subprocess_kwargs(
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors='replace')
            if shell or isinstance(cmd, str):
                kwargs['shell'] = True
            proc = subprocess.Popen(cmd, **kwargs)
            start = time.time()
            for line in iter(proc.stdout.readline, ''):
                if time.time() - start > budget:
                    proc.kill()
                    proc.wait(timeout=5)
                    yield f'[ERROR] 命令执行超时（超过 {int(budget)} 秒）'
                    return
                stripped = line.rstrip('\r\n')
                if stripped:
                    yield stripped
            proc.wait(timeout=10)
            if proc.returncode == 0:
                yield '[DONE] exit_code=0'
            else:
                yield f'[ERROR] exit_code={proc.returncode}'
        except subprocess.TimeoutExpired:
            yield '[ERROR] 命令执行超时'
        except Exception as exc:
            yield f'[ERROR] {exc}'
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        return

    manager = SSHManager.get_instance()
    if isinstance(cmd, list):
        remote_cmd = ' '.join(shlex.quote(c) for c in cmd)
    else:
        remote_cmd = cmd
    yield from manager.exec_command_stream(remote_cmd, timeout=timeout, sudo=sudo)


def run_cmd_check(cmd, **kwargs):
    """类似 ``subprocess.check_output`` —— 失败时抛 CalledProcessError。"""
    result = run_cmd(cmd, **kwargs)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode, cmd, result.stdout, result.stderr)
    return result.stdout


# ==================== 文件系统替代函数 ====================

def sftp_serialized(func):
    """串行化函数内的 SFTP 操作（paramiko SFTPClient 非线程安全）。"""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        if not is_ssh_mode():
            return func(*args, **kwargs)
        manager = SSHManager.get_instance()
        with manager.sftp_locked():
            return func(*args, **kwargs)
    return wrapper


@sftp_serialized
def path_exists(path):
    """路径存在性检查 —— 自动适配本地/远程。"""
    if not is_ssh_mode():
        return os.path.exists(path)
    manager = SSHManager.get_instance()
    try:
        manager.get_sftp().stat(path)
        return True
    except FileNotFoundError:
        return False
    except SshFailure:
        raise
    except Exception:
        result = manager.exec_command(
            f'test -e {shlex.quote(path)} && echo YES || echo NO', timeout=10)
        return 'YES' in result.stdout


@sftp_serialized
def get_file_size(path):
    """获取文件大小 —— 自动适配本地/远程。"""
    if not is_ssh_mode():
        return os.path.getsize(path)
    manager = SSHManager.get_instance()
    try:
        return manager.get_sftp().stat(path).st_size
    except SshFailure:
        raise
    except Exception:
        result = manager.exec_command(
            f'stat -c %s {shlex.quote(path)} 2>/dev/null || echo 0', timeout=10)
        try:
            return int(result.stdout.strip())
        except ValueError:
            return 0


@sftp_serialized
def list_dir(path):
    """列出目录内容 —— 自动适配本地/远程。"""
    if not is_ssh_mode():
        return os.listdir(path)
    manager = SSHManager.get_instance()
    try:
        return manager.get_sftp().listdir(path)
    except SshFailure:
        raise
    except Exception:
        result = manager.exec_command(f'ls -1 {shlex.quote(path)} 2>/dev/null', timeout=10)
        return [f for f in result.stdout.strip().split('\n') if f]


# ==================== 文件传输 ====================

# 本地缓存目录：不再硬编码 /tmp（Windows 没有 /tmp）
LOCAL_CACHE_DIR = cache_dir()
# 远端临时目录始终是 POSIX 路径
REMOTE_BL_DIR = '/tmp/fwtool_bl'


@sftp_serialized
def ssh_download(remote_path, local_path=None):
    """从远程下载文件到本地。"""
    if local_path is None:
        filename = os.path.basename(str(remote_path).replace('\\', '/'))
        os.makedirs(LOCAL_CACHE_DIR, exist_ok=True)
        local_path = os.path.join(LOCAL_CACHE_DIR, filename)

    manager = SSHManager.get_instance()
    sftp = manager.get_sftp()
    parent = os.path.dirname(local_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    sftp.get(remote_path, local_path)
    logger.info(f'SSH 下载: {remote_path} -> {local_path}')
    return local_path


@sftp_serialized
def ssh_upload(local_path, remote_path=None):
    """从本地上传文件到远程。"""
    if remote_path is None:
        remote_path = remote_join(REMOTE_BL_DIR, os.path.basename(local_path))

    manager = SSHManager.get_instance()
    remote_dir = posixpath.dirname(str(remote_path).replace('\\', '/'))
    if remote_dir:
        manager.exec_command(f'mkdir -p {shlex.quote(remote_dir)}', timeout=10)
    manager.get_sftp().put(local_path, remote_path)
    logger.info(f'SSH 上传: {local_path} -> {remote_path}')
    return remote_path


def download_firmware_from_remote(firmware_path):
    """把远端编译产物下载到本地缓存；本地模式直接返回原路径。"""
    if not is_ssh_mode():
        return firmware_path
    filename = os.path.basename(str(firmware_path).replace('\\', '/'))
    os.makedirs(LOCAL_CACHE_DIR, exist_ok=True)
    local_path = os.path.join(LOCAL_CACHE_DIR, filename)
    ssh_download(firmware_path, local_path)
    return local_path


def upload_bl_firmware_for_remote(local_bl_path):
    """把本地 BL 固件上传到远端临时目录；本地模式直接返回原路径。"""
    if not is_ssh_mode():
        return local_bl_path
    remote_path = remote_join(REMOTE_BL_DIR, os.path.basename(local_bl_path))
    ssh_upload(local_bl_path, remote_path)
    return remote_path


def cleanup_remote_bl_dir():
    """清理远端 BL 临时目录。"""
    if not is_ssh_mode():
        return
    try:
        SSHManager.get_instance().exec_command(
            f'rm -rf {shlex.quote(REMOTE_BL_DIR)}', timeout=10)
    except Exception:
        pass


# 兼容旧调用：base64 在 sudo_write_file 里用到
__all__ = [
    'CmdResult', 'SSHManager', 'SshFailure', 'ERROR_CODES', 'classify_error',
    'run_cmd', 'run_cmd_check', 'run_cmd_stream',
    'path_exists', 'get_file_size', 'list_dir',
    'is_ssh_mode', 'is_fast_remote',
    'ssh_upload', 'ssh_download', 'sftp_serialized',
    'download_firmware_from_remote', 'upload_bl_firmware_for_remote',
    'cleanup_remote_bl_dir',
    'save_credential', 'load_credential', 'has_credential', 'clear_credentials',
    'credentials_storage_info', 'clear_host_keys', 'remove_host_key',
    'reset_device_credentials', 'get_host_key_updates',
    'LOCAL_CACHE_DIR', 'REMOTE_BL_DIR', 'KNOWN_HOSTS_PATH',
    'DEFAULT_CMD_TIMEOUT', 'MAX_CMD_TIMEOUT',
]
