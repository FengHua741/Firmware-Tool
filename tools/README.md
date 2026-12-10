# tools/ — 随包携带的外部工具

这个目录放**不进 Git 仓库**的第三方可执行文件，由 `scripts/fetch_tools.ps1`
在打包前下载，`src/platform_support.py` 的 `find_executable()` 会优先在这里查找。

```powershell
powershell -ExecutionPolicy Bypass -File scripts\fetch_tools.ps1
```

## 期望内容

| 文件 | 用途 | 缺失后果 |
|---|---|---|
| `dfu-util.exe` | DFU 烧录与回读校验 | 自动退回内置 DfuSe 实现（`src/dfu_backend.py`，需 WinUSB/libusb 驱动） |
| `libusb-1.0.dll` | pyusb 的后端 | 内置 DFU 实现与 USB 枚举不可用 |
| `katapult/` | Katapult 的 `scripts/flashtool.py` | Katapult / CAN 烧录不可用，页面会提示去哪里获取 |
| `rp2040_flash.exe` | RP2040 命令行烧录（可选） | 无影响：UF2 走复制到 BOOTSEL 盘的方式 |

## 为什么不直接提交进仓库

* `dfu-util` 是 GPLv2、Katapult 是 GPLv3，本项目是 MIT；
  以**源码/独立可执行文件**形式随包分发、不与本项目代码混编，许可边界更清楚。
* 二进制文件会让仓库体积快速膨胀，也不利于审查。

## 驱动说明（Windows）

STM32 / GD32 / APM32 的 DFU 接口以及 candleLight 类 USB-CAN 适配器需要
WinUSB 或 libusb 驱动。用 [Zadig](https://zadig.akeo.ie/) 给对应设备安装 WinUSB 即可。
未安装时，程序会明确报「驱动缺失」而不是静默失败。
