#!/usr/bin/env python3
"""
跨平台支持层（R1）
=================

把所有「只有 Linux 才成立」的假设集中到这一个模块里：

* 运行时目录：Linux 用 ``~/.firmware-tool``；Windows 用 ``%LOCALAPPDATA%\\Firmware-Tool``
* 日志 / 缓存 / 临时目录：不再硬编码 ``/tmp``
* 用户与家目录：不再 ``import pwd``（Windows 没有这个模块）
* 外部工具查找：优先用随包携带的 ``tools/`` 目录，再找 PATH
* 子进程创建：Windows 下不弹黑窗
* 远端路径：SSH 远端永远是 POSIX 路径，用 ``remote_join`` 而不是 ``os.path.join``

其余模块只准通过本模块访问这些能力，不要再直接写 ``/tmp`` 或 ``import pwd``。
"""

import os
import shutil
import subprocess
import sys
import tempfile

IS_WINDOWS = os.name == 'nt'
IS_MACOS = sys.platform == 'darwin'
IS_POSIX = not IS_WINDOWS

APP_NAME = 'Firmware-Tool'


def _resolve_base_dir():
    """只读资源（static/、data/、board_configs/）的根目录。

    源码运行时是 src 的上一级；**打包成单目录产物后**模块都在解包目录里，
    ``dirname(dirname(__file__))`` 会跑到解包目录的上一级去，导致板卡数据、
    机型预设、语言包全部读不到。所以 frozen 时必须用解包目录。
    """
    if getattr(sys, 'frozen', False):
        return getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(sys.executable)))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# 项目根目录（打包后为资源解包目录）
BASE_DIR = _resolve_base_dir()


# ==================== 打包状态 ====================

def is_frozen():
    """是否运行在 PyInstaller 打包产物里。"""
    return bool(getattr(sys, 'frozen', False))


def bundle_dir():
    """打包后的资源解包目录；未打包时返回项目根目录。"""
    if is_frozen():
        return getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
    return BASE_DIR


def executable_dir():
    """可执行文件所在目录（绿色版的「程序目录」）。"""
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return BASE_DIR


# ==================== 运行时目录 ====================

def _default_app_data_dir():
    if IS_WINDOWS:
        root = os.environ.get('LOCALAPPDATA') or os.path.join(
            os.path.expanduser('~'), 'AppData', 'Local')
        return os.path.join(root, APP_NAME)
    if IS_MACOS:
        return os.path.join(os.path.expanduser('~'), 'Library',
                            'Application Support', APP_NAME)
    return os.path.join(os.path.expanduser('~'), '.firmware-tool')


def app_data_dir():
    """用户级可写数据目录；可用 FIRMWARE_TOOL_DATA_DIR 覆盖（便携模式用）。"""
    override = os.environ.get('FIRMWARE_TOOL_DATA_DIR')
    path = override or _default_app_data_dir()
    return os.path.abspath(os.path.expanduser(path))


def ensure_private_dir(path):
    """创建目录并尽量收紧权限（POSIX 下 0700；Windows 依赖用户目录 ACL）。"""
    os.makedirs(path, exist_ok=True)
    if IS_POSIX:
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def harden_file(path):
    """收紧单个文件权限（POSIX 0600）。Windows 无等价轻量操作，跳过。"""
    if IS_POSIX:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


def runtime_dir(*parts):
    """运行时子目录，自动创建。"""
    path = os.path.join(app_data_dir(), *parts) if parts else app_data_dir()
    ensure_private_dir(path)
    return path


def log_dir():
    return runtime_dir('logs')


def log_file_path():
    """日志文件路径。无法写入用户目录时退回系统临时目录。"""
    try:
        return os.path.join(log_dir(), 'firmware-tool.log')
    except OSError:
        return os.path.join(tempfile.gettempdir(), 'firmware-tool.log')


def cache_dir(*parts):
    """本地缓存目录（替代旧的 /tmp/fwtool_cache）。"""
    try:
        return runtime_dir('cache', *parts)
    except OSError:
        path = os.path.join(tempfile.gettempdir(), 'fwtool_cache', *parts)
        os.makedirs(path, exist_ok=True)
        return path


def credentials_dir():
    """SSH 凭据目录。"""
    return runtime_dir('credentials')


def writable_data_dir():
    """**可写**运行时数据目录（config.json、通知、备份、上传的 BL 文件等）。

    * 源码运行：``<仓库>/data`` —— 与现状一致，Linux 服务器上的行为不变；
    * 打包运行：``%LOCALAPPDATA%\\Firmware-Tool\\data`` —— 打包产物的解包目录是
      临时目录，进程退出就没了，配置写在那里等于没保存；放用户目录还能让
      升级时直接覆盖程序目录而不丢配置。
    """
    if is_frozen():
        return runtime_dir('data')
    return os.path.join(BASE_DIR, 'data')


def config_file_path():
    """config.json 的实际位置。ssh_manager 与 shared 必须用同一个来源。"""
    return os.path.join(writable_data_dir(), 'config.json')


def seed_user_data_file(name):
    """首次运行时把随包的模板文件复制到可写目录，返回目标路径。

    只在打包运行且目标不存在时复制，不会覆盖用户已有的文件。
    """
    target_dir = writable_data_dir()
    target = os.path.join(target_dir, name)
    if os.path.exists(target) or not is_frozen():
        return target
    source = os.path.join(BASE_DIR, 'data', name)
    if not os.path.isfile(source):
        return target
    try:
        import shutil
        os.makedirs(target_dir, exist_ok=True)
        shutil.copyfile(source, target)
    except OSError:
        pass
    return target


def temp_dir(*parts):
    """本机临时目录（跨平台，不再假设 /tmp 存在）。"""
    path = os.path.join(tempfile.gettempdir(), 'firmware-tool', *parts)
    os.makedirs(path, exist_ok=True)
    return path


# ==================== 用户与家目录 ====================

def local_user_name():
    """当前本机用户名，不依赖 pwd。"""
    for key in ('USER', 'USERNAME', 'LOGNAME'):
        value = os.environ.get(key)
        if value:
            return value
    try:
        import getpass
        return getpass.getuser()
    except Exception:
        return 'user'


def local_user_home():
    return os.path.abspath(os.path.expanduser('~'))


def local_owner_info(path=None):
    """返回 (用户名, 家目录)。

    POSIX 下如果给了存在的路径，用文件属主；Windows 下一律当前用户。
    """
    if path and IS_POSIX:
        try:
            import pwd  # noqa: WPS433 - 仅 POSIX
            stat_info = os.stat(path)
            entry = pwd.getpwuid(stat_info.st_uid)
            if entry.pw_dir:
                return entry.pw_name, entry.pw_dir
        except Exception:
            pass
    return local_user_name(), local_user_home()


def iter_local_home_candidates():
    """可能装着 klipper 的本机家目录候选，按优先级返回。"""
    seen = set()
    candidates = [local_user_home()]
    if IS_POSIX:
        candidates.append('/data')
        try:
            import pwd  # noqa: WPS433
            for entry in sorted(pwd.getpwall(), key=lambda e: e.pw_uid):
                if entry.pw_uid >= 1000 and entry.pw_name not in ('nobody', 'nogroup'):
                    candidates.append(entry.pw_dir)
        except Exception:
            pass
    for item in candidates:
        if item and item not in seen:
            seen.add(item)
            yield item


# ==================== 外部工具查找 ====================

def tools_dir():
    """随包携带的外部工具目录（dfu-util / rp2040_flash 等）。"""
    for candidate in (os.path.join(bundle_dir(), 'tools'),
                      os.path.join(executable_dir(), 'tools'),
                      os.path.join(BASE_DIR, 'tools')):
        if os.path.isdir(candidate):
            return candidate
    return os.path.join(BASE_DIR, 'tools')


def _executable_names(name):
    if IS_WINDOWS and not name.lower().endswith(('.exe', '.bat', '.cmd')):
        return [name + '.exe', name + '.bat', name + '.cmd', name]
    return [name]


def find_executable(name, extra_dirs=()):
    """查找外部可执行文件：随包 tools/ 优先，然后 extra_dirs，最后 PATH。

    返回绝对路径或 None。调用方必须处理 None（给出可读的「工具缺失」提示）。
    """
    search_dirs = [tools_dir(), os.path.join(tools_dir(), name)]
    search_dirs.extend(extra_dirs)
    for directory in search_dirs:
        if not directory or not os.path.isdir(directory):
            continue
        for candidate_name in _executable_names(name):
            candidate = os.path.join(directory, candidate_name)
            if os.path.isfile(candidate):
                return os.path.abspath(candidate)
    for candidate_name in _executable_names(name):
        found = shutil.which(candidate_name)
        if found:
            return found
    return None


# ==================== 子进程 ====================

def subprocess_kwargs(**extra):
    """统一的 subprocess 参数：Windows 下隐藏控制台窗口。"""
    kwargs = dict(extra)
    if IS_WINDOWS:
        kwargs.setdefault('creationflags', getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return kwargs


def needs_privilege_hint():
    """当前平台下，权限不足时该给用户什么建议。"""
    if IS_WINDOWS:
        return '请以管理员身份运行本程序，或确认设备已安装 WinUSB/libusb 驱动（可用 Zadig 安装）。'
    return '请确认当前用户有设备访问权限（udev 规则）或使用 sudo 运行。'


# ==================== 远端（SSH）路径 ====================

def remote_join(*parts):
    """拼接远端 POSIX 路径。不要用 os.path.join：Windows 会拼出反斜杠。"""
    import posixpath
    cleaned = [str(p).replace('\\', '/') for p in parts if p not in (None, '')]
    if not cleaned:
        return ''
    return posixpath.normpath(posixpath.join(*cleaned))


def to_remote_path(path):
    """把本机风格路径转成远端 POSIX 写法（仅用于日志/展示与远端命令拼接）。"""
    return str(path or '').replace('\\', '/')


# ==================== 浏览器 ====================

def open_browser(url):
    """打开系统默认浏览器；失败不抛异常，返回是否成功。"""
    try:
        import webbrowser
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


def platform_label():
    if IS_WINDOWS:
        return 'windows'
    if IS_MACOS:
        return 'macos'
    return 'linux'
