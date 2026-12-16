"""配置加载与本地轻量预览服务单元测试。"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
import threading
import urllib.request

from PIL import Image

from hidkvm.config import load_config
from hidkvm.server import FrameHub, create_preview_server
from hidkvm.video import fetch_server_snapshot, get_server_health


def test_load_config_and_env_override(tmp_path: Path, monkeypatch) -> None:
    cfg_file = tmp_path / "kvm.toml"
    cfg_file.write_text(
        """
[serial]
port = "COM9"
baudrate = 115200
bios_hold_ms = 95

[video]
device = "MS2130 Capture"
width = 1280
height = 720
""".strip(),
        encoding="utf-8",
    )

    cfg = load_config(cfg_file)
    assert cfg.serial.port == "COM9"
    assert cfg.serial.baudrate == 115200
    assert cfg.serial.bios_hold_ms == 95
    assert cfg.video.device == "MS2130 Capture"
    assert cfg.video.width == 1280

    monkeypatch.setenv("HIDKVM_PORT", "COM7")
    monkeypatch.setenv("HIDKVM_SERVER_PORT", "19090")
    cfg2 = load_config(cfg_file)
    assert cfg2.serial.port == "COM7"
    assert cfg2.server.port == 19090


def test_preview_server_health_and_snapshot() -> None:
    hub = FrameHub(device="Mock MS2130")
    buf = BytesIO()
    Image.new("RGB", (320, 180), (40, 120, 200)).save(buf, format="JPEG")
    jpeg_bytes = buf.getvalue()
    hub.publish(jpeg_bytes)

    httpd = create_preview_server(hub, "127.0.0.1", 0)
    port = httpd.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        health = get_server_health(base_url, timeout=1.0)
        assert health is not None
        assert health["ok"] is True
        assert health["device"] == "Mock MS2130"
        assert health["width"] == 320
        assert health["height"] == 180
        assert health["frame_count"] == 1

        snap = fetch_server_snapshot(base_url, timeout=1.0)
        assert snap is not None
        raw, dev = snap
        assert raw == jpeg_bytes
        assert dev == "Mock MS2130"

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{base_url}/", timeout=1.0) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "hidkvm Live" in html
    finally:
        hub.stop()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)
