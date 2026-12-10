# 变更记录

本文件记录 Windows 版改造的全部变更与关键决策。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

---

## [2.1.0] - 2026-12-10 — Windows 迁移

把工具从 Linux + systemd 迁移到 **Windows 10/11 x64**，交付完整源码与一键打包脚本，
同时按需求条目 R1–R7 做功能改造。**远程 / SSH 模式的既有能力未改动。**

### 需求条目完成情况

| 条目 | 内容 | 状态 |
|---|---|---|
| R1（P0） | Windows 迁移，保留本地 + 远程双模式 | 完成 |
| R2（P0） | 本地模式裁剪为四项能力 | 完成（编译的取舍见下文决策 1） |
| R3（P1） | 连接模式优化，解决莫名卡住 | 完成，附复现与定位说明 |
| R4（P2） | 通知自动清理 | 完成 |
| R5（P2） | 多语言：中 / 英 / 俄 | 机制完成，覆盖范围见下文决策 7 |
| R6（P0） | 双击即起 + 局域网开关 | 完成 |
| R7（P1） | SSH 凭据与主机密钥清理逻辑优化 | 完成 |

---

### 新增

#### 跨平台基础（R1）

* `src/platform_support.py` —— 把所有「只有 Linux 才成立」的假设集中到一个模块：
  运行时目录、日志与缓存位置、用户与家目录、外部工具查找、子进程创建、远端路径拼接。
* `shared.path_join()` / `path_basename()` / `path_dirname()` ——
  按连接模式分派：SSH 模式拼远端 POSIX 路径，本地模式拼本机路径。
* 只读资源与可写数据分离：资源在程序目录，配置 / 通知 / 备份 / 日志 / 凭据在
  `%LOCALAPPDATA%\Firmware-Tool`，升级覆盖程序目录不丢配置。
  **源码运行时仍在 `<仓库>/data`，Linux 服务器行为不变。**

#### 本地模式能力（R2）

* `src/feature_flags.py` —— 功能开关。本地模式只启用 DFU 烧录、设备搜索、
  固件烧录、配置生成器；其余模块的路由返回 `409 feature_disabled`，
  前端按 `/api/features` 隐藏入口。
* `src/local_backend.py` —— Linux 专有机制的 Windows 替代：
  `pyserial` 替代 `/dev/serial/by-id`（按 VID/PID + 序列号识别，COM 号变化也能重新定位）、
  `pyusb` 替代 `lsusb`（并有 PowerShell PnP 兜底）、
  `python-can` 替代 `ip link` + can-utils、
  BOOTSEL 盘符检测与 UF2 写入替代 mount/copy/umount。
* `src/dfu_backend.py` —— DFU 烧录与**回读校验**。优先用随包 `dfu-util`；
  没有时用内置 DfuSe 实现（pyusb）。两条路径都会把写入区间整段读回并逐字节比对，
  给出两边 SHA-256，不一致判为烧录失败。
* `src/canbus_query.py` 增加可插拔传输层：Linux 继续走 SocketCAN，
  Windows 走 `python-can`，**协议逻辑完全复用**，没有两套实现。

#### 启动与访问（R6）

* `launcher.py` —— 交付入口：后台起服务、自动打开默认浏览器、控制台显示
  「本机地址 / 局域网地址」、可选托盘图标（打开页面 / 复制地址 / 局域网开关 / 退出）。
* `src/server_control.py` —— 端口被占用时自动改用空闲端口（不会启动失败）；
  局域网开关**原地重绑**监听地址，不需要重启程序；地址上报给页面与托盘。
* 服务器换成 **waitress**（纯 Python、跨平台的生产级 WSGI），不再用 Flask 开发服务器。

#### 打包与工具（交付物 2）

* `packaging/firmware-tool.spec` —— PyInstaller 描述，产出免安装绿色目录。
* `scripts/build_windows.ps1` —— 一键打包：检查环境 → 建独立虚拟环境 →
  装依赖 → 下载外部工具 → 跑测试与语言包校验 → 打包 → 可选 zip，
  并在产物目录附一份 `使用说明.txt`。
* `scripts/fetch_tools.ps1` —— 下载 `dfu-util` / `libusb-1.0.dll` / Katapult 到 `tools/`。
* `requirements-windows.txt` —— Windows 本地模式专用依赖，Linux 侧不需要安装。

#### 多语言（R5）

* `src/i18n.py` + `static/i18n/{zh-CN,en,ru}.json` —— 前后端共用同一份语言包，
  262 个键三语完全对齐。新增语种只需放一个 JSON + 登记一行，业务代码不动。
* 后端返回体同时带 `*_key` / `*_params`，前端用本地语言包重新渲染，
  避免后端按请求头选错语言时页面混语。
* `scripts/i18n_check.py` —— 检查键对齐、占位符一致、残留中文；
  `--scan` 可列出源码里尚未走语言包的硬编码中文。

#### 其他

* `src/routes_meta.py` —— `/api/features`、`/api/environment`（运行环境自检）、
  语言接口、服务地址与局域网开关接口。
* 设置页新增四张卡片：访问方式（局域网开关 + 地址）、SSH 凭据与主机密钥、
  通知清理、运行环境自检。
* `scripts/soak_test.py` —— 连接模式压测与长稳测试，供 R3 验收复跑
  （含线程数与 `CLOSE-WAIT` 观察）。
* `docs/R3-连接模式卡住-复现与定位.md` —— R3 验收第 3 条要求的复现与定位说明。
* `tests/test_windows_port.py` —— 90 个用例覆盖 R1–R7；平台相关分支通过打补丁
  模拟 Windows，Linux CI 上可全量跑。测试总数 47 → 137。

---

### 变更

* **SSH 层重写**（`src/ssh_manager.py`）—— 详见下面「修复」。对外接口未变。
* 通知按「保留 N 天 / 最多 M 条」自动淘汰（默认 30 天 / 500 条，硬上限 5000），
  在推送时、读取时、每小时后台各清理一次；落盘文件只保留淘汰后的内容。
* 默认 `bind_host` 从 `0.0.0.0` 改为 `127.0.0.1`，由「局域网访问」开关决定是否监听全网卡。
  *（Linux 安装脚本仍写入 `0.0.0.0`，原部署方式不受影响。）*
* 日志从 `/tmp/firmware-tool.log` 改到用户数据目录，并改为滚动日志（2 MB × 4）。
* Kconfig 缓存从 `/tmp/fwtool_cache/kconfig` 改到用户缓存目录。
* SSH 凭据存储：Windows 改用 **DPAPI**（绑定当前 Windows 用户账户）；
  其他平台继续用 Fernet。历史遗留的明文凭据文件会在首次保存时清除。
* 主机密钥改为**按设备**移除（`remove_host_key`），不再只能清整份 `known_hosts`。
* SSH 失败分类扩展为 10 类，每类都有对应的处置建议文案（走语言包）。
* 前端：失败建议不再在 JS 里按 `error_type` 硬编码中文。
* 本地模式裁剪掉编译后，固件页的入口与标题同步显示为「固件烧录」，
  避免出现「固件编译与烧录」却找不到编译的割裂感。
* 图标字体改由 `/static/vendor/fontawesome/css/all.min.css` 提供：
  有随包副本用副本，没有则 302 到 cdnjs（控制台不会留下 MIME 报错）。
* `config.json` 改为先写临时文件再原子替换，避免写坏配置。

---

### 修复

#### R3：连接模式莫名卡住（四条根因）

1. **`recv_exit_status()` 没有超时** —— paramiko 的 `exec_command(timeout=)`
   只约束通道读写，取退出码等的是没有超时的事件。远端进程不退出时请求线程永久阻塞。
   改为 deadline 驱动的 `_collect_channel()`，超时即关闭通道并抛 `command_timeout`。
2. **内部锁没有超时** —— 一个线程卡在建连里，其余线程静默堆在锁上，
   页面表现就是「点了没反应、也不报错」，线程数只增不减。
   所有内部锁改为带超时获取，超时抛 `ssh_lock_timeout` 并给出可操作提示。
3. **存活探测本身会阻塞** —— `transport.send_ignore()` 在半开连接上会阻塞，
   而状态栏每 3 秒就探测一次。改为非阻塞判断 + 带超时的真实探测（最小间隔 5 秒）。
4. **建连超时不可靠，失败后还重试** —— 把 SSH 端口填成一个 HTTP 服务的端口时，
   `/api/settings/ssh-test` 实测要 **51.1 秒**才返回，且 `error_type` 为 `null`。
   现在 TCP 建连自己做（按 errno 分类）、握手阶段加 socket 超时与看门狗、
   建连类失败不再由命令层重试 —— 同场景 **8.0 秒**返回并明确提示
   「该端口上运行的不是 SSH 服务」。

修复过程中发现并解决的衍生缺陷：

* 建连期间就把半成品挂到 `self._client`，会被并发的 `disconnect()` 置空，
  崩在 `'NoneType' object has no attribute 'connect'`；该异常被归类成 `unknown`
  并触发一次无谓重试，用户感知是耗时翻倍。改为**握手认证全部通过后才发布**连接。
* 建连失败时没有关闭自己创建的 socket，留下 `CLOSE-WAIT`
  —— 历史上连续切换模式后连接堆积的原因之一。

**实测**：50 次模式切换 P95 1.9 ms、最大 3.0 ms；长稳轮询期间线程数与
`CLOSE-WAIT` 均不增长。完整数据与复现步骤见
[`docs/R3-连接模式卡住-复现与定位.md`](docs/R3-连接模式卡住-复现与定位.md)。

#### R7：设备刷机后连不上

* 检测到主机密钥变化时**自动更新该设备的密钥记录并继续连接**，不阻断、
  不要求交互确认，同时在页面与日志提示「该设备密钥已变化（疑似重刷系统）」。
* 新增**一键重置该设备连接凭据**（`POST /api/settings/ssh-reset`）：
  清除该设备的 `known_hosts` 条目与已保存密码/私钥缓存并断开连接，
  重置后可立即重连，**不需要重启工具**，全程不必手工编辑任何文件。
* `paramiko.NoValidConnectionsError` 从底层 errno 判断是端口不通还是路由不可达
  （两者的处置建议完全不同），不再落到 `unknown`。
* `error_type` 不再返回 `null`，前端总能取到对应的处置建议。

#### 打包后才会暴露的路径缺陷

* 首页路由用相对路径 `'../static'`，打包后 `/` 返回 **404**
  —— 自动打开的浏览器里看到的就是错误页。
* `BASE_DIR` 用 `dirname(dirname(__file__))`，打包后指向解包目录的上一级，
  板卡索引、机型预设、Mainsail 基准全部读不到。
* `config.json` / 通知 / 备份 / BL 上传 / 编译历史都写在解包目录，
  而解包目录是临时目录、进程退出即消失 —— **等于配置从来没保存上**。
* 缺少 `platformdirs` 等隐式依赖，产物启动即崩在 `pyi_rth_pkgres`。

#### 浏览器实测发现的缺陷

用无头浏览器实际渲染页面后发现：

* 侧边栏里被裁剪的入口**根本没有隐藏** —— `features.js` 设的是 `hidden` 属性，
  而 `.nav-item { display: flex }` 盖掉了浏览器默认的 `[hidden]{display:none}`。
  改为同时打上带 `!important` 的 `.feature-hidden` 类。
* `initFirmwarePage()` 由 `firmware-compile.js` 自己的 `DOMContentLoaded` 触发，
  会早于 `app.js` 里的 `await Features.load()` 完成，此时 `Features.enabled()`
  乐观返回 `true`，于是去打已被裁剪的编译接口。改为初始化时先 `await Features.load()`，
  并且只在固件页确实是当前页时才预初始化。
* 换成 waitress 后 **WebSocket 握手直接 500** —— waitress 不支持协议升级，
  通知与烧录结果推送全部收不到，且前端会无限重连刷控制台。
  新增 SSE 事件流 `/api/events` 作为传输，由后端在 `/api/features` 里告知
  该用哪条，前端不再盲试。
* SSE 响应设了 `Connection: keep-alive`，这是 PEP 3333 的 hop-by-hop 头，
  WSGI 应用不允许设置，waitress 直接 `AssertionError` → 500。
* EventSource 无法携带自定义请求头，`/api/events` 被 CSRF 校验拦成 401。
  该端点只读且自己做同源校验，已豁免 CSRF 头要求。
* **切换「局域网访问」开关会让程序退出** —— 重绑期间 `is_running()` 短暂为
  `False`，启动器的看护循环把它当成「服务已停止」。改为区分重绑状态，
  并要求连续 3 秒确实没在跑才退出。
* 图标字体只从 cdnjs 加载，离线的车间电脑显示不出图标。改为优先用随包副本
  `static/vendor/fontawesome/`，加载失败才回退 CDN。

#### 测试发现的缺陷

* `local_backend.find_serial_by_identity()` 用 `lstrip('0x')` 会把 `'0483'`
  剥成 `'483'`，导致按 VID/PID 重新定位设备失败。
* `ssh_manager.classify_error()` 未覆盖本模块的新文案（「端口不通」「目标不可达」），
  错误消息转成字符串回传后会被误判为 `unknown`。
* `detect_can_adapters()` 仅凭 `import can.interfaces.pcan` 成功就报出一个
  PCAN 适配器 —— python-can 自带该模块，于是在任何机器上都会出现不存在的适配器。

---

### 移除

* 本地模式不再依赖 `systemd`、`ip link`、`/dev/serial/by-id`、`lsusb`、
  `udevadm`、root 提权、`pwd` 模块、`/tmp` 固定路径。
  *（这些在远程模式下仍按原样作用于远端 Linux。）*
* 本地模式隐藏：系统资源监控、服务启停、摄像头、备份恢复、CAN 接口配置、
  固件批量更新、板卡配置管理。对应入口、路由与前端请求一并清理。

---

## 关键决策与取舍

### 1. 本地模式默认不提供固件编译

R2 把本地模式限定为四项能力（不含编译），R1 的验收又要求「本地模式与远程模式
各完成一次编译 → 烧录全流程」，两处冲突。取舍：

* Windows 原生没有 arm-none-eabi 工具链，也没有 Klipper 编译所需的 POSIX 环境，
  在未装工具链的机器上本地编译无法实现 —— 这应该也是 R2 排除编译的原因；
* 本地模式**默认关闭**编译，页面不显示「编译配置」；
* 检测到 `make` + `arm-none-eabi-gcc` 时**自动打开**，此时本地也能走通
  编译 → 烧录，满足 R1 验收；
* 也可用 `local_features.firmware_compile` 或 `FIRMWARE_TOOL_LOCAL_COMPILE=1` 强制打开。

**需要确认**：是否接受这个折中，或者希望「本地一律不编译」/「随包携带工具链」。

### 2. 打包形态：免安装绿色目录 + 控制台常驻

对应需求待确认项第 2 条。当前实现为绿色目录（可选 zip），解压即用、删目录即卸载；
控制台窗口常驻用于显示地址，关窗即退出服务；装了 `pystray` 时额外提供托盘，
此时关掉浏览器不会退出。需要 MSI/NSIS 安装包或开机自启，可在此基础上加一层安装器。

### 3. 「CAN ID 搜索」按 UUID 扫描实现

对应需求待确认项第 1 条，按默认项实现为 CAN 设备 UUID 扫描
（Klipper/Katapult 的 admin 协议），不是 CAN 报文 ID 过滤。

### 4. 通知清理默认值：30 天 / 500 条

对应需求待确认项第 3 条，采纳建议值，可在界面调整，硬上限 5000 条。

### 5. Windows 上的 CAN 需要显式声明适配器

Windows 没有内核 CAN 网卡的概念。candleLight / CANable（gs_usb）与 slcan 串口形态
的适配器会被自动识别；其他适配器需要在 `config.json` 的 `can_adapters` 里声明
`bustype` / `channel` / `bitrate`。这是平台差异，无法完全隐藏。

### 6. 外部工具不入库

`dfu-util`（GPLv2）与 Katapult（GPLv3）以独立可执行文件 / 源码形式随包分发，
不与本项目（MIT）代码混编，许可边界清楚，也避免仓库体积膨胀。
由打包脚本下载；`dfu-util` 缺失时 DFU 自动退回内置 pyusb 实现。

### 7. 多语言的当前覆盖范围

语言包机制、三语文件、切换与持久化、后端提示信息全部完成。
已走语言包的范围是**本地模式会用到的界面** + **全部后端返回的提示信息**；
远程模式独有的历史面板（固件批量更新、配置解析器、配置生成器的部分表单文案）
仍是中文直出。`python scripts/i18n_check.py --scan` 会按文件列出待处理的行数，
可照清单继续推进，不需要再改任何机制代码。

### 8. 本地模式仍不提供板卡配置的**写入**

打包产物里的 `board_configs/` 位于只读的程序目录。板卡配置管理在本地模式已按 R2
隐藏，因此不影响正常使用；若通过 `local_features` 强行打开该模块，新建/修改板卡
配置会因目录只读而失败。需要在 Windows 上编辑板卡配置的话，请从源码运行。

---

## 升级说明

### 从 Linux 版升级（远程模式被控端 / 原有部署）

无需额外操作。`git pull` + 重启服务即可，配置位置与行为不变。
`requirements-windows.txt` 里的依赖是 Windows 专用的，Linux 侧不要安装。

### Windows 首次部署

见 [README 快速开始](README.md#快速开始)。

### 配置文件新增项

以下项缺失时会自动补上默认值，不需要手工迁移：

```json
{
  "lan_access": false,
  "auto_open_browser": true,
  "tray_icon": true,
  "auto_trust_host_key": true,
  "language": "zh-CN",
  "notifications": { "retention_days": 30, "max_items": 500 },
  "local_features": {},
  "can_adapters": []
}
```
