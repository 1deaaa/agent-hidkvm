"""基于 Pillow 的视觉辅助模块：坐标标尺网格、局部放大裁剪、帧差评估与黑屏检测。"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from PIL import Image, ImageChops, ImageDraw, ImageStat


@dataclass(frozen=True)
class SignalAnalysis:
    width: int
    height: int
    mean_luma: float
    std_luma: float
    likely_blank: bool


def load_image_from_bytes(data: bytes) -> Image.Image:
    """从 JPEG/PNG 字节流解码为 RGB Image。"""
    img = Image.open(BytesIO(data))
    img.load()
    return img.convert("RGB")


def analyze_signal(img: Image.Image) -> SignalAnalysis:
    """分析画面基本亮度和对比度，用于判断采集卡是否处于黑屏/无有效画面状态。"""
    gray = img.convert("L").resize((160, 90), Image.Resampling.BILINEAR)
    stat = ImageStat.Stat(gray)
    mean_luma = float(stat.mean[0])
    std_luma = float(stat.stddev[0])
    # 纯黑或几乎单色画面：标准差极小且亮度极低
    likely_blank = (std_luma < 2.0) and (mean_luma < 12.0)
    return SignalAnalysis(
        width=img.width,
        height=img.height,
        mean_luma=round(mean_luma, 2),
        std_luma=round(std_luma, 2),
        likely_blank=likely_blank,
    )


def frame_diff_score(img_a: Image.Image, img_b: Image.Image) -> float:
    """计算两帧画面的归一化平均绝对差异（0.0 ~ 100.0）。

    先降采样至 160x90 灰度图，忽略微小模拟/MJPEG 压缩噪点，计算速度极快（<2ms）。
    """
    size = (160, 90)
    a = img_a.convert("L").resize(size, Image.Resampling.BILINEAR)
    b = img_b.convert("L").resize(size, Image.Resampling.BILINEAR)
    diff = ImageChops.difference(a, b)
    mean_val = float(ImageStat.Stat(diff).mean[0])
    return round((mean_val / 255.0) * 100.0, 3)


def crop_image(
    img: Image.Image,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    coord_mode: str = "norm",
    scale: float = 1.0,
) -> Image.Image:
    """按归一化 (0..1000) 或像素坐标裁剪局部画面，可选等比放大以便看清 BIOS 小字。"""
    w, h = img.size
    mode = coord_mode.lower()
    if mode == "norm":
        px1 = int(round(max(0.0, min(1000.0, x1)) * w / 1000.0))
        py1 = int(round(max(0.0, min(1000.0, y1)) * h / 1000.0))
        px2 = int(round(max(0.0, min(1000.0, x2)) * w / 1000.0))
        py2 = int(round(max(0.0, min(1000.0, y2)) * h / 1000.0))
    elif mode == "pixel":
        px1 = int(round(max(0.0, min(float(w), x1))))
        py1 = int(round(max(0.0, min(float(h), y1))))
        px2 = int(round(max(0.0, min(float(w), x2))))
        py2 = int(round(max(0.0, min(float(h), y2))))
    else:
        raise ValueError(f"不支持的裁剪坐标模式: {coord_mode!r}")

    left, right = min(px1, px2), max(px1, px2)
    top, bottom = min(py1, py2), max(py1, py2)
    if right - left < 4 or bottom - top < 4:
        raise ValueError(f"裁剪区域过小: ({left}, {top}) -> ({right}, {bottom})")

    cropped = img.crop((left, top, right, bottom))
    if scale > 1.01:
        new_size = (int(round(cropped.width * scale)), int(round(cropped.height * scale)))
        cropped = cropped.resize(new_size, Image.Resampling.LANCZOS)
    return cropped


def overlay_coordinate_grid(
    img: Image.Image,
    step: int = 100,
    coord_mode: str = "norm",
) -> Image.Image:
    """在图片副本上叠加高对比度坐标参考网格（默认 0..1000 归一化坐标系）。

    帮助视觉大模型将屏幕元素位置精确换算为 click/move 坐标。
    """
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    w, h = base.size

    major_color = (0, 255, 180, 145)
    minor_color = (0, 255, 180, 55)
    label_bg = (0, 0, 0, 195)
    label_fg = (255, 240, 80, 255)

    if coord_mode.lower() == "norm":
        # 次级 50 刻度线
        minor = max(25, step // 2)
        for v in range(minor, 1000, minor):
            if v % step == 0:
                continue
            px = int(round(v * w / 1000.0))
            py = int(round(v * h / 1000.0))
            draw.line([(px, 0), (px, h)], fill=minor_color, width=1)
            draw.line([(0, py), (w, py)], fill=minor_color, width=1)

        # 主刻度线与标签
        for v in range(step, 1000, step):
            px = int(round(v * w / 1000.0))
            py = int(round(v * h / 1000.0))
            draw.line([(px, 0), (px, h)], fill=major_color, width=1)
            draw.line([(0, py), (w, py)], fill=major_color, width=1)

            x_text = str(v)
            draw.rectangle([px + 2, 2, px + 30, 16], fill=label_bg)
            draw.text((px + 4, 3), x_text, fill=label_fg)
            draw.rectangle([px + 2, h - 16, px + 30, h - 2], fill=label_bg)
            draw.text((px + 4, h - 15), x_text, fill=label_fg)

            y_text = str(v)
            draw.rectangle([2, py + 2, 30, py + 16], fill=label_bg)
            draw.text((4, py + 3), y_text, fill=label_fg)
            draw.rectangle([w - 30, py + 2, w - 2, py + 16], fill=label_bg)
            draw.text((w - 28, py + 3), y_text, fill=label_fg)

        banner = f"GRID: NORM 0..1000 | SRC {w}x{h}"
    else:
        px_step = max(50, step)
        for px in range(px_step, w, px_step):
            draw.line([(px, 0), (px, h)], fill=major_color, width=1)
            draw.rectangle([px + 2, 2, px + 38, 16], fill=label_bg)
            draw.text((px + 4, 3), str(px), fill=label_fg)
        for py in range(px_step, h, px_step):
            draw.line([(0, py), (w, py)], fill=major_color, width=1)
            draw.rectangle([2, py + 2, 38, py + 16], fill=label_bg)
            draw.text((4, py + 3), str(py), fill=label_fg)
        banner = f"GRID: PIXEL {w}x{h}"

    draw.rectangle([4, 4, 4 + len(banner) * 7 + 8, 22], fill=(0, 0, 0, 215))
    draw.text((8, 7), banner, fill=(0, 255, 180, 255))

    return Image.alpha_composite(base, overlay).convert("RGB")


def save_image(img: Image.Image, path: Path, quality: int = 88) -> Path:
    """保存图片到指定路径（自动创建父目录）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if suffix in (".jpg", ".jpeg"):
        img.save(path, format="JPEG", quality=quality, optimize=True)
    else:
        img.save(path, format="PNG")
    return path
