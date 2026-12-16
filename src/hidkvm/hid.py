"""基于 pych9329-hid 底层协议的 CH343/CH9329 硬件键鼠封装。

设计原则：
1. 直接复用 pych9329_hid.CH9329 的帧构造、校验和、ACK 重试逻辑，不使用会强行重置鼠标到 (0,0) 的 HIDController。
2. 修复 pych9329-hid 0.2.1 中 get_info() 期望 3 字节载荷导致真机 8 字节响应被截断的问题。
3. 补全 BIOS/系统排障高频键名别名（del/esc/capslock/pgup/pgdn/prtsc/menu 等），并支持短连接与异常自动抬键。
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Callable, Iterable

from pych9329_hid.ch9329 import (
    CH9329,
    CMD_GET_INFO,
    MOUSE_BUTTON_LEFT,
    MOUSE_BUTTON_MIDDLE,
    MOUSE_BUTTON_RIGHT,
)
from pych9329_hid.keymap import (
    MOD_MAP,
    MOD_NONE,
    to_hid_code as _base_to_hid_code,
)
from pych9329_hid.transport import SerialTransport, TransportError
from serial.tools import list_ports


# WCH（沁恒）USB 串口芯片常见 VID/PID（优先匹配 CH343: 1A86:55D3，兼容 CH340/CH341/CH9102）
WCH_VID = 0x1A86
WCH_PRIORITY_PIDS = (0x55D3, 0x55D4, 0x7523, 0x5523)

MOUSE_BUTTONS: dict[str, int] = {
    "none": 0x00,
    "left": MOUSE_BUTTON_LEFT,
    "l": MOUSE_BUTTON_LEFT,
    "right": MOUSE_BUTTON_RIGHT,
    "r": MOUSE_BUTTON_RIGHT,
    "middle": MOUSE_BUTTON_MIDDLE,
    "m": MOUSE_BUTTON_MIDDLE,
}

# 补充 pych9329_hid.keymap 缺失的键码或高频别名
EXTRA_KEYCODES: dict[str, int] = {
    "capslock": 0x39,
    "caps": 0x39,
    "caps_lock": 0x39,
    "menu": 0x65,
    "apps": 0x65,
    "contextmenu": 0x65,
    "prtsc": 0x46,
    "print": 0x46,
    "print_screen": 0x46,
    "sysrq": 0x46,
    "scroll_lock": 0x47,
    "break": 0x48,
    "ins": 0x49,
    "del": 0x4C,
    "pgup": 0x4B,
    "page_up": 0x4B,
    "pgdn": 0x4E,
    "pgdown": 0x4E,
    "page_down": 0x4E,
    "escape": 0x29,
    "return": 0x28,
    "ret": 0x28,
    "bs": 0x2A,
    "bksp": 0x2A,
    "spc": 0x2C,
    "arrowup": 0x52,
    "arrowdown": 0x51,
    "arrowleft": 0x50,
    "arrowright": 0x4F,
    "num_lock": 0x53,
    "num_enter": 0x58,
    "kp_enter": 0x58,
    "kp_0": 0x62,
    "kp_1": 0x59,
    "kp_2": 0x5A,
    "kp_3": 0x5B,
    "kp_4": 0x5C,
    "kp_5": 0x5D,
    "kp_6": 0x5E,
    "kp_7": 0x5F,
    "kp_8": 0x60,
    "kp_9": 0x61,
}

# 文本输入支持的内联标签映射（用于 --tags 模式，类似 shkvm）
MOD_ALIASES: dict[str, int] = {
    **MOD_MAP,
    "lctrl": MOD_MAP["ctrl"],
    "lshift": MOD_MAP["shift"],
    "lalt": MOD_MAP["alt"],
    "lwin": MOD_MAP["win"],
    "lgui": MOD_MAP["win"],
    "windows": MOD_MAP["win"],
}


class HIDError(RuntimeError):
    """CH343/CH9329 硬件控制异常。"""


@dataclass(frozen=True)
class SerialPortInfo:
    device: str
    description: str
    hwid: str
    vid: int | None
    pid: int | None


@dataclass(frozen=True)
class CH9329Info:
    port: str
    baudrate: int
    version: str
    usb_connected: bool
    num_lock_on: bool
    caps_lock_on: bool
    scroll_lock_on: bool
    raw_hex: str


def list_serial_ports() -> list[SerialPortInfo]:
    """列出当前系统所有可用串口。"""
    ports = []
    for p in list_ports.comports():
        ports.append(
            SerialPortInfo(
                device=p.device,
                description=p.description or "",
                hwid=p.hwid or "",
                vid=p.vid,
                pid=p.pid,
            )
        )
    return ports


def detect_ch343_port(preferred: str = "auto") -> str:
    """自动识别 CH343/WCH 串口，或直接返回显式指定的 COM 口。"""
    if preferred and preferred.lower() != "auto":
        return preferred

    ports = list_serial_ports()
    if not ports:
        raise HIDError("未检测到任何串口设备，请检查 CH343 USB 连接与驱动。")

    # 1. 优先匹配 VID_1A86 且按 CH343/CH340 优先级排序
    wch_ports = [p for p in ports if p.vid == WCH_VID]
    if wch_ports:
        def _rank(item: SerialPortInfo) -> tuple[int, str]:
            if item.pid in WCH_PRIORITY_PIDS:
                return (WCH_PRIORITY_PIDS.index(item.pid), item.device)
            return (len(WCH_PRIORITY_PIDS), item.device)

        wch_ports.sort(key=_rank)
        return wch_ports[0].device

    # 2. 次选按设备描述匹配
    for p in ports:
        desc_u = p.description.upper()
        if any(tag in desc_u for tag in ("CH343", "CH340", "CH341", "CH9102", "USB-ENHANCED-SERIAL")):
            return p.device

    available = ", ".join(f"{p.device}({p.description})" for p in ports)
    raise HIDError(f"未自动匹配到 CH343/WCH 串口，当前串口列表: {available}")


def resolve_key_token(token: str) -> tuple[int, int | None]:
    """将单个键名或单字符解析为 (modifier_mask, hid_keycode)。

    若 token 是纯修饰键（如 'ctrl'/'win'），返回 (mod_mask, None)。
    若无法识别则抛出 ValueError。
    """
    if token == "":
        raise ValueError("按键名不能为空")

    # 单个字符优先保留大小写（用于 A-Z 和 !@# 等需要自动加 Shift 的字符）
    if len(token) == 1:
        mod, code = _base_to_hid_code(token)
        if code is not None:
            return mod, code
        raise ValueError(f"不支持的字符按键: {token!r}（仅支持标准美式键盘 ASCII 字符）")

    norm = token.strip().lower()
    if norm in MOD_ALIASES:
        return MOD_ALIASES[norm], None

    if norm in EXTRA_KEYCODES:
        return MOD_NONE, EXTRA_KEYCODES[norm]

    mod, code = _base_to_hid_code(norm)
    if code is not None:
        return mod, code

    raise ValueError(f"无法识别的按键名称: {token!r}")


def parse_combo_spec(spec: str | Iterable[str]) -> tuple[int, list[int]]:
    """解析组合键表达式，例如 'ctrl+alt+del' 或 ['ctrl', 'shift', 'esc']。"""
    if isinstance(spec, str):
        # 特殊兼容单独按 '+' 字符本身
        if spec == "+":
            tokens = ["+"]
        else:
            tokens = [part.strip() for part in spec.split("+") if part.strip()]
    else:
        tokens = [str(part).strip() for part in spec if str(part).strip()]

    if not tokens:
        raise ValueError("组合键不能为空")

    modifier = 0
    keycodes: list[int] = []
    for tok in tokens:
        mod, code = resolve_key_token(tok)
        modifier |= mod
        if code is not None and code not in keycodes:
            keycodes.append(code)

    if len(keycodes) > 6:
        raise ValueError(f"单次 HID 报告最多同时按下 6 个普通键，当前为 {len(keycodes)} 个")
    return modifier, keycodes


def to_ch9329_abs(
    x: float,
    y: float,
    coord_mode: str = "norm",
    screen_width: int = 1920,
    screen_height: int = 1080,
) -> tuple[int, int]:
    """将归一化坐标 (0..1000) 或像素坐标映射为 CH9329 绝对坐标 (0..4095)。"""
    mode = coord_mode.lower()
    if mode == "norm":
        cx = max(0.0, min(1000.0, float(x)))
        cy = max(0.0, min(1000.0, float(y)))
        ax = int(round(cx * 4095.0 / 1000.0))
        ay = int(round(cy * 4095.0 / 1000.0))
        return max(0, min(4095, ax)), max(0, min(4095, ay))

    if mode == "pixel":
        if screen_width <= 1 or screen_height <= 1:
            raise ValueError(f"无效的屏幕分辨率: {screen_width}x{screen_height}")
        cx = max(0.0, min(float(screen_width - 1), float(x)))
        cy = max(0.0, min(float(screen_height - 1), float(y)))
        ax = int(round(cx * 4095.0 / (screen_width - 1)))
        ay = int(round(cy * 4095.0 / (screen_height - 1)))
        return max(0, min(4095, ax)), max(0, min(4095, ay))

    if mode == "raw":
        return max(0, min(4095, int(round(x)))), max(0, min(4095, int(round(y))))

    raise ValueError(f"不支持的坐标模式: {coord_mode!r}，可选 norm / pixel / raw")


def resolve_mouse_button(button: str) -> int:
    key = button.strip().lower()
    if key not in MOUSE_BUTTONS:
        raise ValueError(f"不支持的鼠标按键: {button!r}，可选 left / right / middle / none")
    return MOUSE_BUTTONS[key]


def split_rel_steps(dx: int, dy: int, max_step: int = 120) -> list[tuple[int, int]]:
    """将任意大小的相对位移拆分为多个 CH9329 单包合法位移（-127..127）。"""
    if dx == 0 and dy == 0:
        return []
    steps = max(1, math.ceil(max(abs(dx), abs(dy)) / max_step))
    result: list[tuple[int, int]] = []
    acc_x = 0
    acc_y = 0
    for i in range(1, steps + 1):
        target_x = int(round(dx * i / steps))
        target_y = int(round(dy * i / steps))
        step_x = target_x - acc_x
        step_y = target_y - acc_y
        acc_x = target_x
        acc_y = target_y
        if step_x != 0 or step_y != 0:
            result.append((step_x, step_y))
    return result


class CH9329Controller:
    """面向短连接 CLI 场景的 CH9329 硬件键鼠控制器。"""

    def __init__(
        self,
        port: str = "auto",
        baudrate: int = 9600,
        protocol: CH9329 | None = None,
    ) -> None:
        self.port = detect_ch343_port(port) if protocol is None else port
        self.baudrate = baudrate
        self._transport: SerialTransport | None = None
        self._proto: CH9329 | None = protocol

    def open(self) -> CH9329Controller:
        if self._proto is None:
            try:
                self._transport = SerialTransport(port=self.port, baudrate=self.baudrate)
            except (TransportError, ValueError) as exc:
                raise HIDError(f"无法打开串口 {self.port} ({self.baudrate} bps): {exc}") from exc
            self._proto = CH9329(self._transport)
        return self

    def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
            self._proto = None

    def __enter__(self) -> CH9329Controller:
        return self.open()

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.close()
        return False

    @property
    def proto(self) -> CH9329:
        if self._proto is None:
            self.open()
        assert self._proto is not None
        return self._proto

    def _require_ok(self, ok: bool, action: str) -> None:
        if not ok:
            raise HIDError(f"CH9329 执行失败或未收到有效 ACK: {action}")

    def get_info(self) -> CH9329Info:
        """读取 CH9329 芯片版本、目标机 USB 枚举状态及键盘 LED 状态。"""
        # 标准 CH9329 GET_INFO 返回 8 字节数据区（总帧长 14 字节）
        data = self.proto._send_frame(CMD_GET_INFO, b"", expected_payload_length=8)
        if data is None or len(data) < 3:
            raise HIDError(f"CH9329 GET_INFO 无有效应答（串口 {self.port} @ {self.baudrate} bps）")
        ver_byte, usb_byte, led_byte = data[0], data[1], data[2]
        version = (
            f"V1.{ver_byte - 0x30}"
            if 0x30 <= ver_byte <= 0x39
            else f"0x{ver_byte:02X}"
        )
        return CH9329Info(
            port=self.port,
            baudrate=self.baudrate,
            version=version,
            usb_connected=(usb_byte == 0x01),
            num_lock_on=bool(led_byte & 0x01),
            caps_lock_on=bool(led_byte & 0x02),
            scroll_lock_on=bool(led_byte & 0x04),
            raw_hex=data.hex(" ").upper(),
        )

    def release_all(self) -> None:
        """释放全部键盘按键与鼠标按键（不移动鼠标指针），防止任何卡键状态。"""
        self._require_ok(self.proto.send_keyboard(0x00, []), "release_keyboard")
        self._require_ok(self.proto.send_mouse_rel(0, 0, buttons=0x00, wheel=0), "release_mouse")

    def press_combo(self, spec: str | Iterable[str], hold_ms: int = 40) -> None:
        """发送单键或组合键（按下 -> 保持 hold_ms -> 释放）。"""
        modifier, keycodes = parse_combo_spec(spec)
        try:
            self._require_ok(self.proto.send_keyboard(modifier, keycodes), f"key_down({spec})")
            if hold_ms > 0:
                time.sleep(hold_ms / 1000.0)
            if keycodes and modifier:
                # 先抬普通键再抬修饰键，更贴近真实物理键盘时序（尤其在 BIOS/UEFI 与快捷键中）
                self._require_ok(self.proto.send_keyboard(modifier, []), f"key_up_codes({spec})")
                time.sleep(0.012)
        finally:
            self._require_ok(self.proto.send_keyboard(0x00, []), f"key_up_all({spec})")

    def press_key(self, key: str, hold_ms: int = 40, repeat: int = 1, interval_ms: int = 80) -> None:
        """按单个键（可重复多次，如方向键连按）。"""
        if repeat < 1:
            raise ValueError("repeat 必须 >= 1")
        for idx in range(repeat):
            self.press_combo(key, hold_ms=hold_ms)
            if idx < repeat - 1 and interval_ms > 0:
                time.sleep(interval_ms / 1000.0)

    def spam_key(
        self,
        key: str,
        duration_sec: float = 5.0,
        interval_ms: int = 150,
        hold_ms: int = 75,
        stop_check: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        """在指定时间内周期性连按某键（典型场景：开机抢进 BIOS 连按 Del/F2/F12）。"""
        deadline = time.monotonic() + max(0.1, duration_sec)
        count = 0
        stopped_early = False
        while time.monotonic() < deadline:
            self.press_combo(key, hold_ms=hold_ms)
            count += 1
            if stop_check is not None and stop_check():
                stopped_early = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(remaining, max(0.02, interval_ms / 1000.0)))
        return {"count": count, "stopped_early": stopped_early}

    def type_text(
        self,
        text: str,
        hold_ms: int = 30,
        delay_ms: int = 30,
        enter: bool = False,
    ) -> int:
        """逐字符输入 ASCII 文本。返回实际输入的按键数。"""
        # 预先校验所有字符，避免打到一半因为非法中文/Unicode 中断
        parsed: list[tuple[int, list[int]]] = []
        for ch in text:
            if ch == "\r":
                continue
            mod, code = resolve_key_token(ch)
            if code is None:
                raise ValueError(f"无法输入字符: {ch!r}")
            parsed.append((mod, [code]))

        if enter:
            parsed.append((0, [0x28]))

        for idx, (mod, codes) in enumerate(parsed):
            self._require_ok(self.proto.send_keyboard(mod, codes), f"type_down[{idx}]")
            if hold_ms > 0:
                time.sleep(hold_ms / 1000.0)
            self._require_ok(self.proto.send_keyboard(0x00, []), f"type_up[{idx}]")
            if idx < len(parsed) - 1 and delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
        return len(parsed)

    def move_abs(
        self,
        x: float,
        y: float,
        coord_mode: str = "norm",
        screen_width: int = 1920,
        screen_height: int = 1080,
        button: str = "none",
    ) -> tuple[int, int]:
        """绝对坐标移动鼠标，返回最终发送给 CH9329 的 (0..4095) 坐标。"""
        ax, ay = to_ch9329_abs(x, y, coord_mode=coord_mode, screen_width=screen_width, screen_height=screen_height)
        mask = resolve_mouse_button(button)
        self._require_ok(self.proto.send_mouse_abs(ax, ay, buttons=mask, wheel=0), f"move_abs({ax},{ay})")
        return ax, ay

    def move_rel(self, dx: int, dy: int, button: str = "none", step_delay_ms: int = 12) -> int:
        """硬件原生相对位移移动鼠标（兼容不支持绝对鼠标的 BIOS/UEFI 或 3D 界面）。"""
        mask = resolve_mouse_button(button)
        steps = split_rel_steps(int(dx), int(dy))
        for idx, (sx, sy) in enumerate(steps):
            self._require_ok(
                self.proto.send_mouse_rel(dx=sx, dy=sy, buttons=mask, wheel=0),
                f"move_rel({sx},{sy})",
            )
            if idx < len(steps) - 1 and step_delay_ms > 0:
                time.sleep(step_delay_ms / 1000.0)
        return len(steps)

    def click(
        self,
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        clicks: int = 1,
        coord_mode: str = "norm",
        screen_width: int = 1920,
        screen_height: int = 1080,
        hold_ms: int = 45,
        interval_ms: int = 90,
    ) -> tuple[int, int] | None:
        """点击鼠标：提供 x,y 时使用绝对定位点击；省略 x,y 时在当前位置用相对报告原地点击。"""
        if clicks < 1:
            raise ValueError("clicks 必须 >= 1")
        mask = resolve_mouse_button(button)
        if mask == 0:
            raise ValueError("click 需要有效的鼠标按键（left / right / middle）")

        abs_pos: tuple[int, int] | None = None
        if x is not None and y is not None:
            ax, ay = to_ch9329_abs(
                x, y, coord_mode=coord_mode, screen_width=screen_width, screen_height=screen_height
            )
            abs_pos = (ax, ay)
            # 先移动到目标位置并短暂稳定，避免部分 UI 未触发 hover 即点击
            self._require_ok(self.proto.send_mouse_abs(ax, ay, buttons=0x00), "click_move")
            time.sleep(0.03)
            for idx in range(clicks):
                self._require_ok(self.proto.send_mouse_abs(ax, ay, buttons=mask), "click_down")
                time.sleep(max(0.015, hold_ms / 1000.0))
                self._require_ok(self.proto.send_mouse_abs(ax, ay, buttons=0x00), "click_up")
                if idx < clicks - 1:
                    time.sleep(max(0.02, interval_ms / 1000.0))
            return abs_pos

        # 未提供坐标：原地相对点击（BIOS 相对鼠标模式也适用）
        for idx in range(clicks):
            self._require_ok(self.proto.send_mouse_rel(0, 0, buttons=mask), "rel_click_down")
            time.sleep(max(0.015, hold_ms / 1000.0))
            self._require_ok(self.proto.send_mouse_rel(0, 0, buttons=0x00), "rel_click_up")
            if idx < clicks - 1:
                time.sleep(max(0.02, interval_ms / 1000.0))
        return None

    def drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        button: str = "left",
        coord_mode: str = "norm",
        screen_width: int = 1920,
        screen_height: int = 1080,
        steps: int = 15,
        duration_ms: int = 350,
    ) -> None:
        """从起点按下并平滑拖拽到终点后松开。"""
        mask = resolve_mouse_button(button)
        ax1, ay1 = to_ch9329_abs(x1, y1, coord_mode, screen_width, screen_height)
        ax2, ay2 = to_ch9329_abs(x2, y2, coord_mode, screen_width, screen_height)
        steps = max(2, steps)
        step_sleep = max(0.01, (duration_ms / 1000.0) / steps)

        self._require_ok(self.proto.send_mouse_abs(ax1, ay1, buttons=0x00), "drag_move_start")
        time.sleep(0.03)
        try:
            self._require_ok(self.proto.send_mouse_abs(ax1, ay1, buttons=mask), "drag_down")
            time.sleep(0.04)
            for i in range(1, steps + 1):
                t = i / steps
                ix = int(round(ax1 + (ax2 - ax1) * t))
                iy = int(round(ay1 + (ay2 - ay1) * t))
                self._require_ok(self.proto.send_mouse_abs(ix, iy, buttons=mask), f"drag_step_{i}")
                time.sleep(step_sleep)
        finally:
            self._require_ok(self.proto.send_mouse_abs(ax2, ay2, buttons=0x00), "drag_up")

    def scroll(self, clicks: int, step_delay_ms: int = 25) -> None:
        """滚轮滚动：正数向上滚，负数向下滚。"""
        if clicks == 0:
            return
        direction = 1 if clicks > 0 else -1
        count = min(abs(int(clicks)), 100)
        for idx in range(count):
            self._require_ok(
                self.proto.send_mouse_rel(0, 0, buttons=0x00, wheel=direction),
                f"scroll_{idx}",
            )
            if idx < count - 1 and step_delay_ms > 0:
                time.sleep(step_delay_ms / 1000.0)
