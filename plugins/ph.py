"""
插件: ph —— 北京时间整点自动更换头像（双风格）

用法:
  #ph        —— 切换开关（开启/关闭）
  #ph on     —— 开启（立即换为当前风格头像）
  #ph off    —— 关闭
  #ph now    —— 立即更换一次（不受开关影响）
  #ph a      —— 切换到 A 风格（十二时辰，2小时一换）并立即应用
  #ph b      —— 切换到 B 风格（随机渐变光晕，1小时一换）并立即应用
  #ph c      —— 切换到 C 风格（液态玻璃泡泡碰撞，1小时一换）并立即应用

风格说明:
  A: 十二时辰国风头像，每2小时随时辰切换
  B: 随机渐变光晕（类似相机镜头光斑），每1小时自动随机生成
  C: 苹果液态玻璃泡泡——几枚玻璃泡互相咬合折射，底下三团颜色加色相撞，
     全图无文字，每1小时按小时数换一套配色/布局
"""
import asyncio
import functools
import io
import json
import logging
import math
import random as _random
import re
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

from telethon import events
from telethon.errors import FloodWaitError
from telethon.tl.functions.photos import UploadProfilePhotoRequest, DeletePhotosRequest
from telethon.tl.types import InputPhoto

from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

_STATE_FILE      = Path("data/ph_state.json")
_TZ_BEIJING      = timezone(timedelta(hours=8))
_FONT_CACHE_DIR  = Path.home() / ".cache" / "tgbot-fonts"
_FONT_CACHE_PATH = _FONT_CACHE_DIR / "NotoSansSC-Regular.otf"

# ═══════════════════════════════════════════════════════════════
#  风格 A：十二时辰数据
# ═══════════════════════════════════════════════════════════════

_SHICHEN = [
    ("子时", "鼠", "23:00-01:00", (  8, 12,  45), (165, 195, 255), (105, 140, 215), "stars",   "夜半精灵"),
    ("丑时", "牛", "01:00-03:00", (  5,  8,  35), (195, 215, 255), (130, 155, 215), "moon",    "夜深人静"),
    ("寅时", "虎", "03:00-05:00", ( 18, 10,  42), (210, 165, 255), (155, 110, 210), "dawn",    "破晓之声"),
    ("卯时", "兔", "05:00-07:00", (185, 75,  20), (255, 238, 185), (235, 200, 125), "sunrise", "旭日东升"),
    ("辰时", "龙", "07:00-09:00", ( 28, 88, 168), (210, 245, 255), (155, 208, 248), "morning", "朝气满满"),
    ("巳时", "蛇", "09:00-11:00", ( 18,118, 185), (242, 255, 255), (175, 235, 252), "sunny",   "午前能量"),
    ("午时", "马", "11:00-13:00", (190,145,  10), (255, 250, 195), (235, 215, 128), "blazing", "正午高阳"),
    ("未时", "羊", "13:00-15:00", (165,102,  14), (255, 245, 175), (228, 198, 105), "lazy",    "午后闲情"),
    ("申时", "猴", "15:00-17:00", (150, 82,  22), (255, 232, 150), (215, 175,  85), "sunset",  "黄昏来临"),
    ("酉时", "鸡", "17:00-19:00", (170, 42,  10), (255, 212, 158), (228, 158,  88), "dusk",    "霞光满天"),
    ("戌时", "狗", "19:00-21:00", ( 65, 20,  68), (255, 192, 212), (210, 138, 165), "night",   "暮色沉沉"),
    ("亥时", "猪", "21:00-23:00", ( 14, 14,  50), (188, 188, 255), (128, 128, 205), "sleep",   "夜梦安宁"),
]


def _get_shichen_index(hour: int) -> int:
    return ((hour + 1) // 2) % 12


# 系统 CJK 字体候选（_find_font 与 _ensure_font 共用一份）
_SYSTEM_FONTS = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/wqy-microhei/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
)


@functools.lru_cache(maxsize=16)
def _find_font(size: int):
    """按字号缓存字体对象，避免每次渲染都把候选路径挨个试一遍。"""
    try:
        from PIL import ImageFont
    except ImportError:
        return None
    for path in (str(_FONT_CACHE_PATH), *_SYSTEM_FONTS):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _draw_text_centered(draw, y: int, text: str, font, color, canvas_w: int):
    if font is None:
        return
    if hasattr(font, "getbbox"):
        bbox = font.getbbox(text)
        tw = bbox[2] - bbox[0]
        ty = y - bbox[1]
    else:
        tw = len(text) * (font.size if hasattr(font, "size") else 20)
        ty = y
    draw.text(((canvas_w - tw) // 2, ty), text, font=font, fill=color)


def _draw_crescent(draw, cx, cy, r, moon_color, bg_color):
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=moon_color)
    ox, oy = int(r * 0.42), int(r * 0.04)
    ir = int(r * 0.80)
    draw.ellipse([cx - ir + ox, cy - ir - oy, cx + ir + ox, cy + ir - oy], fill=bg_color)


def _draw_decoration(draw, deco: str, bg, fg, fg2, W: int, H: int):
    rng = _random.Random(deco)

    if deco == "stars":
        for _ in range(62):
            x, y = rng.randint(32, W-32), rng.randint(32, H-32)
            r = rng.choice([1, 1, 1, 2, 2, 3])
            a = rng.randint(145, 255)
            draw.ellipse([x-r, y-r, x+r, y+r], fill=(a, a, min(255, a+20)))
        _draw_crescent(draw, 388, 70, 44, (205, 225, 255), bg)

    elif deco == "moon":
        for _ in range(25):
            x, y = rng.randint(32, W-32), rng.randint(32, H-32)
            r = rng.choice([1, 1, 2])
            draw.ellipse([x-r, y-r, x+r, y+r], fill=(160, 175, 220))
        _draw_crescent(draw, 372, 66, 54, (218, 235, 255), bg)

    elif deco == "dawn":
        for i in range(8):
            alpha = int(55 * (1 - i/8))
            c = (min(255, bg[0]+alpha), min(255, bg[1]+alpha//3), min(255, bg[2]+alpha//2))
            draw.line([(35, H-90-i*20), (W-35, H-90-i*20)], fill=c, width=2)
        for _ in range(15):
            x, y = rng.randint(32, W-32), rng.randint(32, H//2)
            draw.ellipse([x-1, y-1, x+1, y+1], fill=(188, 162, 238))

    elif deco == "sunrise":
        sx, sy = W//2, H + 50
        for angle in range(15, 166, 13):
            rad = math.radians(angle)
            x2 = sx + int(508*math.cos(rad))
            y2 = sy - int(508*math.sin(rad))
            c = tuple(min(255, v+35) for v in bg)
            draw.line([(sx, sy), (x2, y2)], fill=c, width=2)
        draw.ellipse([W//2-55, H-92, W//2+55, H-2], fill=(255, 200, 88))

    elif deco == "morning":
        sx, sy = W//2, H + 22
        for angle in range(22, 158, 10):
            rad = math.radians(angle)
            x2 = sx + int(462*math.cos(rad))
            y2 = sy - int(462*math.sin(rad))
            c = tuple(min(255, v+25) for v in bg)
            draw.line([(sx, sy), (x2, y2)], fill=c, width=3)
        draw.ellipse([W//2-44, H-74, W//2+44, H-2], fill=(248, 222, 115))

    elif deco == "sunny":
        sx, sy = W//2, 80
        for angle in range(0, 360, 22):
            rad = math.radians(angle)
            draw.line([(sx+int(46*math.cos(rad)), sy+int(46*math.sin(rad))),
                       (sx+int(80*math.cos(rad)), sy+int(80*math.sin(rad)))],
                      fill=(255, 245, 140), width=3)
        draw.ellipse([sx-36, sy-36, sx+36, sy+36], fill=(255, 235, 70))

    elif deco == "blazing":
        sx, sy = W//2, 76
        for r_off in range(105, 38, -10):
            lgt = int((r_off - 38) / 67 * 48)
            c = tuple(min(255, v+lgt) for v in bg)
            draw.ellipse([sx-r_off, sy-r_off, sx+r_off, sy+r_off], fill=c)
        for angle in range(0, 360, 16):
            rad = math.radians(angle)
            draw.line([(sx+int(50*math.cos(rad)), sy+int(50*math.sin(rad))),
                       (sx+int(108*math.cos(rad)), sy+int(108*math.sin(rad)))],
                      fill=(255, 248, 100), width=5)
        draw.ellipse([sx-40, sy-40, sx+40, sy+40], fill=(255, 242, 45))

    elif deco == "lazy":
        def _cloud(cx2, cy2, sz):
            cf = tuple(min(255, v+58) for v in bg)
            for dx, dy, r in [(-sz, 5, sz), (0, -sz//2, int(sz*0.78)),
                               (sz, 5, sz), (0, sz//3, sz//2)]:
                draw.ellipse([cx2+dx-r, cy2+dy-r, cx2+dx+r, cy2+dy+r], fill=cf)
        _cloud(122, 85, 38); _cloud(388, 108, 30); _cloud(255, 58, 22)

    elif deco == "sunset":
        sx, sy = W//2, H - 52
        for angle in range(12, 169, 13):
            rad = math.radians(angle)
            x2 = sx + int(492*math.cos(rad))
            y2 = sy - int(492*math.sin(rad))
            c = tuple(min(255, v+30) for v in bg)
            draw.line([(sx, sy), (x2, y2)], fill=c, width=2)
        draw.ellipse([sx-50, sy-50, sx+50, sy+50], fill=(255, 145, 42))

    elif deco == "dusk":
        cloud_colors = [(255, 122, 58), (255, 165, 78), (220, 90, 48)]
        for i, cc in enumerate(cloud_colors):
            y0 = 52 + i*40
            for _ in range(3):
                x0 = rng.randint(15, 180); cw = rng.randint(72, 172); ch = rng.randint(12, 24)
                cf = tuple(min(255, v+45) for v in cc)
                draw.ellipse([x0, y0, x0+cw, y0+ch], fill=cf)
                x0b = rng.randint(252, 358); cw2 = rng.randint(72, 142)
                draw.ellipse([x0b, y0+4, x0b+cw2, y0+ch+4], fill=cf)

    elif deco == "night":
        for _ in range(20):
            x, y = rng.randint(32, W-32), rng.randint(32, H//2+28)
            r = rng.choice([1, 1, 2])
            draw.ellipse([x-r, y-r, x+r, y+r], fill=(192, 202, 235))
        _draw_crescent(draw, 365, 66, 42, (238, 228, 255), bg)

    elif deco == "sleep":
        for _ in range(48):
            x, y = rng.randint(32, W-32), rng.randint(32, H-32)
            r = rng.choice([1, 1, 2, 2, 3])
            draw.ellipse([x-r, y-r, x+r, y+r], fill=(175, 180, 228))
        for zx, zy, zs, zw in [(348, 115, 24, 3), (386, 80, 16, 2), (416, 100, 12, 2)]:
            zc = (202, 202, 242)
            draw.line([(zx, zy), (zx+zs, zy)], fill=zc, width=zw)
            draw.line([(zx+zs, zy), (zx, zy+zs)], fill=zc, width=zw)
            draw.line([(zx, zy+zs), (zx+zs, zy+zs)], fill=zc, width=zw)


def _render_avatar_a(shichen_idx: int) -> bytes:
    """风格 A：十二时辰国风头像，512×512 PNG。"""
    from PIL import Image, ImageDraw

    name, animal, time_range, bg, fg, fg2, deco, subtitle = _SHICHEN[shichen_idx]
    W = H = 512

    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)
    cx, cy = W // 2, H // 2
    for r in range(232, 0, -4):
        light = int(50 * (1 - r / 232))
        c = tuple(min(255, v + light) for v in bg)
        draw.ellipse([cx-r, cy-r, cx+r, cy+r], fill=c)

    _draw_decoration(draw, deco, bg, fg, fg2, W, H)

    ring = tuple(min(255, v + 72) for v in bg)
    draw.ellipse([20, 20, W-20, H-20], outline=ring, width=3)
    draw.ellipse([30, 30, W-30, H-30], outline=ring, width=1)

    font_big  = _find_font(218)
    font_name = _find_font(52)
    font_sub  = _find_font(28)
    font_time = _find_font(22)

    if font_big:
        if hasattr(font_big, "getbbox"):
            bbox = font_big.getbbox(animal)
            tw, th = bbox[2]-bbox[0], bbox[3]-bbox[1]
            tx = (W - tw) // 2 - bbox[0]
            ty = (H - th) // 2 - 50 - bbox[1]
        else:
            tx, ty = W//2 - 110, H//2 - 165
        draw.text((tx, ty), animal, font=font_big, fill=fg)

    _draw_text_centered(draw, H - 140, name,      font_name, fg,  W)
    _draw_text_centered(draw, H -  88, subtitle,  font_sub,  fg2, W)
    _draw_text_centered(draw, H -  50, time_range, font_time, fg2, W)

    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# ═══════════════════════════════════════════════════════════════
#  风格 B：单锚点彩虹弧渐变 + 磨砂颗粒（每小时不同）
#
#  核心逻辑：从画布角落外一个点出发，以距离为轴做径向色带渐变，
#  最终效果类似参考图：多条彩色弧带从角落扫入，背景接近白色。
# ═══════════════════════════════════════════════════════════════

# 调色盘：颜色从"近端（角落处）"到"远端（画布对角）"排列，尾部渐变到白
# 每条颜色是一个高饱和色，相邻色之间自然过渡
_B_PALETTES = [
    # 红→粉→紫→蓝（参考图风格）
    [(230,  10,  40), (240,  20, 140), (160,  20, 230), (100, 140, 255)],
    # 橙→黄→绿→青
    [(255,  80,  10), (240, 200,   0), ( 60, 210,  60), (  0, 200, 200)],
    # 青→蓝→紫→品红
    [(  0, 210, 230), ( 30,  80, 240), (130,  20, 230), (230,  20, 160)],
    # 橙→品红→紫→蓝紫
    [(255, 100,  10), (230,  20, 130), (150,  10, 230), ( 80, 100, 255)],
    # 黄绿→绿→青→蓝
    [(180, 230,   0), ( 20, 210,  80), (  0, 190, 210), ( 40,  80, 240)],
    # 红→橙→黄→绿
    [(220,  10,  30), (255, 110,   0), (230, 210,   0), ( 50, 200,  80)],
    # 品红→粉→橙→黄
    [(220,   0, 160), (255,  60, 120), (255, 140,  30), (240, 220,   0)],
    # 蓝→青→绿→黄绿
    [( 20,  60, 230), (  0, 180, 230), (  0, 210, 120), (140, 230,  20)],
    # 深紫→紫→粉→橙
    [(100,   0, 200), (200,  20, 200), (255,  80, 130), (255, 160,  40)],
    # 青绿→蓝→紫→红
    [(  0, 200, 160), ( 20, 100, 240), (160,  10, 240), (230,  10,  60)],
    # 金→橙红→品红→紫
    [(240, 190,   0), (240,  60,  20), (200,   0, 140), (120,  10, 220)],
    # 霓虹绿→青→蓝→品
    [( 20, 230,  80), (  0, 200, 200), ( 40,  80, 240), (220,   0, 200)],
]


def _render_avatar_b(seed: int) -> bytes:
    """
    风格 B：单锚点彩虹弧渐变磨砂头像，512×512 PNG。
    seed = 北京时间 epoch_hours。
    """
    from PIL import Image, ImageChops, ImageDraw, ImageFilter

    rng = _random.Random(seed)
    W = H = 512
    WHITE = (255, 255, 255)

    # ── 1. 选调色盘，颜色轻微微扰 ───────────────────────────────────
    colors_base = rng.choice(_B_PALETTES)

    def jitter(c, d=12):
        return tuple(max(0, min(255, v + rng.randint(-d, d))) for v in c)

    colors = [jitter(c) for c in colors_base]
    # 尾部追加白色，让最远处自然淡出
    colors.append(WHITE)

    # ── 2. 随机选锚点（4个角落偏外）────────────────────────────────
    # 角落偏移量：让锚点在画布外 10-30%
    off = int(W * rng.uniform(0.08, 0.28))
    corner_choices = [
        (-off,       -off      ),   # 左上
        (W + off,    -off      ),   # 右上
        (-off,       H + off   ),   # 左下
        (W + off,    H + off   ),   # 右下
    ]
    cx, cy = rng.choice(corner_choices)

    # 对角方向的最远距离（锚点到对角的距离）
    far_x = (W - cx) if cx < W // 2 else -cx
    far_y = (H - cy) if cy < H // 2 else -cy
    max_r  = int(math.sqrt(far_x ** 2 + far_y ** 2)) + 30

    # ── 3. 同心椭圆径向渐变（从外到内绘制，内层覆盖外层）───────────
    img  = Image.new("RGB", (W, H), WHITE)
    draw = ImageDraw.Draw(img)

    # 椭圆轻微形变，增加自然感
    squeeze = rng.uniform(0.82, 1.0)  # y 方向压缩比
    angle_skew = rng.uniform(-0.12, 0.12)  # x 轴轻微平移偏斜（单位：max_r）

    n_steps = 80   # 步数越多，渐变越平滑
    n_colors = len(colors)  # 含尾部白色

    for s in range(n_steps, 0, -1):
        t = s / n_steps        # 1.0 = 最内（近角落），0.0 = 最外（白色）

        # 当前半径
        r = int(max_r * t)

        # t 映射到颜色索引（0→白, 1→colors[0]）
        # 颜色从 colors[0]（内）→ ... → colors[-1]=WHITE（外）
        # 所以 t=1 → 颜色索引 0，t=0 → 颜色索引 n_colors-1（白）
        ci_f = (1.0 - t) * (n_colors - 1)
        ci   = int(ci_f)
        frac = ci_f - ci
        ci   = min(ci, n_colors - 2)
        c1, c2 = colors[ci], colors[ci + 1]
        blend = tuple(int(c1[j] * (1 - frac) + c2[j] * frac) for j in range(3))

        # 椭圆中心随 t 轻微偏移（制造色带非正圆、更自然的弧感）
        skew_x = int(angle_skew * r)
        ry     = int(r * squeeze)
        ex, ey = cx + skew_x, cy

        draw.ellipse([ex - r, ey - ry, ex + r, ey + ry], fill=blend)

    # ── 4. 大半径模糊（核心：让色带柔和衔接，产生散焦感）─────────────
    blur_r = rng.randint(55, 95)
    img = img.filter(ImageFilter.GaussianBlur(radius=blur_r))

    # ── 5. 整体提亮（与旧版画面一致）─────────────────────────────
    # 旧版在全白底上画白圆再模糊，结果仍是纯白图，等价于整体和白色混合。
    # 这里直接混白，省掉一次大半径模糊；rng 调用顺序保持不变。
    rng.randint(100, 200); rng.randint(60, 100)
    img = Image.blend(img, Image.new("RGB", (W, H), WHITE),
                      alpha=rng.uniform(0.20, 0.38))

    # ── 6. 磨砂颗粒纹理（全部交给 Pillow 的 C 实现，不再逐像素 Python 循环）──
    gs = rng.randint(18, 26)
    noise = Image.frombytes("L", (W, H), rng.randbytes(W * H))
    grain = noise.point(lambda v: 128 - gs + (v * (2 * gs + 1)) // 256)   # → 128±gs
    grain = grain.filter(ImageFilter.GaussianBlur(radius=rng.uniform(1.5, 2.5)))
    fa = rng.uniform(0.14, 0.20)   # 可见度适中，不盖色
    # 每像素 delta = (gn-128)*fa，三通道同加：add(img, g, offset=-128)
    grain = grain.point(lambda v: max(0, min(255, int(round(128 + (v - 128) * fa)))))
    img = ImageChops.add(img, Image.merge("RGB", (grain, grain, grain)), 1.0, -128)

    # ── 7. 收尾极轻模糊，颗粒与色带融合 ───────────────────────────
    img = img.filter(ImageFilter.GaussianBlur(radius=0.4))

    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()



# ═══════════════════════════════════════════════════════════════
#  风格 C：液态玻璃泡泡碰撞（Apple Liquid Glass），每小时一换
#
#  做法：
#    · 底图 = 纵向渐变 + 三团高饱和色团做"加色混合"撞在一起
#    · 3~5 枚玻璃泡环形排布必然互相咬合，每枚都从"已画好的画面"里
#      取样折射 —— 所以后排的泡会透过前排的泡被压弯，才有碰撞感
#    · 每颗泡：径向折射(边缘强压缩) + 轻微色散 + 菲涅尔边环 +
#      左上柔光斑 + 底部透光焦点 + 背光侧压暗 + 抗锯齿覆盖率混合
#    · 无任何文字，seed = 北京时间 epoch 小时数
# ═══════════════════════════════════════════════════════════════

# (顶部底色, 底部底色, [三种撞击色]) —— iOS 系统色系
_C_PALETTES = [
    ((18, 24, 52), (44, 26, 72), [(255, 45, 85), (255, 159, 10), (94, 92, 230)]),   # 夜蓝
    ((28, 14, 58), (56, 22, 78), [(191, 90, 242), (10, 132, 255), (255, 55, 95)]),  # 紫玻璃
    ((10, 38, 50), (14, 62, 64), [(48, 209, 88), (10, 132, 255), (255, 214, 10)]),  # 冷青
    ((52, 20, 24), (74, 34, 26), [(255, 105, 97), (255, 179, 64), (175, 82, 222)]), # 暖霞
    ((14, 28, 46), (24, 52, 84), [(100, 210, 255), (94, 92, 230), (255, 55, 95)]),  # 晨蓝
    ((36, 18, 42), (58, 24, 58), [(255, 214, 10), (255, 105, 97), (191, 90, 242)]), # 蜜桃
    ((18, 34, 30), (26, 58, 58), [(48, 209, 88), (100, 210, 255), (255, 214, 10)]), # 青柠
    ((42, 14, 46), (68, 20, 58), [(255, 55, 95), (191, 90, 242), (10, 132, 255)]),  # 品紫
    ((10, 24, 38), (20, 44, 68), [(10, 132, 255), (100, 210, 255), (48, 209, 88)]), # 深蓝绿
    ((48, 24, 16), (76, 40, 22), [(255, 159, 10), (255, 214, 10), (255, 69, 58)]),  # 落日
    ((22, 18, 48), (38, 30, 76), [(94, 92, 230), (191, 90, 242), (100, 210, 255)]), # 星紫
    ((16, 30, 40), (30, 52, 62), [(255, 214, 10), (48, 209, 88), (100, 210, 255)]), # 极光
]

_C_SIZE = 512


def _c_lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _c_radial(size, color, power=2.0, gain=1.0):
    """软径向光团：小画布生成后放大，天然无环带。"""
    from PIL import Image
    n = 56
    c = n / 2.0
    px = []
    for j in range(n):
        dy = (j + 0.5 - c) / c
        for i in range(n):
            dx = (i + 0.5 - c) / c
            d = math.hypot(dx, dy)
            v = 0.0 if d >= 1.0 else (1.0 - d) ** power
            px.append((int(color[0] * v * gain),
                       int(color[1] * v * gain),
                       int(color[2] * v * gain)))
    im = Image.new("RGB", (n, n))
    im.putdata(px)
    return im.resize((size, size), Image.BILINEAR)


def _c_vignette():
    from PIL import Image
    n = 72
    px = []
    for j in range(n):
        dy = (j + 0.5) / n * 2 - 1
        for i in range(n):
            dx = (i + 0.5) / n * 2 - 1
            d = min(1.0, math.hypot(dx, dy) / 1.16)
            g = int(255 * (1.0 - 0.26 * d ** 2.1))
            px.append((g, g, g))
    im = Image.new("RGB", (n, n))
    im.putdata(px)
    return im.resize((_C_SIZE, _C_SIZE), Image.BILINEAR)


_C_VIGNETTE = None


def _c_background(rng, pal):
    """纵向渐变底 + 三团高饱和色团加色相撞。"""
    from PIL import Image, ImageFilter, ImageChops
    global _C_VIGNETTE
    W = H = _C_SIZE
    top, bot, cols = pal

    strip = Image.new("RGB", (1, H))
    strip.putdata([_c_lerp(top, bot, y / (H - 1)) for y in range(H)])
    bg = strip.resize((W, H), Image.BILINEAR)

    a0 = rng.uniform(0, math.tau)
    for i, c in enumerate(cols):
        a = a0 + i * math.tau / 3 + rng.uniform(-0.5, 0.5)
        dist = rng.uniform(0.12, 0.28) * W
        cx = W / 2 + math.cos(a) * dist
        cy = H / 2 + math.sin(a) * dist
        size = int(W * rng.uniform(0.85, 1.25))
        layer = Image.new("RGB", (W, H), (0, 0, 0))
        blob = _c_radial(size, c, power=rng.uniform(2.6, 3.4),
                         gain=rng.uniform(1.25, 1.6))
        layer.paste(blob, (int(cx - size / 2), int(cy - size / 2)))
        bg = ImageChops.add(bg, layer)

    bg = bg.filter(ImageFilter.GaussianBlur(radius=rng.uniform(2.0, 3.5)))
    if _C_VIGNETTE is None:
        _C_VIGNETTE = _c_vignette()
    return ImageChops.multiply(bg, _C_VIGNETTE)


def _c_shadow(canvas, cx, cy, R, off, alpha):
    """泡底柔影，让玻璃浮起来。"""
    from PIL import Image, ImageDraw, ImageFilter
    W = H = _C_SIZE
    m = Image.new("L", (W, H), 0)
    ImageDraw.Draw(m).ellipse([cx - R * 0.88, cy - R * 0.80 + off,
                               cx + R * 0.88, cy + R * 0.80 + off], fill=alpha)
    m = m.filter(ImageFilter.GaussianBlur(radius=R * 0.20))
    canvas.paste((0, 0, 0), (0, 0), m)


def _c_bubble(canvas, cx, cy, R, lx, ly, rng):
    """在 canvas 上画一枚折射玻璃泡（就地修改）。lx/ly = 光照方向单位向量。"""
    from PIL import Image
    W = H = _C_SIZE
    k = rng.uniform(2.05, 2.55)          # 折射强度：越大边缘压缩越狠
    kr, kb = k * 1.04, k * 0.96          # R/B 轻微色散
    tint = (0.985, 0.998, 1.022)

    LUTN = 512
    lut = [i / (LUTN - 1) for i in range(LUTN)]
    lut_g = [u ** (k - 1) for u in lut]
    lut_r = [u ** (kr - 1) for u in lut]
    lut_b = [u ** (kb - 1) for u in lut]

    hx = cx + 0.44 * R * lx
    hy = cy + 0.42 * R * ly
    hsx, hsy = 0.46 * R, 0.30 * R

    x0 = max(0, int(cx - R) - 1)
    y0 = max(0, int(cy - R) - 1)
    x1 = min(W, int(cx + R) + 2)
    y1 = min(H, int(cy + R) + 2)
    bw, bh = x1 - x0, y1 - y0
    if bw <= 0 or bh <= 0:
        return

    sb = canvas.crop((x0, y0, x1, y1)).tobytes()
    out = bytearray(sb)
    invR = 1.0 / R
    R2 = R * R

    for yy in range(bh):
        dy = y0 + yy - cy
        dy2 = dy * dy
        if dy2 > R2:
            continue
        half = math.sqrt(R2 - dy2)
        xa = max(0, int(cx - half) - x0)
        xb = min(bw, int(cx + half) + 1 - x0)
        if xa >= xb:
            continue
        rowoff = yy * bw
        gy = (y0 + yy - hy) / hsy
        gy2 = gy * gy
        for xx in range(xa, xb):
            dx = x0 + xx - cx
            d2 = dx * dx + dy2
            if d2 > R2:
                continue
            u = math.sqrt(d2) * invR

            li = int(u * (LUTN - 1))
            sg, sr, sbb = lut_g[li], lut_r[li], lut_b[li]
            sxi = xx + int(dx * (sg - 1.0))
            syi = yy + int(dy * (sg - 1.0))
            if sxi < 0: sxi = 0
            elif sxi >= bw: sxi = bw - 1
            if syi < 0: syi = 0
            elif syi >= bh: syi = bh - 1
            p = (syi * bw + sxi) * 3
            g_ch = sb[p + 1]

            if u > 0.45:      # 色散只在边缘区算，省时间
                xr = min(bw - 1, max(0, xx + int(dx * (sr - 1.0))))
                yr = min(bh - 1, max(0, yy + int(dy * (sr - 1.0))))
                xb2 = min(bw - 1, max(0, xx + int(dx * (sbb - 1.0))))
                yb2 = min(bh - 1, max(0, yy + int(dy * (sbb - 1.0))))
                r_ch = sb[(yr * bw + xr) * 3]
                b_ch = sb[(yb2 * bw + xb2) * 3 + 2]
            else:
                r_ch = sb[p]
                b_ch = sb[p + 2]

            e = 1.0 - u
            rim = math.exp(-(e / 0.075) ** 2)                 # 边缘薄亮环
            dot = (dx * lx + dy * ly) * invR
            dot = dot / u if u > 1e-6 else 0.0                # 受光侧权重
            fr = 0.5 + 0.5 * dot                             # 1=迎光 0=背光

            lift = 1.0 + 0.07 * e + 0.05 * (1.0 - u) ** 2    # 中心微亮
            spec = math.exp(-0.5 * (((x0 + xx - hx) / hsx) ** 2 + gy2))
            caustic = 0.0
            if dy > 0:                                       # 底部透光焦点
                caustic = math.exp(-((e / 0.22) ** 2)) * (dy * invR) * 0.55

            add = 255.0 * (rim * (0.12 + 0.88 * fr) * 0.92
                           + spec * 0.50
                           + caustic * 0.30)
            dk = 1.0 - 0.20 * rim * (1.0 - fr)               # 背光侧压暗
            dk *= 1.0 - 0.10 * math.exp(-((e / 0.20) ** 2)) * (1.0 - fr)

            nr = (r_ch * lift * tint[0]) * dk + add
            ng = (g_ch * lift * tint[1]) * dk + add * 0.99
            nb = (b_ch * lift * tint[2]) * dk + add * 1.02

            p0 = (rowoff + xx) * 3
            cov = (e * R) + 0.5                              # 抗锯齿覆盖率
            if cov < 1.0:
                if cov < 0.0:
                    cov = 0.0
                nr = out[p0] + (nr - out[p0]) * cov
                ng = out[p0 + 1] + (ng - out[p0 + 1]) * cov
                nb = out[p0 + 2] + (nb - out[p0 + 2]) * cov

            out[p0] = 255 if nr > 255 else (0 if nr < 0 else int(nr))
            out[p0 + 1] = 255 if ng > 255 else (0 if ng < 0 else int(ng))
            out[p0 + 2] = 255 if nb > 255 else (0 if nb < 0 else int(nb))

    canvas.paste(Image.frombytes("RGB", (bw, bh), bytes(out)), (x0, y0))


def _render_avatar_c(seed: int) -> bytes:
    """风格 C：液态玻璃泡泡碰撞，512×512 PNG。seed = 北京时间 epoch_hours。"""
    W = H = _C_SIZE
    rng = _random.Random(seed)
    img = _c_background(rng, _C_PALETTES[seed % len(_C_PALETTES)])

    ang = rng.uniform(-2.35, -1.75)          # 全图统一光照方向
    lx, ly = math.cos(ang), math.sin(ang)

    n = rng.choice([3, 3, 3, 4])
    base_r = W * rng.uniform(0.155, 0.195)
    ring_d = W * rng.uniform(0.105, 0.135)
    a0 = rng.uniform(0, math.tau)

    bubbles = []
    for i in range(n):
        a = a0 + i * math.tau / n + rng.uniform(-0.28, 0.28)
        d = ring_d * rng.uniform(0.82, 1.20)
        bubbles.append((base_r * rng.uniform(0.80, 1.12),
                        W / 2 + math.cos(a) * d + rng.uniform(-8, 8),
                        H / 2 + math.sin(a) * d + rng.uniform(-8, 8)))
    if rng.random() < 0.55:                  # 偶尔加一枚小卫星泡
        a = a0 + rng.uniform(0, math.tau)
        d = ring_d * rng.uniform(1.35, 1.75)
        bubbles.append((base_r * rng.uniform(0.48, 0.62),
                        W / 2 + math.cos(a) * d, H / 2 + math.sin(a) * d))

    bubbles.sort(key=lambda b: -b[0])        # 大泡在下，小泡压上
    for R, cx, cy in bubbles:
        _c_shadow(img, cx, cy, R, R * 0.10, rng.randint(52, 78))
        _c_bubble(img, cx, cy, R, lx, ly, rng)

    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# ═══════════════════════════════════════════════════════════════
#  字体下载
# ═══════════════════════════════════════════════════════════════

def _download(url: str, dst: Path, timeout: float = 30.0):
    with urllib.request.urlopen(url, timeout=timeout) as r, open(dst, "wb") as f:
        while chunk := r.read(64 * 1024):
            f.write(chunk)


async def _ensure_font():
    """没有可用 CJK 字体时后台下载一份；不阻塞插件启动，带超时。"""
    if _FONT_CACHE_PATH.exists():
        return
    for p in _SYSTEM_FONTS:
        if Path(p).exists():
            logger.info("[ph] 使用系统 CJK 字体: %s", p)
            return
    urls = [
        "https://cdn.jsdelivr.net/gh/googlefonts/noto-cjk@main/Sans/SubsetOTF/SC/NotoSansSC-Regular.otf",
        "https://github.com/googlefonts/noto-cjk/raw/main/Sans/SubsetOTF/SC/NotoSansSC-Regular.otf",
    ]
    loop = asyncio.get_running_loop()
    for url in urls:
        tmp = _FONT_CACHE_PATH.with_suffix(".tmp")
        try:
            logger.info("[ph] 下载字体中: %s", url)
            _FONT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            await loop.run_in_executor(None, _download, url, tmp)
            tmp.replace(_FONT_CACHE_PATH)
            _find_font.cache_clear()          # 让后续渲染用上新字体
            logger.info("[ph] 字体已保存: %s", _FONT_CACHE_PATH)
            return
        except Exception as e:
            logger.warning("[ph] 字体下载失败 (%s): %s", url, e)
            tmp.unlink(missing_ok=True)


# ═══════════════════════════════════════════════════════════════
#  插件主体
# ═══════════════════════════════════════════════════════════════

_MODE_DESC = {
    "a": "十二时辰国风（2小时/次）",
    "b": "随机渐变光晕（1小时/次）",
    "c": "液态玻璃泡泡碰撞（1小时/次）",
}
_RENDERERS = {"a": _render_avatar_a, "b": _render_avatar_b, "c": _render_avatar_c}


def _fmt_wait(secs: float) -> str:
    secs = int(secs)
    if secs >= 3600:
        return f"{secs / 3600:.1f} 小时"
    if secs >= 60:
        return f"{secs // 60} 分钟"
    return f"{secs} 秒"


def _avatar_key(mode: str, now: datetime) -> tuple[str, int]:
    """
    返回 (去重键, 渲染参数)。
    去重键相同 = 画面相同，就不必再上传：A 模式一个时辰内连续两个整点不会重复换图。
    """
    if mode == "a":
        idx = _get_shichen_index(now.hour)
        return f"a:{idx}", idx
    epoch_hours = int(now.timestamp() // 3600)
    return f"{mode}:{epoch_hours}", epoch_hours


class PhPlugin(BasePlugin):
    name        = "ph"
    description = "#ph a/b/c 整点自动更换头像（A=十二时辰 B=随机光晕 C=液态玻璃）"
    version     = "2.2.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._enabled: bool               = False
        self._mode:    str                = "a"        # "a" / "b" / "c"
        self._task:    asyncio.Task | None = None
        self._last_key: str | None        = None       # 上次成功上传的画面
        self._flood_until: float          = 0.0        # FloodWait 解除的 unix 时间
        self._lock = asyncio.Lock()                    # 防止 #ph now 与整点任务同时上传
        self._bg: set[asyncio.Task] = set()            # 持有后台任务引用，防止被 GC

    async def on_startup(self):
        self._load_state()
        self._spawn(_ensure_font())                    # 后台下载字体，不卡启动
        if self._enabled:
            self._start_loop()
        logger.info("[ph] 插件就绪，模式=%s，状态=%s", self._mode, "开启" if self._enabled else "关闭")

    async def on_shutdown(self):
        self._stop_loop()
        for t in list(self._bg):
            t.cancel()

    def _spawn(self, coro):
        t = asyncio.create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return t

    async def _reply_temp(self, chat_id, text: str, delay: float = 6):
        """发一条提示，过几秒自动删除；放后台执行，命令处理器立即返回。"""
        msg = await self.client.send_message(chat_id, text)

        async def _later():
            await asyncio.sleep(delay)
            try:
                await msg.delete()
            except Exception:
                pass

        self._spawn(_later())

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))

        @self.client.on(events.NewMessage(
            outgoing=True,
            pattern=rf"(?i)^{prefix}ph(?:\s+(on|off|now|a|b|c))?$",
        ))
        async def cmd_handler(event):
            try:
                await event.delete()
            except Exception:
                pass

            arg = (event.pattern_match.group(1) or "").lower()

            # ── #ph a / b / c：切换风格 ──────────────────────────────
            if arg in _MODE_DESC:
                self._mode = arg
                self._save_state()
                result = await self._update_avatar(force=True)
                await self._reply_temp(
                    event.chat_id, f"切换到风格 {arg.upper()}：{_MODE_DESC[arg]}\n{result}")
                return

            # ── #ph now：立即换一次 ───────────────────────────────────
            if arg == "now":
                result = await self._update_avatar(force=True)
                await self._reply_temp(event.chat_id, result)
                return

            # ── #ph / #ph on / #ph off：开关 ─────────────────────────
            if arg == "on":
                self._enabled = True
            elif arg == "off":
                self._enabled = False
            else:
                self._enabled = not self._enabled
            self._save_state()

            if self._enabled:
                self._start_loop()
                result = await self._update_avatar(force=True)
                interval = "2小时" if self._mode == "a" else "1小时"
                status = f"自动换头像：已开启（风格 {self._mode.upper()}，每{interval}）\n{result}"
            else:
                self._stop_loop()
                status = "自动换头像：已关闭"
            await self._reply_temp(event.chat_id, status, 5)

    # ── 循环调度 ──────────────────────────────────────────────────────

    def _start_loop(self):
        self._stop_loop()
        self._task = asyncio.create_task(self._schedule_loop())
        logger.info("[ph] 换头像任务已启动（模式=%s）", self._mode)

    def _stop_loop(self):
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _schedule_loop(self):
        """
        每个北京时间整点检查一次；画面没变（A 模式时辰未切换）就跳过，不上传。
        遇到 FloodWait 不再关闭功能，而是等到解除后自动继续。
        """
        while self._enabled:
            now = datetime.now(_TZ_BEIJING)
            secs = 3600 - (now.minute * 60 + now.second) + 1   # +1s 防止落在 59:59.9
            secs = max(secs, self._flood_until - time.time())
            logger.info("[ph] 下次检查在 %s 后", _fmt_wait(secs))
            await asyncio.sleep(secs)
            if self._enabled:
                await self._update_avatar()

    async def _update_avatar(self, force: bool = False) -> str:
        """根据当前模式渲染并上传头像。返回状态文字（直接可发送）。"""
        async with self._lock:
            wait = self._flood_until - time.time()
            if wait > 0:
                return f"头像更换过于频繁，还需等待 {_fmt_wait(wait)}，到点会自动继续"

            now = datetime.now(_TZ_BEIJING)
            key, arg = _avatar_key(self._mode, now)
            if not force and key == self._last_key:
                logger.info("[ph] 画面未变化（%s），跳过本次上传", key)
                return "头像无需更换"

            try:
                loop = asyncio.get_running_loop()
                png_bytes = await loop.run_in_executor(None, _RENDERERS[self._mode], arg)
                logger.info("[ph-%s] 渲染完成 key=%s (%s)", self._mode, key, now.strftime("%H:00"))

                uploaded = await self.client.upload_file(
                    io.BytesIO(png_bytes), file_name="avatar.png")
                res = await self.client(UploadProfilePhotoRequest(file=uploaded))
            except FloodWaitError as e:
                self._flood_until = time.time() + e.seconds
                self._save_state()
                msg = f"头像更换过于频繁，需等待 {_fmt_wait(e.seconds)}，到点会自动继续"
                logger.warning("[ph] %s", msg)
                return msg
            except Exception as e:
                logger.warning("[ph] 更新头像失败: %s", e)
                return f"头像更换失败：{e}"

            self._last_key = key
            self._save_state()
            await self._delete_old_photos(getattr(res.photo, "id", None))
            return "头像已更换"

    async def _delete_old_photos(self, keep_id: int | None):
        """删除除刚上传那张之外的所有头像（分 50 张一批）。"""
        try:
            photos = await self.client.get_profile_photos("me")
            old = [p for p in photos if p.id != keep_id] if keep_id else list(photos[1:])
            for i in range(0, len(old), 50):
                await self.client(DeletePhotosRequest(id=[
                    InputPhoto(id=p.id, access_hash=p.access_hash,
                               file_reference=p.file_reference)
                    for p in old[i:i + 50]
                ]))
            if old:
                logger.info("[ph] 已清理 %d 张旧头像", len(old))
        except Exception as e:
            logger.warning("[ph] 清理旧头像失败: %s", e)

    # ── 状态持久化 ────────────────────────────────────────────────────

    def _save_state(self):
        try:
            _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = _STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "enabled":     self._enabled,
                "mode":        self._mode,
                "last_key":    self._last_key,
                "flood_until": self._flood_until,
            }))
            tmp.replace(_STATE_FILE)                   # 原子写，断电不会写坏
        except Exception as e:
            logger.warning("[ph] 保存状态失败: %s", e)

    def _load_state(self):
        try:
            if _STATE_FILE.exists():
                data = json.loads(_STATE_FILE.read_text())
                self._enabled     = bool(data.get("enabled", False))
                mode              = data.get("mode", "a")
                self._mode        = mode if mode in _MODE_DESC else "a"
                self._last_key    = data.get("last_key")
                self._flood_until = float(data.get("flood_until", 0.0))
        except Exception as e:
            logger.warning("[ph] 加载状态失败: %s", e)
