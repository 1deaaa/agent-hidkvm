"""视觉辅助模块（信号分析、帧差、裁剪、坐标网格）单元测试。"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw
import pytest

from hidkvm.vision import (
    analyze_signal,
    crop_image,
    frame_diff_score,
    load_image_from_bytes,
    overlay_coordinate_grid,
    save_image,
)


def _sample_image(w: int = 640, h: int = 360, box_x: int = 100) -> Image.Image:
    img = Image.new("RGB", (w, h), (20, 30, 50))
    draw = ImageDraw.Draw(img)
    draw.rectangle([box_x, 80, box_x + 180, 220], fill=(240, 240, 240))
    return img


def test_analyze_signal_blank_vs_active() -> None:
    blank = Image.new("RGB", (640, 360), (0, 0, 0))
    a_blank = analyze_signal(blank)
    assert a_blank.likely_blank is True

    active = _sample_image()
    a_active = analyze_signal(active)
    assert a_active.likely_blank is False
    assert a_active.width == 640 and a_active.height == 360


def test_frame_diff_score() -> None:
    img1 = _sample_image(box_x=80)
    img2 = _sample_image(box_x=320)
    assert frame_diff_score(img1, img1) == 0.0
    assert frame_diff_score(img1, img2) > 5.0


def test_crop_and_scale() -> None:
    img = _sample_image(1000, 500)
    cropped = crop_image(img, 100, 200, 500, 600, coord_mode="norm", scale=2.0)
    assert cropped.size == (800, 400)

    with pytest.raises(ValueError):
        crop_image(img, 100, 100, 100, 100, coord_mode="norm")


def test_overlay_grid_preserves_size_and_draws_marks(tmp_path: Path) -> None:
    img = _sample_image(640, 360)
    gridded = overlay_coordinate_grid(img, step=100, coord_mode="norm")
    assert gridded.size == img.size
    assert frame_diff_score(img, gridded) > 0.5

    out = save_image(gridded, tmp_path / "grid.jpg")
    assert out.is_file()
    raw = out.read_bytes()
    decoded = load_image_from_bytes(raw)
    assert decoded.size == (640, 360)

    # 确认从内存字节流也能解码
    buf = BytesIO()
    img.save(buf, format="JPEG")
    assert load_image_from_bytes(buf.getvalue()).size == (640, 360)
