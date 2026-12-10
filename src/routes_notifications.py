"""
通知系统蓝图（R4）
=================

通知按「保留 N 天 / 最多 M 条」自动淘汰，上限可在 config.json 配置，无需人工清理：

    "notifications": { "retention_days": 30, "max_items": 500 }

淘汰发生在三个时机，保证长期使用后页面不会变慢：

1. 每次推送新通知时顺手清理（O(n)，n 已被 max_items 限制）；
2. 读取列表时清理（页面打开即生效）；
3. 后台线程每小时清理一次（长时间无人操作也会过期）。

落盘文件只保留淘汰后的内容，因此 ``data/notifications.json`` 不会无限增长。
"""

import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request

from shared import config, logger, BASE_DIR, save_config
from platform_support import writable_data_dir
from i18n import message_payload, error_payload

notifications_bp = Blueprint('notifications', __name__)

# 硬上限：防止把 max_items 配成天文数字后内存失控
ABSOLUTE_MAX_ITEMS = 5000
DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAX_ITEMS = 500
CLEANUP_INTERVAL_SECONDS = 3600

# 可写文件放用户数据目录：打包产物的解包目录退出即消失
NOTIF_PATH = os.path.join(writable_data_dir(), 'notifications.json')

_notifications = deque()
_notif_lock = threading.Lock()
_last_cleanup_ts = 0.0


# ==================== 配置 ====================

def _retention_settings():
    """读取保留策略；非法值回落到默认值，不让坏配置把通知全删掉。"""
    raw = config.get('notifications') or {}
    if not isinstance(raw, dict):
        raw = {}

    def _positive_int(value, default, maximum=None):
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        if number <= 0:
            return default
        return min(number, maximum) if maximum else number

    days = _positive_int(raw.get('retention_days'), DEFAULT_RETENTION_DAYS, 3650)
    items = _positive_int(raw.get('max_items'), DEFAULT_MAX_ITEMS, ABSOLUTE_MAX_ITEMS)
    return days, items


# ==================== 持久化 ====================

def _parse_ts(value):
    """把通知时间戳解析成 epoch 秒；无法解析时返回 None（按「不过期」处理）。"""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or '').strip()
    if not text:
        return None
    for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _prune_locked(now=None):
    """在持有 _notif_lock 的前提下执行淘汰。返回删除条数。"""
    days, max_items = _retention_settings()
    now = now or time.time()
    cutoff = now - days * 86400
    removed = 0

    # 1. 按保留天数淘汰
    kept = []
    for item in _notifications:
        ts = item.get('ts_epoch')
        if ts is None:
            ts = _parse_ts(item.get('ts'))
            if ts is not None:
                item['ts_epoch'] = ts
        if ts is not None and ts < cutoff:
            removed += 1
            continue
        kept.append(item)

    # 2. 按条数上限淘汰（deque 头部是最新的，超出部分从尾部丢）
    if len(kept) > max_items:
        removed += len(kept) - max_items
        kept = kept[:max_items]

    if removed:
        _notifications.clear()
        _notifications.extend(kept)
    return removed


def _persist_locked():
    try:
        os.makedirs(os.path.dirname(NOTIF_PATH), exist_ok=True)
        tmp_path = NOTIF_PATH + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as handle:
            json.dump(list(_notifications), handle, ensure_ascii=False, indent=2)
        os.replace(tmp_path, NOTIF_PATH)
    except Exception as exc:
        logger.warning(f'通知持久化失败: {exc}')


def _load_persisted():
    if not os.path.isfile(NOTIF_PATH):
        return
    try:
        with open(NOTIF_PATH, 'r', encoding='utf-8') as handle:
            items = json.load(handle)
        if not isinstance(items, list):
            return
    except Exception:
        return
    _days, max_items = _retention_settings()
    with _notif_lock:
        for item in items[:max_items]:
            if isinstance(item, dict):
                _notifications.append(item)
        removed = _prune_locked()
    if removed:
        logger.info(f'启动时清理过期通知 {removed} 条')
        with _notif_lock:
            _persist_locked()


_load_persisted()


# ==================== 后台清理线程 ====================

def _cleanup_worker():
    while True:
        time.sleep(CLEANUP_INTERVAL_SECONDS)
        try:
            with _notif_lock:
                removed = _prune_locked()
                if removed:
                    _persist_locked()
            if removed:
                logger.info(f'定时清理过期通知 {removed} 条')
        except Exception as exc:
            logger.warning(f'通知定时清理失败: {exc}')


_cleanup_thread = threading.Thread(target=_cleanup_worker, daemon=True,
                                   name='notification-cleanup')
_cleanup_thread.start()


# ==================== 推送 ====================

def push_notification(notif_type, title, message='', level='info'):
    """创建通知 + 淘汰 + 持久化 + WebSocket 广播。可从任何模块调用。"""
    now = time.time()
    notif = {
        'id': f'{int(now * 1000)}',
        'type': notif_type,
        'title': title,
        'message': message,
        'level': level,
        'read': False,
        'ts': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(now)),
        'ts_epoch': now,
    }
    with _notif_lock:
        _notifications.appendleft(notif)
        _prune_locked(now)
        _persist_locked()
    try:
        from websocket_manager import broadcast
        broadcast('notification', notif)
    except Exception:
        pass
    return notif


# ==================== API ====================

@notifications_bp.route('/api/notifications', methods=['GET'])
def list_notifications():
    with _notif_lock:
        _prune_locked()
        items = list(_notifications)
    unread = sum(1 for n in items if not n.get('read'))
    days, max_items = _retention_settings()
    return jsonify({
        'success': True,
        'notifications': items,
        'unread': unread,
        'retention': {'retention_days': days, 'max_items': max_items},
    })


@notifications_bp.route('/api/notifications/read', methods=['POST'])
def mark_read():
    data = request.get_json(silent=True) or {}
    notif_id = data.get('id', '')
    with _notif_lock:
        if notif_id:
            for item in _notifications:
                if item.get('id') == notif_id:
                    item['read'] = True
                    break
        else:
            for item in _notifications:
                item['read'] = True
        _persist_locked()
    return jsonify({'success': True})


@notifications_bp.route('/api/notifications', methods=['DELETE'])
def clear_all():
    with _notif_lock:
        _notifications.clear()
        _persist_locked()
    return jsonify(message_payload('msg.notifications_cleared'))


@notifications_bp.route('/api/notifications/settings', methods=['GET', 'POST'])
def notification_settings():
    """读取 / 修改自动清理上限（R4：上限可配置）。"""
    if request.method == 'GET':
        days, max_items = _retention_settings()
        with _notif_lock:
            total = len(_notifications)
        return jsonify({
            'success': True,
            'retention_days': days,
            'max_items': max_items,
            'current_count': total,
            'absolute_max_items': ABSOLUTE_MAX_ITEMS,
        })

    data = request.get_json(silent=True) or {}
    settings = dict(config.get('notifications') or {})
    try:
        if 'retention_days' in data:
            days = int(data['retention_days'])
            if not 1 <= days <= 3650:
                raise ValueError
            settings['retention_days'] = days
        if 'max_items' in data:
            items = int(data['max_items'])
            if not 1 <= items <= ABSOLUTE_MAX_ITEMS:
                raise ValueError
            settings['max_items'] = items
    except (TypeError, ValueError):
        return jsonify(error_payload('err.invalid_notification_settings',
                                     max_items=ABSOLUTE_MAX_ITEMS)), 400

    config['notifications'] = settings
    if not save_config(config):
        return jsonify(error_payload('err.save_config_failed')), 500

    with _notif_lock:
        removed = _prune_locked()
        if removed:
            _persist_locked()
    payload = message_payload('msg.settings_saved')
    payload['removed'] = removed
    payload['config'] = settings
    return jsonify(payload)
