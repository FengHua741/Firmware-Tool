# Firmware-Tool（Windows 版）

Klipper 固件的**编译 + 烧录 + 板卡配置生成**工具，Web 界面操作。

本版本在原 Linux 版基础上迁移到 **Windows 10/11 x64**，同时保留两种运行模式：

* **本地模式** —— 在这台 Windows 上直接操作设备。按需求裁剪为四项能力：
  DFU 烧录、设备搜索（CAN UUID / USB ID）、固件烧录（含烧写后回读校验）、配置生成器。
* **远程 / SSH 模式** —— 通过 SSH 连到 Linux 构建机执行编译与烧录，**功能与行为和原 Linux 版一致**。

两种模式共用同一套代码，靠功能开关隔离；本次改造没有改动远程模式的既有能力。

---

## 目录

- [快速开始](#快速开始)
- [环境要求](#环境要求)
- [运行模式与功能范围](#运行模式与功能范围)
- [局域网访问](#局域网访问)
- [打包分发](#打包分发)
- [数据与文件位置](#数据与文件位置)
- [凭据存放与清理](#凭据存放与清理)
- [多语言](#多语言)
- [常见问题](#常见问题)
- [Linux 服务器部署（远程模式的被控端 / 原有部署方式）](#linux-服务器部署远程模式的被控端--原有部署方式)
- [开发](#开发)
- [关键决策与取舍](#关键决策与取舍)
- [完整功能清单](#完整功能清单)
- [参考资料](#参考资料)
- [数据维护](#数据维护) · [烧录模式速查](#烧录模式速查) · [路径访问限制](#路径访问限制) · [项目结构](#项目结构) · [主要 API](#主要-api) · [远程模式与 Linux 侧排查](#远程模式与-linux-侧排查)

---

## 快速开始

### 用打包产物（面向最终用户，**不需要装 Python**）

1. 解压拿到的 `Firmware-Tool-<版本>-win64.zip`；
2. 双击 `Firmware-Tool.exe`；
3. 浏览器会自动打开页面；控制台窗口里显示「本机地址」和「局域网地址」。

关闭控制台窗口即退出服务。装了托盘依赖时还会有托盘图标（打开页面 / 复制地址 /
局域网开关 / 退出）。

### 从源码运行（面向开发与自行打包）

```powershell
git clone https://github.com/FengHua741/Firmware-Tool.git
cd Firmware-Tool

python -m venv .venv
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
pip install -r requirements-windows.txt

python launcher.py
```

`launcher.py` 的可用参数：

| 参数 | 说明 |
|---|---|
| `--port 8080` | 指定首选端口（被占用会自动让位） |
| `--lan` / `--no-lan` | 本次启动强制开启 / 关闭局域网访问 |
| `--no-browser` | 不自动打开浏览器 |
| `--no-tray` | 不使用托盘图标，只用控制台 |

> `python src/app.py` 也能起服务，但它是调试入口，没有自动开浏览器与托盘。

---

## 环境要求

### 运行打包产物

* Windows 10 1809 或更高 / Windows 11，x64
* 不需要 Python、不需要管理员权限（下面两种情况除外）

需要额外准备的情况：

| 要用的功能 | 额外要求 |
|---|---|
| DFU 烧录（STM32 / GD32 / APM32） | 给 DFU 设备安装 WinUSB 驱动，推荐用 [Zadig](https://zadig.akeo.ie/) |
| CAN UUID 搜索 / CAN 烧录 | 一个 USB-CAN 适配器（candleLight / CANable / PCAN 等）及其驱动 |
| Katapult / CAN 烧录 | Katapult 源码（随包携带，或在「路径设置」里指向已有目录） |
| 本地编译固件 | `make` + `arm-none-eabi-gcc`（见下文「关键决策」） |

### 从源码运行 / 打包

* Python 3.10 及以上（x64）
* `requirements.txt` + `requirements-windows.txt`
* 打包还需要 PyInstaller（打包脚本会自动装到独立虚拟环境里）

---

## 运行模式与功能范围

在「系统设置 → 连接模式」切换。

### 本地模式（Windows 单机）

只保留四项能力：

| 能力 | 说明 |
|---|---|
| **DFU 烧录** | 优先用随包 `dfu-util`；没有时自动退回内置 DfuSe 实现（`src/dfu_backend.py`） |
| **设备搜索** | CAN 设备 UUID 扫描、USB ID 搜索、串口设备识别 |
| **固件烧录** | DFU / Katapult(USB) / CAN / UF2；**烧写后回读校验** |
| **配置生成器** | 板卡配置、引脚映射、接口热区，功能完整 |

其余模块（系统资源监控、服务启停、摄像头、备份恢复、CAN 接口配置、固件批量更新、
板卡配置管理）在本地模式下**隐藏**，对应接口返回 `409 feature_disabled`，
页面不会留下点进去报错的入口。

想临时打开某个被裁剪的模块，可在 `data/config.json` 里写：

```json
{ "local_features": { "backup_restore": true } }
```

### 远程 / SSH 模式

保留全部原有能力，编译与烧录都在远端 Linux 执行，行为与原 Linux 版一致。
连接成功后会自动识别 FlyOS-Fast 并启用对应路径与烧录逻辑。

### 回读校验怎么做的

| 烧录方式 | 校验方式 |
|---|---|
| DFU | 把写入区间整段回读，与源文件**逐字节**比对，并给出两边的 SHA-256；不一致判为失败 |
| Katapult（USB / CAN） | Katapult 的 `flashtool.py` 自身按块回读并比对校验和，界面会显式报告校验结论 |
| UF2 | 设备收到完整 UF2 后自行校验并重启，以「盘符消失」作为写入完成的判据 |

需要跳过校验时，烧录请求里带 `skip_verify: true`。

---

## 局域网访问

一个开关控制，位置在「系统设置 → 访问方式 → 局域网访问」。

| 状态 | 监听地址 | 效果 |
|---|---|---|
| **关闭（默认）** | `127.0.0.1` | 只有本机能访问 |
| 打开 | `0.0.0.0` | 同一局域网的手机、同事电脑都能访问 |

* 切换**立即生效**，服务原地重绑监听地址，不需要重启程序；
* 按需求**不做登录认证**，因此请只在可信网络里打开；
* 打开后页面与控制台都会列出可用的局域网地址。

> 若确实要暴露到不可信网络，请在 `data/config.json` 里配置 `api_token`，
> 之后远程访问需在请求头携带 `X-API-Token`。

### 端口

默认 `9999`。端口被占用时**自动改用下一个空闲端口**，不会启动失败；
实际地址见控制台窗口与「系统设置 → 访问方式」。

自动让位用的是临时端口，**不会改写**你在配置里设定的首选端口 ——
下次启动若首选端口空出来了，会回到首选端口。

---

## 打包分发

在 Windows 上执行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1 -Zip
```

脚本依次完成：检查 Python → 建独立虚拟环境 `.venv-build` → 安装依赖与 PyInstaller →
下载随包外部工具 → 跑测试与语言包校验 → PyInstaller 打包 → 产出
`dist\Firmware-Tool\`（免安装绿色目录）与 `dist\Firmware-Tool-<版本>-win64.zip`。

常用参数：

| 参数 | 说明 |
|---|---|
| `-Zip` | 额外产出 zip |
| `-Clean` | 打包前清掉 `build/` 与 `dist/` |
| `-SkipTests` | 跳过测试 |
| `-SkipTools` | 跳过下载外部工具（DFU 会退回内置实现） |

外部工具（`dfu-util`、`libusb-1.0.dll`、Katapult）因许可与体积原因不入库，
由 `scripts\fetch_tools.ps1` 下载到 `tools\`，详见 [`tools/README.md`](tools/README.md)。

产物目录里会自动附一份 `使用说明.txt`，可直接随 zip 发给最终用户。

---

## 数据与文件位置

**只读资源**（随程序分发）和**可写数据**（用户自己的）分开放，
这样升级时直接覆盖程序目录就行，配置不会丢。

| 内容 | 源码运行 | 打包运行 |
|---|---|---|
| 静态资源、板卡数据、机型预设 | `<仓库>/static`、`<仓库>/data`、`<仓库>/board_configs` | 程序目录内（只读） |
| 运行配置 `config.json` | `<仓库>/data/config.json` | `%LOCALAPPDATA%\Firmware-Tool\data\config.json` |
| 通知、备份、编译历史、上传的 BL 文件 | `<仓库>/data/...` | `%LOCALAPPDATA%\Firmware-Tool\data\...` |
| 日志 | `~/.firmware-tool/logs/firmware-tool.log` | `%LOCALAPPDATA%\Firmware-Tool\logs\firmware-tool.log`（滚动，2 MB × 4） |
| SSH 凭据与 `known_hosts` | `~/.firmware-tool/credentials/` | `%LOCALAPPDATA%\Firmware-Tool\credentials\` |
| Kconfig 缓存 | `~/.firmware-tool/cache/kconfig/` | `%LOCALAPPDATA%\Firmware-Tool\cache\kconfig\` |

> 源码运行时 `config.json` 仍在 `<仓库>/data/` 下 —— **Linux 服务器上的现有行为没有变化**。

想把全部数据放到程序旁边（真正的便携模式），设环境变量
`FIRMWARE_TOOL_DATA_DIR=.\data` 后再启动。

**卸载**：删掉程序目录即可；要同时清掉个人数据，再删
`%LOCALAPPDATA%\Firmware-Tool`。

---

## 凭据存放与清理

| 平台 | 保护方式 | 位置 |
|---|---|---|
| Windows | **DPAPI**（绑定当前 Windows 用户账户，别的账户解不开） | `%LOCALAPPDATA%\Firmware-Tool\credentials\ssh_credentials.dpapi` |
| Linux / macOS | Fernet 对称加密，密钥文件权限 600 | `~/.firmware-tool/credentials/ssh_credentials.enc`（密钥同目录 `ssh_key`） |

* **不会**留下明文密码文件；历史版本遗留的明文文件会在首次保存时被清掉。
* 位置与保护方式在「系统设置 → SSH 凭据与主机密钥」里直接显示，不用翻文档。
* 清理方式有两种：
  * 「一键重置该设备连接凭据」—— 只清这台设备的主机密钥与已保存密码；
  * 「清除主机密钥」—— 清掉整份 `known_hosts`。

### 设备刷机后连不上怎么办

设备重刷系统后 SSH 主机密钥必然变化。本版本的处理是：

1. **自动**更新该设备的密钥记录并继续连接，不阻断、不要求交互确认
   （旧密钥留一份 `known_hosts.bak` 便于回查）；
2. 同时在页面与日志提示「该设备密钥已变化（疑似重刷系统）」；
3. 万一仍连不上，点「一键重置该设备连接凭据」，重填密码即可
   —— **全程不需要手工编辑任何文件**。

不想要自动接管的话，在 `data/config.json` 里设 `"auto_trust_host_key": false`，
退回手动确认。

### 连接失败会分类提示

不再统一报「连接失败」。失败原因分为：主机密钥不匹配、密码错误、目标不可达、
端口不通、连接超时、握手超时、对端不是 SSH 服务、本工具侧繁忙、冷却保护中。
每一类都给出对应的处置建议。

---

## 多语言

中文（简体）/ English / Русский，采用语言包机制。

* 切换位置：「系统设置 → 语言」；选择写入 `localStorage`，**刷新后保持**；
* 同时同步给后端，API 返回的提示信息、启动器控制台文案、托盘菜单一起切换；
* 语言包在 `static/i18n/<语种>.json`，**前后端共用同一份**；
* 新增语种：放一个 `<语种>.json` + 在 `src/i18n.py` 的 `SUPPORTED_LANGUAGES`
  里登记一行，**业务代码不用改**，页面的语言下拉框会自动出现新选项。

校验语言包：

```bash
python scripts/i18n_check.py          # 检查三语键是否对齐、占位符是否一致
python scripts/i18n_check.py --scan   # 顺带列出源码里尚未走语言包的硬编码中文
```

> 当前覆盖范围：本地模式会用到的界面与**全部后端返回的提示信息**已走语言包。
> 远程模式独有的历史面板（固件批量更新、配置解析器、配置生成器的部分表单文案）
> 仍是中文直出，`--scan` 会列出具体文件和行数，可按清单继续推进。

---

## 常见问题

**双击后浏览器没打开**
Windows 版默认不自动打开浏览器（避免个别机器上浏览器权限弹窗），
控制台窗口里有地址，复制到浏览器打开即可。想恢复自动打开，在
`%LOCALAPPDATA%\Firmware-Tool\data\config.json` 里设 `"auto_open_browser": true`，
或去掉快捷方式里的 `--no-browser` 参数。

**提示端口被占用 / 地址和上次不一样**
属于预期行为：端口冲突时会自动让位，实际地址看控制台窗口。

**局域网里的手机打不开**
① 确认「局域网访问」开关已打开；② 用控制台显示的局域网地址（不是 `127.0.0.1`）；
③ 放行 Windows 防火墙对该程序的入站规则；④ 确认手机和电脑在同一网段、
路由器没开 AP 隔离。

**DFU 设备搜不到 / 烧录报无法访问设备**
① 用 Zadig 给 DFU 设备装 WinUSB 驱动；② 重新进 DFU 模式（按住 BOOT → 点一下
RESET → 松开 BOOT）；③ 换短 USB 线、直连主机 USB 口，不要经 HUB 或扩展坞；
④ 「系统设置 → 运行环境自检」会显示 DFU 后端是否可用。

**CAN 接口下拉框是空的**
Windows 没有 `ip link` 那种内核 CAN 网卡。需要装 `python-can`（打包产物已内置）
并接上适配器；candleLight/CANable 会被自动识别，其他适配器可在
`data/config.json` 里显式声明：

```json
{ "can_adapters": [
    { "name": "can0", "bustype": "slcan", "channel": "COM5", "bitrate": 1000000 }
] }
```

**串口号（COM 口）每次插拔都变**
正常现象。本工具按 `VID:PID + 序列号`认板子，COM 号变了也能重新定位。

**本地模式看不到「编译配置」**
Windows 原生没有 arm-none-eabi 工具链，本地模式默认不提供编译。
装好 `make` 与 `arm-none-eabi-gcc`（放进 PATH）后重启程序会自动出现；
或用远程模式连到 Linux 构建机编译。详见「关键决策与取舍」。

**连接模式操作很慢 / 像卡住**
本版本已消除无限等待，各类异常都会在设定超时内返回明确错误。
排查方法与实测耗时见 [`docs/R3-连接模式卡住-复现与定位.md`](docs/R3-连接模式卡住-复现与定位.md)，
可用 `python scripts/soak_test.py --switches 50 --soak-minutes 30` 复跑验收。

**通知越来越多需要手动清理吗**
不需要。按「保留天数 / 最多条数」自动淘汰，默认 30 天 / 500 条，
可在「系统设置 → 通知清理」里改。

**图标显示不出来（方框或空白）**
图标字体优先用随包副本 `static/vendor/fontawesome/`，没有副本时才回退到
cdnjs —— 离线的车间电脑就会显示不出图标（**功能不受影响**）。
打包前跑一次 `scripts\fetch_tools.ps1` 即可把副本带上，详见
[`static/vendor/README.md`](static/vendor/README.md)。

**通知/烧录结果有时不会自动弹出**
事件总线优先用 WebSocket，但打包产物用的 waitress 不支持 WebSocket 升级，
此时自动改用 SSE（`/api/events`），两者都走不通时退化为「切换页面时主动拉取」。
后端会在 `/api/features` 里告知该用哪条传输，前端不会盲试。

**日志在哪**
`%LOCALAPPDATA%\Firmware-Tool\logs\firmware-tool.log`（滚动保留 4 份）。

---

## Linux 服务器部署（远程模式的被控端 / 原有部署方式）

原有的 Linux 部署方式**没有变化**，脚本与 systemd 服务都照旧：

```bash
git clone https://github.com/FengHua741/Firmware-Tool.git
cd Firmware-Tool/scripts
sudo ./install.sh
```

安装脚本会检测系统类型（FlyOS-Fast / 普通 Linux）、安装依赖、创建 systemd 服务、
在检测到 Moonraker 时登记到 `moonraker.asvc`。服务管理：

```bash
sudo systemctl {start|stop|restart|status} firmware-tool
sudo journalctl -u firmware-tool -f
```

Linux 上运行时配置仍在 `<仓库>/data/config.json`，`bind_host` 默认 `0.0.0.0`，
行为与改造前一致。`requirements-windows.txt` 里的依赖是 Windows 本地模式专用的，
Linux 侧**不需要**安装。

---

## 开发

```bash
pip install -r requirements.txt -r requirements-windows.txt pytest
python -m pytest tests -q          # 137 个用例，含 Windows 相关分支（Linux 上也能跑）
python scripts/i18n_check.py       # 语言包一致性
python scripts/soak_test.py --switches 50   # 连接层压测
```

测试里和平台相关的分支都通过打补丁模拟 Windows，不依赖真实 Windows、串口、
CAN 适配器或 DFU 设备，因此在 Linux CI 上可以全量跑。

新增的后端模块：

| 模块 | 职责 |
|---|---|
| `src/platform_support.py` | 跨平台支持层：路径、用户、工具查找、子进程、远端路径 |
| `src/feature_flags.py` | 功能开关（本地模式裁剪） |
| `src/i18n.py` | 后端语言包 |
| `src/local_backend.py` | 本地设备枚举（串口 / USB / CAN / BOOTSEL）与 UF2 烧录 |
| `src/dfu_backend.py` | DFU 烧录与回读校验（dfu-util + 内置 DfuSe 实现） |
| `src/server_control.py` | 端口让位、局域网开关原地重绑、地址上报 |
| `src/routes_meta.py` | `/api/features`、`/api/environment`、语言与服务地址接口 |
| `launcher.py` | 双击入口：起服务、开浏览器、托盘 |

**写代码时请注意一条**：凡是拼「远端可能用到」的路径，用 `shared.path_join()`，
不要用 `os.path.join()` —— SSH 模式下目标是 Linux，而 `os.path.join` 在 Windows
上会拼出反斜杠，远端命令随即失败。

---

## 关键决策与取舍

### 1. 本地模式默认不提供固件编译

需求 R2 把本地模式限定为四项能力，其中不含编译；R1 的验收又写了
「本地模式与远程模式各完成一次编译 → 烧录全流程」。两处有冲突，取舍如下：

* Windows 原生**没有** arm-none-eabi 工具链，也没有 Klipper 编译所需的 POSIX 环境，
  本地编译在未装工具链的机器上无法实现 —— 这大概也是 R2 把编译排除在外的原因；
* 因此本地模式**默认关闭**编译，页面不显示「编译配置」；
* 检测到 `make` + `arm-none-eabi-gcc` 时**自动打开**，此时本地也能走通
  「编译 → 烧录」，满足 R1 的验收；
* 也可用 `local_features.firmware_compile` 或环境变量
  `FIRMWARE_TOOL_LOCAL_COMPILE=1` 强制打开。

如果希望「本地模式一律不提供编译」或「随包携带工具链」，这点需要确认后调整。

### 2. 打包形态选「免安装绿色目录」

需求待确认项里问的是绿色目录还是安装包。当前实现：

* 产物是绿色目录（可选打成 zip），解压即用，删目录即卸载；
* 控制台窗口常驻用于显示地址，关窗即退出服务；装了 `pystray` 时额外提供托盘，
  此时关掉浏览器不会退出；
* 用户数据在 `%LOCALAPPDATA%`，升级覆盖程序目录不丢配置。

需要 MSI/NSIS 安装包或「开机自启」的话，可在此基础上加一层安装器。

### 3. 「CAN ID 搜索」按 UUID 扫描实现

按需求默认项实现为 **CAN 设备 UUID 扫描**（Klipper/Katapult 的 admin 协议），
不是 CAN 报文 ID 过滤。实现方式是给原 `canbus_query.py` 加了一个可插拔传输层：
Linux 仍走 SocketCAN，Windows 走 `python-can`，**协议逻辑完全复用**，没有两套实现。

### 4. 通知清理默认值

按需求建议取 **保留 30 天 / 最多 500 条**，可在界面或 `config.json` 调整，
硬上限 5000 条。

### 5. 外部工具不入库

`dfu-util`（GPLv2）与 Katapult（GPLv3）以独立可执行文件 / 源码形式随包分发，
不与本项目（MIT）代码混编，许可边界更清楚；也避免仓库体积膨胀。
由打包脚本下载，缺失时 DFU 自动退回内置 pyusb 实现。

### 6. 远程模式行为不变

本次改造没有改动远程模式的既有能力。所有平台差异都收敛在
`platform_support.py` / `feature_flags.py` 两个模块里，SSH 模式一律放开全部功能。
原有 47 个测试全部保持通过。

---

## 完整功能清单

<details>
<summary>展开查看（远程模式下全部可用；本地模式按上文裁剪）</summary>

#### 系统资源监控
- CPU / 内存 / 磁盘使用率实时显示
- 网络接口状态与 IP 地址
- 系统版本信息（Klipper / Moonraker / Firmware-Tool）
- 服务在线状态检测与一键重启
- Klipper `config` 整目录 ZIP 备份、下载与恢复，并兼容旧版 `printer.cfg` 单文件备份

#### 设备搜索
- USB 串口设备（by-id / by-path，智能识别 Klipper/Katapult 设备）
- CAN 总线设备 UUID 扫描
- USB 设备列表（lsusb）
- 摄像头设备
- CAN 接口列表

#### CAN 网络管理
- 配置 CAN 接口（波特率、txqueuelen）
- 支持 systemd-networkd 配置
- CAN 总线诊断与自动修复
- 在线修改 CAN 波特率（无需重启 Klipper）

#### 固件编译

#### 预设模式
- 三级选择：厂家 -> 主板类型 -> 型号
- 自动填充 MCU 参数（处理器、偏移量、连接方式）
- 页面加载自动选中 FLY 厂家 + 主板类型

#### 自定义模式
- 手动选择 MCU 平台与型号
- 支持全平台 MCU：
  - STM32 系列（F0/F1/F2/F4/G0/G4/H7 等）
  - RP2040 / RP2350
  - ATSAMD 系列（D21/D51/E5x 等）
  - LPC176x 系列
  - HC32F460
  - ATSAM 系列（SAM3X8E/SAM4E/SAME70 等）
  - GD32 系列（GD32F502 等）
  - AVR 系列（ATmega2560 等）
- MCU 型号、通信接口、晶振频率与 Bootloader 偏移从 Klipper Kconfig 实时解析
- 通信接口支持：USB / UART / Serial / CAN / USB-CAN 桥接
- USB 序列号选项（仅 USB / USB-CAN 桥接固件显示）：`[ ] USB serial number from CHIPID` 默认使用芯片 ID（CHIPID），取消勾选后可填写 `(main) USB serial number` 自定义序列号
- 启动引脚（CONFIG_INITIAL_PINS）配置
- 晶振频率与 Bootloader 偏移量设置

#### 编译过程
- SSE 流式输出，实时显示编译日志
- 固件下载（.bin / .uf2）
- 编译成功后生成 `~/klipper/out/firmware-tool-manifest.json`，记录板卡、MCU、连接方式、Bootloader 偏移、固件路径与校验信息

#### 固件烧录
- 基于最近一次编译 manifest、固件后缀与当前设备状态生成烧录推荐
- 烧录前预检固件文件、设备选择、CAN 接口与 DFU 地址，发现阻塞问题时默认停止烧录

#### DFU 模式（STM32）
- Klipper 主固件 DFU 烧录仅用于 NOBL（无 Bootloader 偏移）固件
- 自动检测 DFU 设备（含 lsusb 兜底）
- 自定义地址偏移
- 通过 dfu-util 直接写入固件
- 烧录失败时提示重新进入 DFU 模式

#### Katapult 模式（USB / CAN）
- USB 方式：直接通过 USB 串口烧录
- CAN 方式：CAN 总线重置 -> USB 枚举 -> 烧录
- 支持 Klipper / Katapult 运行状态的智能判断

#### BL（Bootloader）烧录
- BL 区域使用独立设备选择，不复用主固件烧录的设备 ID
- 检测按钮只读扫描 DFU 与 RP2040/RP2350 BOOTSEL，并检查烧录工具是否可用
- 单个兼容设备自动联动烧录工具；多个兼容设备必须手动选择
- 烧录前校验 BL 文件格式、MCU 平台、烧录地址、设备类型与工具兼容性
- `st-flash` 与 OpenOCD 后端接口仍保留，但当前浏览器界面隐藏这两个选项

#### UF2 模式（RP2040 / RP2350）
- 自动检测 RP2040 BOOT 设备
- 自动挂载 -> 复制 UF2 -> 同步 -> 卸载

#### TF 卡模式
- 下载固件到本地，手动复制到 TF 卡烧录

#### HOST MCU 烧录
- SSH 自动识别 FlyOS-Fast 后使用 fly-flash 烧录 HOST 固件并尝试重启 Klipper
- 普通本地 / SSH 模式将固件复制到 Klipper out 目录，便于后续手动处理

#### BL 固件烧录
- 三级选择：厂家 -> 主板类型（mainboard/toolboard）-> BL 固件
- 根据当前选择的板卡过滤并优先展示匹配的 BL 固件
- 选择 BL 固件后自动填充推荐烧录工具与默认地址
- 烧录地址/偏移从当前 MCU 的 Klipper Kconfig 规则生成（NO BL / 8 KB / 16 KB 等）
- 全片擦除默认开启，执行前需要二次确认；擦除失败时停止 BL 烧录
- 支持 DFU / UF2 / Katapult 烧录方式，接口层也支持 `st-flash` 与 `openocd`
- 嵌套目录结构：`BL/MainBoard/产品/xxx.bin`

#### 配置管理
- 主板配置创建 / 编辑 / 删除 / 上传
- MCU 型号数据库（自动从 Klipper 源码解析）
- 晶振、Bootloader 偏移与默认通信接口按当前 MCU 联动，通信选项来自 Klipper Kconfig
- 配置以“厂家 / 产品类型 / ID”为唯一身份，修改身份时同步移动 JSON 文件
- JSON 配置文件版本管理

#### Klipper 配置生成器
- 6 个选项卡引导式配置：机器设置 / 轴分配与TMC / 限位与调平 / 归位与调平 / 温控与冷却 / 生成配置
- 生成配置页内置配置解析器，可上传或远程加载 printer.cfg 及 include 文件
- 解析器可识别引脚分配、驱动器配置、传感器型号，并执行重复 section、引脚冲突与 Mainsail 宏基准比对
- 主板与打印机型号选择，自动匹配引脚映射与运动学参数
- 自定义机型支持 Cartesian / CoreXY、轴数与 XYZ 行程联动，未选机型时禁止生成
- 驱动器轴分配与 TMC 驱动配置（TMC2209/5160/2240 等），采样电阻/Rref 动态切换
- Z 限位/调平传感器三种模式：仅物理限位 / 物理限位 + 探针 / 探针替代 Z 限位（`probe:z_virtual_endstop`）
- BL-Touch、Voron Tap、电感/微动类探针支持，可选择主板或工具板作为探针来源并自动生成 MCU 前缀
- 探针上拉/反相 pin 修饰符、`safe_z_home` 联动，并按 Klipper 的探针/喷嘴坐标语义检查 `bed_mesh` / `safe_z_home` / `z_tilt` / `screws_tilt_adjust` 可达区域
- 启用探针时生成 `QUERY_PROBE`、`PROBE_CALIBRATE`、BLTouch 调试等检查清单注释
- 工具板按子 MCU 管理，轴、限位、探针、加热、风扇、断料/堵料检测在对应选项卡中直接选择主板或工具板接口
- 选择工具板型号后加载对应板卡图片和接口热区，点击可查看真实 pin 与当前用途
- 工具板 `serial` / `canbus_uuid` 可留空，填写后才检查格式；新增工具板型号后默认将首个驱动、HE、TH 分配给挤出机
- 工具板驱动电流、驱动类型、采样电阻/Rref 可在轴分配页配置
- 对应选项卡内按坐标 JSON 显示板卡接口热区，支持悬停高亮、点击查看物理位置/真实 pin，并提供常用快捷分配
- 生成前检查跨功能引脚冲突，按实际 MCU pin 识别加热、热敏、风扇、限位、探针、断料/堵料、ADXL 与 DIAG 占用
- 断料/堵料检测支持 `switch` / `motion` 两种传感器、上拉/反相、`event_delay`、`pause_delay`、`runout_gcode` / `insert_gcode`
- 支持完整配置、仅工具板片段、仅主板片段、与现有配置合并建议四种输出模式
- 导入旧 printer.cfg 后识别 `[mcu xxx]`、工具板前缀 pin、serial/canbus_uuid，并提供 section 级 diff
- 生成后可执行本地结构校验，检查重复 section 与缺失 MCU 前缀定义
- DIAG 传感器限位（含 DIAG0/DIAG1 通道选择）
- 原点位置驱动归位方向与限位位置统一设置，手动限位位置独立可调
- 配置输出自动对齐注释至第 49 列，段落标题可视宽度对齐
- 一键下载/复制配置，生成后自动跳转至预览选项卡

#### 系统设置
- Klipper 路径配置
- SSH 凭据管理（SSH 远程模式）
- 时区设置
- 服务管理（Klipper / Moonraker / Firmware-Tool 重启）
- 固件更新检查与在线升级

</details>

---

## 参考资料

* [`docs/R3-连接模式卡住-复现与定位.md`](docs/R3-连接模式卡住-复现与定位.md) ——
  连接模式卡住问题的复现步骤、根因定位与实测耗时对比
* [`CHANGELOG.md`](CHANGELOG.md) —— 本次改造的完整变更与决策记录
* [`tools/README.md`](tools/README.md) —— 随包外部工具说明

## 数据维护

`board_configs/` 是固件编译预设的唯一数据源。`scripts/build_boards_index.py` 用于从板卡预设与映射文件生成 `data/boards_index.json`；当新增或调整 `board_configs/`、`data/boards/board/` 下的板卡数据后，应同步更新索引文件。

同一板卡的不同连接方式若需要不同的 Bootloader 偏移、Kconfig 通信符号、CAN GPIO/速率或烧录模式，可在板卡 JSON 的 `connection_profiles` 中按 `usb`、`serial`、`can`、`usbcanbridge` 分别声明。预设模式切换连接方式时会联动这些参数；例如 FLY 文档中的 RS232 在 Klipper 中对应 `serial`/UART。

板卡 JSON 数据主要分两类：
- `board_configs/FLY/mainboard/` 与 `board_configs/FLY/toolboard/`：用于固件编译预设。
- `data/boards/board/`：用于配置生成器的板卡元数据、图片路径与 Klipper/RRF 引脚映射。

MCU 型号、能力和连接接口在运行时统一从当前 Klipper Kconfig 解析。解析器会根据 `select`、`default`、`depends on` 以及嵌套 `choice/if` 条件计算每个 MCU 的 USB、UART、CAN 与 USB-CAN 桥接兼容性；同一已支持平台新增 MCU 时无需维护独立能力表。全新 MCU 平台仍需在 `KlipperKconfigParser.PLATFORM_DEFINITIONS` 中声明其目录、显示名称和架构符号。

Kconfig 解析源与编译目标保持一致：本地模式直接解析本机 Klipper 目录；SSH 模式由 `src/kconfig_source.py` 将远端 Klipper 的 `src/Kconfig` 与 `PLATFORM_DEFINITIONS` 中各平台的 Kconfig 同步到本地缓存目录后再解析，因此页面展示的 MCU、晶振、Bootloader 偏移与通信选项始终与远端实际可编译参数一致（远端能编译什么就显示什么）。同步通过远端文件 mtime/size 签名比对触发，15 秒内复用缓存；同步失败时依次降级为上一次缓存或本地路径。远端 Klipper 缺少某平台目录时该平台不会出现，属预期行为。

固件文件主要存放在 `board_configs/FLY/BL/` 下，目录名区分 MainBoard、ToolBoard、ExtensionBoard、Screen 等类别。

## 烧录模式速查

| 模式 | 主要用途 | 关键依赖 |
|------|----------|----------|
| `DFU` | STM32/GD32/APM32 等 DFU 设备烧录 | `dfu-util` 与正确 DFU 地址 |
| `KAT` / `CAN` | Katapult/CanBoot 设备通过 USB 或 CAN 烧录 | Katapult `flashtool.py` 或 Klipper `flash_can.py` |
| `UF2` | RP2040/RP2350 BOOTSEL 设备烧录 | Klipper `lib/rp2040_flash/rp2040_flash` |
| `TF` | 生成可下载固件后由用户复制到 TF 卡 | 浏览器下载固件文件 |

BL 固件接口还接受 `st-flash` 与 `openocd` 模式，调用本机对应命令执行 ST-Link/OpenOCD 烧录。

## 路径访问限制

- 固件下载和主固件烧录只允许访问 Klipper `out` 目录、`/data/klipper/out`、项目 `board_configs/` 和项目 `out/`。
- BL 固件烧录只允许使用项目 `board_configs/` 下的固件文件，或经上传接口保存到 `data/bl_uploads/` 的临时 BL 文件。
- 远程浏览接口限制在 Klipper 目录、Klipper `out` 目录、项目 `board_configs/`、Klipper 所属用户家目录、`/data` 与 `/tmp`。
- 板卡图片接口只允许读取项目 `data/` 目录下由索引指向的图片文件。

## 项目结构

```
Firmware-Tool/
├── src/                          # 后端源码（Flask 蓝图模块）
│   ├── app.py                    # 应用初始化与蓝图注册（调试入口）
│   ├── platform_support.py       # 跨平台支持层 - 路径/用户/工具查找/子进程/远端路径
│   ├── feature_flags.py          # 功能开关 - 本地模式只保留四项能力
│   ├── i18n.py                   # 后端语言包（中/英/俄）
│   ├── server_control.py         # 端口让位、局域网开关原地重绑、地址上报
│   ├── local_backend.py          # 本地设备枚举（串口/USB/CAN/BOOTSEL）与 UF2 烧录
│   ├── dfu_backend.py            # DFU 烧录与回读校验（dfu-util + 内置 DfuSe 实现）
│   ├── routes_meta.py            # 元信息蓝图 - 功能开关、环境自检、语言、服务地址
│   ├── canbus_query.py           # CAN UUID 查询（可插拔传输层：SocketCAN / python-can）
│   ├── shared.py                 # 共享资源 - 全局常量、配置、工具函数
│   ├── routes_system.py          # 系统管理蓝图 - 资源监控、设备检测、服务管理
│   ├── routes_firmware.py        # 固件蓝图 - 编译、烧录、下载
│   ├── routes_tools.py           # 工具蓝图 - 配置解析器、配置生成器、板卡/机型API
│   ├── routes_config.py          # 板级配置蓝图 - 配置增删改查
│   ├── routes_settings.py        # 系统设置蓝图 - SSH配置、CAN配置诊断、时区
│   ├── routes_klipper.py         # Klipper MCU 数据库蓝图 - Kconfig 解析
│   ├── routes_update.py          # 固件更新蓝图 - 更新配置管理
│   ├── ssh_manager.py            # SSH 远程执行管理
│   ├── board_config_loader.py    # 主板配置加载器 - 三级结构解析与标准化
│   ├── kconfig_can_parser.py     # Klipper Kconfig CAN 解析
│   ├── kconfig_source.py         # Kconfig 来源解析 - SSH 模式同步远端 Kconfig 到本地缓存
│   └── klipper_kconfig_parser.py # Klipper Kconfig 全平台解析
├── data/                         # 数据文件
│   ├── config.example.json       # 配置文件样例
│   ├── config.json               # 运行时配置（安装或手动复制后生成）
│   ├── boards_index.json         # 板卡索引
│   ├── machines/                 # 机型预设
│   ├── boards/                   # 板卡元数据与引脚映射
│   ├── mainsail_baseline.cfg     # Mainsail 宏基准配置
│   ├── klipper_rules.json        # 旧版 Klipper 编译规则数据（兼容 API）
│   └── mcu_database.json         # 手动生成的 MCU 数据库离线快照
├── board_configs/                # 主板固件与配置
│   └── FLY/
│       ├── mainboard/            # 主板 JSON 配置
│       ├── toolboard/            # 工具板 JSON 配置
│       └── BL/                   # Bootloader 固件
├── static/                       # 前端静态资源
│   ├── index.html                # 主页面
│   ├── pages/                    # 子页面
│   ├── js/                       # 前端逻辑
│   └── css/                      # 样式
├── tools/                        # 随包外部工具（dfu-util 等，由脚本下载，不入库）
├── packaging/
│   └── firmware-tool.spec        # PyInstaller 打包描述
├── docs/
│   └── R3-连接模式卡住-复现与定位.md
├── launcher.py                   # Windows 交付入口：双击起服务 + 开浏览器 + 托盘
├── requirements-windows.txt      # Windows 本地模式额外依赖
└── scripts/
    ├── build_windows.ps1         # Windows 一键打包
    ├── fetch_tools.ps1           # 下载随包外部工具
    ├── i18n_check.py             # 语言包一致性检查 / 硬编码中文扫描
    ├── soak_test.py              # 连接模式压测与长稳测试（R3 验收）
    ├── build_boards_index.py     # 生成板卡索引
    ├── install.sh                # Linux 安装脚本
    └── uninstall.sh              # Linux 卸载脚本
```

## 主要 API

接口按当前蓝图分组如下。SSE 接口会持续返回流式文本或事件，前端用于展示执行进度。启用 `api_token` 时，API 请求需携带 `X-API-Token` 请求头；未使用 token 时，同源页面请求需通过 CSRF Cookie 与 `X-CSRF-Token` 请求头校验。

### 系统与设备

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/system/resources` | GET | 系统资源信息 |
| `/api/system/serial` | GET | 串口设备列表 |
| `/api/system/lsusb` | GET | USB 设备列表 |
| `/api/system/can-iface` | GET | CAN 接口列表 |
| `/api/system/can-uuid` | POST | CAN 设备 UUID 扫描；Klipper 节点可返回 identify 常量，Katapult 节点可返回应用地址并计算 BL 偏移 |
| `/api/system/video` | GET | 摄像头设备 |
| `/api/system/ids` | GET | 汇总 USB、CAN、摄像头、Katapult USB 与 RP BOOT 设备 |
| `/api/system/versions` | GET | 系统版本信息 |
| `/api/system/services` | GET | 可管理服务列表与状态 |
| `/api/system/service` | POST | 控制允许列表中的服务启动、停止、重启或查询状态 |
| `/api/system/can-config` | GET/POST | CAN 网络配置 |
| `/api/system/can-diagnose` | GET | CAN 网络诊断 |
| `/api/system/can-repair` | POST | 尝试修复 CAN 网络配置 |
| `/api/firmware/detect-can` | GET | 为固件烧录检测 CAN 设备 |

### 固件编译与烧录

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/firmware/boards` | GET | 固件编译板卡预设列表 |
| `/api/firmware/manufacturers` | GET | 固件编译厂家列表 |
| `/api/firmware/rules` | GET | 旧版 Klipper 编译规则 |
| `/api/firmware/rules/<processor>` | GET | 指定处理器的旧版编译规则 |
| `/api/firmware/current-config` | GET | 读取 Klipper `.config` 并返回可回填的编译参数 |
| `/api/firmware/dependencies` | GET | 检查编译依赖 |
| `/api/firmware/dependencies/install` | POST | 安装编译依赖（SSE 流式） |
| `/api/firmware/compile` | POST | 编译固件（SSE 流式） |
| `/api/firmware/manifest` | GET | 最近一次编译生成的固件 manifest |
| `/api/firmware/flash/plan` | POST | 生成烧录推荐与预检结果 |
| `/api/firmware/flash` | POST | 烧录固件（SSE 流式） |
| `/api/firmware/install-host` | POST | 安装 HOST 固件（SSE 流式） |
| `/api/firmware/host-info` | GET | HOST MCU 编译与安装状态信息 |
| `/api/firmware/detect` | GET | 检测可烧录设备 |
| `/api/firmware/can/scan` | GET | 扫描 CAN 烧录设备 |
| `/api/firmware/download` | GET | 下载允许目录内的固件文件 |
| `/api/firmware/bl-firmwares` | GET | BL 固件列表，支持厂家、板卡类型与型号过滤 |
| `/api/firmware/bl-firmwares/<manufacturer>` | GET | 指定厂家 BL 固件列表 |
| `/api/firmware/bl-firmwares/<manufacturer>/<board_type>` | GET | 指定厂家与板卡类型 BL 固件列表 |
| `/api/firmware/bl/address-options` | GET | 根据 Klipper Kconfig 生成 BL 烧录地址/偏移选项 |
| `/api/firmware/bl/flash` | POST | 烧录 BL 固件 |
| `/api/remote/browse` | GET | 浏览允许目录内的本地或远程文件 |

### Klipper MCU 数据

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/klipper/communication-options` | GET | 全平台通信接口选项 |
| `/api/klipper/mcu-database` | GET | MCU 数据库 |
| `/api/klipper/platforms` | GET | MCU 平台列表 |
| `/api/klipper/mcus/<platform>` | GET | 指定平台 MCU 列表 |
| `/api/klipper/mcu-info/<mcu_id>` | GET | 指定 MCU 详情 |
| `/api/klipper/refresh-database` | POST | 重新解析并刷新 Klipper MCU 数据库 |

### 配置生成器与板卡数据

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/tools/config-files` | GET | 列出 Klipper 配置目录中的配置文件 |
| `/api/tools/config-wildcard` | POST | 按通配符列出 include 文件 |
| `/api/tools/config-content` | POST | 读取指定配置文件内容 |
| `/api/tools/mainsail-config` | GET | 获取 Mainsail 配置或本地基准 |
| `/api/tools/mainsail-config/update` | POST | 从目标环境更新 Mainsail 基准 |
| `/api/tools/boards` | GET | 板卡索引 |
| `/api/tools/boards/<id>/mapping` | GET | 板卡引脚映射 |
| `/api/tools/boards/<id>/image` | GET | 板卡图片 |
| `/api/tools/machines` | GET | 机型预设列表 |
| `/api/tools/machines/<id>` | GET | 机型预设详情 |
| `/api/tools/validate-klipper-config` | POST | 校验生成的 Klipper 配置结构 |
| `/api/tools/detect-mcus` | GET | 检测配置生成器可用 MCU 设备 |

### 板卡配置管理

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/config/list/<manufacturer>` | GET | 列出指定厂家的板卡配置 |
| `/api/config/get/<manufacturer>/<config_id>` | GET | 读取指定板卡配置 |
| `/api/config/item/<manufacturer>/<board_type>/<config_id>` | GET / PUT / DELETE | 按完整身份读取、更新或删除板卡配置 |
| `/api/config/create/<manufacturer>` | POST | 创建板卡配置 |
| `/api/config/delete/<manufacturer>/<config_id>` | DELETE | 删除板卡配置 |
| `/api/config/upload` | POST | 上传板卡配置 JSON |
| `/api/config/mcu-list` | GET | MCU 型号列表 |
| `/api/config/manufacturers` | GET | 板卡配置厂家列表 |
| `/api/config/create-manufacturer` | POST | 创建厂家目录 |
| `/api/config/all` | GET | 获取全部板卡配置 |
| `/api/config/save` | POST | 保存板卡配置 |

### Klipper 配置备份

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/backup/config` | POST | 将整个 Klipper `config` 目录创建为 ZIP 备份 |
| `/api/backup/list` | GET | 列出 ZIP 和兼容的旧版单文件备份 |
| `/api/backup/<backup_id>/download` | GET | 下载指定备份 |
| `/api/backup/rollback` | POST | 恢复 ZIP 内的配置文件，不删除当前目录的额外文件 |
| `/api/backup/<backup_id>` | DELETE | 删除指定备份及元数据 |
| `/api/backup/diff` | POST | 对比新旧备份中的 `printer.cfg` |
| `/api/backup/settings` | GET/POST | 读取或保存自动备份设置 |

### 系统设置与 SSH

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/settings/config` | GET/POST | 系统配置 |
| `/api/settings/ssh-credentials` | GET/POST | SSH 凭据读取与保存 |
| `/api/settings/resolve-paths` | GET | 解析当前模式下的关键路径 |
| `/api/settings/local-test` | POST | 测试本地 Klipper/Katapult 路径 |
| `/api/settings/ssh-test` | POST | 测试 SSH 连接 |
| `/api/ssh/status` | GET | SSH 连接状态 |
| `/api/ssh/reconnect` | POST | 重新建立 SSH 连接 |
| `/api/settings/timezone` | GET/POST | 读取或设置系统时区 |
| `/api/settings/service/<action>` | POST | 管理允许列表中的系统服务 |

### 固件更新配置

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/firmware-update/configs` | GET | 固件更新配置列表 |
| `/api/firmware-update/config/<manufacturer>/<config_id>` | GET | 读取固件更新配置 |
| `/api/firmware-update/config/<manufacturer>/<config_id>` | POST/PUT | 保存固件更新配置 |
| `/api/firmware-update/config/<manufacturer>/<config_id>` | DELETE | 删除固件更新配置 |

### CAN UUID 扫描

`src/canbus_query.py` 由 `/api/system/can-uuid` 在本地模式优先调用；SSH 模式会临时上传到远端 `/tmp/firmware-tool-canbus_query.py` 后执行。脚本通过 Python 直接运行，无单独构建步骤。

MCU 型号、固件版本、CAN 速率、CAN 保留引脚和启动引脚来自 Klipper 节点的 identify 字典。Klipper 节点的连接方式优先由固件常量推断，例如 `CANBUS_BRIDGE=1` 会标记为 USB桥接CAN，`CANBUS_FREQUENCY` 或 `RESERVE_PINS_CAN` 会标记为 CANBUS。Katapult 节点可通过 `flashtool.py -s` 读取 MCU 型号、Katapult 版本、协议版本、块大小和应用启动地址，并由应用启动地址计算 BL 偏移。旧 Katapult 固件不直接上报 CAN RX/TX、LED 引脚或启动引脚；这些字段仅在命中板卡数据库时标记为数据库推断。固件没有足够信息时，连接方式才会结合板卡库候选兜底归纳为 USB桥接CAN、CANBUS、USB 或串口/UART。

## API 使用约定

- 返回 JSON 的接口通常包含 `success`、`error`、`message` 或业务数据字段；错误时会返回 4xx/5xx 状态码或 `success: false`。
- `/api/firmware/compile`、`/api/firmware/flash`、`/api/firmware/install-host`、`/api/firmware/dependencies/install` 使用 `text/event-stream`。
- 需要路径参数的接口会做路径白名单校验，非法路径返回 403。

## 远程模式与 Linux 侧排查

> Windows 本地模式的常见问题见上文[常见问题](#常见问题)。这里是远程模式与
> Linux 被控端的排查要点。

- 服务无法访问（Linux 部署）：检查 `data/config.json` 中的 `bind_host` 为 `0.0.0.0` 、`port` 与 systemd 服务状态；如仍无法访问，再检查防火墙、路由器和网络隔离设置。
- API 返回未授权：若已配置 `api_token`，确认请求头包含 `X-API-Token`；未配置时刷新页面重新获取页面令牌即可。
- 手动运行正常但服务运行异常：检查 `sudo journalctl -u firmware-tool -f` 输出，以及 systemd 服务中的 `WorkingDirectory` 和 `PYTHONPATH`。
- CAN 扫描无结果：先确认 CAN 接口存在并处于 UP 状态，再使用 CAN 诊断/修复接口检查 bitrate 与 txqueuelen。
- DFU 烧录失败：重新让主板进入 DFU 模式，并确认 DFU 地址与编译时 Bootloader 偏移匹配。
- RP2040/RP2350 UF2 烧录失败：确认设备已进入 BOOTSEL/BOOT 模式，并检查挂载权限。
- SSH 模式路径解析异常：检查 `/api/settings/resolve-paths` 返回的解析路径，并确认远端 Klipper/Katapult 目录存在。
- Mainsail 基准更新失败：确认 Moonraker 可访问，或在 SSH 模式下确认远端配置目录中存在 `mainsail.cfg`。
- BL 固件被拒绝烧录：确认选择的固件位于项目 `board_configs/` 目录内。

---

## 技术栈

* 后端：Python 3 + Flask + waitress（WSGI）+ Paramiko（SSH）
* 本地设备：pyserial / pyusb / python-can
* 前端：原生 HTML / CSS / JavaScript
* 流式输出：SSE（Server-Sent Events）
* 打包：PyInstaller

## 许可证

MIT License。随包携带的第三方工具遵循各自许可（见 `tools/README.md`）。
