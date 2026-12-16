---
name: kvm-control
description: >-
  通过本机连接的 MS2130 USB 视频采集卡与 CH343+CH9329 硬件级模拟键鼠，以「看图 → 定位 → 键鼠操作 → 核验」闭环方式操控另一台物理电脑（支持 Windows / Linux / PE / 终端 / 桌面 GUI）。凡是需要查看目标机屏幕、点击按钮、输入命令、排查故障或自动化执行任务时，必须先读取本技能。
---

# 实体机硬件 KVM 闭环操控指南 (`hidkvm`)

## 1. 启动前检查（每次会话第一步）

在项目根目录执行体检命令，确认串口、CH9329 USB 枚举状态、键盘大小写灯和采集卡画面是否正常：

```powershell
.\kvm.cmd doctor --pretty
```

重点核对返回的 JSON 字段：
- `serial.ok == true` 且 `serial.usb_connected == true`：CH9329 已连上目标机并枚举成功。
- `serial.caps_lock_on`：**输入密码或命令行前务必留意**，若 Caps Lock 意外开启会导致大小写反转！
- `video.ok == true` 且 `video.capture.likely_blank == false`：画面信号正常；直接用图像读取工具打开 `video.capture.image_path` 查看当前屏幕。
- 若 `video.ok == false` 且提示 `obs64.exe` 等程序占用采集卡：不要反复重试，请告知用户关闭 OBS 对 `MS2130 Capture` 的占用，或改用 `.\kvm.cmd serve` 浏览器同屏预览模式（服务启动后 `.\kvm.cmd` 会自动毫秒级从服务取帧，不再争抢硬件）。

## 2. 核心命令速查

所有命令默认输出 JSON，退出码 `0` 表示成功；截图默认保存在 `.kvm_shots/` 并返回绝对路径 `image_path`。

### 2.1 看图与视觉定位

```powershell
# 普通截图（返回 image_path）
.\kvm.cmd capture

# 叠加 0..1000 归一化坐标网格（准备用鼠标点击前强烈推荐！）
.\kvm.cmd capture --grid

# 局部裁剪放大（看清小字、终端报错、弹窗细节；坐标采用 0..1000 归一化）
.\kvm.cmd capture --crop 100,200,600,500 --scale 2.0

# 本地等待画面发生变化（如点击重启、打开大程序、等待弹窗）
.\kvm.cmd wait-change --threshold 2.0 --timeout 25

# 本地等待画面静止稳定（如进度条、加载圈、开机进入桌面）
.\kvm.cmd wait-settle --threshold 1.2 --settle 2.0 --timeout 60 --grid
```

### 2.2 键盘控制

```powershell
# 单键（常用键名: enter, esc, tab, space, backspace, del, up, down, left, right, f1..f12, home, end, pgup, pgdn, capslock, prtsc, menu）
.\kvm.cmd key enter
.\kvm.cmd key down --repeat 3 --interval-ms 100 --capture

# 组合键（用 + 连接；修饰键支持 ctrl, shift, alt, win / gui / cmd）
.\kvm.cmd key win+r --capture
.\kvm.cmd key ctrl+shift+esc --capture
.\kvm.cmd key alt+f4

# 输入纯 ASCII 文本（仅支持美式键盘 ASCII 字符，切勿直接传入中文！）
.\kvm.cmd type "cmd" --enter --capture
.\kvm.cmd type --file .\payload.txt --delay-ms 25

# 紧急释放全部按键与鼠标键（防卡键）
.\kvm.cmd release
```

### 2.3 鼠标控制

默认坐标系为 **`norm`（`0..1000` 归一化千分比坐标）**，自动适配任意屏幕分辨率（1080p / 720p / 1024x768），与 `capture --grid` 上的标尺一一对应！

```powershell
# 绝对坐标移动与点击（配合 --capture 省一次往返）
.\kvm.cmd click 500 500 --capture
.\kvm.cmd click 320 480 --button right --capture
.\kvm.cmd click 120 85 --clicks 2 --capture

# 仅移动不点击（查看悬停菜单/Tooltip）
.\kvm.cmd move 250 180 --capture

# 硬件相对位移（当目标系统/BIOS/全屏软件不响应绝对鼠标时使用）
.\kvm.cmd move-rel 80 -40 --capture
.\kvm.cmd click               # 不传坐标 = 原地相对点击

# 拖拽与滚轮（正数向上滚，负数向下滚）
.\kvm.cmd drag 200 300 600 300 --duration-ms 400 --capture
.\kvm.cmd scroll -5 --capture
```

## 3. 标准「Observe → Plan → Act → Verify」工作流

1. **Observe**：`capture` 获取当前画面并读取图片；若需要点击小目标，加 `--grid` 或 `--crop`。
2. **Plan**：优先判断能否用**纯键盘/命令行**完成（例如 Windows 下 `win+r` 打开 PowerShell/cmd，Linux 下打开终端）；终端文本操作比点 GUI 按钮快十倍且零坐标误差。
3. **Act**：执行单步清晰操作（可加 `--capture --after-wait 0.5` 自动带回结果图）。
4. **Verify**：查看新截图，确认文字/光标/窗口状态已按预期变化。若画面未变：
   - 检查焦点是否在目标窗口/输入框内；
   - 检查目标机是否处于中文输入法状态（导致英文命令被吞进候选框！若是，先按 `shift` 或 `ctrl+space` 切回英文，或先发 `esc` 清空候选框）；
   - 检查 `info` 中的 `caps_lock_on` 是否误开；
   - 若正在加载，改用 `wait-settle` 等待而不要盲目重复点击。

## 4. 关键注意事项

- **中文输入法陷阱**：CH9329 发送的是物理美式键盘扫描码，不能直接打汉字。如果目标机正开着中文输入法，`type` 会打出拼音候选词！输入命令/路径/密码前，先确认右下角输入法为英文，或按 `shift` 切换后再验证。
- **单次操作原子化**：不要一口气盲打一长串依赖多个弹窗的键鼠动作；遇到跨画面跳转必须看图确认。
- **只看图，不猜坐标**：不确定目标位置时，永远先跑 `capture --grid`，对照网格十字线读出 `(x, y)` 再 `click`。
- **同屏围观模式**：若用户想同时实时看目标机屏幕，提示用户在新终端执行 `.\kvm.cmd serve` 并用浏览器打开 `http://127.0.0.1:18080/`（该页面还支持鼠标悬停实时显示 `norm` 坐标）。
