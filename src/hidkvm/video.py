"""基于 ffmpeg DirectShow 的 USB 采集卡视频抓取与本地帧差监测模块。

支持两种透明协作模式：
1. 若本地 `hidkvm serve` 预览服务正在运行，自动优先从其 `/snapshot.jpg` 毫秒级拉帧，零硬件冲突；
2. 若本地预览服务未运行，零常驻直接通过 `ffmpeg` 按设备名称精确绑定采集卡抓帧。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from typing import Iterator

from PIL import Image

from .config import KVMConfig
from .vision import frame_diff_score, load_image_from_bytes


# 不走系统 HTTP/SOCKS 代理的本地直连 Opener（避免本机代理软件拦截 127.0.0.1）
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 自动匹配采集卡的关键词优先级与排除词
CAPTURE_INCLUDE_PATTERNS = (
    "ms2130",
    "ms2109",
    "usb3 capture",
    "hdmi capture",
    "video capture",
    "cam link",
    "capture",
    "usb video",
)
CAPTURE_EXCLUDE_PATTERNS = (
    "integrated",
    "ir camera",
    "webcam",
    "facetime",
    "virtual",
    "obs ",
    "vivo",
    "droidcam",
    "iriun",
)
KNOWN_CONFLICT_PROCESSES = (
    "obs64.exe",
    "obs32.exe",
    "PotPlayerMini64.exe",
    "PotPlayerMini.exe",
    "WindowsCamera.exe",
    "vlc.exe",
    "ffplay.exe",
)


class VideoError(RuntimeError):
    """视频采集与帧监测异常。"""


@dataclass(frozen=True)
class VideoDeviceInfo:
    name: str
    alternative_name: str = ""


@dataclass(frozen=True)
class CapturedFrame:
    image: Image.Image
    raw_jpeg: bytes
    source: str  # "server" 或 "dshow"
    device: str
    elapsed_ms: int


def ensure_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise VideoError("未在 PATH 中找到 ffmpeg，请先安装 ffmpeg 并确保命令行可直接调用。")
    return path


def list_video_devices() -> list[VideoDeviceInfo]:
    """枚举 Windows DirectShow 视频设备列表。"""
    ffmpeg = ensure_ffmpeg()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8,
    )
    output = (proc.stderr or "") + "\n" + (proc.stdout or "")
    lines = output.splitlines()
    devices: list[VideoDeviceInfo] = []
    dev_pattern = re.compile(r'\]\s+"([^"]+)"\s+\(video\)')
    alt_pattern = re.compile(r'Alternative name\s+"([^"]+)"')

    for i, line in enumerate(lines):
        m = dev_pattern.search(line)
        if not m:
            continue
        name = m.group(1)
        alt = ""
        if i + 1 < len(lines):
            m_alt = alt_pattern.search(lines[i + 1])
            if m_alt:
                alt = m_alt.group(1)
        devices.append(VideoDeviceInfo(name=name, alternative_name=alt))
    return devices


def detect_capture_device(preferred: str = "auto") -> str:
    """自动选择 USB 视频采集卡，避开笔记本自带/虚拟摄像头；若显式指定则直接返回。"""
    if preferred and preferred.lower() != "auto":
        return preferred

    devices = list_video_devices()
    if not devices:
        raise VideoError("未通过 DirectShow 检测到任何视频采集设备，请检查采集卡 USB 连接。")

    scored: list[tuple[int, str]] = []
    for dev in devices:
        low = dev.name.lower()
        if any(ex in low for ex in CAPTURE_EXCLUDE_PATTERNS):
            continue
        for idx, pat in enumerate(CAPTURE_INCLUDE_PATTERNS):
            if pat in low:
                scored.append((idx, dev.name))
                break

    if scored:
        scored.sort(key=lambda item: item[0])
        return scored[0][1]

    names = ", ".join(d.name for d in devices)
    raise VideoError(
        f"未自动匹配到 USB 视频采集卡（已跳过自带/虚拟摄像头）。当前视频设备: {names}。"
        "可在 kvm.toml 的 [video].device 或 --video-device 中手动指定。"
    )


def find_running_conflict_apps() -> list[str]:
    """检测当前可能正在独占采集卡的常见桌面软件。"""
    try:
        proc = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except Exception:
        return []

    found: list[str] = []
    low_out = (proc.stdout or "").lower()
    for exe in KNOWN_CONFLICT_PROCESSES:
        if f'"{exe.lower()}"' in low_out:
            found.append(exe)
    return found


def format_dshow_error(device: str, stderr_text: str) -> str:
    low = stderr_text.lower()
    if "could not run graph" in low or "already in use" in low or "i/o error" in low:
        apps = find_running_conflict_apps()
        app_hint = (
            f"检测到以下程序正在运行并可能占用采集卡: {', '.join(apps)}。"
            if apps
            else "可能有其他程序（如 OBS、PotPlayer、Windows 相机）正在占用采集卡。"
        )
        return (
            f"无法打开视频采集卡 '{device}'（设备正被其他程序占用或当前信号格式冲突）。"
            f"{app_hint}"
            "建议关闭该程序对采集卡的占用；如需同时人眼预览画面，请运行 `hidkvm serve` 后通过浏览器查看。"
        )
    cleaned = " | ".join(line.strip() for line in stderr_text.splitlines() if line.strip())[-300:]
    return f"ffmpeg 打开视频设备 '{device}' 失败: {cleaned}"


def get_server_health(base_url: str, timeout: float = 0.25) -> dict | None:
    """检查本地 `hidkvm serve` 是否在线，在线则返回其健康状态 JSON，否则返回 None。"""
    url = f"{base_url.rstrip('/')}/health"
    try:
        with _LOCAL_OPENER.open(url, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    return None


def fetch_server_snapshot(base_url: str, timeout: float = 1.5) -> tuple[bytes, str] | None:
    """从本地预览服务获取最新 JPEG 帧字节流。若服务未运行返回 None。"""
    url = f"{base_url.rstrip('/')}/snapshot.jpg"
    try:
        with _LOCAL_OPENER.open(url, timeout=timeout) as resp:
            if resp.status == 200:
                device = resp.headers.get("X-KVM-Device", "server")
                return resp.read(), device
    except (urllib.error.URLError, TimeoutError, OSError):
        return None
    return None


def _build_dshow_input_args(
    device: str,
    width: int,
    height: int,
    fps: int,
    vcodec: str,
    strict_format: bool = True,
) -> list[str]:
    args = ["-hide_banner", "-loglevel", "error", "-f", "dshow", "-rtbufsize", "64M"]
    if strict_format:
        if vcodec:
            args += ["-vcodec", vcodec]
        if width > 0 and height > 0:
            args += ["-video_size", f"{width}x{height}"]
        if fps > 0:
            args += ["-framerate", str(fps)]
    args += ["-i", f"video={device}"]
    return args


def _capture_dshow_single_jpeg(
    device: str,
    width: int,
    height: int,
    fps: int,
    vcodec: str,
    timeout: float = 8.0,
) -> bytes:
    """通过 ffmpeg DirectShow 直连抓取单帧 JPEG（首选配置格式，格式不匹配时自动回退默认协商）。"""
    ffmpeg = ensure_ffmpeg()
    attempts = [True, False] if (vcodec or (width > 0 and height > 0)) else [False]
    last_stderr = ""

    for strict in attempts:
        cmd = [
            ffmpeg,
            *_build_dshow_input_args(device, width, height, fps, vcodec, strict_format=strict),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "3",
            "pipe:1",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise VideoError(f"采集卡 '{device}' 抓帧超时（>{timeout:.1f}s），请检查 HDMI 信号与 USB 连接。") from exc

        if proc.returncode == 0 and proc.stdout and proc.stdout.startswith(b"\xff\xd8"):
            return proc.stdout

        last_stderr = proc.stderr.decode("utf-8", errors="replace")
        # 若明确是设备被占用，无需再回退重试
        if "could not run graph" in last_stderr.lower() or "already in use" in last_stderr.lower():
            break

    raise VideoError(format_dshow_error(device, last_stderr))


def capture_frame(
    cfg: KVMConfig,
    video_device: str | None = None,
    prefer_server: bool = True,
) -> CapturedFrame:
    """抓取一帧当前画面（自动优先本地预览服务，否则直连采集卡）。"""
    t0 = time.monotonic()

    if prefer_server:
        snap = fetch_server_snapshot(cfg.server.base_url)
        if snap is not None:
            raw_jpeg, srv_dev = snap
            img = load_image_from_bytes(raw_jpeg)
            elapsed = int((time.monotonic() - t0) * 1000)
            return CapturedFrame(
                image=img,
                raw_jpeg=raw_jpeg,
                source="server",
                device=srv_dev,
                elapsed_ms=elapsed,
            )

    device = detect_capture_device(video_device or cfg.video.device)
    raw_jpeg = _capture_dshow_single_jpeg(
        device=device,
        width=cfg.video.width,
        height=cfg.video.height,
        fps=cfg.video.fps,
        vcodec=cfg.video.vcodec,
    )
    img = load_image_from_bytes(raw_jpeg)
    elapsed = int((time.monotonic() - t0) * 1000)
    return CapturedFrame(
        image=img,
        raw_jpeg=raw_jpeg,
        source="dshow",
        device=device,
        elapsed_ms=elapsed,
    )


class MjpegStreamReader:
    """单进程 ffmpeg DirectShow 持续拉流器，按 JPEG SOI/EOI 边界切帧，避免反复冷启动采集卡。"""

    def __init__(
        self,
        device: str,
        width: int = 1920,
        height: int = 1080,
        fps: int = 30,
        vcodec: str = "mjpeg",
        output_fps: int = 10,
        quality: int = 5,
        strict_format: bool = True,
    ) -> None:
        self.device = device
        self.width = width
        self.height = height
        self.fps = fps
        self.vcodec = vcodec
        self.output_fps = output_fps
        self.quality = quality
        self.strict_format = strict_format
        self._proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        ffmpeg = ensure_ffmpeg()
        cmd = [
            ffmpeg,
            *_build_dshow_input_args(
                self.device,
                self.width,
                self.height,
                self.fps,
                self.vcodec,
                strict_format=self.strict_format,
            ),
            "-vf",
            f"fps={max(1, self.output_fps)}",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            str(self.quality),
            "pipe:1",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )

    def frames(self) -> Iterator[bytes]:
        if self._proc is None:
            self.start()
        assert self._proc is not None and self._proc.stdout is not None

        buf = bytearray()
        stdout = self._proc.stdout
        while True:
            chunk = stdout.read(32768)
            if not chunk:
                break
            buf.extend(chunk)
            while True:
                soi = buf.find(b"\xff\xd8")
                if soi < 0:
                    buf.clear()
                    break
                if soi > 0:
                    del buf[:soi]
                eoi = buf.find(b"\xff\xd9", 2)
                if eoi < 0:
                    break
                frame = bytes(buf[: eoi + 2])
                del buf[: eoi + 2]
                yield frame

    def read_stderr(self) -> str:
        if self._proc is None or self._proc.stderr is None:
            return ""
        try:
            return self._proc.stderr.read().decode("utf-8", errors="replace")
        except Exception:
            return ""

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def __enter__(self) -> MjpegStreamReader:
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.stop()
        return False


def iter_live_frames(
    cfg: KVMConfig,
    video_device: str | None = None,
    sample_fps: int = 5,
    prefer_server: bool = True,
) -> Iterator[tuple[bytes, str, str]]:
    """统一实时帧迭代器，yield (jpeg_bytes, source, device_name)。"""
    if prefer_server and get_server_health(cfg.server.base_url) is not None:
        interval = 1.0 / max(1, sample_fps)
        while True:
            t0 = time.monotonic()
            snap = fetch_server_snapshot(cfg.server.base_url)
            if snap is None:
                raise VideoError("本地预览服务在监测过程中断开连接。")
            raw_jpeg, srv_dev = snap
            yield raw_jpeg, "server", srv_dev
            sleep_s = interval - (time.monotonic() - t0)
            if sleep_s > 0:
                time.sleep(sleep_s)
        return

    device = detect_capture_device(video_device or cfg.video.device)
    attempts = [True, False] if (cfg.video.vcodec or (cfg.video.width > 0 and cfg.video.height > 0)) else [False]
    last_err = ""
    for strict in attempts:
        yielded = False
        reader = MjpegStreamReader(
            device=device,
            width=cfg.video.width,
            height=cfg.video.height,
            fps=cfg.video.fps,
            vcodec=cfg.video.vcodec,
            output_fps=sample_fps,
            strict_format=strict,
        )
        try:
            reader.start()
            for frame_bytes in reader.frames():
                yielded = True
                yield frame_bytes, "dshow", device
            if yielded:
                return
            last_err = reader.read_stderr()
            if "could not run graph" in last_err.lower() or "already in use" in last_err.lower():
                break
        finally:
            reader.stop()

    raise VideoError(format_dshow_error(device, last_err))


@dataclass(frozen=True)
class WaitResult:
    matched: bool
    mode: str  # "change" 或 "settle"
    frame: CapturedFrame
    diff_score: float
    elapsed_ms: int
    samples: int


def wait_for_screen(
    cfg: KVMConfig,
    mode: str = "settle",
    threshold: float = 1.5,
    settle_sec: float = 1.5,
    timeout_sec: float = 20.0,
    sample_fps: int = 4,
    video_device: str | None = None,
    prefer_server: bool = True,
) -> WaitResult:
    """本地 Frame-Diff 画面等待（借鉴 jetkvm-controller 的防 Token 浪费机制）。

    - mode="change": 等待当前画面与起始基准帧的差异 >= threshold（用于等待重启、进 BIOS、弹窗出现）。
    - mode="settle": 等待相邻帧差异连续保持 < threshold 达到 settle_sec 秒（用于等待系统加载/进度条静止）。
    """
    if mode not in ("change", "settle"):
        raise ValueError("mode 必须为 'change' 或 'settle'")

    t_start = time.monotonic()
    deadline = t_start + max(0.5, timeout_sec)
    gen = iter_live_frames(
        cfg,
        video_device=video_device,
        sample_fps=sample_fps,
        prefer_server=prefer_server,
    )

    baseline_img: Image.Image | None = None
    prev_img: Image.Image | None = None
    last_jpeg = b""
    last_img: Image.Image | None = None
    last_source = "dshow"
    last_device = video_device or cfg.video.device
    last_diff = 0.0
    stable_since: float | None = None
    samples = 0

    try:
        for raw_jpeg, source, device in gen:
            now = time.monotonic()
            img = load_image_from_bytes(raw_jpeg)
            samples += 1
            last_jpeg = raw_jpeg
            last_img = img
            last_source = source
            last_device = device

            if baseline_img is None:
                baseline_img = img
                prev_img = img
                if mode == "settle":
                    stable_since = now
                if now >= deadline:
                    break
                continue

            if mode == "change":
                last_diff = frame_diff_score(baseline_img, img)
                if last_diff >= threshold:
                    elapsed = int((now - t_start) * 1000)
                    return WaitResult(
                        matched=True,
                        mode=mode,
                        frame=CapturedFrame(img, raw_jpeg, source, device, elapsed),
                        diff_score=last_diff,
                        elapsed_ms=elapsed,
                        samples=samples,
                    )
            else:
                assert prev_img is not None
                last_diff = frame_diff_score(prev_img, img)
                prev_img = img
                if last_diff < threshold:
                    if stable_since is None:
                        stable_since = now
                    elif (now - stable_since) >= settle_sec:
                        elapsed = int((now - t_start) * 1000)
                        return WaitResult(
                            matched=True,
                            mode=mode,
                            frame=CapturedFrame(img, raw_jpeg, source, device, elapsed),
                            diff_score=last_diff,
                            elapsed_ms=elapsed,
                            samples=samples,
                        )
                else:
                    stable_since = None

            if now >= deadline:
                break
    finally:
        gen.close()

    if last_img is None:
        raise VideoError("等待画面期间未能采集到任何有效帧。")

    elapsed = int((time.monotonic() - t_start) * 1000)
    return WaitResult(
        matched=False,
        mode=mode,
        frame=CapturedFrame(last_img, last_jpeg, last_source, last_device, elapsed),
        diff_score=last_diff,
        elapsed_ms=elapsed,
        samples=samples,
    )
