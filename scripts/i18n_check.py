#!/usr/bin/env python3
"""
语言包一致性检查（R5）
=====================

用途：

1. 校验各语种语言包的键完全对齐（缺键 / 多键都会报出来）；
2. 检查非中文语言包里是否残留中文（典型的漏翻译）；
3. 检查占位符（``{name}``）在各语种间是否一致，避免运行时格式化出错；
4. 可选 ``--scan`` 扫描前后端源码里**未走语言包的硬编码中文**，输出待处理清单。

用法::

    python scripts/i18n_check.py            # 检查语言包
    python scripts/i18n_check.py --scan     # 顺带扫描硬编码中文
    python scripts/i18n_check.py --scan --top 20

退出码：0 一致；1 存在问题（可用于 CI）。
"""

import argparse
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
I18N_DIR = os.path.join(ROOT, 'static', 'i18n')
BASE_LANG = 'zh-CN'

CJK_RE = re.compile(r'[一-鿿]')
PLACEHOLDER_RE = re.compile(r'\{([a-zA-Z_][a-zA-Z0-9_]*)\}')

# 扫描范围与豁免：注释、日志、docstring 不要求翻译
SCAN_TARGETS = (
    ('static', ('.html', '.js')),
    ('src', ('.py',)),
)
SCAN_SKIP_FILES = {'i18n.js', 'i18n.py'}


def load_catalogs():
    catalogs = {}
    if not os.path.isdir(I18N_DIR):
        print(f'找不到语言包目录: {I18N_DIR}')
        sys.exit(1)
    for name in sorted(os.listdir(I18N_DIR)):
        if not name.endswith('.json'):
            continue
        lang = name[:-5]
        with open(os.path.join(I18N_DIR, name), 'r', encoding='utf-8') as handle:
            catalogs[lang] = json.load(handle)
    return catalogs


def check_catalogs(catalogs):
    problems = []
    if BASE_LANG not in catalogs:
        problems.append(f'缺少基准语言包 {BASE_LANG}.json')
        return problems

    base = catalogs[BASE_LANG]
    base_keys = set(base)
    print(f'基准语言 {BASE_LANG}: {len(base_keys)} 个键')

    for lang, catalog in catalogs.items():
        if lang == BASE_LANG:
            continue
        keys = set(catalog)
        missing = sorted(base_keys - keys)
        extra = sorted(keys - base_keys)
        print(f'  {lang}: {len(keys)} 个键，缺 {len(missing)}，多 {len(extra)}')
        for key in missing:
            problems.append(f'{lang}: 缺少键 {key}')
        for key in extra:
            problems.append(f'{lang}: 多出键 {key}（基准语言没有）')

        for key, text in catalog.items():
            if key not in base:
                continue
            # 残留中文
            if lang != BASE_LANG and CJK_RE.search(str(text)):
                problems.append(f'{lang}: 键 {key} 仍含中文 → {text!r}')
            # 占位符一致性
            base_holders = set(PLACEHOLDER_RE.findall(str(base[key])))
            holders = set(PLACEHOLDER_RE.findall(str(text)))
            if base_holders != holders:
                problems.append(
                    f'{lang}: 键 {key} 占位符不一致 '
                    f'(基准 {sorted(base_holders)} / 本语种 {sorted(holders)})')
    return problems


def _strip_comments(line, suffix):
    stripped = line.strip()
    if suffix == '.py' and stripped.startswith('#'):
        return ''
    if suffix == '.js' and (stripped.startswith('//') or stripped.startswith('*')
                            or stripped.startswith('/*')):
        return ''
    if suffix == '.html' and stripped.startswith('<!--'):
        return ''
    return line


def scan_hardcoded(top=0):
    """扫描未走语言包的硬编码中文，按文件汇总。"""
    findings = {}
    for folder, suffixes in SCAN_TARGETS:
        base = os.path.join(ROOT, folder)
        for dirpath, _dirs, files in os.walk(base):
            if 'i18n' in dirpath:
                continue
            for name in files:
                if name in SCAN_SKIP_FILES:
                    continue
                suffix = os.path.splitext(name)[1]
                if suffix not in suffixes:
                    continue
                path = os.path.join(dirpath, name)
                hits = []
                try:
                    with open(path, 'r', encoding='utf-8', errors='replace') as handle:
                        for number, line in enumerate(handle, 1):
                            if not CJK_RE.search(line):
                                continue
                            if not _strip_comments(line, suffix):
                                continue
                            hits.append(number)
                except OSError:
                    continue
                if hits:
                    findings[os.path.relpath(path, ROOT)] = hits

    if not findings:
        print('\n未发现硬编码中文。')
        return findings

    print('\n未走语言包的硬编码中文（按文件行数排序）：')
    ordered = sorted(findings.items(), key=lambda kv: len(kv[1]), reverse=True)
    if top:
        ordered = ordered[:top]
    for path, hits in ordered:
        print(f'  {len(hits):5d} 行  {path}')
    print(f'  合计 {sum(len(v) for v in findings.values())} 行 / '
          f'{len(findings)} 个文件')
    return findings


def main():
    parser = argparse.ArgumentParser(description='语言包一致性检查')
    parser.add_argument('--scan', action='store_true',
                        help='扫描源码里的硬编码中文')
    parser.add_argument('--top', type=int, default=0,
                        help='扫描结果只显示前 N 个文件')
    parser.add_argument('--strict-scan', action='store_true',
                        help='扫描发现硬编码中文时也返回非零退出码')
    args = parser.parse_args()

    catalogs = load_catalogs()
    problems = check_catalogs(catalogs)

    findings = {}
    if args.scan:
        findings = scan_hardcoded(args.top)

    if problems:
        print(f'\n发现 {len(problems)} 个问题：')
        for item in problems:
            print(f'  - {item}')
        return 1

    print('\n语言包一致性检查通过。')
    if args.strict_scan and findings:
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
