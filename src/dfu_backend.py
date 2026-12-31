#!/usr/bin/env python3
"""
DFU 烧录与回读校验（R2 第 1、3 项）
==================================

两条实现路径，优先级从高到低：

1. ``dfu-util``（随包携带或 PATH 中）—— 久经考验，默认走这条；
2. 内置 DfuSe 实现（pyusb）—— 没有 dfu-util 时兜底，Windows 上只要装了
   WinUSB/libusb 驱动（Zadig）即可工作。

两条路径都支持**烧写后回读校验**：把写入区间重新读回主机，与源文件逐字节比对，
并给出 SHA-256。校验失败视为烧录失败。

设备访问前提（Windows）
----------------------
STM32/GD32/APM32 的 DFU 接口需要 WinUSB 或 libusb 驱动。未安装时 pyusb 打不开设备，
本模块会返回明确的「驱动缺失」错误而不是沉默失败。
"""

import hashlib
import os
import re
import subprocess
import time

from platform_support import (
    IS_WINDOWS,
    find_executable,
    needs_privilege_hint,
    subprocess_kwargs,
    temp_dir,
)

# 常见 DFU 设备 VID:PID → 芯片系列
DFU_KNOWN_DEVICES = {
    '0483:df11': 'STM32',
    '314b:0106': 'APM32',
    '28e9:0189': 'GD32',
}

# DFU 类请求
DFU_DETACH = 0
DFU_DNLOAD = 1
DFU_UPLOAD = 2
DFU_GETSTATUS = 3
DFU_CLRSTATUS = 4
DFU_GETSTATE = 5
DFU_ABORT = 6

# DfuSe 特殊命令（写入 wBlockNum=0 的数据块）
DFUSE_SET_ADDRESS = 0x21
DFUSE_ERASE = 0x41
DFUSE_READ_UNPROTECT = 0x92

# DFU 状态机
DFU_STATE_DFU_IDLE = 2
DFU_STATE_DFU_DNLOAD_IDLE = 5
DFU_STATE_DFU_ERROR = 10

USB_CLASS_APP_SPECIFIC = 0xFE
USB_SUBCLASS_DFU = 0x01

DEFAULT_TRANSFER_SIZE = 1024
DEFAULT_TIMEOUT_MS = 10000


class DfuError(Exception):
    """DFU 操作失败。消息面向最终用户，可直接展示。"""

    def __init__(self, message, hint=''):
        super().__init__(message)
        self.message = message
        self.hint = hint


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b''):
            digest.update(chunk)
    return digest.hexdigest()


def parse_address(value, default=0x08000000):
    """解析 ``0x08000000`` / ``134217728`` 形式的地址。"""
    raw = str(value or '').strip()
    if not raw:
        return default
    try:
        return int(raw, 16) if raw.lower().startswith('0x') else int(raw, 0)
    except ValueError:
        raise DfuError(f'无效的烧录地址: {value}')


# ==================== dfu-util 路径 ====================

def dfu_util_path():
    return find_executable('dfu-util')


def _run(cmd, timeout):
    return subprocess.run(
        cmd,
        **subprocess_kwargs(capture_output=True, text=True, timeout=timeout,
                            errors='replace')
    )


def list_devices_via_dfu_util():
    """用 dfu-util -l 列出 DFU 设备。"""
    binary = dfu_util_path()
    if not binary:
        return None
    try:
        result = _run([binary, '-l'], timeout=15)
    except subprocess.TimeoutExpired:
        raise DfuError('dfu-util 列举设备超时')
    except OSError as exc:
        raise DfuError(f'无法执行 dfu-util: {exc}')

    devices = []
    seen = set()
    for line in ((result.stdout or '') + (result.stderr or '')).splitlines():
        if 'Found DFU' not in line:
            continue
        vid_pid_match = re.search(r'\[([0-9a-fA-F]{4}:[0-9a-fA-F]{4})\]', line)
        if not vid_pid_match:
            continue
        vid_pid = vid_pid_match.group(1).lower()
        serial_match = re.search(r'serial="([^"]*)"', line)
        serial = serial_match.group(1) if serial_match else ''
        # GD32 等设备序列号含非 ASCII 原始字节，解码后无法用于 -S 过滤
        if serial and not re.fullmatch(r'[\x20-\x7e]+', serial):
            serial = ''
        path_match = re.search(r'path="([^"]*)"', line)
        usb_path = path_match.group(1) if path_match else ''
        alt_match = re.search(r'alt=(\d+)', line)
        devnum_match = re.search(r'devnum=(\d+)', line)
        key = (vid_pid, serial, usb_path, devnum_match.group(1) if devnum_match else '')
        if key in seen:
            continue
        seen.add(key)
        devices.append({
            'vid_pid': vid_pid,
            'serial': serial,
            'usb_path': usb_path,
            'devnum': devnum_match.group(1) if devnum_match else '',
            'alt': int(alt_match.group(1)) if alt_match else 0,
            'chip': DFU_KNOWN_DEVICES.get(vid_pid, ''),
            'backend': 'dfu-util',
        })
    return devices


def _dfu_util_filter(device):
    """把设备描述转成 dfu-util 的过滤参数。"""
    args = []
    vid_pid = (device or {}).get('vid_pid') or ''
    if vid_pid:
        args += ['-d', vid_pid]
    serial = (device or {}).get('serial') or ''
    if serial:
        args += ['-S', serial]
    usb_path = (device or {}).get('usb_path') or ''
    if usb_path:
        args += ['-p', usb_path]
    return args


def flash_via_dfu_util(firmware_path, address, device=None, log=None,
                       timeout=180):
    """用 dfu-util 写入固件。返回 (成功, 输出)。"""
    binary = dfu_util_path()
    if not binary:
        raise DfuError('未找到 dfu-util')
    emit = log or (lambda _msg: None)

    # 部分板卡的 DFU 接口在 alt=0，部分在 alt=1；按顺序尝试。
    libusb_fatal = (
        'LIBUSB_ERROR_OTHER', 'LIBUSB_ERROR_NOT_FOUND', 'LIBUSB_ERROR_NO_DEVICE',
        'LIBUSB_ERROR_ACCESS', 'Cannot claim interface', 'Cannot set alternate interface',
    )
    last_output = ''
    for alt in (0, 1):
        cmd = [binary, '-a', str(alt)] + _dfu_util_filter(device) + [
            '--dfuse-address', f'0x{address:08X}',
            '-D', firmware_path,
        ]
        emit(f'执行: {" ".join(cmd[1:])}')
        try:
            result = _run(cmd, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise DfuError('dfu-util 烧录超时')
        last_output = (result.stdout or '') + (result.stderr or '')
        if result.returncode == 0:
            return True, last_output
        if not any(marker in last_output for marker in libusb_fatal):
            return False, last_output
        emit(f'alt={alt} 无法访问设备，尝试 alt={1 - alt}')
    return False, last_output


def readback_via_dfu_util(address, length, device=None, timeout=180):
    """用 dfu-util 回读指定区间，返回字节内容。"""
    binary = dfu_util_path()
    if not binary:
        raise DfuError('未找到 dfu-util')
    out_path = os.path.join(temp_dir('dfu'), f'readback_{int(time.time() * 1000)}.bin')
    try:
        for alt in (0, 1):
            cmd = [binary, '-a', str(alt)] + _dfu_util_filter(device) + [
                '-s', f'0x{address:08X}:{length}',
                '-U', out_path,
            ]
            try:
                result = _run(cmd, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise DfuError('dfu-util 回读超时')
            if result.returncode == 0 and os.path.isfile(out_path):
                with open(out_path, 'rb') as handle:
                    return handle.read(length)
        output = (result.stdout or '') + (result.stderr or '')
        raise DfuError('回读失败: ' + (output.strip().splitlines()[-1] if output.strip() else '未知错误'))
    finally:
        try:
            os.remove(out_path)
        except OSError:
            pass


# ==================== 内置 DfuSe 实现（pyusb） ====================

def _import_usb():
    try:
        import usb.core
        import usb.util
        return usb.core, usb.util
    except ImportError:
        raise DfuError(
            'pyusb 未安装，且未找到 dfu-util，无法进行 DFU 操作',
            hint='请安装 pyusb（pip install pyusb）或把 dfu-util 放进 tools/ 目录'
        )


def _usb_backend_error_hint():
    if IS_WINDOWS:
        return ('Windows 需要 libusb-1.0.dll 与 WinUSB 驱动：把 libusb-1.0.dll 放到 '
                'tools/ 目录，并用 Zadig 给 DFU 设备安装 WinUSB 驱动。')
    return needs_privilege_hint()


def _find_dfu_interface(device, usb_util):
    """找出设备上的 DFU 接口（类 0xFE / 子类 0x01）。"""
    for cfg in device:
        for intf in cfg:
            if (intf.bInterfaceClass == USB_CLASS_APP_SPECIFIC
                    and intf.bInterfaceSubClass == USB_SUBCLASS_DFU):
                return cfg, intf
    return None, None


def _dfu_functional_transfer_size(device, interface):
    """从 DFU 功能描述符读取 wTransferSize，失败时用默认值。"""
    try:
        raw = device.ctrl_transfer(0x81, 0x06, (0x21 << 8), interface.bInterfaceNumber, 255)
        data = bytes(raw)
        # 功能描述符: bLength(9) bDescriptorType(0x21) bmAttributes wDetachTimeOut wTransferSize bcdDFUVersion
        for offset in range(0, max(0, len(data) - 8)):
            if data[offset] == 9 and data[offset + 1] == 0x21:
                size = data[offset + 5] | (data[offset + 6] << 8)
                if 64 <= size <= 4096:
                    return size
    except Exception:
        pass
    return DEFAULT_TRANSFER_SIZE


class _DfuSeDevice:
    """最小可用的 DfuSe（ST DFU 扩展）客户端。"""

    def __init__(self, device, interface, alt_setting=0):
        self.device = device
        self.interface = interface
        self.intf_num = interface.bInterfaceNumber
        self.alt_setting = alt_setting
        self.transfer_size = _dfu_functional_transfer_size(device, interface)

    # --- 底层控制传输 ---
    def _out(self, request, value, data=b''):
        return self.device.ctrl_transfer(
            0x21, request, value, self.intf_num, data, DEFAULT_TIMEOUT_MS)

    def _in(self, request, value, length):
        return self.device.ctrl_transfer(
            0xA1, request, value, self.intf_num, length, DEFAULT_TIMEOUT_MS)

    def get_status(self):
        data = bytes(self._in(DFU_GETSTATUS, 0, 6))
        if len(data) < 6:
            raise DfuError('DFU 状态读取失败（返回长度异常）')
        status = data[0]
        poll_timeout = data[1] | (data[2] << 8) | (data[3] << 16)
        state = data[4]
        return status, poll_timeout, state

    def clear_status(self):
        try:
            self._out(DFU_CLRSTATUS, 0)
        except Exception:
            pass

    def abort(self):
        try:
            self._out(DFU_ABORT, 0)
        except Exception:
            pass

    def wait_idle(self, label=''):
        """等待设备回到空闲态；出错时抛出可读异常。"""
        for _ in range(200):
            status, poll_timeout, state = self.get_status()
            if state == DFU_STATE_DFU_ERROR:
                self.clear_status()
                raise DfuError(f'DFU 设备报错（状态码 {status}）{(" @ " + label) if label else ""}')
            if poll_timeout:
                time.sleep(min(poll_timeout, 5000) / 1000.0)
            if state in (DFU_STATE_DFU_IDLE, DFU_STATE_DFU_DNLOAD_IDLE):
                return state
        raise DfuError(f'DFU 设备长时间未就绪{(" @ " + label) if label else ""}')

    def ensure_idle(self):
        status, _poll, state = self.get_status()
        if state == DFU_STATE_DFU_ERROR:
            self.clear_status()
        elif state not in (DFU_STATE_DFU_IDLE,):
            self.abort()
        self.wait_idle('初始化')

    # --- DfuSe 命令 ---
    def set_address_pointer(self, address):
        payload = bytes([DFUSE_SET_ADDRESS,
                         address & 0xFF,
                         (address >> 8) & 0xFF,
                         (address >> 16) & 0xFF,
                         (address >> 24) & 0xFF])
        self._out(DFU_DNLOAD, 0, payload)
        self.wait_idle('设置地址指针')

    def erase_page(self, address):
        payload = bytes([DFUSE_ERASE,
                         address & 0xFF,
                         (address >> 8) & 0xFF,
                         (address >> 16) & 0xFF,
                         (address >> 24) & 0xFF])
        self._out(DFU_DNLOAD, 0, payload)
        self.wait_idle('擦除')

    def write(self, address, data, progress=None):
        """按 transfer_size 分块写入。"""
        self.ensure_idle()
        self.set_address_pointer(address)
        total = len(data)
        block_num = 2  # DfuSe 数据块从 2 开始
        written = 0
        while written < total:
            chunk = data[written:written + self.transfer_size]
            self._out(DFU_DNLOAD, block_num, chunk)
            self.wait_idle('写入')
            written += len(chunk)
            block_num += 1
            if progress:
                progress(written, total)
        # 发送零长度块结束下载
        self._out(DFU_DNLOAD, 0, b'')
        try:
            self.wait_idle('结束写入')
        except DfuError:
            # manifest 阶段部分设备会直接复位，属正常现象
            pass

    def read(self, address, length, progress=None):
        """回读指定区间。"""
        self.ensure_idle()
        self.abort()
        self.wait_idle('回读准备')
        self.set_address_pointer(address)
        self.abort()
        self.wait_idle('回读定位')
        result = bytearray()
        block_num = 2
        while len(result) < length:
            want = min(self.transfer_size, length - len(result))
            chunk = bytes(self._in(DFU_UPLOAD, block_num, want))
            if not chunk:
                break
            result.extend(chunk)
            block_num += 1
            if progress:
                progress(len(result), length)
            if len(chunk) < want:
                break
        self.abort()
        return bytes(result[:length])


def _open_dfu_device(target=None):
    """打开匹配的 DFU 设备，返回 (_DfuSeDevice, 设备信息)。"""
    usb_core, usb_util = _import_usb()

    want_vid_pid = (target or {}).get('vid_pid') or ''
    want_serial = (target or {}).get('serial') or ''

    try:
        candidates = list(usb_core.find(find_all=True))
    except Exception as exc:
        raise DfuError(f'USB 枚举失败: {exc}', hint=_usb_backend_error_hint())

    for device in candidates:
        cfg, intf = _find_dfu_interface(device, usb_util)
        if intf is None:
            continue
        vid_pid = f'{device.idVendor:04x}:{device.idProduct:04x}'
        if want_vid_pid and vid_pid != want_vid_pid.lower():
            continue
        serial = ''
        try:
            serial = usb_util.get_string(device, device.iSerialNumber) or ''
        except Exception:
            serial = ''
        if want_serial and serial and serial != want_serial:
            continue
        try:
            if IS_WINDOWS:
                # Windows 上 set_configuration 可能因驱动未就绪而失败，不致命
                try:
                    device.set_configuration()
                except Exception:
                    pass
            else:
                device.set_configuration()
            usb_util.claim_interface(device, intf.bInterfaceNumber)
        except Exception as exc:
            raise DfuError(
                f'无法打开 DFU 设备 {vid_pid}: {exc}',
                hint=_usb_backend_error_hint()
            )
        info = {
            'vid_pid': vid_pid,
            'serial': serial,
            'chip': DFU_KNOWN_DEVICES.get(vid_pid, ''),
            'backend': 'pyusb',
            'alt': intf.bAlternateSetting,
        }
        return _DfuSeDevice(device, intf, intf.bAlternateSetting), info

    raise DfuError('未找到处于 DFU 模式的设备', hint=dfu_mode_hint())


def list_devices_via_pyusb():
    """用 pyusb 列出 DFU 设备（不打开设备，只读描述符）。"""
    try:
        usb_core, usb_util = _import_usb()
    except DfuError:
        return []
    devices = []
    try:
        candidates = list(usb_core.find(find_all=True))
    except Exception:
        return []
    for device in candidates:
        try:
            _cfg, intf = _find_dfu_interface(device, usb_util)
        except Exception:
            # 枚举瞬间有设备在断开/重扫时，单个描述符读取失败应跳过，
            # 不能让整个检测接口 500
            continue
        if intf is None:
            continue
        vid_pid = f'{device.idVendor:04x}:{device.idProduct:04x}'
        serial = ''
        try:
            serial = usb_util.get_string(device, device.iSerialNumber) or ''
        except Exception:
            pass
        devices.append({
            'vid_pid': vid_pid,
            'serial': serial,
            'usb_path': '',
            'devnum': str(getattr(device, 'address', '') or ''),
            'alt': intf.bAlternateSetting,
            'chip': DFU_KNOWN_DEVICES.get(vid_pid, ''),
            'backend': 'pyusb',
        })
    return devices


# ==================== 对外统一接口 ====================

def dfu_mode_hint():
    """「怎么进 DFU 模式」的操作提示，烧录失败时回给用户。"""
    return (
        '请重新让主板进入 DFU 模式：\n'
        '  方法一：按住 BOOT 键不放 → 按一下 RESET 键后松开 → 松开 BOOT 键 → 重新烧录\n'
        '  方法二：拔掉 USB 线 → 按住 BOOT 键 → 插上 USB 线后松开 BOOT 键 → 重新烧录\n'
        '若仍失败：换一根短 USB 线、直连主机 USB 口（不要经过 HUB 或扩展坞）、换一个 USB 口。'
    )


def available_backends():
    """当前可用的 DFU 后端，按优先级排列。"""
    backends = []
    if dfu_util_path():
        backends.append('dfu-util')
    try:
        _import_usb()
        backends.append('pyusb')
    except DfuError:
        pass
    return backends


def list_dfu_devices():
    """列出 DFU 设备；dfu-util 不可用时自动用 pyusb。"""
    try:
        via_util = list_devices_via_dfu_util()
    except DfuError:
        via_util = None
    if via_util:
        return via_util
    pyusb_devices = list_devices_via_pyusb()
    if pyusb_devices:
        return pyusb_devices
    return via_util or []


def flash_firmware(firmware_path, address='0x08000000', device=None,
                   verify=True, log=None, backend=None):
    """烧录固件并（默认）回读校验。

    返回 dict：
        {'success': bool, 'output': str, 'verified': bool|None,
         'sha256': str, 'readback_sha256': str, 'backend': str,
         'bytes': int, 'hint': str}
    """
    emit = log or (lambda _msg: None)
    if not os.path.isfile(firmware_path):
        raise DfuError(f'固件文件不存在: {firmware_path}')

    size = os.path.getsize(firmware_path)
    if size <= 0:
        raise DfuError('固件文件为空')
    with open(firmware_path, 'rb') as handle:
        payload = handle.read()
    source_sha = _sha256_bytes(payload)
    start = parse_address(address)

    chosen = backend
    if chosen is None:
        chosen = 'dfu-util' if dfu_util_path() else 'pyusb'

    result = {
        'success': False,
        'output': '',
        'verified': None,
        'sha256': source_sha,
        'readback_sha256': '',
        'backend': chosen,
        'bytes': size,
        'hint': '',
    }

    emit(f'固件: {os.path.basename(firmware_path)}（{size} 字节, SHA-256 {source_sha[:16]}…）')
    emit(f'目标地址: 0x{start:08X}，后端: {chosen}')

    if chosen == 'dfu-util':
        ok, output = flash_via_dfu_util(firmware_path, start, device, log=emit)
        result['output'] = output
        result['success'] = ok
        if not ok:
            result['hint'] = dfu_mode_hint()
            return result
    else:
        dfu_device, info = _open_dfu_device(device)
        result['backend'] = 'pyusb'
        emit(f'已打开设备 {info["vid_pid"]}（传输块 {dfu_device.transfer_size} 字节）')
        last_pct = [-1]

        def _progress(done, total):
            pct = int(done * 100 / max(1, total))
            if pct // 10 != last_pct[0] // 10:
                last_pct[0] = pct
                emit(f'写入 {pct}%')

        dfu_device.write(start, payload, progress=_progress)
        result['output'] = '内置 DfuSe 写入完成'
        result['success'] = True

    if not verify:
        emit('已跳过回读校验（调用方要求）')
        return result

    # ---- 烧写后回读校验 ----
    emit('开始回读校验…')
    try:
        if result['backend'] == 'dfu-util':
            readback = readback_via_dfu_util(start, size, device)
        else:
            dfu_device, _info = _open_dfu_device(device)
            readback = dfu_device.read(start, size)
    except DfuError as exc:
        result['verified'] = False
        result['success'] = False
        result['output'] += f'\n回读校验失败: {exc.message}'
        result['hint'] = exc.hint or ''
        return result

    result['readback_sha256'] = _sha256_bytes(readback)
    if len(readback) != size:
        result['verified'] = False
        result['success'] = False
        result['output'] += (f'\n回读校验失败: 期望 {size} 字节，实际读回 {len(readback)} 字节')
        return result
    if readback != payload:
        mismatch = next((i for i in range(size) if readback[i] != payload[i]), -1)
        result['verified'] = False
        result['success'] = False
        result['output'] += (
            f'\n回读校验失败: 内容不一致（首个差异字节偏移 0x{mismatch:X}）'
            f'\n  源文件 SHA-256 : {source_sha}'
            f'\n  回读内容 SHA-256: {result["readback_sha256"]}'
        )
        result['hint'] = '请确认烧录地址与编译时的 Bootloader 偏移一致，然后重新烧录。'
        return result

    result['verified'] = True
    emit(f'回读校验通过（{size} 字节一致，SHA-256 {source_sha[:16]}…）')
    return result


def readback(address, length, device=None, backend=None):
    """只回读，不写入。用于「校验当前固件」。"""
    start = parse_address(address)
    chosen = backend or ('dfu-util' if dfu_util_path() else 'pyusb')
    if chosen == 'dfu-util':
        return readback_via_dfu_util(start, length, device)
    dfu_device, _info = _open_dfu_device(device)
    return dfu_device.read(start, length)


def verify_against_file(firmware_path, address='0x08000000', device=None,
                        backend=None):
    """把设备上的内容和给定固件比对，不写入。"""
    if not os.path.isfile(firmware_path):
        raise DfuError(f'固件文件不存在: {firmware_path}')
    size = os.path.getsize(firmware_path)
    data = readback(address, size, device, backend)
    with open(firmware_path, 'rb') as handle:
        expected = handle.read()
    return {
        'verified': data == expected,
        'bytes': size,
        'sha256': _sha256_bytes(expected),
        'readback_sha256': _sha256_bytes(data),
    }
