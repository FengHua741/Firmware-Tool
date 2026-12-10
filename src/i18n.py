#!/usr/bin/env python3
"""
后端语言包（R5）
===============

中文 / 英语 / 俄语三语，采用语言包机制：新增语种只需在 ``static/i18n/`` 放一个
``<lang>.json`` 并在 :data:`SUPPORTED_LANGUAGES` 里登记，业务代码不动。

前后端共用同一批 JSON 文件（``static/i18n/zh-CN.json`` 等），避免两套文案漂移。

后端返回提示信息的约定
---------------------
接口不要再直接拼中文字符串，而是用 :func:`msg` 或 :func:`error_payload`：

    return jsonify(error_payload('err.device_not_found', device=dev)), 404

返回体同时带上 ``*_key`` 与 ``*_params``：

    {"success": false,
     "error": "找不到设备 COM3",
     "error_key": "err.device_not_found",
     "error_params": {"device": "COM3"}}

这样即使后端按请求头选错了语言，前端也能用自己的语言包重新渲染同一条消息。
"""

import json
import os
import threading

from platform_support import BASE_DIR

# 登记支持的语种；新增语种在这里加一行 + 放一个 JSON 文件即可。
SUPPORTED_LANGUAGES = ('zh-CN', 'en', 'ru')
DEFAULT_LANGUAGE = 'zh-CN'

I18N_DIR = os.path.join(BASE_DIR, 'static', 'i18n')

_catalogs = {}
_catalog_lock = threading.Lock()
_mtimes = {}

# 线程内的当前语言（每个请求一个线程，Flask 默认模型下够用）
_local = threading.local()


def _catalog_path(lang):
    return os.path.join(I18N_DIR, f'{lang}.json')


def _load_catalog(lang):
    path = _catalog_path(lang)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    with _catalog_lock:
        if _catalogs.get(lang) is not None and _mtimes.get(lang) == mtime:
            return _catalogs[lang]
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    with _catalog_lock:
        _catalogs[lang] = data
        _mtimes[lang] = mtime
    return data


def normalize_language(value):
    """把浏览器/配置给的语言标签归一到受支持的语种。"""
    raw = str(value or '').strip()
    if not raw:
        return ''
    lowered = raw.replace('_', '-').lower()
    for lang in SUPPORTED_LANGUAGES:
        if lowered == lang.lower():
            return lang
    # zh / zh-tw / zh-hans → zh-CN；en-us → en；ru-ru → ru
    primary = lowered.split('-', 1)[0]
    for lang in SUPPORTED_LANGUAGES:
        if lang.lower().split('-', 1)[0] == primary:
            return lang
    return ''


def _language_from_request():
    try:
        from flask import request, has_request_context
        if not has_request_context():
            return ''
    except Exception:
        return ''
    explicit = normalize_language(request.headers.get('X-Lang'))
    if explicit:
        return explicit
    for part in (request.headers.get('Accept-Language') or '').split(','):
        tag = part.split(';', 1)[0].strip()
        resolved = normalize_language(tag)
        if resolved:
            return resolved
    return ''


def _language_from_config():
    try:
        import shared
        return normalize_language(shared.config.get('language'))
    except Exception:
        return ''


def current_language():
    """当前请求/线程应使用的语言。"""
    explicit = getattr(_local, 'lang', '')
    if explicit:
        return explicit
    return (_language_from_request()
            or _language_from_config()
            or DEFAULT_LANGUAGE)


def set_language(lang):
    """显式固定当前线程语言（后台线程推送通知时用）。"""
    _local.lang = normalize_language(lang)
    return _local.lang


def clear_language():
    _local.lang = ''


def translate(key, lang=None, **params):
    """取翻译文本；缺键时回退到默认语言，再回退到 key 本身。"""
    language = normalize_language(lang) or current_language()
    text = _load_catalog(language).get(key)
    if text is None and language != DEFAULT_LANGUAGE:
        text = _load_catalog(DEFAULT_LANGUAGE).get(key)
    if text is None:
        text = key
    if params:
        for name, value in params.items():
            text = text.replace('{' + name + '}', str(value))
    return text


# 常用别名
msg = translate
t = translate


def _payload(field, key, params, lang=None):
    data = {field: translate(key, lang, **params), f'{field}_key': key}
    if params:
        data[f'{field}_params'] = params
    return data


def error_payload(key, success=False, lang=None, **params):
    """标准错误返回体：文本 + key + 参数。"""
    data = {'success': success}
    data.update(_payload('error', key, params, lang))
    return data


def message_payload(key, success=True, lang=None, **params):
    """标准成功返回体。"""
    data = {'success': success}
    data.update(_payload('message', key, params, lang))
    return data


def available_languages():
    """给前端的语种清单（带本地化显示名）。"""
    result = []
    for lang in SUPPORTED_LANGUAGES:
        catalog = _load_catalog(lang)
        result.append({
            'code': lang,
            'name': catalog.get('lang.name', lang),
            'available': bool(catalog),
        })
    return result


def catalog_keys(lang):
    """某语种的全部键，供一致性检查脚本使用。"""
    return set(_load_catalog(lang).keys())


def reset_cache():
    with _catalog_lock:
        _catalogs.clear()
        _mtimes.clear()
