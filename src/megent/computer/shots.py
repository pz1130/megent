"""截图缩放、坐标换算、画红框、局部裁剪与转成模型图片块（设计 §5.1、§5.8）。"""
from __future__ import annotations

import base64
import io

from agentscope.message import Base64Source, DataBlock
from PIL import Image, ImageDraw

from megent.computer.api import Shot
from megent.harness.limits import COMPUTER_CROP_PX, COMPUTER_SCREENSHOT_MAX_W


def to_model(shot: Shot, max_w: int = COMPUTER_SCREENSHOT_MAX_W) -> tuple[Shot, float]:
    """把截屏等比缩放到宽 <= max_w；返回 (新 Shot, k)，k 为模型图 1 像素对应的屏幕点数。"""
    points_w = shot.width / shot.scale
    if shot.width <= max_w:
        k = points_w / shot.width
        return shot, k

    new_w = max_w
    new_h = max(1, round(shot.height * max_w / shot.width))
    im = Image.open(io.BytesIO(shot.png))
    resized = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    resized.save(buf, format="PNG")
    new_scale = new_w / points_w
    k = points_w / new_w
    return Shot(
        png=buf.getvalue(),
        width=new_w,
        height=new_h,
        scale=new_scale,
        origin_x=shot.origin_x,
        origin_y=shot.origin_y,
    ), k


def model_to_screen(x: int, y: int, shot: Shot, k: float) -> tuple[int, int]:
    """模型图像素坐标 → 屏幕点坐标。"""
    return round(shot.origin_x + x * k), round(shot.origin_y + y * k)


def screen_to_model(x: int, y: int, shot: Shot, k: float) -> tuple[int, int]:
    """屏幕点坐标 → 模型图像素坐标。"""
    return round((x - shot.origin_x) / k), round((y - shot.origin_y) / k)


def draw_box(shot: Shot, box: tuple[int, int, int, int]) -> bytes:
    """按屏幕点矩形 (x, y, w, h) 在截屏上画 4 像素红框，返回 PNG。"""
    bx, by, bw, bh = box
    im = Image.open(io.BytesIO(shot.png)).convert("RGB")
    x0 = max(0, min(im.width - 1, round((bx - shot.origin_x) * shot.scale)))
    y0 = max(0, min(im.height - 1, round((by - shot.origin_y) * shot.scale)))
    x1 = max(x0 + 1, min(im.width - 1, round((bx + bw - shot.origin_x) * shot.scale)))
    y1 = max(y0 + 1, min(im.height - 1, round((by + bh - shot.origin_y) * shot.scale)))
    ImageDraw.Draw(im).rectangle((x0, y0, x1, y1), outline=(220, 38, 38), width=4)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def crop(shot: Shot, cx: int, cy: int, size_pt: int = COMPUTER_CROP_PX) -> bytes:
    """以屏幕点 (cx, cy) 为中心裁剪 size_pt×size_pt 点范围，返回 PNG。"""
    im = Image.open(io.BytesIO(shot.png)).convert("RGB")
    half = max(1, round(size_pt * shot.scale / 2))
    px_cx = round((cx - shot.origin_x) * shot.scale)
    px_cy = round((cy - shot.origin_y) * shot.scale)
    x0 = max(0, min(im.width - 1, px_cx - half))
    y0 = max(0, min(im.height - 1, px_cy - half))
    x1 = max(x0 + 1, min(im.width, px_cx + half))
    y1 = max(y0 + 1, min(im.height, px_cy + half))
    buf = io.BytesIO()
    im.crop((x0, y0, x1, y1)).save(buf, format="PNG")
    return buf.getvalue()


def image_block(png: bytes) -> DataBlock:
    """把 PNG 字节转成交给视觉模型的 DataBlock。"""
    return DataBlock(
        source=Base64Source(
            media_type="image/png",
            data=base64.b64encode(png).decode("ascii"),
        )
    )
