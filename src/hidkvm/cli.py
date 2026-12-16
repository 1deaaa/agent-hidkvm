"""hidkvm 统一命令行入口（面向 Codex / Antigravity 等 AI Agent 及人类调试）。

默认输出紧凑 JSON，便于 Agent 稳定解析；退出码 0 表示成功，非 0 表示失败。
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any

from . import __version__
from .config import KVMConfig, load_config
from .hid import (
    CH9329Controller,
    HIDError,
    detect_ch343_port,
    list_serial_ports,
)
from .server import run_preview_server
from .video import (
    CapturedFrame,
    VideoError,
    capture_frame,
    detect_capture_device,
    find_running_conflict_apps,
    get_server_health,
    iter_live_frames,
    list_video_devices,
    wait_for_screen,
)
from .vision import (
    analyze_signal,
    crop_image,
    frame_diff_score,
    load_image_from_bytes,
    overlay_coordinate_grid,
    save_image,
)


def _emit(payload: dict[str, Any], pretty: bool = False) -> None:
    if pretty:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload, ensure_ascii=False))


def _default_shot_path(cfg: KVMConfig, prefix: str = "shot") -> Path:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    return (cfg.shots_path / f"{prefix}_{ts}.jpg").resolve()


def _parse_crop_box(raw: str) -> tuple[float, float, float, float]:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError(f"--crop 格式必须为 x1,y1,x2,y2，当前为: {raw!r}")
    return tuple(float(p) for p in parts)  # type: ignore[return-value]


def _save_captured_frame(
    cfg: KVMConfig,
    frame: CapturedFrame,
    out_path: str | None = None,
    prefix: str = "shot",
    grid: bool = False,
    grid_mode: str = "norm",
    grid_step: int = 100,
    crop: str | None = None,
    crop_mode: str = "norm",
    scale: float = 1.0,
) -> dict[str, Any]:
    img = frame.image
    analysis = analyze_signal(img)

    if crop:
        x1, y1, x2, y2 = _parse_crop_box(crop)
        img = crop_image(img, x1, y1, x2, y2, coord_mode=crop_mode, scale=scale)

    if grid:
        img = overlay_coordinate_grid(img, step=grid_step, coord_mode=grid_mode)

    target = Path(out_path).resolve() if out_path else _default_shot_path(cfg, prefix=prefix)
    save_image(img, target)

    return {
        "image_path": str(target),
        "width": img.width,
        "height": img.height,
        "source_width": analysis.width,
        "source_height": analysis.height,
        "source": frame.source,
        "device": frame.device,
        "capture_ms": frame.elapsed_ms,
        "likely_blank": analysis.likely_blank,
        "mean_luma": analysis.mean_luma,
        "std_luma": analysis.std_luma,
        "grid": grid,
        "cropped": bool(crop),
    }


def _make_hid(cfg: KVMConfig, args: argparse.Namespace) -> CH9329Controller:
    port = args.port or cfg.serial.port
    baud = args.baudrate or cfg.serial.baudrate
    return CH9329Controller(port=port, baudrate=baud)


def _effective_hold_ms(cfg: KVMConfig, args: argparse.Namespace) -> int:
    if getattr(args, "hold_ms", None) is not None:
        return int(args.hold_ms)
    if getattr(args, "bios", False):
        return cfg.serial.bios_hold_ms
    return cfg.serial.hold_ms


def _maybe_post_capture(cfg: KVMConfig, args: argparse.Namespace, result: dict[str, Any]) -> None:
    if not getattr(args, "capture", False):
        return
    wait_s = float(getattr(args, "after_wait", 0.35))
    if wait_s > 0:
        time.sleep(wait_s)
    frame = capture_frame(
        cfg,
        video_device=args.video_device,
        prefer_server=not args.direct,
    )
    shot = _save_captured_frame(
        cfg,
        frame,
        out_path=getattr(args, "out", None),
        prefix="after",
        grid=bool(getattr(args, "grid", False)),
    )
    result["capture"] = shot


def _cmd_devices(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    serials = [asdict(p) for p in list_serial_ports()]
    videos = [asdict(v) for v in list_video_devices()]
    auto_port = None
    auto_port_err = None
    try:
        auto_port = detect_ch343_port(args.port or cfg.serial.port)
    except HIDError as exc:
        auto_port_err = str(exc)

    auto_video = None
    auto_video_err = None
    try:
        auto_video = detect_capture_device(args.video_device or cfg.video.device)
    except VideoError as exc:
        auto_video_err = str(exc)

    return {
        "ok": True,
        "action": "devices",
        "selected_serial": auto_port,
        "selected_serial_error": auto_port_err,
        "selected_video": auto_video,
        "selected_video_error": auto_video_err,
        "serial_ports": serials,
        "video_devices": videos,
    }


def _cmd_info(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    with _make_hid(cfg, args) as hid:
        info = hid.get_info()
    return {
        "ok": True,
        "action": "info",
        **asdict(info),
    }


def _cmd_doctor(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    report: dict[str, Any] = {
        "ok": True,
        "action": "doctor",
        "version": __version__,
        "project_root": str(cfg.project_root),
        "serial": {},
        "video": {},
        "preview_server": {},
    }

    # 1. 检测 CH343 + CH9329
    try:
        with _make_hid(cfg, args) as hid:
            info = hid.get_info()
        report["serial"] = {
            "ok": True,
            **asdict(info),
        }
        if not info.usb_connected:
            report["serial"]["warning"] = "CH9329 串口通信正常，但被控端 USB 未枚举（目标机可能未开机或 USB 未插稳）。"
    except Exception as exc:
        report["ok"] = False
        report["serial"] = {"ok": False, "error": str(exc)}

    # 2. 检测本地预览服务
    srv_health = get_server_health(cfg.server.base_url)
    report["preview_server"] = {
        "running": srv_health is not None,
        "url": cfg.server.base_url,
        "health": srv_health,
    }

    # 3. 检测视频采集卡与实际抓帧
    try:
        dev = detect_capture_device(args.video_device or cfg.video.device)
        vid_info: dict[str, Any] = {
            "ok": True,
            "device": dev,
            "conflict_apps": find_running_conflict_apps(),
        }
        if not args.skip_capture:
            frame = capture_frame(cfg, video_device=dev, prefer_server=not args.direct)
            shot = _save_captured_frame(cfg, frame, prefix="doctor")
            vid_info["capture"] = shot
            if shot["likely_blank"]:
                vid_info["warning"] = "当前抓取画面疑似纯黑/无 HDMI 信号，请确认目标机已开机且视频输出正常。"
        report["video"] = vid_info
    except Exception as exc:
        report["ok"] = False
        report["video"] = {
            "ok": False,
            "error": str(exc),
            "conflict_apps": find_running_conflict_apps(),
        }

    return report


def _cmd_capture(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    frame = capture_frame(
        cfg,
        video_device=args.video_device,
        prefer_server=not args.direct,
    )
    shot = _save_captured_frame(
        cfg,
        frame,
        out_path=args.out,
        prefix="shot",
        grid=args.grid,
        grid_mode=args.grid_mode,
        grid_step=args.grid_step,
        crop=args.crop,
        crop_mode=args.crop_mode,
        scale=args.scale,
    )
    return {"ok": True, "action": "capture", **shot}


def _cmd_wait(cfg: KVMConfig, args: argparse.Namespace, mode: str) -> dict[str, Any]:
    res = wait_for_screen(
        cfg,
        mode=mode,
        threshold=args.threshold,
        settle_sec=getattr(args, "settle", 1.5),
        timeout_sec=args.timeout,
        sample_fps=args.sample_fps,
        video_device=args.video_device,
        prefer_server=not args.direct,
    )
    shot = _save_captured_frame(
        cfg,
        res.frame,
        out_path=args.out,
        prefix=f"wait_{mode}",
        grid=args.grid,
    )
    return {
        "ok": res.matched,
        "action": f"wait-{mode}",
        "matched": res.matched,
        "diff_score": res.diff_score,
        "elapsed_ms": res.elapsed_ms,
        "samples": res.samples,
        **shot,
    }


def _cmd_key(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    hold_ms = _effective_hold_ms(cfg, args)
    with _make_hid(cfg, args) as hid:
        hid.press_key(
            args.key,
            hold_ms=hold_ms,
            repeat=args.repeat,
            interval_ms=args.interval_ms,
        )
    res: dict[str, Any] = {
        "ok": True,
        "action": "key",
        "key": args.key,
        "repeat": args.repeat,
        "hold_ms": hold_ms,
    }
    _maybe_post_capture(cfg, args, res)
    return res


def _cmd_spam_key(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    hold_ms = args.hold_ms if args.hold_ms is not None else cfg.serial.bios_hold_ms
    stop_event = threading.Event()
    changed_flag = threading.Event()
    latest_frame_box: list[CapturedFrame] = []
    monitor_error: list[str] = []

    monitor_thread: threading.Thread | None = None
    if args.stop_on_change:
        def _watch() -> None:
            try:
                gen = iter_live_frames(
                    cfg,
                    video_device=args.video_device,
                    sample_fps=4,
                    prefer_server=not args.direct,
                )
                baseline = None
                try:
                    for raw_jpeg, source, device in gen:
                        if stop_event.is_set():
                            break
                        img = load_image_from_bytes(raw_jpeg)
                        if baseline is None:
                            baseline = img
                            continue
                        if frame_diff_score(baseline, img) >= args.threshold:
                            latest_frame_box.append(CapturedFrame(img, raw_jpeg, source, device, 0))
                            changed_flag.set()
                            break
                finally:
                    gen.close()
            except Exception as exc:
                monitor_error.append(str(exc))

        monitor_thread = threading.Thread(target=_watch, daemon=True)
        monitor_thread.start()
        time.sleep(0.2)

    try:
        with _make_hid(cfg, args) as hid:
            stats = hid.spam_key(
                args.key,
                duration_sec=args.duration,
                interval_ms=args.interval_ms,
                hold_ms=hold_ms,
                stop_check=changed_flag.is_set if args.stop_on_change else None,
            )
    finally:
        stop_event.set()
        if monitor_thread is not None:
            monitor_thread.join(timeout=2.0)

    res: dict[str, Any] = {
        "ok": True,
        "action": "spam-key",
        "key": args.key,
        "hold_ms": hold_ms,
        "duration_sec": args.duration,
        **stats,
    }
    if monitor_error:
        res["monitor_warning"] = monitor_error[0]

    if latest_frame_box:
        res["capture"] = _save_captured_frame(
            cfg,
            latest_frame_box[0],
            out_path=args.out,
            prefix="bios_entered",
            grid=args.grid,
        )
    elif args.capture:
        _maybe_post_capture(cfg, args, res)

    return res


def _cmd_type(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    elif args.text is not None:
        text = args.text
    else:
        raise ValueError("请提供要输入的文本，或使用 --file 指定文本文件。")

    hold_ms = args.hold_ms if args.hold_ms is not None else (cfg.serial.bios_hold_ms if args.bios else 30)
    delay_ms = args.delay_ms if args.delay_ms is not None else (50 if args.bios else cfg.serial.type_delay_ms)

    with _make_hid(cfg, args) as hid:
        chars = hid.type_text(text, hold_ms=hold_ms, delay_ms=delay_ms, enter=args.enter)

    res: dict[str, Any] = {
        "ok": True,
        "action": "type",
        "chars_sent": chars,
        "enter": args.enter,
        "hold_ms": hold_ms,
        "delay_ms": delay_ms,
    }
    _maybe_post_capture(cfg, args, res)
    return res


def _cmd_move(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    with _make_hid(cfg, args) as hid:
        ax, ay = hid.move_abs(
            args.x,
            args.y,
            coord_mode=args.coord,
            screen_width=args.screen_width or cfg.video.width,
            screen_height=args.screen_height or cfg.video.height,
        )
    res: dict[str, Any] = {
        "ok": True,
        "action": "move",
        "x": args.x,
        "y": args.y,
        "coord": args.coord,
        "ch9329_abs": [ax, ay],
    }
    _maybe_post_capture(cfg, args, res)
    return res


def _cmd_move_rel(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    with _make_hid(cfg, args) as hid:
        steps = hid.move_rel(args.dx, args.dy, button=args.button)
    res: dict[str, Any] = {
        "ok": True,
        "action": "move-rel",
        "dx": args.dx,
        "dy": args.dy,
        "steps": steps,
    }
    _maybe_post_capture(cfg, args, res)
    return res


def _cmd_click(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    if (args.x is None) != (args.y is None):
        raise ValueError("click 必须同时提供 x 和 y，或者两者都省略以原地点击。")
    with _make_hid(cfg, args) as hid:
        abs_pos = hid.click(
            x=args.x,
            y=args.y,
            button=args.button,
            clicks=args.clicks,
            coord_mode=args.coord,
            screen_width=args.screen_width or cfg.video.width,
            screen_height=args.screen_height or cfg.video.height,
            hold_ms=args.hold_ms,
        )
    res: dict[str, Any] = {
        "ok": True,
        "action": "click",
        "button": args.button,
        "clicks": args.clicks,
        "x": args.x,
        "y": args.y,
        "coord": args.coord if args.x is not None else "in-place",
        "ch9329_abs": list(abs_pos) if abs_pos is not None else None,
    }
    _maybe_post_capture(cfg, args, res)
    return res


def _cmd_drag(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    with _make_hid(cfg, args) as hid:
        hid.drag(
            args.x1,
            args.y1,
            args.x2,
            args.y2,
            button=args.button,
            coord_mode=args.coord,
            screen_width=args.screen_width or cfg.video.width,
            screen_height=args.screen_height or cfg.video.height,
            duration_ms=args.duration_ms,
        )
    res: dict[str, Any] = {
        "ok": True,
        "action": "drag",
        "from": [args.x1, args.y1],
        "to": [args.x2, args.y2],
        "button": args.button,
        "coord": args.coord,
    }
    _maybe_post_capture(cfg, args, res)
    return res


def _cmd_scroll(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    with _make_hid(cfg, args) as hid:
        hid.scroll(args.clicks)
    res: dict[str, Any] = {
        "ok": True,
        "action": "scroll",
        "clicks": args.clicks,
    }
    _maybe_post_capture(cfg, args, res)
    return res


def _cmd_release(cfg: KVMConfig, args: argparse.Namespace) -> dict[str, Any]:
    with _make_hid(cfg, args) as hid:
        hid.release_all()
    return {"ok": True, "action": "release"}


def _add_post_capture_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--capture", action="store_true", help="操作完成后自动截图并返回路径")
    parser.add_argument("--after-wait", type=float, default=0.35, help="操作后截图前的等待秒数（默认 0.35）")
    parser.add_argument("--grid", action="store_true", help="配合 --capture 时叠加坐标网格")
    parser.add_argument("-o", "--out", default=None, help="配合 --capture 时指定输出图片路径")


def _add_coord_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--coord",
        choices=("norm", "pixel", "raw"),
        default="norm",
        help="坐标系：norm 为 0..1000 归一化坐标（推荐，默认），pixel 为像素坐标，raw 为 0..4095",
    )
    parser.add_argument("--screen-width", type=int, default=None, help="pixel 模式下的屏幕宽（默认取配置）")
    parser.add_argument("--screen-height", type=int, default=None, help="pixel 模式下的屏幕高（默认取配置）")


def _build_common_parent() -> argparse.ArgumentParser:
    """供主解析器与全部子命令共享的全局选项，确保写在子命令前后均可识别且互不覆盖。"""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="自定义 kvm.toml 配置文件路径")
    common.add_argument("--port", default=argparse.SUPPRESS, help="指定 CH343 串口（如 COM3），默认自动识别")
    common.add_argument("--baudrate", type=int, default=argparse.SUPPRESS, help="串口波特率（默认 9600）")
    common.add_argument("--video-device", default=argparse.SUPPRESS, help="指定 DirectShow 视频设备名（默认自动匹配 MS2130）")
    common.add_argument(
        "--direct",
        action="store_const",
        const=True,
        default=argparse.SUPPRESS,
        help="忽略本地预览服务，强制直连采集卡",
    )
    common.add_argument(
        "--pretty",
        action="store_const",
        const=True,
        default=argparse.SUPPRESS,
        help="以带缩进的易读 JSON 格式输出",
    )
    return common


def _normalize_global_args(ns: argparse.Namespace) -> argparse.Namespace:
    """补齐未显式传入的全局选项默认值，避免 argparse 子解析器覆盖父解析器已解析的值。"""
    defaults = {
        "config": None,
        "port": None,
        "baudrate": None,
        "video_device": None,
        "direct": False,
        "pretty": False,
    }
    for key, val in defaults.items():
        if not hasattr(ns, key):
            setattr(ns, key, val)
    return ns


def build_parser() -> argparse.ArgumentParser:
    common = _build_common_parent()
    parser = argparse.ArgumentParser(
        prog="hidkvm",
        description="面向 AI Agent（Codex / Antigravity）的 USB 采集卡 + CH343/CH9329 硬件级 KVM 控制工具",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"hidkvm {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # devices / info / doctor
    sub.add_parser("devices", parents=[common], help="枚举串口与 DirectShow 视频设备")
    sub.add_parser("info", parents=[common], help="查询 CH9329 版本、目标机 USB 连接状态及键盘 LED")

    p_doc = sub.add_parser("doctor", parents=[common], help="一键检查 CH343/CH9329 与视频采集卡链路健康状态")
    p_doc.add_argument("--skip-capture", action="store_true", help="仅检查硬件枚举，不尝试抓帧")

    # capture
    p_cap = sub.add_parser("capture", parents=[common], help="抓取当前目标屏幕截图并保存")
    p_cap.add_argument("-o", "--out", default=None, help="保存路径（默认写入 .kvm_shots/）")
    p_cap.add_argument("--grid", action="store_true", help="叠加 0..1000 归一化坐标网格便于精确定位")
    p_cap.add_argument("--grid-mode", choices=("norm", "pixel"), default="norm", help="网格坐标系")
    p_cap.add_argument("--grid-step", type=int, default=100, help="主网格步长（默认 100）")
    p_cap.add_argument("--crop", default=None, help="局部裁剪区域 x1,y1,x2,y2（默认按 norm 0..1000）")
    p_cap.add_argument("--crop-mode", choices=("norm", "pixel"), default="norm", help="裁剪坐标系")
    p_cap.add_argument("--scale", type=float, default=1.0, help="裁剪后放大倍数（如 2.0 看清 BIOS 小字）")

    # wait-change / wait-settle
    p_wc = sub.add_parser("wait-change", parents=[common], help="本地等待画面发生变化后保存最新截图（省 Token）")
    p_wc.add_argument("--threshold", type=float, default=2.0, help="判定变化的帧差阈值 0..100（默认 2.0）")
    p_wc.add_argument("--timeout", type=float, default=20.0, help="最长等待秒数（默认 20）")
    p_wc.add_argument("--sample-fps", type=int, default=4, help="本地抽样帧率（默认 4）")
    p_wc.add_argument("--grid", action="store_true", help="输出截图叠加坐标网格")
    p_wc.add_argument("-o", "--out", default=None, help="指定输出截图路径")

    p_ws = sub.add_parser("wait-settle", parents=[common], help="本地等待画面静止稳定后保存最新截图（装系统/重启必备）")
    p_ws.add_argument("--threshold", type=float, default=1.2, help="判定静止的帧差上限 0..100（默认 1.2）")
    p_ws.add_argument("--settle", type=float, default=1.5, help="需连续静止的秒数（默认 1.5）")
    p_ws.add_argument("--timeout", type=float, default=30.0, help="最长等待秒数（默认 30）")
    p_ws.add_argument("--sample-fps", type=int, default=4, help="本地抽样帧率（默认 4）")
    p_ws.add_argument("--grid", action="store_true", help="输出截图叠加坐标网格")
    p_ws.add_argument("-o", "--out", default=None, help="指定输出截图路径")

    # key / spam-key / type / release
    p_key = sub.add_parser("key", parents=[common], help="发送单键或组合键（如 enter、f2、del、ctrl+alt+del、win+r）")
    p_key.add_argument("key", help="键名或组合键表达式（用 + 连接）")
    p_key.add_argument("--repeat", type=int, default=1, help="连按次数（默认 1）")
    p_key.add_argument("--interval-ms", type=int, default=90, help="连按间隔毫秒（默认 90）")
    p_key.add_argument("--hold-ms", type=int, default=None, help="按键保持毫秒")
    p_key.add_argument("--bios", action="store_true", help="启用 BIOS 稳健时序（延长按键保持时间防丢键）")
    _add_post_capture_flags(p_key)

    p_spam = sub.add_parser("spam-key", parents=[common], help="在一段时间内高频连按指定键（开机抢进 BIOS 专用）")
    p_spam.add_argument("key", help="键名（如 del、f2、f12、esc）")
    p_spam.add_argument("--duration", type=float, default=8.0, help="持续秒数（默认 8.0）")
    p_spam.add_argument("--interval-ms", type=int, default=150, help="相邻连按间隔毫秒（默认 150）")
    p_spam.add_argument("--hold-ms", type=int, default=None, help="单次按键保持毫秒（默认使用 bios_hold_ms）")
    p_spam.add_argument("--stop-on-change", action="store_true", help="监测到画面剧烈变化（进入 BIOS）即提前停止并截图")
    p_spam.add_argument("--threshold", type=float, default=4.0, help="配合 --stop-on-change 的画面变化阈值（默认 4.0）")
    _add_post_capture_flags(p_spam)

    p_type = sub.add_parser("type", parents=[common], help="输入纯 ASCII 文本字符串")
    p_type.add_argument("text", nargs="?", default=None, help="要输入的 ASCII 文本")
    p_type.add_argument("-f", "--file", default=None, help="从文本文件读取待输入内容")
    p_type.add_argument("--enter", action="store_true", help="输入完毕后自动按 Enter")
    p_type.add_argument("--hold-ms", type=int, default=None, help="单字符按下保持毫秒")
    p_type.add_argument("--delay-ms", type=int, default=None, help="字符间隔毫秒")
    p_type.add_argument("--bios", action="store_true", help="启用 BIOS/慢速终端稳健打字时序")
    _add_post_capture_flags(p_type)

    sub.add_parser("release", parents=[common], help="紧急释放所有键盘与鼠标按键，防止卡键")

    # mouse: move / move-rel / click / drag / scroll
    p_mv = sub.add_parser("move", parents=[common], help="绝对坐标移动鼠标（默认 0..1000 归一化坐标）")
    p_mv.add_argument("x", type=float, help="目标 X 坐标")
    p_mv.add_argument("y", type=float, help="目标 Y 坐标")
    _add_coord_flags(p_mv)
    _add_post_capture_flags(p_mv)

    p_mr = sub.add_parser("move-rel", parents=[common], help="硬件相对位移移动鼠标（兼容不支持绝对鼠标的 BIOS/UEFI）")
    p_mr.add_argument("dx", type=int, help="水平相对位移（正右负左）")
    p_mr.add_argument("dy", type=int, help="垂直相对位移（正下负上）")
    p_mr.add_argument("--button", default="none", choices=("none", "left", "right", "middle"), help="移动期间是否按住按键")
    _add_post_capture_flags(p_mr)

    p_ck = sub.add_parser("click", parents=[common], help="鼠标点击（提供 x y 绝对定位点击；省略则原地相对点击）")
    p_ck.add_argument("x", nargs="?", type=float, default=None, help="可选目标 X 坐标")
    p_ck.add_argument("y", nargs="?", type=float, default=None, help="可选目标 Y 坐标")
    p_ck.add_argument("-b", "--button", default="left", choices=("left", "right", "middle"), help="鼠标按键（默认 left）")
    p_ck.add_argument("-c", "--clicks", type=int, default=1, help="点击次数（2 为双击）")
    p_ck.add_argument("--hold-ms", type=int, default=45, help="点击按下保持毫秒")
    _add_coord_flags(p_ck)
    _add_post_capture_flags(p_ck)

    p_dg = sub.add_parser("drag", parents=[common], help="绝对坐标拖拽")
    p_dg.add_argument("x1", type=float, help="起点 X")
    p_dg.add_argument("y1", type=float, help="起点 Y")
    p_dg.add_argument("x2", type=float, help="终点 X")
    p_dg.add_argument("y2", type=float, help="终点 Y")
    p_dg.add_argument("-b", "--button", default="left", choices=("left", "right", "middle"), help="鼠标按键")
    p_dg.add_argument("--duration-ms", type=int, default=350, help="拖拽耗时毫秒")
    _add_coord_flags(p_dg)
    _add_post_capture_flags(p_dg)

    p_sc = sub.add_parser("scroll", parents=[common], help="滚轮滚动（正数向上，负数向下）")
    p_sc.add_argument("clicks", type=int, help="滚动格数（正上负下）")
    _add_post_capture_flags(p_sc)

    # serve
    p_srv = sub.add_parser("serve", parents=[common], help="启动轻量本地采集共享与浏览器实时预览服务")
    p_srv.add_argument("--host", default=None, help="监听地址（默认 127.0.0.1）")
    p_srv.add_argument("--server-port", type=int, default=None, help="监听端口（默认 18080）")
    p_srv.add_argument("--fps", type=int, default=20, help="实时流目标帧率（默认 20）")

    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    return _normalize_global_args(parser.parse_args(argv))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cfg = load_config(args.config)

    try:
        cmd = args.command
        if cmd == "serve":
            run_preview_server(
                cfg,
                video_device=args.video_device,
                host=args.host,
                port=args.server_port,
                stream_fps=args.fps,
            )
            return 0

        handlers = {
            "devices": _cmd_devices,
            "info": _cmd_info,
            "doctor": _cmd_doctor,
            "capture": _cmd_capture,
            "wait-change": lambda c, a: _cmd_wait(c, a, mode="change"),
            "wait-settle": lambda c, a: _cmd_wait(c, a, mode="settle"),
            "key": _cmd_key,
            "spam-key": _cmd_spam_key,
            "type": _cmd_type,
            "release": _cmd_release,
            "move": _cmd_move,
            "move-rel": _cmd_move_rel,
            "click": _cmd_click,
            "drag": _cmd_drag,
            "scroll": _cmd_scroll,
        }
        result = handlers[cmd](cfg, args)
        _emit(result, pretty=args.pretty)
        return 0 if result.get("ok", True) else 1
    except (HIDError, VideoError, ValueError, FileNotFoundError) as exc:
        _emit({"ok": False, "action": args.command, "error": str(exc)}, pretty=args.pretty)
        return 2
    except KeyboardInterrupt:
        _emit({"ok": False, "action": args.command, "error": "操作被用户中断"}, pretty=args.pretty)
        return 130


if __name__ == "__main__":
    sys.exit(main())
