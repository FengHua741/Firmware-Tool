#!/usr/bin/env python3
"""
连接模式压测 / 长稳测试（R3 验收第 2 条）
=======================================

对应验收项：**连续切换连接模式 50 次、连续使用页面 30 分钟不卡**。

脚本做三件事：

1. **切换压测**：反复在 local / ssh 之间切换连接模式，记录每次请求耗时；
2. **长稳压测**：按固定频率轮询页面常用接口，记录耗时分布；
3. **资源观察**：采样进程的线程数与 ``CLOSE-WAIT`` 连接数 —— 历史问题正是
   线程堆积与 CLOSE-WAIT 堆积，光看「页面还能点」发现不了。

任何一次请求超过 ``--max-latency``（默认 15 秒）即判定失败并退出非零，
这样可以直接接到 CI 或验收脚本里。

用法::

    # 50 次模式切换（默认）
    python scripts/soak_test.py --url http://127.0.0.1:9999 --switches 50

    # 30 分钟长稳
    python scripts/soak_test.py --url http://127.0.0.1:9999 --soak-minutes 30

    # 两项一起跑，并指定一台不可达的 SSH 目标（覆盖异常路径）
    python scripts/soak_test.py --switches 50 --soak-minutes 30 \
        --ssh-host 192.0.2.1 --ssh-user pi

注意：脚本会修改目标实例的 ``connection_mode`` 等配置，请勿直接对生产实例运行。
"""

import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

# 长稳阶段轮询的接口。都是页面实际会打的，覆盖本地与 SSH 两条路径。
SOAK_ENDPOINTS = (
    '/api/features',
    '/api/ssh/status',
    '/api/settings/config',
    '/api/server/addresses',
    '/api/notifications',
    '/api/system/serial',
    '/api/environment',
)


class Client:
    """最小 HTTP 客户端：带 cookie 与 CSRF 头，不依赖 requests。"""

    def __init__(self, base_url, timeout):
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self.jar = CookieJar()
        self.server_pid = None
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))
        self.csrf = ''

    def _csrf_header(self):
        for cookie in self.jar:
            if cookie.name == 'firmware_tool_csrf':
                return cookie.value
        return ''

    def prime(self):
        """取首页以拿到 CSRF cookie，并定位被测进程。"""
        self.request('GET', '/')
        from urllib.parse import urlsplit
        port = urlsplit(self.base_url).port or 80
        self.server_pid = find_server_pid(port)
        if self.server_pid:
            print(f'  被测进程 pid={self.server_pid}')
        self.csrf = self._csrf_header()
        if not self.csrf:
            print('  [!] 未取到 CSRF cookie；若目标配置了 api_token 需另行提供',
                  file=sys.stderr)

    def request(self, method, path, payload=None):
        """返回 (耗时秒, 状态码, 响应体文本)。异常也计时，不抛出。"""
        url = self.base_url + path
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        if self.csrf:
            headers['X-CSRF-Token'] = self.csrf
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method=method)
        started = time.perf_counter()
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                body = response.read().decode('utf-8', errors='replace')
                return time.perf_counter() - started, response.status, body
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='replace')
            return time.perf_counter() - started, exc.code, body
        except Exception as exc:  # 超时 / 连接断开
            return time.perf_counter() - started, 0, f'{type(exc).__name__}: {exc}'


def find_server_pid(port):
    """按「谁在监听这个端口」找被测进程。

    不要按命令行关键字找：外层 shell 的命令行里也可能出现 launcher.py
    或 Firmware-Tool，会把包装进程误当成服务进程（线程数会显示成 1）。
    """
    try:
        import psutil
    except ImportError:
        return None
    try:
        for item in psutil.net_connections(kind='inet'):
            if item.status == psutil.CONN_LISTEN and item.laddr \
                    and item.laddr.port == port and item.pid:
                return item.pid
    except Exception:
        pass
    return None


def sample_process_state(pid):
    """采样被测进程的线程数与 CLOSE-WAIT 连接数。"""
    result = {'threads': None, 'close_wait': None, 'pid': pid}
    if not pid:
        return result
    try:
        import psutil
        process = psutil.Process(pid)
        result['threads'] = process.num_threads()
        result['close_wait'] = sum(
            1 for item in process.net_connections(kind='tcp')
            if item.status == 'CLOSE_WAIT')
    except Exception:
        pass
    return result


def report(name, latencies, failures, max_latency):
    if not latencies:
        print(f'{name}: 没有采集到数据')
        return True
    ordered = sorted(latencies)
    p95 = ordered[int(len(ordered) * 0.95) - 1] if len(ordered) >= 20 else ordered[-1]
    print(f'{name}:')
    print(f'  请求数   {len(latencies)}')
    print(f'  中位数   {statistics.median(ordered) * 1000:7.1f} ms')
    print(f'  P95      {p95 * 1000:7.1f} ms')
    print(f'  最大     {ordered[-1] * 1000:7.1f} ms')
    if failures:
        print(f'  异常     {len(failures)} 次')
        for item in failures[:10]:
            print(f'    - {item}')
    ok = ordered[-1] <= max_latency and not failures
    print(f'  判定     {"通过" if ok else "未通过"}'
          f'（阈值 {max_latency} 秒，且不允许无响应/挂起）')
    return ok


def run_switch_test(client, args):
    """连续切换连接模式。"""
    print(f'\n=== 模式切换压测（{args.switches} 次）===')
    latencies = []
    failures = []
    base_payload = {
        'ssh_host': args.ssh_host,
        'ssh_port': args.ssh_port,
        'ssh_user': args.ssh_user,
        'sudo_mode': 'password',
    }
    for index in range(args.switches):
        mode = 'ssh' if index % 2 == 0 else 'local'
        payload = dict(base_payload, connection_mode=mode)
        elapsed, status, body = client.request('POST', '/api/settings/config', payload)
        latencies.append(elapsed)
        if status != 200:
            failures.append(f'第 {index + 1} 次切到 {mode}: HTTP {status} {body[:120]}')

        # 切换后立刻打一次状态接口 —— 历史问题就出在这一步长时间无响应
        elapsed, status, body = client.request('GET', '/api/ssh/status')
        latencies.append(elapsed)
        if status != 200:
            failures.append(f'第 {index + 1} 次状态查询: HTTP {status} {body[:120]}')

        # 每轮再打一次真正走 SSH 的接口：只做状态查询的话，
        # 连接层的卡顿根本暴露不出来。
        if mode == 'ssh':
            elapsed, status, body = client.request('POST', '/api/settings/ssh-test')
            latencies.append(elapsed)
            if status != 200:
                failures.append(f'第 {index + 1} 次连接测试: HTTP {status} {body[:120]}')
            else:
                try:
                    payload = json.loads(body)
                except ValueError:
                    payload = {}
                # 异常场景必须给出明确的错误分类，不能只说「连接失败」
                if not payload.get('success') and not payload.get('error_type'):
                    failures.append(
                        f'第 {index + 1} 次连接测试缺少 error_type: {body[:120]}')

        if (index + 1) % 10 == 0:
            state = sample_process_state(client.server_pid)
            print(f'  已切换 {index + 1:3d} 次  '
                  f'最近耗时 {elapsed * 1000:6.1f} ms  '
                  f'线程 {state["threads"]}  CLOSE-WAIT {state["close_wait"]}')
    # 收尾恢复本地模式
    client.request('POST', '/api/settings/config',
                   dict(base_payload, connection_mode='local'))
    return report('模式切换', latencies, failures, args.max_latency)


def run_soak_test(client, args):
    """长时间轮询页面接口。"""
    minutes = args.soak_minutes
    print(f'\n=== 长稳压测（{minutes} 分钟）===')
    deadline = time.time() + minutes * 60
    latencies = []
    failures = []
    samples = []
    round_index = 0
    next_report = time.time() + 60

    while time.time() < deadline:
        round_index += 1
        for path in SOAK_ENDPOINTS:
            elapsed, status, body = client.request('GET', path)
            latencies.append(elapsed)
            # 409 是功能被裁剪的正常响应，不算失败
            if status not in (200, 409):
                failures.append(f'第 {round_index} 轮 {path}: HTTP {status} {body[:100]}')
            if elapsed > args.max_latency:
                failures.append(f'第 {round_index} 轮 {path}: 耗时 {elapsed:.1f}s 超阈值')
        if time.time() >= next_report:
            next_report = time.time() + 60
            state = sample_process_state(client.server_pid)
            samples.append(state)
            remaining = int(deadline - time.time())
            print(f'  剩余 {remaining:5d}s  轮次 {round_index:5d}  '
                  f'线程 {state["threads"]}  CLOSE-WAIT {state["close_wait"]}')
        time.sleep(args.interval)

    ok = report('长稳轮询', latencies, failures, args.max_latency)

    # 线程数与 CLOSE-WAIT 不该随时间单调上涨
    thread_counts = [s['threads'] for s in samples if s['threads']]
    close_waits = [s['close_wait'] for s in samples if s['close_wait'] is not None]
    if len(thread_counts) >= 2:
        growth = thread_counts[-1] - thread_counts[0]
        print(f'  线程数变化 {thread_counts[0]} → {thread_counts[-1]}（{growth:+d}）')
        if growth > 20:
            print('  [!] 线程数显著增长，疑似线程堆积')
            ok = False
    if close_waits:
        print(f'  CLOSE-WAIT 峰值 {max(close_waits)}')
        if max(close_waits) > 20:
            print('  [!] CLOSE-WAIT 连接堆积')
            ok = False
    return ok


def main():
    parser = argparse.ArgumentParser(description='连接模式压测 / 长稳测试')
    parser.add_argument('--url', default='http://127.0.0.1:9999',
                        help='被测实例地址')
    parser.add_argument('--switches', type=int, default=50,
                        help='模式切换次数，0 表示跳过')
    parser.add_argument('--soak-minutes', type=float, default=0,
                        help='长稳轮询分钟数，0 表示跳过')
    parser.add_argument('--interval', type=float, default=1.0,
                        help='长稳阶段每轮间隔秒数')
    parser.add_argument('--timeout', type=float, default=30,
                        help='单请求超时（秒）')
    parser.add_argument('--max-latency', type=float, default=15,
                        help='单请求可接受的最大耗时（秒）')
    parser.add_argument('--ssh-host', default='192.0.2.1',
                        help='切到 SSH 模式时使用的目标地址'
                             '（默认用 TEST-NET-1 的不可达地址，覆盖异常路径）')
    parser.add_argument('--ssh-port', type=int, default=22)
    parser.add_argument('--ssh-user', default='pi')
    args = parser.parse_args()

    print(f'目标: {args.url}')
    client = Client(args.url, args.timeout)
    client.prime()

    results = []
    if args.switches:
        results.append(run_switch_test(client, args))
    if args.soak_minutes:
        results.append(run_soak_test(client, args))
    if not results:
        parser.error('--switches 与 --soak-minutes 至少要有一项大于 0')

    print()
    if all(results):
        print('全部通过。')
        return 0
    print('存在未通过项。')
    return 1


if __name__ == '__main__':
    sys.exit(main())
