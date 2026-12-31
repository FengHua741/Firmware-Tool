#!/usr/bin/env python3
"""
Firmware-Tool 共享资源模块
提供全局常量、配置管理、工具函数等
"""

from flask import Flask, jsonify, request
from flask_cors import CORS
from werkzeug.exceptions import HTTPException
import subprocess
import os
import shlex
import re
import json
import secrets
import time
import base64
import logging
import logging.handlers
import sys
from urllib.parse import urlsplit

# 跨平台支持层（R1）：路径、用户、工具查找、日志位置都走这里
from platform_support import (
    BASE_DIR as _platform_base_dir,
    IS_WINDOWS,
    is_frozen,
    seed_user_data_file,
    writable_data_dir,
    bundle_dir,
    harden_file,
    iter_local_home_candidates,
    local_owner_info,
    log_file_path,
    remote_join,
)
import feature_flags
from i18n import error_payload, message_payload, translate as _t

# 导入主板配置
from board_config_loader import load_all_boards, load_board_config, get_manufacturers, get_board_types, get_bl_firmwares
from kconfig_can_parser import parse_can_options
from ssh_manager import run_cmd, run_cmd_check, run_cmd_stream, path_exists, get_file_size, list_dir, is_ssh_mode, is_fast_remote, download_firmware_from_remote, upload_bl_firmware_for_remote, cleanup_remote_bl_dir, SSHManager, SshFailure

# 配置日志：位置由 platform_support 决定（Windows 下为 %LOCALAPPDATA%）
_log_handlers = [logging.StreamHandler()]
LOG_PATH = log_file_path()
try:
    _file_handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding='utf-8')
    harden_file(LOG_PATH)
    _log_handlers.append(_file_handler)
except OSError:
    pass  # 无权限写日志文件时仅输出到控制台
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=_log_handlers
)
logger = logging.getLogger(__name__)

# 常见 DFU 设备 VID:PID 映射
DFU_KNOWN_DEVICES = {
    '0483:df11': 'STM32',
    '314b:0106': 'APM32',
    '28e9:0189': 'GD32',
}
DFU_KNOWN_VIDPIDS = list(DFU_KNOWN_DEVICES.keys())

# CAN 相关常量
CAN_NETWORK_DIR = '/etc/systemd/network'
CAN_INTERFACES_DIR = '/etc/network/interfaces.d'
CAN_BITRATES = {
    1000000: '1M',
    500000: '500K',
    250000: '250K',
}
BITRATE_VALUES = sorted(CAN_BITRATES.keys(), reverse=True)  # [1000000, 500000, 250000]

# ==================== Flask 应用初始化 ====================
# 打包后静态资源在解包目录里，不能用相对路径 '../static'
STATIC_DIR = os.path.join(bundle_dir(), 'static')
app = Flask(__name__, static_folder=STATIC_DIR)
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0

@app.after_request
def add_no_cache_headers(response):
    """为静态文件添加 no-cache 头，确保开发期间始终加载最新文件"""
    if request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response


@app.after_request
def add_security_headers(response):
    """统一安全响应头：点击劫持 / MIME 嗅探 / CSP / 来源策略"""
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('Referrer-Policy', 'no-referrer')
    response.headers.setdefault(
        'Content-Security-Policy',
        "default-src 'self'; img-src 'self' blob: data:; "
        "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
        "script-src 'self' 'unsafe-inline'; "
        "connect-src 'self' ws: wss:; "
        "font-src 'self' data: https://cdnjs.cloudflare.com; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    return response


def safe_error(e):
    """错误脱敏：业务校验类异常返回原文（截断），其余返回通用消息，详细原因仅记日志。"""
    if isinstance(e, SshFailure):
        return e.message[:500]
    if isinstance(e, (ValueError, ConnectionError, subprocess.TimeoutExpired)):
        return str(e)[:500]
    logger.warning(f"接口异常（响应已脱敏）: {e!r}")
    return _t('err.internal')


def error_type_of(e):
    """给前端的稳定错误分类码（SSH 失败分类见 ssh_manager.ERROR_CODES）。"""
    if isinstance(e, SshFailure):
        return e.code
    from ssh_manager import classify_error
    return classify_error(e)


def feature_guard(name):
    """路由装饰器：当前模式下功能被裁剪时，直接返回明确错误（R2）。

    不是 404 —— 404 会让前端以为接口不存在；这里返回 409 + ``feature_disabled``，
    前端据此隐藏入口。配合 ``/api/features``，页面不会出现死链或空白面板。
    """
    from functools import wraps

    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if not feature_flags.feature_enabled(name, config):
                payload = error_payload('err.feature_disabled', feature=name)
                payload['error_type'] = 'feature_disabled'
                payload['feature'] = name
                return jsonify(payload), 409
            return view(*args, **kwargs)
        return wrapper
    return decorator


@app.errorhandler(Exception)
def handle_uncaught_exception(e):
    """全局未捕获异常：统一脱敏，避免泄露内部实现细节。"""
    if isinstance(e, HTTPException):
        return e
    logger.exception('未捕获异常')
    return jsonify({'error': '服务器内部错误'}), 500

# 配置路径 - 使用动态路径，不硬编码
# 打包后指向资源解包目录（见 platform_support._resolve_base_dir）
BASE_DIR = _platform_base_dir
# 只读资源在 BASE_DIR（打包后是解包目录）；可写数据在 DATA_DIR。
# 源码运行时两者都指向 <仓库>/data，Linux 上的现有行为完全不变。
DATA_DIR = writable_data_dir()
CONFIG_PATH = seed_user_data_file('config.json') if is_frozen() \
    else os.path.join(DATA_DIR, 'config.json')
# 打包首次运行时 config.json 可能还不存在，用随包的 config.example.json 打底
if is_frozen() and not os.path.exists(CONFIG_PATH):
    seed_user_data_file('config.example.json')
    _example = os.path.join(DATA_DIR, 'config.example.json')
    if os.path.isfile(_example):
        try:
            import shutil as _shutil
            _shutil.copyfile(_example, CONFIG_PATH)
        except OSError:
            pass
# 统一使用 board_configs 目录存放所有配置
BOARD_CONFIGS_DIR = os.path.join(BASE_DIR, 'board_configs')
# 保留 USER_CONFIGS_DIR 和 CONFIGS_DIR 指向同一目录，用于兼容旧代码
USER_CONFIGS_DIR = BOARD_CONFIGS_DIR
CONFIGS_DIR = BOARD_CONFIGS_DIR

# 默认配置
DEFAULT_CONFIG = {
    'port': 9999,
    # R6：默认只监听本机，由「局域网访问」开关决定是否监听 0.0.0.0。
    'bind_host': '127.0.0.1',
    'lan_access': False,
    'auto_open_browser': False,
    'tray_icon': True,
    'klipper_path': '~/klipper',
    'katapult_path': '~/katapult',
    'json_repo_url': '',  # JSON配置仓库地址
    'last_json_update': None,
    'moonraker_host': '127.0.0.1',
    'moonraker_port': 7125,
    # SSH 远程连接配置
    'connection_mode': 'local',  # 'local' 或 'ssh'
    'ssh_host': '',
    'ssh_port': 22,
    'ssh_user': '',
    'sudo_mode': 'password',  # 'nopasswd' 或 'password'
    # R7：主机密钥变化时自动更新信任并继续连接
    'auto_trust_host_key': True,
    # R5：界面与后端提示语言（zh-CN / en / ru）
    'language': 'zh-CN',
    # R4：通知自动清理上限
    'notifications': {
        'retention_days': 30,
        'max_items': 500,
    },
    # R2：本地模式功能开关覆盖（留空用内置默认）
    'local_features': {},
    # 本地 CAN 适配器（Windows 没有 ip link，需显式声明）
    # 例: [{"name": "can0", "bustype": "slcan", "channel": "COM5", "bitrate": 1000000}]
    'can_adapters': [],
    # 安全开关默认保持兼容；需要收紧时可在 config.json 或环境变量中启用
    'allowed_origins': [],
    'api_token': '',
    'require_csrf': True,
}

def _merge_defaults(target):
    """补齐缺失的默认项（含一层嵌套 dict，如 notifications）。"""
    import copy
    for key, value in DEFAULT_CONFIG.items():
        if key not in target:
            target[key] = copy.deepcopy(value)
        elif isinstance(value, dict) and isinstance(target[key], dict):
            for sub_key, sub_value in value.items():
                target[key].setdefault(sub_key, sub_value)
    return target


def load_config():
    """加载配置"""
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError('配置文件根节点必须是 JSON 对象')
            return _merge_defaults(loaded)
        except Exception as e:
            logger.error(f"加载配置失败: {e}")
    import copy
    return copy.deepcopy(DEFAULT_CONFIG)

def save_config(config):
    """保存配置（先写临时文件再替换，避免写坏配置）"""
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        tmp_path = CONFIG_PATH + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, CONFIG_PATH)
        harden_file(CONFIG_PATH)
        return True
    except Exception as e:
        logger.error(f"保存配置失败: {e}")
        return False

config = load_config()

# 旧版 FAST-SSH 配置迁移：统一为 SSH，并复用原有用户与凭据。
_legacy_fast_mode = config.get('connection_mode') == 'fast-ssh'
_legacy_fast_keys = any(
    key in config for key in ('fast_ssh_user', 'fast_ssh_password')
)
if _legacy_fast_mode:
    from ssh_manager import save_credential as _save_legacy_credential

    _legacy_user = (
        config.get('ssh_user')
        or os.environ.get('FAST_SSH_USER')
        or config.get('fast_ssh_user')
        or 'root'
    )
    _legacy_password = (
        os.environ.get('FAST_SSH_PASSWORD')
        or config.get('fast_ssh_password')
        or ''
    )
    config['connection_mode'] = 'ssh'
    config['ssh_user'] = _legacy_user
    config['sudo_mode'] = 'password'
    if _legacy_password:
        _save_legacy_credential('ssh_password', _legacy_password)
        _save_legacy_credential('sudo_password', _legacy_password)
if _legacy_fast_mode or _legacy_fast_keys:
    config.pop('fast_ssh_user', None)
    config.pop('fast_ssh_password', None)
    if save_config(config):
        if _legacy_fast_mode:
            logger.info('旧版 FAST-SSH 配置已迁移为统一 SSH 模式')
        else:
            logger.info('已清理旧版 FAST-SSH 遗留配置字段')
    else:
        logger.warning('旧版 FAST-SSH 配置清理后无法写回配置文件')
# 配置文件权限：POSIX 下仅属主可读写（可能包含 api_token 等敏感配置）
harden_file(CONFIG_PATH)
# 收紧 SSH 凭据目录/文件权限（700/600）
try:
    from ssh_manager import _ensure_credentials_dir as _ensure_creds
    _ensure_creds()
except Exception:
    pass
PORT = config.get('port', 9999)
CSRF_COOKIE_NAME = 'firmware_tool_csrf'
CSRF_HEADER_NAME = 'X-CSRF-Token'


def _configured_cors_origins():
    raw_origins = os.environ.get('FIRMWARE_TOOL_ALLOWED_ORIGINS', '')
    if raw_origins:
        origins = [item.strip() for item in raw_origins.split(',') if item.strip()]
        return origins
    origins = config.get('allowed_origins') or []
    # 默认不允许跨域（空列表 = 不添加 CORS 头，跨域请求将被浏览器拒绝）
    return origins


CORS(app, origins=_configured_cors_origins())

# WebSocket 全局事件总线
from websocket_manager import init_websocket, broadcast as ws_broadcast
init_websocket(app)


def _is_loopback_addr(addr):
    addr = (addr or '').split(',')[0].strip()
    return addr in ('127.0.0.1', '::1', 'localhost')


@app.before_request
def require_api_token():
    """API Token（可选）与同源 CSRF 校验。

    默认模式（未配置 api_token）：所有请求仅需同源 CSRF 校验（浏览器自动携带），
    无需任何手动配置；仅当用户自愿在 config.json 配置 api_token 后，
    远程（非回环）访问才强制要求 X-API-Token 请求头。
    """
    # SSE 事件流用 EventSource 建立，浏览器不允许它带自定义请求头，
    # 因此无法携带 X-CSRF-Token。该端点是只读的、且自己做同源校验，
    # 跨源页面也拿不到它（EventSource 受 CORS 限制而我们不发 CORS 头），
    # 所以这里豁免它的 CSRF 头要求。
    if (request.method == 'OPTIONS' or request.path == '/'
            or request.path.startswith('/static/')
            or request.path == '/api/events'):
        return None
    if not request.path.startswith('/api/'):
        return None

    # Origin/Referer 同源校验：跨站请求一律拒绝（防 CSRF 与跨站调用）
    origin = request.headers.get('Origin') or ''
    referer = request.headers.get('Referer') or ''
    for candidate in (origin, referer):
        if candidate:
            try:
                parsed = urlsplit(candidate)
                if parsed.hostname and parsed.netloc.lower() != request.host.lower():
                    return jsonify({'success': False, 'error': '跨源请求被拒绝'}), 403
            except ValueError:
                return jsonify({'success': False, 'error': '无效的请求来源'}), 403

    token = os.environ.get('FIRMWARE_TOOL_API_TOKEN') or config.get('api_token') or ''
    # Token 仅接受请求头传递（可选启用：配置了 api_token 才强制远程认证）
    supplied = request.headers.get('X-API-Token') or ''
    if token and secrets.compare_digest(supplied, token):
        return None

    if token and not _is_loopback_addr(request.remote_addr):
        return jsonify({
            'success': False,
            'error': '未授权：远程访问需要有效的 API Token（请求头 X-API-Token）'
        }), 401

    require_csrf = config.get('require_csrf', True)
    if not require_csrf:
        return None

    csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME, '')
    csrf_header = request.headers.get(CSRF_HEADER_NAME, '')
    if not csrf_cookie or not csrf_header or not secrets.compare_digest(csrf_cookie, csrf_header):
        return jsonify({'success': False, 'error': '未授权或页面令牌已过期，请刷新页面'}), 401
    return None


def new_csrf_token():
    return secrets.token_urlsafe(32)


def normalize_host_value(value):
    """归一化主机输入，允许用户误填 URL，只保留 hostname/IP。"""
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

    # 兜底处理畸形 URL 或裸 IPv6，去掉路径、查询和片段。
    host = re.split(r'[/?#]', raw, 1)[0].strip()
    if host.startswith('[') and ']' in host:
        return host[1:host.index(']')]
    if host.count(':') == 1:
        host = host.split(':', 1)[0]
    return host


for _host_config_key in ('moonraker_host', 'ssh_host'):
    if _host_config_key in config:
        config[_host_config_key] = normalize_host_value(config.get(_host_config_key, ''))


def public_config(raw_config=None):
    """返回可给前端使用的配置，避免泄露凭据和内部安全字段。"""
    source = raw_config or config
    hidden_keys = {
        'api_token',
        'ssh_password',
        'sudo_password',
    }
    return {k: v for k, v in source.items() if k not in hidden_keys}

# ==================== 工具函数 ====================

def _get_fallback_user_home():
    """没有检测到 Klipper 目录时返回动态的用户/家目录（跨平台，不依赖 pwd）。"""
    return local_owner_info()


def get_klipper_owner(klipper_path=None):
    """获取 Klipper 安装用户的用户名和家目录。

    SSH 模式：解析远端 SSH 用户的 home（远端始终是 POSIX 路径）。
    本地模式：Windows 下就是当前用户；POSIX 下沿用按文件属主判断的旧逻辑。
    """
    if not klipper_path:
        klipper_path = config.get('klipper_path', '~/klipper')

    # ---- SSH 模式：远端 home ----
    if is_ssh_mode():
        ssh_user = config.get('ssh_user', 'root')
        # FlyOS-Fast 由 SSH 建连后自动识别，Klipper 约定安装在 /data
        if is_fast_remote() and path_exists('/data/klipper'):
            return ssh_user, '/data'
        try:
            result = run_cmd(f'eval echo ~{ssh_user}', shell=True,
                             capture_output=True, text=True, timeout=10)
            remote_home = (result.stdout or '').strip()
            if remote_home and remote_home != f'~{ssh_user}':
                return ssh_user, remote_home
        except Exception:
            pass
        if ssh_user == 'root':
            return 'root', '/root'
        return ssh_user, f'/home/{ssh_user}'

    # ---- 本地模式 ----
    if klipper_path.startswith('~'):
        for home in iter_local_home_candidates():
            candidate = os.path.join(home, 'klipper')
            if os.path.isdir(candidate):
                klipper_path = candidate
                break
    if os.path.exists(klipper_path):
        user, home = local_owner_info(klipper_path)
        # Klipper 装在 /data 下时（FlyOS/嵌入式），基目录用 /data
        if not IS_WINDOWS and str(klipper_path).startswith('/data/'):
            return user, '/data'
        return user, home
    if not IS_WINDOWS and os.path.isdir('/data/klipper'):
        user, _home = local_owner_info('/data/klipper')
        return user, '/data'
    for home in iter_local_home_candidates():
        if os.path.isdir(os.path.join(home, 'klipper')):
            return local_owner_info(os.path.join(home, 'klipper'))[0], home
    return _get_fallback_user_home()


def get_moonraker_base_url():
    """获取 Moonraker HTTP API 基础 URL"""
    host = config.get('moonraker_host') or ('127.0.0.1' if not is_ssh_mode() else config.get('ssh_host', '127.0.0.1'))
    host = normalize_host_value(host)
    port = config.get('moonraker_port', 7125)
    return f'http://{host}:{port}'


def expand_klipper_path(path, force_local=False):
    """展开 Klipper 路径中的 ``~``。

    * SSH 模式：解析成**远端** POSIX 路径（永远用 ``/``，不受本机是 Windows 影响）。
    * 本地模式：解析成本机路径（Windows 下即 ``C:\\Users\\<用户>\\klipper``）。

    Args:
        path: 路径字符串，支持 ``~`` 前缀
        force_local: 强制本地解析（Kconfig 解析等需要本机文件的场景）
    """
    raw = str(path or '')
    if not raw.startswith('~'):
        # SSH 模式下的绝对路径保持远端写法，不做本机规范化
        if is_ssh_mode() and not force_local:
            return raw.replace('\\', '/')
        return os.path.expanduser(raw)

    suffix = raw[1:]

    # ---- 远端解析 ----
    if is_ssh_mode() and not force_local:
        if is_fast_remote():
            return remote_join('/data', suffix.lstrip('/\\'))
        ssh_user = config.get('ssh_user', 'root')
        remote_home = '/root' if ssh_user == 'root' else f'/home/{ssh_user}'
        try:
            result = run_cmd(f'eval echo ~{ssh_user}', shell=True,
                             capture_output=True, text=True, timeout=10)
            resolved = (result.stdout or '').strip()
            if resolved and resolved != f'~{ssh_user}':
                remote_home = resolved
        except Exception:
            pass
        return remote_join(remote_home, suffix.lstrip('/\\'))

    # ---- 本地解析 ----
    # /data/klipper 优先：FlyOS / 嵌入式系统的常见安装路径（Windows 上不存在）
    if not IS_WINDOWS and os.path.isdir('/data/klipper'):
        return os.path.join('/data', suffix.lstrip('/\\'))
    for home in iter_local_home_candidates():
        candidate = os.path.join(home, suffix.lstrip('/\\'))
        if os.path.isdir(candidate):
            return candidate
    _, fallback_home = _get_fallback_user_home()
    return os.path.join(fallback_home, suffix.lstrip('/\\'))


def get_klipper_python_bin(home_dir):
    """获取 Klipper 的 python 可执行文件路径。

    本地 Windows 模式下 ``klippy-env`` 不适用，直接返回可用的系统 Python
    （打包成 exe 后 ``sys.executable`` 是本程序，不能拿来跑脚本）。
    """
    if is_ssh_mode():
        venv_python = remote_join(home_dir, 'klippy-env/bin/python3')
        try:
            manager = SSHManager.get_instance()
            result = manager.exec_command(f'test -x {venv_python} && echo YES', timeout=10)
            if 'YES' in result.stdout:
                return venv_python
        except Exception:
            pass
        return '/usr/bin/python3'

    if IS_WINDOWS:
        from local_backend import python_executable
        return python_executable() or sys.executable

    venv_python = os.path.join(home_dir, 'klippy-env', 'bin', 'python3')
    if os.path.exists(venv_python):
        return venv_python
    return '/usr/bin/python3'


def path_join(*parts):
    """按当前模式拼路径。

    **这是 Windows 移植里最容易踩的坑**：SSH 模式下目标是 Linux，路径必须用 ``/``；
    但 ``os.path.join`` 在 Windows 上会拼出 ``\\``，远端命令随即失败。
    凡是拼「远端可能用到」的路径（Klipper 目录、out/、katapult 脚本等）都用本函数。
    纯本地路径（BASE_DIR 下的仓库资源）继续用 ``os.path.join``。
    """
    if is_ssh_mode():
        return remote_join(*parts)
    return os.path.join(*parts)


def path_basename(path):
    """取文件名，同时兼容两种分隔符。"""
    return os.path.basename(str(path or '').replace('\\', '/'))


def path_dirname(path):
    """取父目录；SSH 模式下返回 POSIX 写法。"""
    text = str(path or '')
    if is_ssh_mode():
        import posixpath
        return posixpath.dirname(text.replace('\\', '/'))
    return os.path.dirname(text)


def sanitize_manufacturer(mfr):
    """清理厂家名称，防止路径遍历"""
    if not mfr:
        return ''
    # 移除路径遍历字符和特殊字符
    safe = os.path.basename(os.path.normpath(mfr))
    # 只允许字母、数字、连字符、下划线
    safe = re.sub(r'[^a-zA-Z0-9_-]', '', safe)
    return safe

def sanitize_config_id(cid):
    """清理配置ID，防止路径遍历"""
    if not cid:
        return ''
    # 只允许字母、数字、连字符、下划线、点（不含路径分隔符）
    safe = re.sub(r'[^a-zA-Z0-9_.\-]', '', cid)
    # 禁止以点开头（防止 .. 或 .）
    safe = safe.lstrip('.')
    # 禁止包含连续点
    while '..' in safe:
        safe = safe.replace('..', '.')
    return safe


def sudo_write_file(path, content):
    """使用 sudo 写入文件内容（本地/远程兼容）"""
    if is_ssh_mode():
        # SSH 模式：两步法写入（先写临时文件，再 sudo cp 到目标）
        # sudo 密码经 stdin 传输，避免出现在远程命令行中
        encoded = base64.b64encode(content.encode()).decode()
        manager = SSHManager.get_instance()
        from ssh_manager import load_credential
        sudo_pwd = load_credential('sudo_password') or load_credential('ssh_password') or ''
        tmp_path = f'/tmp/fwtool_write_{secrets.token_hex(12)}'
        # 第1步：写入临时文件（无需sudo）
        manager.exec_command(f'echo {shlex.quote(encoded)} | base64 -d > {shlex.quote(tmp_path)}', timeout=10, inject_sudo=False)
        # 第2步：sudo cp 到目标
        if sudo_pwd:
            result = manager.exec_command(
                f"sudo -S -p '' cp {shlex.quote(tmp_path)} {shlex.quote(path)}",
                timeout=10, inject_sudo=False, sudo_password=sudo_pwd
            )
        else:
            result = manager.exec_command(f'sudo cp {shlex.quote(tmp_path)} {shlex.quote(path)}', timeout=10, inject_sudo=False)
        # 清理临时文件
        manager.exec_command(f'rm -f {shlex.quote(tmp_path)}', timeout=5, inject_sudo=False)
        if result.returncode != 0:
            raise Exception(f'写入文件失败 {path}: {result.stderr}')
    elif IS_WINDOWS:
        # Windows 本地模式没有 sudo，也没有需要 root 写入的系统文件
        # （CAN 接口配置等相关功能在本地模式已按 R2 移除）。
        raise ValueError(_t('err.not_supported_on_windows', action=f'写入系统文件 {path}'))
    else:
        # POSIX 本地模式：保持原有 Popen 方式
        proc = subprocess.Popen(
            ['sudo', 'tee', path],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE
        )
        _stdout, stderr = proc.communicate(content.encode(), timeout=30)
        if proc.returncode != 0:
            raise Exception(f'写入文件失败 {path}: {stderr.decode()}')


def sudo_mkdir(path):
    """使用 sudo 创建目录（Windows 本地模式下不适用）"""
    if not is_ssh_mode() and IS_WINDOWS:
        raise ValueError(_t('err.not_supported_on_windows', action=f'创建系统目录 {path}'))
    run_cmd(f'sudo mkdir -p {shlex.quote(path)}', shell=True, capture_output=True, timeout=15)
