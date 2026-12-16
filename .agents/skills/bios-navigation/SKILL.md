---
name: bios-navigation
description: >-
  专门用于通过 CH343+CH9329 硬件键鼠与 MS2130 采集卡操控目标电脑的 BIOS / UEFI 固件设置界面、开机启动项菜单（Boot Menu）、GRUB/Windows Boot Manager 及无系统裸机排障。当任务涉及进入 BIOS、修改引导顺序、开启虚拟化/安全启动/XMP、硬件自检排错时，必须读取本技能。
---

# BIOS / UEFI 固件级硬件操控专项技能

在 BIOS/UEFI 与 POST（开机自检）阶段，目标机尚未加载操作系统驱动，存在**窗口期短、易丢键、部分固件不支持绝对鼠标、分辨率频繁跳变**等特性。务必遵循以下专项规程。

## 1. 进入 BIOS / Boot Menu 的标准策略

### 1.1 优先使用「系统内命令直达 UEFI」（最稳，若目标机当前能进 OS）
- **Windows**：在管理员终端执行 `shutdown /r /fw /t 0`（重启后直接进入 UEFI 固件设置，无需抢按键窗口！）。
- **Linux (systemd)**：执行 `sudo systemctl reboot --firmware-setup`。
- 发起重启后，使用 `.\kvm.cmd wait-change --timeout 30` 和 `.\kvm.cmd wait-settle --settle 2.0 --timeout 40` 等待进入 UEFI 画面并截图确认。

### 1.2 冷开机 / 硬件重启抢窗口（使用 `spam-key`）
若目标机无法进系统或需要拦截 Boot Menu：
1. 先确认目标主板常见热键（不确定时优先试 `del` 或 `f2` 进 BIOS，`f12`/`f8`/`f11`/`esc` 进 Boot Menu）：
   - 华硕 (ASUS)：`del` / `f2`（Boot Menu: `f8`）
   - 微星 (MSI)：`del`（Boot Menu: `f11`）
   - 技嘉 (Gigabyte)：`del`（Boot Menu: `f12`）
   - 联想 / ThinkPad：`f1` / `f2` / `enter`（Boot Menu: `f12`）
   - 戴尔 (Dell)：`f2`（Boot Menu: `f12`）
   - 惠普 (HP)：`f10` / `esc`（Boot Menu: `f9`）
2. 触发重启或请用户按电源键后，立即执行 BIOS 专用连击命令：

```powershell
# 持续连按 Del 键 10 秒，间隔 150ms，每次保持 85ms，一旦检测到屏幕发生剧烈变化即提前停止并自动截图
.\kvm.cmd spam-key del --duration 10 --interval-ms 150 --hold-ms 85 --stop-on-change
```

> 若出现黑屏无信号（`likely_blank: true`）属自检切换分辨率正常现象，稍等 2~3 秒后再 `.\kvm.cmd capture` 或 `wait-settle`。

## 2. BIOS 内的键鼠操作铁律

1. **所有键盘命令务必加 `--bios` 参数**：
   - `--bios` 会将按键按下保持时间延长至 `85ms`（可在 `kvm.toml` 调整 `bios_hold_ms`），大幅降低老旧 BIOS/UEFI 轮询丢键概率。
   - 示例：
     ```powershell
     .\kvm.cmd key right --bios --capture
     .\kvm.cmd key down --bios --repeat 2 --interval-ms 140 --capture
     .\kvm.cmd key enter --bios --capture
     .\kvm.cmd key esc --bios --capture
     ```
2. **纯键盘导航绝对优先**：
   - 几乎所有传统 BIOS 与现代图形化 UEFI（EZ Mode / Advanced Mode）都完整支持键盘导航：
     - 切换菜单/选项：`left`, `right`, `up`, `down`, `tab`
     - 确认/展开：`enter`
     - 修改数值/开关：`+`（`add`）, `-`（`subtract`）, `pgup`, `pgdn`, `enter` 弹出列表
     - 返回上级：`esc`
     - 切换简易/高级模式：常见 `f7`（ASUS/MSI）或 `f2`（Gigabyte）
     - 保存并退出：通常是 **`f10`**（随后看图确认弹窗，按 `enter` 确认 `Yes`）
3. **绝对鼠标失效时的降级方案**：
   - 部分 UEFI 固件在 USB HID Boot Protocol 下**忽略绝对鼠标报告（0x04）**，表现为 `click x y` 光标纹丝不动。
   - 若发现绝对点击无效：**立刻切换纯键盘导航**；确实必须移动鼠标指针时，改用硬件原生相对位移 `move-rel <dx> <dy>` + 原地点击 `click`（无坐标），步步截图校准。
4. **看清小字与高亮焦点**：
   - BIOS 菜单字小且高亮框对比度有时偏弱；不确定当前选中哪一项时，用局部放大确认：
     ```powershell
     .\kvm.cmd capture --crop 50,150,950,850 --scale 1.5
     ```

## 3. BIOS 修改安全红线与审计流程

1. **修改前留底**：进入目标子菜单后先 `capture` 保留修改前的原始配置截图，并在回复中向用户明确记录「原值 → 新值」。
2. **高危项必须二次确认**：涉及以下设置，**必须先截图展示给用户并获得明确同意**后才能按 `F10` 保存退出：
   - 内存 XMP/EXPO/手动时序与 CPU/内存超频及电压修改（错误参数可能导致不开机需清 CMOS）
   - Secure Boot 密钥管理 / CSM 开关切换（可能导致原系统蓝屏或找不到引导盘）
   - TPM / fTPM 清除（Clear TPM 会导致 Windows BitLocker 锁盘！）
   - RAID / AHCI / VMD 存储控制器模式切换
   - BIOS 固件刷写（EZ Flash / M-Flash / Q-Flash）与 Load Optimized Defaults（加载出厂默认会覆盖全部已有设定）
3. **保存退出后必须追踪至自检完成**：
   - 按 `f10` → 确认弹窗 → `enter` 后，调用 `.\kvm.cmd wait-settle --settle 3.0 --timeout 45` 确认机器顺利通过 POST，而不是卡在黑屏或自检报错页。

## 4. CH9329 在 BIOS 下无响应时的硬件排障清单

如果目标机进入 OS 后键鼠正常，但在 BIOS/POST 阶段完全无反应（`info` 显示 `usb_connected: true` 但按键无效），按以下顺序告知用户排查：
1. **换主板原生 USB 2.0 接口**：将 CH9329 的 USB 端插到主板背板最上方紧邻 PS/2 口的黑色 **USB 2.0** 口（不要插机箱前置、扩展坞或第三方主控 USB 3.2 口）。
2. **关闭 Fast Boot / Ultra Fast Boot**：从系统重启进入 UEFI 后，关闭快速启动并开启 `Legacy USB Support` / `USB Keyboard Support` / `XHCI Hand-off`。
3. **增加保持时长**：尝试显式加长保持时间，如 `.\kvm.cmd key down --hold-ms 120`。
