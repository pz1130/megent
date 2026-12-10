# tests/computer/test_shots.py
import io

from PIL import Image

from megent.computer.api import Shot
from megent.computer.shots import crop, draw_box, image_block, model_to_screen, screen_to_model, to_model
from tests.computer.fakes import png_of


def test_scale_and_coordinates():
    shot = Shot(png_of(2880, 1800), 2880, 1800, 2.0, 0, 0)  # 1440×900 点的屏幕
    small, k = to_model(shot)
    assert (small.width, small.height) == (1280, 800) and abs(k - 1440 / 1280) < 1e-9
    assert model_to_screen(640, 400, shot, k) == (720, 450)
    assert screen_to_model(720, 450, shot, k) == (640, 400)
    off = Shot(png_of(1000, 800), 1000, 800, 2.0, 100, 50)  # 只截了一个窗口
    s2, k2 = to_model(off)
    assert (s2.width, k2) == (1000, 0.5) and model_to_screen(0, 0, off, k2) == (100, 50)


def test_draw_box_crop_and_image_block():
    shot = Shot(png_of(800, 600, (255, 255, 255)), 800, 600, 2.0, 100, 50)
    boxed = draw_box(shot, (120, 70, 40, 20))
    im = Image.open(io.BytesIO(boxed))
    assert im.size == (800, 600)
    # 框线在 (40, 40) 附近是红色
    r, g, b = im.getpixel((40, 40))
    assert r > 180 and g < 80 and b < 80
    cropped = crop(shot, 200, 150, size_pt=100)
    cim = Image.open(io.BytesIO(cropped))
    assert cim.size == (200, 200)
    blk = image_block(boxed)
    assert blk.type == "data" and blk.source.media_type == "image/png"
