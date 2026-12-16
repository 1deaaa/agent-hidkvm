"""轻量本地采集共享与实时浏览器预览服务（`hidkvm serve`）。

用途：
- 解决 Windows DirectShow 物理采集卡独占问题：由本服务单一占用采集卡，同时向：
  1. 人类提供浏览器实时画面预览（`/` 与 `/stream.mjpg`，支持鼠标悬停显示归一化 0..1000 坐标）；
  2. AI Agent CLI 提供毫秒级零冷启动快照接口（`/snapshot.jpg` 与 `/health`）。
"""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

from .config import KVMConfig
from .video import MjpegStreamReader, detect_capture_device
from .vision import load_image_from_bytes


PREVIEW_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>hidkvm 实时画面预览</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { background: #0f1115; color: #e5e7eb; font-family: system-ui, -apple-system, sans-serif; display: flex; flex-direction: column; height: 100vh; }
    header { padding: 10px 16px; background: #161922; border-bottom: 1px solid #262b38; display: flex; gap: 18px; align-items: center; font-size: 13px; }
    .badge { padding: 2px 8px; border-radius: 999px; background: #1f2937; color: #34d399; font-weight: 600; }
    #coords { color: #fde047; font-family: ui-monospace, Consolas, monospace; margin-left: auto; }
    main { flex: 1; display: flex; align-items: center; justify-content: center; overflow: hidden; padding: 8px; }
    img { max-width: 100%; max-height: 100%; object-fit: contain; border: 1px solid #262b38; cursor: crosshair; background: #000; }
  </style>
</head>
<body>
  <header>
    <span class="badge">hidkvm Live</span>
    <span id="meta">连接中...</span>
    <span id="coords">悬停画面查看坐标 (norm 0..1000)</span>
  </header>
  <main>
    <img id="screen" src="/stream.mjpg" alt="KVM Video Stream" />
  </main>
  <script>
    const img = document.getElementById('screen');
    const meta = document.getElementById('meta');
    const coords = document.getElementById('coords');
    let srcW = 1920, srcH = 1080;

    async function pollHealth() {
      try {
        const res = await fetch('/health');
        const d = await res.json();
        srcW = d.width || srcW;
        srcH = d.height || srcH;
        meta.textContent = `设备: ${d.device} | 分辨率: ${d.width}x${d.height} | FPS: ${d.fps} | 帧数: ${d.frame_count}`;
      } catch (e) {
        meta.textContent = '服务连接中断';
      }
    }
    pollHealth();
    setInterval(pollHealth, 2000);

    img.addEventListener('mousemove', (ev) => {
      const r = img.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return;
      const nx = Math.max(0, Math.min(1000, Math.round(((ev.clientX - r.left) / r.width) * 1000)));
      const ny = Math.max(0, Math.min(1000, Math.round(((ev.clientY - r.top) / r.height) * 1000)));
      const px = Math.round(nx * srcW / 1000);
      const py = Math.round(ny * srcH / 1000);
      coords.textContent = `norm: (${nx}, ${ny}) | pixel: (${px}, ${py})`;
    });
  </script>
</body>
</html>
"""


class FrameHub:
    """线程安全的最新帧缓存与分发中心。"""

    def __init__(self, device: str) -> None:
        self.device = device
        self._cond = threading.Condition()
        self._latest_jpeg: bytes | None = None
        self._frame_count: int = 0
        self._width: int = 0
        self._height: int = 0
        self._last_ts: float = 0.0
        self._start_ts: float = time.monotonic()
        self._recent_ts: list[float] = []
        self._error: str | None = None
        self._stopped = False

    def publish(self, jpeg_bytes: bytes) -> None:
        now = time.monotonic()
        with self._cond:
            if self._frame_count == 0 or self._frame_count % 60 == 0:
                try:
                    img = load_image_from_bytes(jpeg_bytes)
                    self._width, self._height = img.size
                except Exception:
                    pass
            self._latest_jpeg = jpeg_bytes
            self._frame_count += 1
            self._last_ts = now
            self._error = None
            self._recent_ts.append(now)
            cutoff = now - 2.0
            self._recent_ts = [t for t in self._recent_ts if t >= cutoff]
            self._cond.notify_all()

    def set_error(self, message: str) -> None:
        with self._cond:
            self._error = message
            self._cond.notify_all()

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify_all()

    def get_latest(self, timeout: float = 2.0) -> bytes | None:
        with self._cond:
            if self._latest_jpeg is None and not self._stopped:
                self._cond.wait(timeout=timeout)
            return self._latest_jpeg

    def wait_next(self, last_seq: int, timeout: float = 2.0) -> tuple[int, bytes | None]:
        with self._cond:
            if self._frame_count <= last_seq and not self._stopped:
                self._cond.wait(timeout=timeout)
            return self._frame_count, self._latest_jpeg

    def health(self) -> dict[str, object]:
        with self._cond:
            fps = round(len(self._recent_ts) / 2.0, 1)
            age_ms = int((time.monotonic() - self._last_ts) * 1000) if self._last_ts else None
            return {
                "ok": self._latest_jpeg is not None and self._error is None,
                "device": self.device,
                "width": self._width,
                "height": self._height,
                "fps": fps,
                "frame_count": self._frame_count,
                "last_frame_age_ms": age_ms,
                "uptime_sec": round(time.monotonic() - self._start_ts, 1),
                "error": self._error,
            }


def create_preview_server(hub: FrameHub, host: str, port: int) -> ThreadingHTTPServer:
    """创建绑定指定 FrameHub 的轻量 HTTP 预览与快照服务。"""

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/" or path == "/index.html":
                body = PREVIEW_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/health":
                body = json.dumps(hub.health(), ensure_ascii=False).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/snapshot.jpg":
                data = hub.get_latest(timeout=3.0)
                if not data:
                    err = json.dumps({"ok": False, "error": "尚无可用视频帧"}, ensure_ascii=False).encode("utf-8")
                    self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-KVM-Device", hub.device)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/stream.mjpg":
                boundary = "hidkvmframe"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                seq = 0
                try:
                    while True:
                        seq, frame = hub.wait_next(seq, timeout=2.0)
                        if not frame:
                            continue
                        part = (
                            f"--{boundary}\r\n"
                            f"Content-Type: image/jpeg\r\n"
                            f"Content-Length: {len(frame)}\r\n\r\n"
                        ).encode("ascii") + frame + b"\r\n"
                        self.wfile.write(part)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    return ThreadingHTTPServer((host, port), _Handler)


def run_preview_server(
    cfg: KVMConfig,
    video_device: str | None = None,
    host: str | None = None,
    port: int | None = None,
    stream_fps: int = 20,
) -> None:
    """启动阻塞式本地预览与快照共享服务（Ctrl+C 优雅退出）。"""
    device = detect_capture_device(video_device or cfg.video.device)
    bind_host = host or cfg.server.host
    bind_port = port or cfg.server.port
    hub = FrameHub(device=device)
    stop_event = threading.Event()

    def _capture_loop() -> None:
        strict_mode = bool(cfg.video.vcodec or (cfg.video.width > 0 and cfg.video.height > 0))
        while not stop_event.is_set():
            reader = MjpegStreamReader(
                device=device,
                width=cfg.video.width,
                height=cfg.video.height,
                fps=cfg.video.fps,
                vcodec=cfg.video.vcodec,
                output_fps=stream_fps,
                quality=4,
                strict_format=strict_mode,
            )
            got_frame = False
            try:
                reader.start()
                for frame in reader.frames():
                    if stop_event.is_set():
                        break
                    got_frame = True
                    hub.publish(frame)
            except Exception as exc:
                hub.set_error(str(exc))
            finally:
                err = reader.read_stderr() if not got_frame else ""
                reader.stop()

            if stop_event.is_set():
                break
            if not got_frame:
                if strict_mode and "already in use" not in err.lower() and "could not run graph" not in err.lower():
                    # 自动降级到默认协商模式，适配 BIOS 分辨率切换
                    strict_mode = False
                    continue
                hub.set_error(err.strip() or "采集流中断，正在重试...")
                stop_event.wait(1.5)

    worker = threading.Thread(target=_capture_loop, daemon=True)
    worker.start()

    httpd = create_preview_server(hub, bind_host, bind_port)
    print(f"[hidkvm] 预览服务已启动: http://{bind_host}:{bind_port}/")
    print(f"[hidkvm] 采集设备: {device} | 实时流: /stream.mjpg | 快照: /snapshot.jpg | 按 Ctrl+C 停止")
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n[hidkvm] 正在停止预览服务...")
    finally:
        stop_event.set()
        hub.stop()
        httpd.shutdown()
        httpd.server_close()
        worker.join(timeout=3.0)
