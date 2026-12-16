"""CH9329 键鼠抽象层与 CLI 参数解析单元测试。"""

from __future__ import annotations

import pytest

from hidkvm.cli import parse_args
from hidkvm.hid import (
    CH9329Controller,
    HIDError,
    parse_combo_spec,
    resolve_key_token,
    split_rel_steps,
    to_ch9329_abs,
)


class FakeProto:
    """模拟 pych9329_hid.CH9329 底层协议对象，记录全部发包顺序。"""

    def __init__(self, fail_next: bool = False) -> None:
        self.calls: list[tuple] = []
        self.fail_next = fail_next
        self.info_payload: bytes | None = bytes([0x30, 0x01, 0x03, 0x00, 0x46, 0x00, 0x00, 0x00])

    def _send_frame(self, cmd: int, payload: bytes, expected_payload_length: int | None = None):
        self.calls.append(("raw", cmd, payload, expected_payload_length))
        return self.info_payload

    def send_keyboard(self, modifier: int, keycodes: list[int]) -> bool:
        self.calls.append(("kbd", modifier, list(keycodes)))
        if self.fail_next:
            self.fail_next = False
            return False
        return True

    def send_mouse_abs(self, x: int, y: int, buttons: int = 0, wheel: int = 0) -> bool:
        self.calls.append(("abs", x, y, buttons, wheel))
        return True

    def send_mouse_rel(self, dx: int = 0, dy: int = 0, buttons: int = 0, wheel: int = 0) -> bool:
        self.calls.append(("rel", dx, dy, buttons, wheel))
        return True


def test_resolve_key_tokens_and_aliases() -> None:
    assert resolve_key_token("a") == (0x00, 0x04)
    assert resolve_key_token("A") == (0x02, 0x04)
    assert resolve_key_token("!") == (0x02, 0x1E)
    assert resolve_key_token("del") == (0x00, 0x4C)
    assert resolve_key_token("escape") == (0x00, 0x29)
    assert resolve_key_token("capslock") == (0x00, 0x39)
    assert resolve_key_token("f12") == (0x00, 0x45)
    assert resolve_key_token("menu") == (0x00, 0x65)
    assert resolve_key_token("ctrl") == (0x01, None)
    assert resolve_key_token("win") == (0x08, None)

    with pytest.raises(ValueError):
        resolve_key_token("中")
    with pytest.raises(ValueError):
        resolve_key_token("nonexistent_key")


def test_parse_combo_spec() -> None:
    mod, codes = parse_combo_spec("ctrl+alt+del")
    assert mod == (0x01 | 0x04)
    assert codes == [0x4C]

    mod2, codes2 = parse_combo_spec("win+r")
    assert mod2 == 0x08
    assert codes2 == [0x15]

    mod3, codes3 = parse_combo_spec("+")
    assert mod3 == 0x02
    assert codes3 == [0x2E]

    with pytest.raises(ValueError):
        parse_combo_spec("a+b+c+d+e+f+g")


def test_to_ch9329_abs_mapping() -> None:
    assert to_ch9329_abs(0, 0, "norm") == (0, 0)
    assert to_ch9329_abs(1000, 1000, "norm") == (4095, 4095)
    assert to_ch9329_abs(500, 500, "norm") == (2048, 2048)
    # 越界应自动截断
    assert to_ch9329_abs(-20, 1500, "norm") == (0, 4095)
    # 像素模式
    assert to_ch9329_abs(0, 0, "pixel", 1920, 1080) == (0, 0)
    assert to_ch9329_abs(1919, 1079, "pixel", 1920, 1080) == (4095, 4095)
    # raw 模式
    assert to_ch9329_abs(1234, 3456, "raw") == (1234, 3456)


def test_split_rel_steps_conserves_total_delta() -> None:
    steps = split_rel_steps(-310, 245, max_step=120)
    assert len(steps) == 3
    assert sum(sx for sx, _ in steps) == -310
    assert sum(sy for _, sy in steps) == 245
    assert all(-127 <= sx <= 127 and -127 <= sy <= 127 for sx, sy in steps)
    assert split_rel_steps(0, 0) == []


def test_controller_get_info_uses_8_byte_payload() -> None:
    proto = FakeProto()
    ctrl = CH9329Controller(port="COM3", baudrate=9600, protocol=proto)  # type: ignore[arg-type]
    info = ctrl.get_info()
    assert info.version == "V1.0"
    assert info.usb_connected is True
    assert info.num_lock_on is True
    assert info.caps_lock_on is True
    assert info.scroll_lock_on is False
    assert proto.calls[0] == ("raw", 0x01, b"", 8)


def test_controller_combo_and_spam_key_and_mouse() -> None:
    proto = FakeProto()
    ctrl = CH9329Controller(port="COM3", baudrate=9600, protocol=proto)  # type: ignore[arg-type]

    ctrl.press_combo("ctrl+c", hold_ms=0)
    assert proto.calls == [
        ("kbd", 0x01, [0x06]),
        ("kbd", 0x01, []),
        ("kbd", 0x00, []),
    ]

    proto.calls.clear()
    ticks = iter([False, True])
    res = ctrl.spam_key("del", duration_sec=2.0, interval_ms=10, hold_ms=0, stop_check=lambda: next(ticks))
    assert res == {"count": 2, "stopped_early": True}

    proto.calls.clear()
    pos = ctrl.click(500, 500, button="left", clicks=1, hold_ms=0)
    assert pos == (2048, 2048)
    assert proto.calls == [
        ("abs", 2048, 2048, 0x00, 0),
        ("abs", 2048, 2048, 0x01, 0),
        ("abs", 2048, 2048, 0x00, 0),
    ]

    proto.calls.clear()
    pos_rel = ctrl.click(button="right", clicks=1, hold_ms=0)
    assert pos_rel is None
    assert proto.calls == [
        ("rel", 0, 0, 0x02, 0),
        ("rel", 0, 0, 0x00, 0),
    ]


def test_controller_ack_failure_raises_hid_error() -> None:
    proto = FakeProto(fail_next=True)
    ctrl = CH9329Controller(port="COM3", baudrate=9600, protocol=proto)  # type: ignore[arg-type]
    with pytest.raises(HIDError):
        ctrl.press_key("enter", hold_ms=0)


def test_cli_negative_numeric_args() -> None:
    a1 = parse_args(["move-rel", "-50", "-30"])
    assert a1.dx == -50 and a1.dy == -30

    a2 = parse_args(["scroll", "-5"])
    assert a2.clicks == -5


def test_cli_global_flags_before_and_after_subcommand() -> None:
    a1 = parse_args(["--pretty", "--port", "COM5", "info"])
    assert a1.pretty is True and a1.port == "COM5" and a1.command == "info"

    a2 = parse_args(["doctor", "--pretty", "--direct", "--video-device", "MS2130 Capture"])
    assert a2.pretty is True and a2.direct is True and a2.video_device == "MS2130 Capture"

    a3 = parse_args(["info"])
    assert a3.pretty is False and a3.port is None and a3.direct is False
