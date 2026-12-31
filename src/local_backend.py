#!/usr/bin/env python3
"""
本地模式后端（R1 / R2）
======================

本地模式在 Windows 上不能再依赖 Linux 专有机制。本模块提供等价实现：

====================  =========================  ================================
能力                  Linux 旧实现               本模块实现
====================  =========================  ================================
串口识别              ``/dev/serial/by-id/*``    ``pyserial``，按 VID/PID + 序列号
USB 设备列表          ``lsusb``                  ``pyusb``（失败时退回 PowerShell）
CAN 接口              ``ip link`` + can-utils    ``python-can`` + 明确适配器
CAN UUID 扫描         socketcan 原始套接字       ``canbus_query.py --driver python-can``
DFU                   ``dfu-util``               随包 ``dfu-util`` 或内置 DfuSe
UF2 (RP2040)          mount/copy/umount          直接写 BOOTSEL 盘符
====================  =========================  ================================

所有函数都是**纯本地**的：SSH 模式不会走到这里（见 routes_* 中的分支）。
每个对外函数都有明确超时，不存在无限等待。
"""

import json
import os
import re
import shutil
import string
import subprocess
import time

from platform_support import (
    IS_WINDOWS,
    find_executable,
    needs_privilege_hint,
    subprocess_kwargs,
)

# Klipper / Katapult 设备的识别关键字（串口描述或序列号里出现即认为相关）
KLIPPER_KEYWORDS = ('klipper', 'katapult', 'canboot')

# 常见主控 USB VID（用于给串口打标签）
KNOWN_USB_VENDORS = {
    0x0483: 'STMicroelectronics',
    0x1d50: 'OpenMoko (Klipper/Katapult/candleLight)',
    0x2e8a: 'Raspberry Pi (RP2040/RP2350)',
    0x314b: 'Geehy (APM32)',
    0x28e9: 'GigaDevice (GD32)',
    0x1a86: 'QinHeng (CH340/CH343)',
    0x0403: 'FTDI',
    0x10c4: 'Silicon Labs (CP210x)',
}

# RP2040 / RP2350 BOOTSEL
RP_VENDOR_ID = 0x2e8a
RP_BOOTSEL_PRODUCT_IDS = (0x0003, 0x000f)

# 已知 USB-CAN 适配器：(VID, PID) → (显示名, python-can bustype)
KNOWN_CAN_ADAPTERS = {
    (0x1d50, 0x606f): ('candleLight / CANable (gs_usb)', 'gs_usb'),
    (0x1209, 0x2323): ('CANable (gs_usb)', 'gs_usb'),
    (0x1d50, 0x6070): ('CANable2 (gs_usb)', 'gs_usb'),
}

# slcan 固件的 CANable 等适配器以虚拟串口出现
SLCAN_SERIAL_KEYWORDS = ('canable', 'slcan', 'usb2can', 'cantact')


class LocalBackendError(Exception):
    """本地操作失败，消息面向最终用户。"""

    def __init__(self, message, hint=''):
        super().__init__(message)
        self.message = message
        self.hint = hint


# ==================== 串口设备 ====================

def _import_serial_tools():
    try:
        from serial.tools import list_ports
        return list_ports
    except ImportError:
        raise LocalBackendError(
            'pyserial 未安装，无法枚举串口设备',
            hint='请执行 pip install pyserial'
        )


def _looks_like_klipper(*fields):
    joined = ' '.join(str(f or '') for f in fields).lower()
    return any(keyword in joined for keyword in KLIPPER_KEYWORDS)


def list_serial_devices():
    """枚举本机串口设备。

    返回与 Linux 版 ``/api/system/serial`` 相同的字段结构，便于前端复用：
    ``path / by_id / display_path / prefer_by_id / devname / model / vendor /
    vid / pid / driver``。

    Windows 没有 ``/dev/serial/by-id``，这里用 ``VID:PID + 序列号`` 合成一个
    稳定标识放进 ``by_id``，作用等价（重新插拔后仍能认出同一块板）。
    """
    list_ports = _import_serial_tools()
    devices = []
    for port in list_ports.comports():
        if port.vid is None:
            # 非 USB 串口（主板 legacy COM1/COM2、蓝牙 SPP 等）默认屏蔽，
            # 与 Linux 版只列 /dev/serial/by-id（纯 USB）的行为对齐
            continue
        vid = f'{port.vid:04x}' if port.vid is not None else ''
        pid = f'{port.pid:04x}' if port.pid is not None else ''
        serial_number = port.serial_number or ''
        vendor = KNOWN_USB_VENDORS.get(port.vid or -1, port.manufacturer or '')
        product = port.product or port.description or ''

        # 合成稳定标识，向 Linux /dev/serial/by-id 命名靠拢：
        # 有序列号 → usb-<厂商>_<产品>_<序列号>-if00-port0
        # 无序列号 → 退到物理位置（by-path 风格），同一 USB 口重插不变
        def _tok(value):
            return re.sub(r'[^A-Za-z0-9._-]+', '_', value).strip('_')

        mfr = _tok(vendor.split()[0]) if vendor else ''
        # Windows 的 product/description 常混着 "(COM33)"，剥掉保证重插稳定
        prod = _tok(re.sub(r'\(COM\d+\)', '', product, flags=re.IGNORECASE)) if product else ''
        if serial_number:
            stable_id = f'usb-{mfr}_{prod}_{_tok(serial_number)}-if00'
        elif port.location and mfr and prod:
            stable_id = f'usb-{mfr}_{prod}_{_tok(str(port.location))}-port0'
        elif port.location:
            stable_id = f'usb-{_tok(str(port.location))}-port0'
        else:
            stable_id = ''

        prefer = _looks_like_klipper(product, serial_number, stable_id)
        devices.append({
            'path': port.device,
            'by_id': stable_id,
            'display_path': stable_id or port.device,
            'prefer_by_id': prefer,
            'devname': port.device,
            'model': product,
            'vendor': vendor,
            'vid': vid,
            'pid': pid,
            'serial': serial_number,
            'driver': (port.hwid or ''),
            'location': port.location or '',
            'is_klipper_like': prefer,
        })
    devices.sort(key=lambda d: (not d['prefer_by_id'], d['path']))
    return devices


def find_serial_by_identity(vid='', pid='', serial_number=''):
    """按 VID/PID/序列号找串口，返回端口名（如 ``COM5``）或 ``None``。

    Windows 下 COM 号会变，但 VID/PID + 序列号稳定 —— 烧录流程用它重新定位设备。
    """
    # 注意不能用 lstrip('0x')：那会把 '0483' 里前导的 '0' 也剥掉，导致匹配不上
    def _normalize_id(value):
        text = str(value or '').strip().lower()
        return text[2:] if text.startswith('0x') else text

    want_vid = _normalize_id(vid)
    want_pid = _normalize_id(pid)
    for device in list_serial_devices():
        if want_vid and device['vid'] != want_vid:
            continue
        if want_pid and device['pid'] != want_pid:
            continue
        if serial_number and device.get('serial') != serial_number:
            continue
        return device['path']
    return None


# ==================== USB 设备列表（替代 lsusb） ====================

def _list_usb_via_pyusb():
    try:
        import usb.core
        import usb.util
    except ImportError:
        return None
    devices = []
    try:
        found = list(usb.core.find(find_all=True))
    except Exception:
        return None
    for device in found:
        vid_pid = f'{device.idVendor:04x}:{device.idProduct:04x}'

        def _string(index):
            try:
                return usb.util.get_string(device, index) or ''
            except Exception:
                return ''

        manufacturer = _string(device.iManufacturer)
        product = _string(device.iProduct)
        serial_number = _string(device.iSerialNumber)
        name = ' '.join(p for p in (manufacturer, product) if p) or \
            KNOWN_USB_VENDORS.get(device.idVendor, '') or 'USB Device'
        devices.append({
            'name': name,
            'usb_id': vid_pid,
            'bus': str(getattr(device, 'bus', '') or ''),
            'device': str(getattr(device, 'address', '') or ''),
            'serial': serial_number,
            'has_product': bool(product),
            'formatted': f'ID {vid_pid} {name}' + (f' SN:{serial_number}' if serial_number else ''),
            'source': 'pyusb',
        })
    return devices


def _list_usb_via_powershell():
    """pyusb 不可用时的兜底：用 PowerShell 读 PnP 设备。"""
    if not IS_WINDOWS:
        return []
    script = (
        "Get-PnpDevice -PresentOnly -Class USB,Ports,Net,HIDClass "
        "| Select-Object -Property FriendlyName,InstanceId "
        "| ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
            **subprocess_kwargs(capture_output=True, text=True, timeout=20,
                                errors='replace')
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0 or not (result.stdout or '').strip():
        return []
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return []
    if isinstance(payload, dict):
        payload = [payload]
    devices = []
    for item in payload:
        instance_id = str(item.get('InstanceId') or '')
        name = str(item.get('FriendlyName') or '').strip()
        match = re.search(r'VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})', instance_id)
        usb_id = f'{match.group(1).lower()}:{match.group(2).lower()}' if match else ''
        if not usb_id:
            continue
        devices.append({
            'name': name or 'USB Device',
            'usb_id': usb_id,
            'bus': '',
            'device': '',
            'serial': '',
            'has_product': bool(name) and name.strip().lower() not in ('usb device', 'unknown usb device'),
            'formatted': f'ID {usb_id} {name}',
            'source': 'powershell',
        })
    return devices


_INTERESTING_USB_VIDS = {f'{v:04x}' for v in KNOWN_USB_VENDORS} | \
    {f'{vid:04x}' for vid, _pid in KNOWN_CAN_ADAPTERS}


def _is_generic_usb(device):
    """没有产品名字符串、又不属于已知板卡/CAN 厂商的裸设备（主板内置 hub 等）。"""
    if device.get('has_product', True):
        return False
    vid = (device.get('usb_id') or '').split(':')[0]
    if vid in _INTERESTING_USB_VIDS:
        return False
    name = (device.get('name') or '').lower()
    return not any(kw in name for kw in ('boot', 'dfu', 'katapult', 'canable', 'candle'))


def list_usb_devices(exclude=''):
    """USB ID 搜索（R2 第 2 项）。``exclude`` 为排除关键字。"""
    devices = _list_usb_via_pyusb()
    if devices is None:
        devices = _list_usb_via_powershell()
    devices = [d for d in devices if not _is_generic_usb(d)]
    if exclude:
        needle = exclude.lower()
        devices = [d for d in devices if needle not in d['formatted'].lower()]
    # 去重：同一 VID:PID + 序列号只留一条
    seen = set()
    unique = []
    for device in devices:
        key = (device['usb_id'], device.get('serial', ''), device['name'])
        if key in seen:
            continue
        seen.add(key)
        unique.append(device)
    unique.sort(key=lambda d: d['usb_id'])
    return unique


# ==================== RP2040 / RP2350 BOOTSEL ====================

def _windows_removable_drives():
    """列出可移动盘符。"""
    drives = []
    if not IS_WINDOWS:
        return drives
    try:
        import ctypes
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
    except Exception:
        return drives
    for index, letter in enumerate(string.ascii_uppercase):
        if not (bitmask >> index) & 1:
            continue
        root = f'{letter}:\\'
        try:
            drive_type = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
        except Exception:
            continue
        if drive_type == 2:  # DRIVE_REMOVABLE
            drives.append(root)
    return drives


def find_rp_bootsel_drives():
    """找出处于 BOOTSEL 模式的 RP2040/RP2350 盘（含 INFO_UF2.TXT 的可移动盘）。"""
    results = []
    if IS_WINDOWS:
        candidates = _windows_removable_drives()
    else:
        candidates = []
        for base in ('/media', '/mnt', '/run/media'):
            if not os.path.isdir(base):
                continue
            for root, dirs, _files in os.walk(base):
                for name in dirs:
                    candidates.append(os.path.join(root, name))
                break
    for root in candidates:
        info_path = os.path.join(root, 'INFO_UF2.TXT')
        if not os.path.isfile(info_path):
            continue
        model = ''
        try:
            with open(info_path, 'r', encoding='utf-8', errors='replace') as handle:
                for line in handle:
                    if line.lower().startswith('model:'):
                        model = line.split(':', 1)[1].strip()
                        break
        except OSError:
            pass
        results.append({'drive': root, 'model': model or 'RP2040/RP2350 BOOTSEL'})
    return results


def find_rp_bootsel_usb():
    """通过 USB 描述符检测 BOOTSEL（盘符尚未挂载时也能发现设备）。"""
    found = []
    for device in list_usb_devices():
        usb_id = device.get('usb_id', '')
        if not usb_id.startswith(f'{RP_VENDOR_ID:04x}:'):
            continue
        try:
            pid = int(usb_id.split(':', 1)[1], 16)
        except ValueError:
            continue
        if pid in RP_BOOTSEL_PRODUCT_IDS:
            found.append({'usb_id': usb_id, 'name': device.get('name', '')})
    return found


def flash_uf2(firmware_path, drive=None, log=None, timeout=60):
    """把 UF2 文件复制到 BOOTSEL 盘完成烧录。

    UF2 烧录没有「读回」通道 —— 设备收到完整 UF2 后会立即重启并从盘符消失，
    因此这里的校验方式是：写入后确认设备已重启（盘符消失）或文件已完整落盘。
    """
    emit = log or (lambda _msg: None)
    if not os.path.isfile(firmware_path):
        raise LocalBackendError(f'固件文件不存在: {firmware_path}')

    targets = [drive] if drive else [d['drive'] for d in find_rp_bootsel_drives()]
    targets = [t for t in targets if t]
    if not targets:
        usb_hits = find_rp_bootsel_usb()
        if usb_hits:
            raise LocalBackendError(
                '检测到 RP2040/RP2350 处于 BOOTSEL 模式，但系统还没有分配盘符',
                hint='请等待几秒让 Windows 挂载 RPI-RP2 盘，然后重新烧录。'
            )
        raise LocalBackendError(
            '未找到处于 BOOTSEL 模式的 RP2040/RP2350 设备',
            hint='请按住 BOOT/BOOTSEL 键后插入 USB 线，确认出现 RPI-RP2 可移动磁盘后重试。'
        )

    target = targets[0]
    size = os.path.getsize(firmware_path)
    dest = os.path.join(target, os.path.basename(firmware_path))
    emit(f'复制 {os.path.basename(firmware_path)}（{size} 字节）到 {target}')
    try:
        shutil.copyfile(firmware_path, dest)
        try:
            with open(dest, 'rb') as handle:
                os.fsync(handle.fileno())
        except OSError:
            pass
    except OSError as exc:
        raise LocalBackendError(
            f'写入 BOOTSEL 盘失败: {exc}',
            hint=needs_privilege_hint()
        )

    # 设备重启后盘符消失 → 视为烧录成功
    deadline = time.time() + min(timeout, 30)
    while time.time() < deadline:
        if not os.path.isdir(target) or not os.path.isfile(os.path.join(target, 'INFO_UF2.TXT')):
            emit('设备已重启，UF2 烧录完成')
            return {'success': True, 'drive': target, 'bytes': size,
                    'verified': True,
                    'output': f'UF2 已写入 {target} 并由设备校验后重启'}
        time.sleep(0.5)
    emit('文件已写入，但设备未在预期时间内重启')
    return {'success': True, 'drive': target, 'bytes': size, 'verified': None,
            'output': ('UF2 文件已写入，但设备未在 30 秒内重启。'
                       '请确认板卡已重新上电；若盘符仍在，说明 UF2 可能被拒绝。')}


# ==================== CAN 适配器 ====================

def detect_can_adapters(configured=()):
    """枚举本机可用的 CAN 适配器。

    Windows 没有 ``ip link`` 的概念，这里返回「适配器 + 驱动类型 + 通道」三元组，
    前端据此让用户选择，而不是让用户猜 ``can0``。

    返回项字段：``ifname``（给前端当接口名用）、``label``、``bustype``、
    ``channel``、``operstate``、``source``。
    """
    adapters = []
    seen = set()

    def _add(ifname, label, bustype, channel, source, operstate='UNKNOWN'):
        key = (bustype, str(channel))
        if key in seen:
            return
        seen.add(key)
        adapters.append({
            'ifname': ifname,
            'label': label,
            'bustype': bustype,
            'channel': channel,
            'operstate': operstate,
            'source': source,
        })

    # 1. 用户在设置里显式配置的适配器优先
    for item in configured or ():
        if not isinstance(item, dict):
            continue
        bustype = str(item.get('bustype') or '').strip()
        channel = item.get('channel')
        if not bustype or channel in (None, ''):
            continue
        name = str(item.get('name') or f'{bustype}:{channel}')
        _add(name, f'{name}（已配置）', bustype, channel, 'config', 'UP')

    # 2. gs_usb / candleLight 原生设备
    for device in list_usb_devices():
        usb_id = device.get('usb_id', '')
        try:
            vid_str, pid_str = usb_id.split(':', 1)
            vid, pid = int(vid_str, 16), int(pid_str, 16)
        except (ValueError, AttributeError):
            continue
        known = KNOWN_CAN_ADAPTERS.get((vid, pid))
        if known:
            label, bustype = known
            _add(f'{bustype}0', label, bustype, 0, 'usb', 'UP')

    # 3. slcan：虚拟串口形态的 CAN 适配器
    try:
        for port in list_serial_devices():
            text = ' '.join(str(port.get(k) or '') for k in ('model', 'vendor', 'driver')).lower()
            if any(keyword in text for keyword in SLCAN_SERIAL_KEYWORDS):
                _add(port['path'], f'{port["model"] or "slcan"} @ {port["path"]}',
                     'slcan', port['path'], 'serial', 'UP')
    except LocalBackendError:
        pass

    # 4. PCAN：只在真的装了 PEAK 驱动时才列出。
    #    注意不能只看 `import can.interfaces.pcan` 是否成功 —— python-can 自带该模块，
    #    那样会在任何机器上都报出一个不存在的适配器。
    if IS_WINDOWS:
        import ctypes.util
        if ctypes.util.find_library('PCANBasic') or \
                os.path.exists(os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                                            'System32', 'PCANBasic.dll')):
            _add('PCAN_USBBUS1', 'PEAK PCAN-USB', 'pcan', 'PCAN_USBBUS1', 'driver')

    return adapters


def can_available():
    """python-can 是否可用。"""
    try:
        import can  # noqa: F401
        return True
    except ImportError:
        return False


def resolve_can_target(iface, adapters=None, bitrate=1000000):
    """把前端传来的接口名解析成 python-can 的 (bustype, channel, bitrate)。"""
    adapters = adapters if adapters is not None else detect_can_adapters()
    for adapter in adapters:
        if str(adapter.get('ifname')) == str(iface) or str(adapter.get('channel')) == str(iface):
            return adapter.get('bustype', 'slcan'), adapter.get('channel', iface), bitrate
    # 兜底：当成 slcan 串口名（COM5 这种）
    return 'slcan', iface, bitrate


# ==================== Katapult 烧录 ====================

def katapult_flashtool(katapult_path):
    """定位 Katapult 的 flashtool.py。"""
    candidates = []
    if katapult_path:
        candidates.append(os.path.join(katapult_path, 'scripts', 'flashtool.py'))
        candidates.append(os.path.join(katapult_path, 'flashtool.py'))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return os.path.abspath(candidate), candidates
    return None, candidates


def python_executable():
    """用于跑 flashtool.py 的 Python。

    打包成 exe 后 ``sys.executable`` 是我们自己的程序，不能用来跑脚本，
    因此优先找系统 Python。
    """
    import sys
    from platform_support import is_frozen
    if not is_frozen():
        return sys.executable
    for name in ('python', 'python3', 'py'):
        found = find_executable(name)
        if found:
            return found
    return ''
