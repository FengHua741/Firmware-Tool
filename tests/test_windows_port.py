"""
Windows 迁移相关测试（R1-R7）
============================

这些测试在 Linux CI 上也能跑：凡是平台相关的分支都通过打补丁模拟 Windows，
不依赖真实的 Windows、串口、CAN 适配器或 DFU 设备。

重点覆盖：

* R1  路径层：远端路径永远是 POSIX；本地路径跟随平台
* R2  功能裁剪：本地模式恰好只剩需求规定的四项能力
* R3  **不允许无限挂起**：通道读取与锁等待都有 deadline（回归测试）
* R4  通知按天数/条数淘汰
* R5  三语语言包键对齐、占位符一致
* R6  端口让位与地址上报
* R7  主机密钥按设备移除、凭据重置、失败原因分类
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import platform_support
import feature_flags
import i18n
import ssh_manager
import server_control
import dfu_backend
import local_backend


# ==================== R1：跨平台路径 ====================

class PlatformPathTests(unittest.TestCase):
    def test_remote_join_always_uses_posix_separators(self):
        # Windows 上用 os.path.join 会拼出反斜杠，远端命令随即失败
        self.assertEqual(
            platform_support.remote_join('/home/pi', 'klipper', 'out'),
            '/home/pi/klipper/out')
        self.assertEqual(
            platform_support.remote_join('/home/pi\\klipper', 'out/klipper.bin'),
            '/home/pi/klipper/out/klipper.bin')

    def test_to_remote_path_normalizes_backslashes(self):
        self.assertEqual(platform_support.to_remote_path(r'\data\klipper'),
                         '/data/klipper')

    def test_app_data_dir_follows_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {'FIRMWARE_TOOL_DATA_DIR': tmp}):
                self.assertEqual(platform_support.app_data_dir(),
                                 os.path.abspath(tmp))

    def test_app_data_dir_uses_localappdata_on_windows(self):
        with mock.patch.object(platform_support, 'IS_WINDOWS', True), \
                mock.patch.dict(os.environ, {'LOCALAPPDATA': r'C:\Users\tester\AppData\Local'},
                                clear=False):
            os.environ.pop('FIRMWARE_TOOL_DATA_DIR', None)
            path = platform_support._default_app_data_dir()
        # 在 Linux 上跑这个测试时分隔符会是 '/'，只校验基于 LOCALAPPDATA 的组成部分
        self.assertIn('AppData', path)
        self.assertTrue(path.endswith('Firmware-Tool'), msg=path)
        self.assertNotIn('.firmware-tool', path, '不应回落到 Linux 的点目录')

    def test_find_executable_prefers_bundled_tools_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundled = os.path.join(tmp, 'dfu-util')
            with open(bundled, 'w', encoding='utf-8') as handle:
                handle.write('#!/bin/sh\n')
            os.chmod(bundled, 0o755)
            with mock.patch.object(platform_support, 'tools_dir', return_value=tmp):
                found = platform_support.find_executable('dfu-util')
        self.assertEqual(found, bundled)

    def test_find_executable_returns_none_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(platform_support, 'tools_dir', return_value=tmp):
                self.assertIsNone(
                    platform_support.find_executable('definitely-not-a-real-tool-xyz'))

    def test_local_owner_info_does_not_need_pwd(self):
        # Windows 上没有 pwd 模块；该函数必须在 pwd 不可用时仍然工作
        user, home = platform_support.local_owner_info()
        self.assertTrue(user)
        self.assertTrue(os.path.isabs(home))


class PathJoinDispatchTests(unittest.TestCase):
    """shared.path_join：SSH 模式拼远端 POSIX，本地模式拼本机路径。"""

    def test_ssh_mode_produces_posix_path(self):
        import shared
        with mock.patch.object(shared, 'is_ssh_mode', return_value=True):
            self.assertEqual(shared.path_join('/home/pi', 'klipper', 'out'),
                             '/home/pi/klipper/out')

    def test_local_mode_uses_native_join(self):
        import shared
        with mock.patch.object(shared, 'is_ssh_mode', return_value=False):
            self.assertEqual(shared.path_join('base', 'sub'),
                             os.path.join('base', 'sub'))

    def test_path_basename_handles_both_separators(self):
        import shared
        self.assertEqual(shared.path_basename('/home/pi/out/klipper.bin'), 'klipper.bin')
        self.assertEqual(shared.path_basename(r'C:\tmp\klipper.uf2'), 'klipper.uf2')


# ==================== R2：本地模式功能裁剪 ====================

class FeatureFlagTests(unittest.TestCase):
    def setUp(self):
        feature_flags.reset_toolchain_cache()

    def tearDown(self):
        feature_flags.reset_toolchain_cache()

    def _local(self, config=None):
        with mock.patch.object(feature_flags, '_detect_local_toolchain', return_value=False):
            return feature_flags.active_features(config or {}, ssh_mode=False)

    def test_local_mode_keeps_exactly_the_four_required_capabilities(self):
        enabled = self._local()
        # R2：DFU 烧录、设备搜索、固件烧录（含回读校验）、配置生成器
        self.assertEqual(
            enabled,
            {'dfu_flash', 'device_search', 'firmware_flash', 'config_generator',
             'notifications'})

    def test_local_mode_removes_every_module_listed_in_requirements(self):
        enabled = self._local()
        for name in feature_flags.LOCAL_MODE_REMOVED_FEATURES:
            with self.subTest(feature=name):
                self.assertNotIn(name, enabled)

    def test_ssh_mode_keeps_all_features(self):
        enabled = feature_flags.active_features({}, ssh_mode=True)
        self.assertEqual(enabled, set(feature_flags.ALL_FEATURES))

    def test_local_compile_enabled_when_toolchain_detected(self):
        with mock.patch.object(feature_flags, '_detect_local_toolchain', return_value=True):
            enabled = feature_flags.active_features({}, ssh_mode=False)
        self.assertIn('firmware_compile', enabled)

    def test_config_override_can_reopen_a_trimmed_module(self):
        config = {'local_features': {'backup_restore': True}}
        self.assertIn('backup_restore', self._local(config))

    def test_config_override_ignores_unknown_feature_names(self):
        config = {'local_features': {'not_a_feature': True}}
        self.assertNotIn('not_a_feature', self._local(config))

    def test_feature_state_reports_mode_and_flags(self):
        state = feature_flags.feature_state({}, ssh_mode=False)
        self.assertEqual(state['mode'], 'local')
        self.assertFalse(state['features']['camera'])
        self.assertTrue(state['features']['config_generator'])


# ==================== R5：语言包 ====================

class LanguagePackTests(unittest.TestCase):
    def setUp(self):
        self.catalogs = {}
        for lang in i18n.SUPPORTED_LANGUAGES:
            path = ROOT / 'static' / 'i18n' / f'{lang}.json'
            self.assertTrue(path.is_file(), f'缺少语言包 {path}')
            self.catalogs[lang] = json.loads(path.read_text(encoding='utf-8'))

    def test_all_languages_have_identical_key_sets(self):
        base = set(self.catalogs[i18n.DEFAULT_LANGUAGE])
        for lang, catalog in self.catalogs.items():
            with self.subTest(lang=lang):
                self.assertEqual(set(catalog), base)

    def test_non_chinese_packs_have_no_leftover_chinese(self):
        import re
        cjk = re.compile(r'[\u4e00-\u9fff]')
        for lang in ('en', 'ru'):
            for key, text in self.catalogs[lang].items():
                with self.subTest(lang=lang, key=key):
                    self.assertIsNone(cjk.search(text),
                                      f'{lang}/{key} 仍含中文: {text!r}')

    def test_placeholders_match_across_languages(self):
        import re
        holder = re.compile(r'\{([a-zA-Z_][a-zA-Z0-9_]*)\}')
        base = self.catalogs[i18n.DEFAULT_LANGUAGE]
        for lang, catalog in self.catalogs.items():
            for key, text in catalog.items():
                with self.subTest(lang=lang, key=key):
                    self.assertEqual(set(holder.findall(text)),
                                     set(holder.findall(base[key])))

    def test_translate_substitutes_parameters(self):
        text = i18n.translate('err.feature_disabled', lang='en', feature='camera')
        self.assertIn('camera', text)
        self.assertNotIn('{feature}', text)

    def test_translate_falls_back_to_default_language(self):
        # 不存在的键回落为键本身，不抛异常
        self.assertEqual(i18n.translate('no.such.key.exists', lang='ru'),
                         'no.such.key.exists')

    def test_normalize_language_maps_regional_tags(self):
        cases = {'en-US': 'en', 'ru_RU': 'ru', 'zh': 'zh-CN',
                 'zh-TW': 'zh-CN', 'ZH-cn': 'zh-CN', 'fr': ''}
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(i18n.normalize_language(value), expected)

    def test_error_payload_carries_key_and_params(self):
        payload = i18n.error_payload('err.invalid_can_iface', lang='en', iface='can9')
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error_key'], 'err.invalid_can_iface')
        self.assertEqual(payload['error_params'], {'iface': 'can9'})
        self.assertIn('can9', payload['error'])


# ==================== R3：不允许无限挂起 ====================

class _StuckChannel:
    """模拟一个远端进程挂住、永远不返回退出码的通道。"""

    def __init__(self):
        self.closed = False
        self.status_event = threading.Event()  # 永不 set

    def recv_ready(self):
        return False

    def recv_stderr_ready(self):
        return False

    def exit_status_ready(self):
        return False

    def sendall(self, _data):
        pass

    def shutdown_write(self):
        pass

    def close(self):
        self.closed = True

    def recv_exit_status(self):
        raise AssertionError('超时后不应再等待退出码')


class SshNoHangTests(unittest.TestCase):
    """R3 回归测试：这类场景在旧实现里会让请求线程永久阻塞。"""

    def test_stuck_channel_times_out_instead_of_blocking_forever(self):
        manager = ssh_manager.SSHManager()
        channel = _StuckChannel()
        started = time.time()
        with self.assertRaises(ssh_manager.SshFailure) as caught:
            manager._collect_channel(channel, deadline=started + 0.3)
        elapsed = time.time() - started
        self.assertEqual(caught.exception.code, 'command_timeout')
        self.assertTrue(channel.closed, '超时后必须关闭通道，避免连接堆积')
        self.assertLess(elapsed, 5, f'应在 deadline 附近返回，实际 {elapsed:.2f}s')

    def test_lock_acquisition_has_timeout_and_readable_error(self):
        lock = threading.Lock()
        lock.acquire()
        try:
            started = time.time()
            with self.assertRaises(ssh_manager.SshFailure) as caught:
                with ssh_manager._acquire(lock, 0.2, '测试锁'):
                    pass
            self.assertEqual(caught.exception.code, 'ssh_lock_timeout')
            self.assertTrue(caught.exception.hint, '锁超时必须给出可操作建议')
            self.assertLess(time.time() - started, 5)
        finally:
            lock.release()

    def test_default_timeout_is_applied_when_caller_passes_none(self):
        # 旧实现里大量调用点传 None，等价于「永不超时」
        self.assertEqual(ssh_manager._bounded_timeout(None),
                         ssh_manager.DEFAULT_CMD_TIMEOUT)
        self.assertEqual(ssh_manager._bounded_timeout(0),
                         ssh_manager.DEFAULT_CMD_TIMEOUT)
        self.assertEqual(ssh_manager._bounded_timeout('bad'),
                         ssh_manager.DEFAULT_CMD_TIMEOUT)

    def test_timeout_is_capped(self):
        self.assertEqual(ssh_manager._bounded_timeout(10 ** 9),
                         ssh_manager.MAX_CMD_TIMEOUT)

    def test_collect_channel_returns_output_and_exit_code(self):
        class _OkChannel:
            def __init__(self):
                self.status_event = threading.Event()
                self.status_event.set()
                self._out = [b'hello\n']
                self._err = [b'warn\n']

            def recv_ready(self):
                return bool(self._out)

            def recv_stderr_ready(self):
                return bool(self._err)

            def recv(self, _n):
                return self._out.pop(0) if self._out else b''

            def recv_stderr(self, _n):
                return self._err.pop(0) if self._err else b''

            def exit_status_ready(self):
                return True

            def sendall(self, _data):
                pass

            def shutdown_write(self):
                pass

            def recv_exit_status(self):
                return 3

        manager = ssh_manager.SSHManager()
        code, out, err = manager._collect_channel(_OkChannel(), time.time() + 5)
        self.assertEqual(code, 3)
        self.assertEqual(out.strip(), 'hello')
        self.assertEqual(err.strip(), 'warn')

    def test_disconnect_bumps_generation_so_inflight_results_are_dropped(self):
        manager = ssh_manager.SSHManager()
        before = manager.generation
        manager.disconnect()
        self.assertGreater(manager.generation, before)

    def test_disconnect_does_not_block_when_connection_lock_is_held(self):
        """模式切换时若有线程卡在建连里，disconnect 不能跟着一起卡住。"""
        manager = ssh_manager.SSHManager()
        manager._conn_lock.acquire()
        try:
            started = time.time()
            manager.disconnect()
            self.assertLess(time.time() - started, 5)
        finally:
            manager._conn_lock.release()


# ==================== R7：主机密钥与凭据 ====================

class HostKeyAndCredentialTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        base = Path(self.tempdir.name)
        self.known_hosts = base / 'known_hosts'
        self.creds = base / 'ssh_credentials.enc'
        self.key = base / 'ssh_key'
        self.patches = [
            mock.patch.object(ssh_manager, 'CREDENTIALS_DIR', str(base)),
            mock.patch.object(ssh_manager, 'KNOWN_HOSTS_PATH', str(self.known_hosts)),
            mock.patch.object(ssh_manager, 'CREDENTIALS_PATH', str(self.creds)),
            mock.patch.object(ssh_manager, 'KEY_PATH', str(self.key)),
            mock.patch.object(ssh_manager, 'DPAPI_CREDENTIALS_PATH',
                              str(base / 'ssh_credentials.dpapi')),
            mock.patch.object(ssh_manager, '_LEGACY_PATHS', ()),
            mock.patch.object(ssh_manager, '_LEGACY_KNOWN_HOSTS',
                              str(base / 'legacy_known_hosts')),
            mock.patch.object(ssh_manager, '_dpapi_available', return_value=False),
        ]
        for patch in self.patches:
            patch.start()
        ssh_manager._fernet_instance = None

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        ssh_manager._fernet_instance = None
        self.tempdir.cleanup()

    def _write_known_hosts(self):
        # 两台设备各一条记录，用于验证「只删目标设备」
        import paramiko
        host_keys = paramiko.HostKeys()
        key_a = paramiko.RSAKey.generate(1024)
        key_b = paramiko.RSAKey.generate(1024)
        host_keys.add('192.168.1.100', key_a.get_name(), key_a)
        host_keys.add('192.168.1.200', key_b.get_name(), key_b)
        host_keys.save(str(self.known_hosts))
        return key_a, key_b

    def test_remove_host_key_only_affects_the_target_device(self):
        self._write_known_hosts()
        self.assertTrue(ssh_manager.remove_host_key('192.168.1.100'))
        import paramiko
        remaining = paramiko.HostKeys()
        remaining.load(str(self.known_hosts))
        names = {name.split(',')[0] for name in remaining.keys()}
        self.assertNotIn('192.168.1.100', names)
        self.assertIn('192.168.1.200', names)

    def test_remove_host_key_reports_false_for_unknown_host(self):
        self._write_known_hosts()
        self.assertFalse(ssh_manager.remove_host_key('10.0.0.1'))

    def test_update_host_key_replaces_entry_and_keeps_backup(self):
        key_a, _key_b = self._write_known_hosts()
        import paramiko
        new_key = paramiko.RSAKey.generate(1024)
        self.assertTrue(ssh_manager._update_host_key('192.168.1.100', new_key))

        stored = paramiko.HostKeys()
        stored.load(str(self.known_hosts))
        self.assertEqual(stored.lookup('192.168.1.100')[new_key.get_name()], new_key)
        self.assertNotEqual(new_key.asbytes(), key_a.asbytes())
        self.assertTrue(os.path.exists(str(self.known_hosts) + '.bak'),
                        '旧密钥应留一份备份便于回查')
        self.assertIn('192.168.1.100', ssh_manager.get_host_key_updates())

    def test_credentials_roundtrip_and_clear(self):
        ssh_manager.save_credential('ssh_password', 'hunter2')
        self.assertEqual(ssh_manager.load_credential('ssh_password'), 'hunter2')
        self.assertTrue(ssh_manager.has_credential('ssh_password'))
        # 落盘内容不得是明文
        raw = self.creds.read_bytes()
        self.assertNotIn(b'hunter2', raw)

        ssh_manager.clear_credentials()
        self.assertEqual(ssh_manager.load_credential('ssh_password'), '')
        self.assertFalse(self.creds.exists())

    def test_reset_device_credentials_clears_key_and_passwords(self):
        self._write_known_hosts()
        ssh_manager.save_credential('ssh_password', 'hunter2')
        ssh_manager.save_credential('sudo_password', 'hunter2')

        ok, detail = ssh_manager.reset_device_credentials('192.168.1.100')

        self.assertTrue(ok)
        self.assertTrue(detail['host_key_removed'])
        self.assertTrue(detail['credentials_removed'])
        self.assertEqual(ssh_manager.load_credential('ssh_password'), '')
        import paramiko
        remaining = paramiko.HostKeys()
        remaining.load(str(self.known_hosts))
        names = {name.split(',')[0] for name in remaining.keys()}
        self.assertIn('192.168.1.200', names, '不能顺手清掉其他设备的密钥')

    def test_credentials_storage_info_tells_user_where_secrets_live(self):
        info = ssh_manager.credentials_storage_info()
        self.assertIn(info['backend'], ('fernet', 'dpapi'))
        self.assertTrue(info['path'])
        self.assertTrue(info['note'])
        self.assertTrue(info['known_hosts'])


class SshErrorClassificationTests(unittest.TestCase):
    """R7 第 3 条：四类失败必须给出不同的分类，不能统一报「连接失败」。"""

    CASES = {
        'Bad host key from server': 'host_key_mismatch',
        '主机密钥不匹配：设备的密钥已变更': 'host_key_mismatch',
        'Authentication failed.': 'auth_failed',
        'SSH 认证失败：用户名或密码错误': 'auth_failed',
        '[Errno 111] Connection refused': 'connection_refused',
        '端口不通（连接被拒绝）': 'connection_refused',
        '[Errno 113] No route to host': 'no_route',
        '目标不可达：无法路由到 192.168.1.9': 'no_route',
        'Connection timed out': 'timeout',
        'Error reading SSH protocol banner': 'connection_reset',
    }

    def test_each_failure_mode_gets_its_own_code(self):
        for message, expected in self.CASES.items():
            with self.subTest(message=message):
                self.assertEqual(ssh_manager.classify_error(message), expected)

    def test_four_required_categories_are_distinguishable(self):
        codes = {
            ssh_manager.classify_error('Bad host key from server'),
            ssh_manager.classify_error('Authentication failed.'),
            ssh_manager.classify_error('[Errno 113] No route to host'),
            ssh_manager.classify_error('[Errno 111] Connection refused'),
        }
        self.assertEqual(len(codes), 4, '密钥不匹配/密码错误/目标不可达/端口不通必须互相区分')

    def test_ssh_failure_exposes_dict_for_api_responses(self):
        failure = ssh_manager.SshFailure('timeout', '连接超时', hint='检查防火墙')
        self.assertEqual(failure.to_dict()['error_type'], 'timeout')
        # 兼容既有 except ConnectionError 的调用点
        self.assertIsInstance(failure, ConnectionError)

    def test_every_error_code_has_a_hint_in_all_languages(self):
        """分类码必须都有对应的可操作提示文案，否则前端只能显示空白。"""
        for lang in i18n.SUPPORTED_LANGUAGES:
            for code in ssh_manager.ERROR_CODES:
                key = f'ssh.hint.{code}'
                with self.subTest(lang=lang, code=code):
                    self.assertNotEqual(
                        i18n.translate(key, lang=lang), key,
                        f'语言包缺少 {key}')


# ==================== R6：端口与地址 ====================

class ServerControlTests(unittest.TestCase):
    def test_find_free_port_returns_preferred_when_available(self):
        import socket
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            free_port = probe.getsockname()[1]
        self.assertEqual(
            server_control.find_free_port('127.0.0.1', free_port), free_port)

    def test_find_free_port_shifts_when_preferred_is_busy(self):
        import socket
        holder = socket.socket()
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind(('127.0.0.1', 0))
        holder.listen(1)
        busy = holder.getsockname()[1]
        try:
            chosen = server_control.find_free_port('127.0.0.1', busy)
            self.assertNotEqual(chosen, busy, '端口被占用时必须让位，不能启动失败')
            self.assertTrue(server_control.port_available('127.0.0.1', chosen))
        finally:
            holder.close()

    def test_find_free_port_never_fails_even_with_invalid_input(self):
        port = server_control.find_free_port('127.0.0.1', 'not-a-port')
        self.assertTrue(1 <= port <= 65535)

    def test_addresses_hide_lan_urls_when_lan_access_is_off(self):
        controller = server_control.ServerController(app=None)
        controller._host = server_control.LOOPBACK_HOST
        controller._port = 9999
        snapshot = controller.addresses()
        self.assertEqual(snapshot['local'], 'http://127.0.0.1:9999')
        self.assertEqual(snapshot['lan'], [])
        self.assertFalse(snapshot['lan_enabled'])

    def test_addresses_list_lan_urls_when_lan_access_is_on(self):
        controller = server_control.ServerController(app=None)
        controller._host = server_control.ALL_INTERFACES
        controller._port = 8080
        with mock.patch.object(server_control, 'local_ip_addresses',
                               return_value=[{'interface': 'eth0', 'ip': '192.168.1.50'}]):
            snapshot = controller.addresses()
        self.assertTrue(snapshot['lan_enabled'])
        self.assertEqual(snapshot['lan'], ['http://192.168.1.50:8080'])

    def test_local_ip_addresses_excludes_loopback_and_apipa(self):
        for item in server_control.local_ip_addresses():
            with self.subTest(ip=item['ip']):
                self.assertFalse(item['ip'].startswith('127.'))
                self.assertFalse(item['ip'].startswith('169.254.'))


# ==================== R4：通知自动清理 ====================

class NotificationRetentionTests(unittest.TestCase):
    def setUp(self):
        import routes_notifications as notifications
        self.notifications = notifications
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tempdir.name, 'notifications.json')
        self.patches = [
            mock.patch.object(notifications, 'NOTIF_PATH', self.path),
            mock.patch.dict(notifications.config,
                            {'notifications': {'retention_days': 7, 'max_items': 5}}),
        ]
        for patch in self.patches:
            patch.start()
        notifications._notifications.clear()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.notifications._notifications.clear()
        self.tempdir.cleanup()

    def _push(self, count):
        for index in range(count):
            self.notifications.push_notification('test', f'通知 {index}')

    def test_item_cap_drops_oldest_notifications(self):
        self._push(12)
        self.assertEqual(len(self.notifications._notifications), 5)
        titles = [item['title'] for item in self.notifications._notifications]
        self.assertEqual(titles[0], '通知 11', '最新的应留在最前')
        self.assertNotIn('通知 0', titles, '超出上限的旧通知应被淘汰')

    def test_expired_notifications_are_pruned_by_age(self):
        now = time.time()
        self.notifications._notifications.appendleft({
            'id': 'old', 'type': 'test', 'title': '很久以前', 'message': '',
            'level': 'info', 'read': True,
            'ts': '2020-01-01T00:00:00', 'ts_epoch': now - 40 * 86400,
        })
        self.notifications._notifications.appendleft({
            'id': 'fresh', 'type': 'test', 'title': '刚刚', 'message': '',
            'level': 'info', 'read': False,
            'ts': '2026-12-10T00:00:00', 'ts_epoch': now,
        })
        removed = self.notifications._prune_locked(now)
        ids = [item['id'] for item in self.notifications._notifications]
        self.assertEqual(removed, 1)
        self.assertEqual(ids, ['fresh'])

    def test_legacy_items_without_epoch_are_parsed_not_dropped(self):
        # 旧版本落盘的通知只有 ts 字符串，没有 ts_epoch
        self.notifications._notifications.appendleft({
            'id': 'legacy', 'type': 'test', 'title': '旧格式', 'message': '',
            'level': 'info', 'read': False,
            'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
        })
        self.notifications._prune_locked()
        self.assertEqual(
            [item['id'] for item in self.notifications._notifications], ['legacy'])

    def test_persisted_file_only_keeps_surviving_items(self):
        self._push(12)
        with open(self.path, encoding='utf-8') as handle:
            stored = json.load(handle)
        self.assertEqual(len(stored), 5, '落盘文件不能无限增长')

    def test_invalid_retention_config_falls_back_to_defaults(self):
        with mock.patch.dict(self.notifications.config,
                             {'notifications': {'retention_days': -1, 'max_items': 'x'}}):
            days, items = self.notifications._retention_settings()
        self.assertEqual(days, self.notifications.DEFAULT_RETENTION_DAYS)
        self.assertEqual(items, self.notifications.DEFAULT_MAX_ITEMS)

    def test_max_items_is_capped_to_absolute_limit(self):
        with mock.patch.dict(self.notifications.config,
                             {'notifications': {'max_items': 10 ** 9}}):
            _days, items = self.notifications._retention_settings()
        self.assertEqual(items, self.notifications.ABSOLUTE_MAX_ITEMS)


# ==================== R2：DFU 烧录与回读校验 ====================

class DfuBackendTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.firmware = os.path.join(self.tempdir.name, 'klipper.bin')
        with open(self.firmware, 'wb') as handle:
            handle.write(b'\xde\xad\xbe\xef' * 64)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_parse_address_accepts_hex_and_decimal(self):
        self.assertEqual(dfu_backend.parse_address('0x08008000'), 0x08008000)
        self.assertEqual(dfu_backend.parse_address('134217728'), 0x08000000)
        self.assertEqual(dfu_backend.parse_address(''), 0x08000000)

    def test_parse_address_rejects_garbage(self):
        with self.assertRaises(dfu_backend.DfuError):
            dfu_backend.parse_address('not-an-address')

    def test_readback_match_marks_flash_verified(self):
        with open(self.firmware, 'rb') as handle:
            payload = handle.read()
        with mock.patch.object(dfu_backend, 'dfu_util_path', return_value='/usr/bin/dfu-util'), \
                mock.patch.object(dfu_backend, 'flash_via_dfu_util',
                                  return_value=(True, 'Download done.')), \
                mock.patch.object(dfu_backend, 'readback_via_dfu_util',
                                  return_value=payload):
            result = dfu_backend.flash_firmware(self.firmware, '0x08000000')
        self.assertTrue(result['success'])
        self.assertIs(result['verified'], True)
        self.assertEqual(result['sha256'], result['readback_sha256'])

    def test_readback_mismatch_fails_the_flash(self):
        """回读内容不一致必须判为烧录失败，不能报成功。"""
        with open(self.firmware, 'rb') as handle:
            payload = bytearray(handle.read())
        payload[10] ^= 0xFF
        with mock.patch.object(dfu_backend, 'dfu_util_path', return_value='/usr/bin/dfu-util'), \
                mock.patch.object(dfu_backend, 'flash_via_dfu_util',
                                  return_value=(True, 'Download done.')), \
                mock.patch.object(dfu_backend, 'readback_via_dfu_util',
                                  return_value=bytes(payload)):
            result = dfu_backend.flash_firmware(self.firmware, '0x08000000')
        self.assertFalse(result['success'])
        self.assertIs(result['verified'], False)
        self.assertIn('0xA', result['output'])

    def test_short_readback_fails_the_flash(self):
        with mock.patch.object(dfu_backend, 'dfu_util_path', return_value='/usr/bin/dfu-util'), \
                mock.patch.object(dfu_backend, 'flash_via_dfu_util',
                                  return_value=(True, 'ok')), \
                mock.patch.object(dfu_backend, 'readback_via_dfu_util',
                                  return_value=b'\x00' * 8):
            result = dfu_backend.flash_firmware(self.firmware, '0x08000000')
        self.assertFalse(result['success'])
        self.assertIs(result['verified'], False)

    def test_verify_can_be_skipped_explicitly(self):
        with mock.patch.object(dfu_backend, 'dfu_util_path', return_value='/usr/bin/dfu-util'), \
                mock.patch.object(dfu_backend, 'flash_via_dfu_util',
                                  return_value=(True, 'ok')), \
                mock.patch.object(dfu_backend, 'readback_via_dfu_util') as readback:
            result = dfu_backend.flash_firmware(self.firmware, verify=False)
        readback.assert_not_called()
        self.assertTrue(result['success'])
        self.assertIsNone(result['verified'])

    def test_failed_write_reports_dfu_mode_instructions(self):
        with mock.patch.object(dfu_backend, 'dfu_util_path', return_value='/usr/bin/dfu-util'), \
                mock.patch.object(dfu_backend, 'flash_via_dfu_util',
                                  return_value=(False, 'LIBUSB_ERROR_ACCESS')):
            result = dfu_backend.flash_firmware(self.firmware)
        self.assertFalse(result['success'])
        self.assertIn('BOOT', result['hint'])

    def test_missing_firmware_file_raises(self):
        with self.assertRaises(dfu_backend.DfuError):
            dfu_backend.flash_firmware(os.path.join(self.tempdir.name, 'nope.bin'))

    def test_verify_against_file_compares_without_writing(self):
        with open(self.firmware, 'rb') as handle:
            payload = handle.read()
        with mock.patch.object(dfu_backend, 'readback', return_value=payload):
            outcome = dfu_backend.verify_against_file(self.firmware)
        self.assertTrue(outcome['verified'])
        self.assertEqual(outcome['bytes'], len(payload))


# ==================== R2：本地设备枚举 ====================

class _FakePort:
    def __init__(self, device, vid=None, pid=None, serial_number='',
                 product='', manufacturer='', hwid='', location=''):
        self.device = device
        self.vid = vid
        self.pid = pid
        self.serial_number = serial_number
        self.product = product
        self.description = product
        self.manufacturer = manufacturer
        self.hwid = hwid
        self.location = location


class LocalBackendTests(unittest.TestCase):
    def _with_ports(self, ports):
        fake = mock.Mock()
        fake.comports.return_value = ports
        return mock.patch.object(local_backend, '_import_serial_tools', return_value=fake)

    def test_serial_devices_expose_stable_identity_instead_of_com_number(self):
        """Windows 的 COM 号会变，必须靠 VID/PID + 序列号认板子。"""
        ports = [_FakePort('COM5', vid=0x1d50, pid=0x614e,
                           serial_number='45FF6E06',
                           product='Klipper STM32F446')]
        with self._with_ports(ports):
            devices = local_backend.list_serial_devices()
        self.assertEqual(len(devices), 1)
        device = devices[0]
        self.assertEqual(device['path'], 'COM5')
        self.assertEqual(device['vid'], '1d50')
        self.assertEqual(device['pid'], '614e')
        self.assertIn('45FF6E06', device['by_id'])
        self.assertTrue(device['is_klipper_like'])

    def test_klipper_like_devices_are_listed_first(self):
        ports = [
            _FakePort('COM3', vid=0x1a86, pid=0x7523, product='USB-SERIAL CH340'),
            _FakePort('COM7', vid=0x1d50, pid=0x6177, product='Katapult'),
        ]
        with self._with_ports(ports):
            devices = local_backend.list_serial_devices()
        self.assertEqual(devices[0]['path'], 'COM7')

    def test_find_serial_by_identity_locates_port_after_renumbering(self):
        ports = [_FakePort('COM9', vid=0x0483, pid=0xdf11, serial_number='ABC123')]
        with self._with_ports(ports):
            found = local_backend.find_serial_by_identity(
                vid='0483', pid='df11', serial_number='ABC123')
            missing = local_backend.find_serial_by_identity(serial_number='OTHER')
        self.assertEqual(found, 'COM9')
        self.assertIsNone(missing)

    def test_missing_pyserial_gives_actionable_error(self):
        with mock.patch.dict(sys.modules, {'serial.tools': None, 'serial': None}):
            with mock.patch.object(local_backend, '_import_serial_tools',
                                   side_effect=local_backend.LocalBackendError(
                                       'pyserial 未安装', hint='pip install pyserial')):
                with self.assertRaises(local_backend.LocalBackendError) as caught:
                    local_backend.list_serial_devices()
        self.assertIn('pyserial', caught.exception.hint)

    def test_bootsel_drive_detected_by_info_uf2_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            drive = os.path.join(tmp, 'RPI-RP2')
            os.makedirs(drive)
            with open(os.path.join(drive, 'INFO_UF2.TXT'), 'w', encoding='utf-8') as handle:
                handle.write('UF2 Bootloader v3.0\nModel: Raspberry Pi RP2040\n')
            with mock.patch.object(local_backend, 'IS_WINDOWS', True), \
                    mock.patch.object(local_backend, '_windows_removable_drives',
                                      return_value=[drive]):
                found = local_backend.find_rp_bootsel_drives()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['model'], 'Raspberry Pi RP2040')

    def test_uf2_flash_copies_file_to_bootsel_drive(self):
        with tempfile.TemporaryDirectory() as tmp:
            drive = os.path.join(tmp, 'RPI-RP2')
            os.makedirs(drive)
            info = os.path.join(drive, 'INFO_UF2.TXT')
            with open(info, 'w', encoding='utf-8') as handle:
                handle.write('Model: RP2040\n')
            firmware = os.path.join(tmp, 'klipper.uf2')
            with open(firmware, 'wb') as handle:
                handle.write(b'UF2\n' * 16)

            # 设备收到完整 UF2 后会重启、盘符消失 —— 用删掉标记文件来模拟
            original_isfile = os.path.isfile
            state = {'calls': 0}

            def _isfile(path):
                if path == info:
                    state['calls'] += 1
                    return state['calls'] <= 1
                return original_isfile(path)

            with mock.patch.object(local_backend, 'find_rp_bootsel_drives',
                                   return_value=[{'drive': drive, 'model': 'RP2040'}]), \
                    mock.patch('os.path.isfile', side_effect=_isfile):
                result = local_backend.flash_uf2(firmware)

            self.assertTrue(result['success'])
            self.assertTrue(original_isfile(os.path.join(drive, 'klipper.uf2')))

    def test_uf2_flash_without_device_explains_how_to_enter_bootsel(self):
        with tempfile.TemporaryDirectory() as tmp:
            firmware = os.path.join(tmp, 'klipper.uf2')
            with open(firmware, 'wb') as handle:
                handle.write(b'UF2')
            with mock.patch.object(local_backend, 'find_rp_bootsel_drives', return_value=[]), \
                    mock.patch.object(local_backend, 'find_rp_bootsel_usb', return_value=[]):
                with self.assertRaises(local_backend.LocalBackendError) as caught:
                    local_backend.flash_uf2(firmware)
        self.assertIn('BOOT', caught.exception.hint)

    def test_configured_can_adapters_take_priority(self):
        configured = [{'name': 'can0', 'bustype': 'slcan',
                       'channel': 'COM5', 'bitrate': 1000000}]
        with mock.patch.object(local_backend, 'list_usb_devices', return_value=[]), \
                mock.patch.object(local_backend, 'list_serial_devices', return_value=[]), \
                mock.patch.object(local_backend, 'IS_WINDOWS', False):
            adapters = local_backend.detect_can_adapters(configured)
        self.assertEqual(adapters[0]['ifname'], 'can0')
        self.assertEqual(adapters[0]['bustype'], 'slcan')
        self.assertEqual(adapters[0]['channel'], 'COM5')

    def test_gs_usb_adapter_detected_from_usb_descriptor(self):
        with mock.patch.object(local_backend, 'list_usb_devices',
                               return_value=[{'usb_id': '1d50:606f', 'name': 'candleLight'}]), \
                mock.patch.object(local_backend, 'list_serial_devices', return_value=[]), \
                mock.patch.object(local_backend, 'IS_WINDOWS', False):
            adapters = local_backend.detect_can_adapters()
        self.assertTrue(any(a['bustype'] == 'gs_usb' for a in adapters))

    def test_pcan_is_not_reported_without_the_driver(self):
        """python-can 自带 pcan 模块，不能据此就说有 PCAN 适配器。"""
        with mock.patch.object(local_backend, 'list_usb_devices', return_value=[]), \
                mock.patch.object(local_backend, 'list_serial_devices', return_value=[]), \
                mock.patch.object(local_backend, 'IS_WINDOWS', False):
            adapters = local_backend.detect_can_adapters()
        self.assertFalse(any(a['bustype'] == 'pcan' for a in adapters))

    def test_resolve_can_target_falls_back_to_slcan_serial_port(self):
        bustype, channel, bitrate = local_backend.resolve_can_target('COM5', [])
        self.assertEqual((bustype, channel), ('slcan', 'COM5'))
        self.assertEqual(bitrate, 1000000)


# ==================== CAN 查询脚本的可插拔传输层 ====================

class CanbusQueryTransportTests(unittest.TestCase):
    def setUp(self):
        import canbus_query
        self.module = canbus_query
        self._saved = dict(canbus_query._BUS_OPTIONS)

    def tearDown(self):
        self.module._BUS_OPTIONS.update(self._saved)

    def test_configure_bus_records_python_can_options(self):
        self.module.configure_bus('python-can', 'slcan', 'COM5', 500000)
        self.assertEqual(self.module._BUS_OPTIONS['bustype'], 'slcan')
        self.assertEqual(self.module._BUS_OPTIONS['channel'], 'COM5')
        self.assertEqual(self.module._BUS_OPTIONS['bitrate'], 500000)

    def test_auto_driver_uses_socketcan_only_where_available(self):
        self.module.configure_bus('auto')
        with mock.patch.object(self.module, 'SocketCan') as socketcan, \
                mock.patch.object(self.module, 'HAS_SOCKETCAN', True):
            self.module.open_bus('can0', 0x3f1)
        socketcan.assert_called_once()

    def test_auto_driver_falls_back_to_python_can_without_socketcan(self):
        self.module.configure_bus('auto', 'slcan', 'COM5')
        with mock.patch.object(self.module, 'PythonCanBus') as python_can, \
                mock.patch.object(self.module, 'HAS_SOCKETCAN', False):
            self.module.open_bus('can0', 0x3f1)
        python_can.assert_called_once()
        self.assertEqual(python_can.call_args.args[0], 'COM5')

    def test_python_can_without_library_raises_readable_error(self):
        with mock.patch.dict(sys.modules, {'can': None}):
            with self.assertRaises(self.module.error) as caught:
                self.module.PythonCanBus('COM5', 'slcan', 1000000)
        self.assertIn('python-can', str(caught.exception))


if __name__ == '__main__':
    unittest.main()


# ==================== 前端契约（R2/R4/R5/R6/R7） ====================

class FrontendWiringTests(unittest.TestCase):
    """页面要真的把新能力接上，而不是只有后端接口。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
        cls.app_js = (ROOT / 'static' / 'js' / 'app.js').read_text(encoding='utf-8')
        cls.features_js = (ROOT / 'static' / 'js' / 'features.js').read_text(encoding='utf-8')
        cls.i18n_js = (ROOT / 'static' / 'js' / 'i18n.js').read_text(encoding='utf-8')

    def test_feature_script_is_loaded_before_page_switch(self):
        self.assertIn('/static/js/features.js', self.html)
        # 必须在首次 switchPage 之前把开关取回来，否则会先渲染出随后被隐藏的入口
        self.assertIn('await Features.load();', self.app_js)
        self.assertIn('Features.applyToDOM();', self.app_js)

    def test_trimmed_modules_are_tagged_in_markup(self):
        for feature in ('camera', 'backup_restore', 'service_control',
                        'resource_monitor', 'can_interface_config',
                        'firmware_compile', 'firmware_flash'):
            with self.subTest(feature=feature):
                self.assertIn(f'data-feature="{feature}"', self.html)

    def test_navigation_entries_are_gated_by_feature(self):
        for features in ('firmware_update', 'board_config', 'config_generator'):
            with self.subTest(features=features):
                self.assertIn(features, self.html)
        self.assertIn('data-feature-any=', self.html)

    def test_blocked_pages_redirect_instead_of_showing_blank_panel(self):
        self.assertIn('Features.pageEnabled(pageId)', self.app_js)
        self.assertIn('Features.firstAvailablePage()', self.app_js)

    def test_lan_access_switch_is_wired(self):
        self.assertIn('id="lanAccessToggle"', self.html)
        self.assertIn('toggleLanAccess', self.app_js)
        self.assertIn('/api/server/lan-access', self.app_js)
        self.assertIn('/api/server/addresses', self.app_js)
        self.assertIn('id="serverAddresses"', self.html)

    def test_notification_retention_settings_are_wired(self):
        self.assertIn('id="notifRetentionDays"', self.html)
        self.assertIn('id="notifMaxItems"', self.html)
        self.assertIn('/api/notifications/settings', self.app_js)

    def test_language_selector_supports_three_languages(self):
        for code in ('zh-CN', 'en', 'ru'):
            with self.subTest(code=code):
                self.assertIn(f'value="{code}"', self.html)
        # 语种清单从接口动态渲染，新增语种不必改 HTML
        self.assertIn('/api/i18n/languages', self.i18n_js)

    def test_language_choice_persists_and_reaches_backend(self):
        self.assertIn("localStorage.setItem('firmwareToolLang'", self.i18n_js)
        self.assertIn('/api/i18n/language', self.i18n_js)
        # 每个请求都带上语言，后端提示语才能跟着切
        self.assertIn("headers.set('X-Lang', lang)", self.app_js)

    def test_backend_payload_is_rerendered_with_local_catalog(self):
        self.assertIn('fromPayload(payload, field)', self.i18n_js)
        self.assertIn("I18n.fromPayload(data, 'error')", self.app_js)

    def test_credential_storage_location_is_shown_to_user(self):
        self.assertIn('id="credStorageInfo"', self.html)
        self.assertIn('loadCredentialStorageInfo', self.app_js)

    def test_environment_self_check_is_wired(self):
        self.assertIn('id="environmentInfo"', self.html)
        self.assertIn('/api/environment', self.app_js)


# ==================== 事件总线（SSE 回退） ====================

class EventBusTests(unittest.TestCase):
    """waitress 不支持 WebSocket，必须有 SSE 这条路，否则推送全丢。"""

    def setUp(self):
        import websocket_manager
        self.bus = websocket_manager
        with self.bus._sse_lock:
            self.bus._sse_subscribers.clear()

    def tearDown(self):
        with self.bus._sse_lock:
            self.bus._sse_subscribers.clear()

    def test_sse_response_has_no_hop_by_hop_headers(self):
        """Connection 是 PEP 3333 的 hop-by-hop 头，设置它会让 waitress 直接 500。"""
        import inspect
        source = inspect.getsource(self.bus.sse_events)
        self.assertNotIn("'Connection'", source)
        self.assertIn('text/event-stream', source)

    def test_broadcast_reaches_sse_subscribers(self):
        import queue
        subscriber = queue.Queue(maxsize=self.bus.SSE_QUEUE_MAXSIZE)
        with self.bus._sse_lock:
            self.bus._sse_subscribers.append(subscriber)
        self.bus.broadcast('flash_complete', {'message': 'ok'})
        payload = json.loads(subscriber.get(timeout=2))
        self.assertEqual(payload['type'], 'flash_complete')
        self.assertEqual(payload['data']['message'], 'ok')

    def test_slow_subscriber_drops_oldest_instead_of_blocking(self):
        import queue
        subscriber = queue.Queue(maxsize=2)
        with self.bus._sse_lock:
            self.bus._sse_subscribers.append(subscriber)
        for index in range(5):
            self.bus.broadcast('notification', {'n': index})
        # 队列不会被撑爆，且留下的是最新的事件
        self.assertEqual(subscriber.qsize(), 2)
        newest = json.loads(subscriber.get_nowait())
        self.assertGreaterEqual(newest['data']['n'], 3)

    def test_broadcast_survives_dead_subscriber(self):
        class _Dead:
            def put_nowait(self, _msg):
                raise RuntimeError('boom')
        with self.bus._sse_lock:
            self.bus._sse_subscribers.append(_Dead())
        # 不应抛异常：一个坏订阅者不能影响其他订阅者与调用方
        self.bus.broadcast('notification', {'n': 1})

    def test_sse_endpoint_is_exempt_from_csrf_header_check(self):
        """EventSource 不能带自定义请求头，否则会被 CSRF 校验拦成 401。"""
        import inspect
        import shared
        source = inspect.getsource(shared.require_api_token)
        self.assertIn("/api/events", source)

    def test_waitress_controller_declares_sse_transport(self):
        import server_control
        original = server_control.WEBSOCKET_SUPPORTED
        try:
            server_control.WEBSOCKET_SUPPORTED = False
            self.assertEqual(server_control.event_transport(), 'sse')
            server_control.WEBSOCKET_SUPPORTED = True
            self.assertEqual(server_control.event_transport(), 'websocket')
        finally:
            server_control.WEBSOCKET_SUPPORTED = original


class LauncherResilienceTests(unittest.TestCase):
    def test_controller_exposes_rebinding_state(self):
        """切换局域网开关时 is_running() 会短暂为 False，
        启动器必须据此区分「正在重绑」与「服务真的停了」，否则会误退出。"""
        controller = server_control.ServerController(app=None)
        self.assertFalse(controller.is_rebinding)
        controller._rebinding = True
        self.assertTrue(controller.is_rebinding)

    def test_launcher_tolerates_transient_downtime(self):
        launcher_source = (ROOT / 'launcher.py').read_text(encoding='utf-8')
        self.assertIn('controller.is_rebinding', launcher_source)
        self.assertIn('missing_checks', launcher_source)

    def test_launcher_does_not_persist_shifted_port(self):
        """端口让位是临时的，不该改写用户配置的首选端口。"""
        launcher_source = (ROOT / 'launcher.py').read_text(encoding='utf-8')
        self.assertIn('shared.PORT = port', launcher_source)
        self.assertNotIn("config['port'] = port", launcher_source)


class LocalEnvironmentTestEndpointTests(unittest.TestCase):
    """Windows 本地模式下的「测试连接」不应去跑 systemctl / uname。"""

    def test_windows_branch_skips_systemd_and_uname(self):
        import inspect
        import routes_settings
        source = inspect.getsource(routes_settings.test_local_connection)
        windows_branches = source.count('IS_WINDOWS')
        self.assertGreaterEqual(windows_branches, 3,
                                'Klipper 路径/服务/系统内核三处都要有 Windows 分支')
        self.assertIn('Windows 本机不托管 Klipper 服务', source)

    def test_missing_klipper_is_not_fatal_on_windows(self):
        """本地模式的四项能力都不依赖本机 Klipper 源码。"""
        import inspect
        import routes_settings
        source = inspect.getsource(routes_settings.test_local_connection)
        self.assertIn("本地烧录与配置生成器不需要", source)


class OfflineAssetTests(unittest.TestCase):
    def test_icon_font_prefers_bundled_copy_with_cdn_fallback(self):
        html = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('/static/vendor/fontawesome/css/all.min.css', html)
        self.assertIn('onerror=', html)
        self.assertIn('cdnjs.cloudflare.com', html)

    def test_feature_hidden_class_overrides_display(self):
        """靠 hidden 属性不够：.nav-item 的 display:flex 会盖掉它。"""
        css = (ROOT / 'static' / 'css' / 'style.css').read_text(encoding='utf-8')
        self.assertIn('.feature-hidden', css)
        self.assertIn('display: none !important', css)
        features_js = (ROOT / 'static' / 'js' / 'features.js').read_text(encoding='utf-8')
        self.assertIn("classList.toggle('feature-hidden', !ok)", features_js)

    def test_icon_stylesheet_route_keeps_webfont_relative_paths(self):
        """Font Awesome 的 CSS 用 ../webfonts/* 相对路径，端点 URL 不能换位置。"""
        import routes_meta
        rule = [r for r in routes_meta.meta_bp.deferred_functions]
        source = __import__('inspect').getsource(routes_meta.fontawesome_css)
        self.assertIn('static/vendor/fontawesome/css', source)
        self.assertIn('redirect', source)
        self.assertTrue(rule)

    def test_firmware_page_waits_for_feature_flags(self):
        js = (ROOT / 'static' / 'js' / 'firmware-compile.js').read_text(encoding='utf-8')
        self.assertIn('await Features.load()', js)
        self.assertIn("Features.enabled('firmware_compile')", js)
