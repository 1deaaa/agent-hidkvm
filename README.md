# agent-hidkvm (`hidkvm`)

面向 **OpenAI Codex CLI**、**Antigravity** 等支持 Agent Skills 的 AI 编程助手的硬件级实体机 KVM 控制工作区。

借助 **MS2130 USB HDMI 视频采集卡**（视觉输入）+ **CH343 串口 / CH9329 USB HID 模拟键鼠**（硬件级输入），打开本文件夹即可直接让 AI Agent 查看并操控另一台物理电脑——包括 Windows/Linux 桌面、命令行、重装系统、引导菜单乃至 **BIOS / UEFI 固件界面**。

## 架构特点

- **开箱即用的跨 Agent 规范**：根目录自带 `AGENTS.md`，并在 `.agents/skills/` 中内置 `kvm-control`（通用实体机闭环控制）与 `bios-navigation`（BIOS/UEFI 专项操作）双技能，**Codex CLI** 与 **Antigravity** 打开本目录即可自动发现。
- **零常驻默认直连 + 可选同屏围观服务**：
  - 默认无需启动任何后台服务，CLI 直接按设备名精确绑定 `MS2130 Capture`（永不误拍笔记本自带摄像头），自动识别 `VID_1A86&PID_55D3`（CH343）串口。
  - 当你既想自己实时看着目标机画面、又想让 AI 随时抓帧操作时，可运行 `.\kvm.cmd serve` 启动极轻本地预览服务（`http://127.0.0.1:18080/`），解决 Windows 下 OBS 等软件与采集卡的独占冲突。
- **专为视觉大模型 & BIOS 打造的增强原语**：
  - `capture --grid`：自动叠加 `0..1000` 归一化坐标网格标尺，点击定位无视分辨率变化。
  - `capture --crop x1,y1,x2,y2 --scale 2.0`：局部裁剪放大，看清 BIOS 小字与报错信息。
  - `wait-change` / `wait-settle`：本地 Frame-Diff 画面变化/稳定监测，重启和装系统过程大幅节省视觉 Token。
  - `key --bios` / `spam-key --stop-on-change`：加长按键保持时长防 BIOS 丢键、开机抢点连按并在画面跳变进 BIOS 时自动停止截图。
  - 兼容绝对鼠标（0..1000 归一化）与硬件原生相对鼠标（`move-rel` + 原地 `click`）。

## 环境要求与安装

- Windows 10/11
- 已安装 [`uv`](https://docs.astral.sh/uv/) 与 `ffmpeg`（已加入 `PATH`）
- 硬件已连接：USB 采集卡（如 MS2130）+ CH343/CH9329 模拟键鼠模块

首次拉取/初始化依赖：

```powershell
uv sync --extra dev
```

## 快速自检

```powershell
# 列出自动匹配到的串口与视频采集设备
.\kvm.cmd devices --pretty

# 一键体检（CH9329 通信、目标机 USB 枚举、LED 状态、采集卡抓帧）
.\kvm.cmd doctor --pretty
```

## 常用命令示例

```powershell
# 截一张带 0..1000 坐标网格的图
.\kvm.cmd capture --grid

# 启动本地同屏预览服务（浏览器打开 http://127.0.0.1:18080/，支持悬停读坐标）
.\kvm.cmd serve

# 点击归一化坐标 (500, 320) 并在 0.4 秒后自动截图核验
.\kvm.cmd click 500 320 --capture

# 输入英文命令并回车
.\kvm.cmd type "ipconfig" --enter --capture

# BIOS 模式下连按方向键
.\kvm.cmd key down --bios --repeat 3 --capture

# 开机抢进 BIOS（连按 Del 10 秒，画面变化立即停止并截图）
.\kvm.cmd spam-key del --duration 10 --stop-on-change

# 紧急释放所有键鼠按键
.\kvm.cmd release
```

## 配置文件 (`kvm.toml`)

所有默认参数均可在根目录 [kvm.toml](./kvm.toml) 中调整，也可通过环境变量（`HIDKVM_PORT`、`HIDKVM_VIDEO_DEVICE` 等）或命令行选项临时覆盖。

> **关于 OBS 冲突提示**：Windows DirectShow 下物理采集卡同一时间仅允许一个程序打开。如果 `doctor` / `capture` 提示设备被 `obs64.exe` 占用，请关闭 OBS 中的采集卡源，或者直接用 `.\kvm.cmd serve` 提供的浏览器实时预览页面（也可以把 `http://127.0.0.1:18080/stream.mjpg` 添加为 OBS 的浏览器源，实现 OBS + AI 共存）。

## 在 Codex / Antigravity 中使用

克隆本仓库并完成 `uv sync` 后，直接用 **Codex CLI** 或 **Antigravity** 打开本项目根目录，直接下达自然语言任务即可，例如：
- “帮我先看一下目标机现在屏幕上是什么画面”
- “帮我重启目标机进入 BIOS，查看虚拟化（SVM / VT-x）有没有开启，先截图给我看，确认后再修改”
- “帮我在目标机打开 PowerShell，查一下本机 IP 和磁盘空间”

## 许可证

本项目基于 [MIT License](./LICENSE) 开源。
