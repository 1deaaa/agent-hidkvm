"""项目配置加载与路径解析模块。"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import tomllib
from typing import Any


def find_project_root(start: Path | None = None) -> Path:
    """向上查找包含 kvm.toml 或 pyproject.toml 的项目根目录，找不到则回退当前目录。"""
    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "kvm.toml").is_file() or (candidate / "pyproject.toml").is_file():
            return candidate
    return current


@dataclass
class SerialConfig:
    port: str = "auto"
    baudrate: int = 9600
    hold_ms: int = 40
    bios_hold_ms: int = 85
    type_delay_ms: int = 30


@dataclass
class VideoConfig:
    device: str = "auto"
    width: int = 1920
    height: int = 1080
    fps: int = 30
    vcodec: str = "mjpeg"
    shots_dir: str = ".kvm_shots"


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 18080

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


@dataclass
class KVMConfig:
    project_root: Path = field(default_factory=find_project_root)
    serial: SerialConfig = field(default_factory=SerialConfig)
    video: VideoConfig = field(default_factory=VideoConfig)
    server: ServerConfig = field(default_factory=ServerConfig)

    @property
    def shots_path(self) -> Path:
        p = Path(self.video.shots_dir)
        return p if p.is_absolute() else (self.project_root / p)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw.strip())


def load_config(config_path: str | Path | None = None) -> KVMConfig:
    """按优先级加载配置：默认值 < kvm.toml < 环境变量 HIDKVM_*。"""
    if config_path is not None:
        cfg_file = Path(config_path).resolve()
        root = cfg_file.parent
    else:
        root = find_project_root()
        cfg_file = root / "kvm.toml"

    raw: dict[str, Any] = {}
    if cfg_file.is_file():
        with cfg_file.open("rb") as f:
            raw = tomllib.load(f)

    ser_raw = raw.get("serial", {})
    vid_raw = raw.get("video", {})
    srv_raw = raw.get("server", {})

    serial_cfg = SerialConfig(
        port=os.getenv("HIDKVM_PORT", str(ser_raw.get("port", "auto"))).strip() or "auto",
        baudrate=_env_int("HIDKVM_BAUDRATE", int(ser_raw.get("baudrate", 9600))),
        hold_ms=_env_int("HIDKVM_HOLD_MS", int(ser_raw.get("hold_ms", 40))),
        bios_hold_ms=_env_int("HIDKVM_BIOS_HOLD_MS", int(ser_raw.get("bios_hold_ms", 85))),
        type_delay_ms=_env_int("HIDKVM_TYPE_DELAY_MS", int(ser_raw.get("type_delay_ms", 30))),
    )

    video_cfg = VideoConfig(
        device=os.getenv("HIDKVM_VIDEO_DEVICE", str(vid_raw.get("device", "auto"))).strip()
        or "auto",
        width=_env_int("HIDKVM_VIDEO_WIDTH", int(vid_raw.get("width", 1920))),
        height=_env_int("HIDKVM_VIDEO_HEIGHT", int(vid_raw.get("height", 1080))),
        fps=_env_int("HIDKVM_VIDEO_FPS", int(vid_raw.get("fps", 30))),
        vcodec=os.getenv("HIDKVM_VIDEO_VCODEC", str(vid_raw.get("vcodec", "mjpeg"))).strip(),
        shots_dir=os.getenv("HIDKVM_SHOTS_DIR", str(vid_raw.get("shots_dir", ".kvm_shots"))).strip()
        or ".kvm_shots",
    )

    server_cfg = ServerConfig(
        host=os.getenv("HIDKVM_SERVER_HOST", str(srv_raw.get("host", "127.0.0.1"))).strip()
        or "127.0.0.1",
        port=_env_int("HIDKVM_SERVER_PORT", int(srv_raw.get("port", 18080))),
    )

    return KVMConfig(
        project_root=root,
        serial=serial_cfg,
        video=video_cfg,
        server=server_cfg,
    )
