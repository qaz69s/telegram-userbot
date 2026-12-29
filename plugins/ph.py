"""
插件: ph —— 北京时间整点自动更换头像（双风格）

用法:
  #ph        —— 切换开关（开启/关闭）
  #ph on     —— 开启（立即换为当前风格头像）
  #ph off    —— 关闭
  #ph now    —— 立即更换一次（不受开关影响）
  #ph a      —— 切换到 A 风格（山水时辰，2小时一换）并立即应用
  #ph b      —— 切换到 B 风格（柔和网格渐变，1小时一换）并立即应用
  #ph c      —— 切换到 C 风格（液态玻璃泡泡碰撞，1小时一换）并立即应用
  #ph d      —— D 节气圆相（1小时）     #ph e —— E 包豪斯几何（1小时）
  #ph f      —— F 极光雪山（1小时）     #ph g —— G 真实月相（每天）
  #ph h      —— H 毛玻璃时钟（1小时）   #ph i —— I 行星轨道（每天）

风格说明:
  A: 山水时辰——层叠远山与山间薄雾，日月随时辰在天上移动，宋体生肖大字 + 朱红时辰印，
     每2小时随时辰切换
  B: 柔和网格渐变（类似 iOS 壁纸的 Mesh Gradient）+ 细磨砂，12 套配色，每1小时一换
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
_SERIF_CACHE_PATH = _FONT_CACHE_DIR / "NotoSerifSC-SemiBold.otf"

# ═══════════════════════════════════════════════════════════════
#  风格 A：山水时辰
# ═══════════════════════════════════════════════════════════════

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


_SERIF_FONTS = (
    str(_SERIF_CACHE_PATH),
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-SemiBold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSerifCJK-SemiBold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSerifCJK-Regular.ttc",
    "C:/Windows/Fonts/simsun.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
)


@functools.lru_cache(maxsize=16)
def _find_serif(size: int):
    """宋体/衬线优先（更有国风味），找不到就退回黑体。"""
    from PIL import ImageFont
    for path in _SERIF_FONTS:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return _find_font(size)


# (名, 生肖, 时段, 天顶色, 天底色, 天体, 天体位置(x,y 0..1), 星点数)
_SHICHEN = [
    ("子时", "鼠", "23:00 – 01:00", (8, 12, 34),    (30, 40, 82),    "crescent", (0.78, 0.21), 70),
    ("丑时", "牛", "01:00 – 03:00", (6, 8, 26),     (24, 30, 64),    "moon",     (0.22, 0.22), 60),
    ("寅时", "虎", "03:00 – 05:00", (16, 16, 48),   (86, 62, 116),   "venus",    (0.80, 0.26), 35),
    ("卯时", "兔", "05:00 – 07:00", (62, 86, 146),  (248, 176, 132), "sun_low",  (0.50, 0.66), 0),
    ("辰时", "龙", "07:00 – 09:00", (112, 164, 216),(236, 224, 200), "sun",      (0.17, 0.33), 0),
    ("巳时", "蛇", "09:00 – 11:00", (84, 150, 220), (206, 228, 242), "sun",      (0.24, 0.19), 0),
    ("午时", "马", "11:00 – 13:00", (58, 132, 214), (218, 234, 246), "sun",      (0.50, 0.105), 0),
    ("未时", "羊", "13:00 – 15:00", (98, 154, 206), (240, 228, 198), "sun",      (0.77, 0.19), 0),
    ("申时", "猴", "15:00 – 17:00", (140, 150, 192),(248, 202, 150), "sun",      (0.84, 0.33), 0),
    ("酉时", "鸡", "17:00 – 19:00", (64, 54, 112),  (244, 136, 96),  "sun_low",  (0.50, 0.66), 0),
    ("戌时", "狗", "19:00 – 21:00", (22, 20, 58),   (86, 58, 98),    "crescent", (0.21, 0.23), 30),
    ("亥时", "猪", "21:00 – 23:00", (10, 12, 38),   (38, 38, 78),    "moon",     (0.79, 0.22), 80),
]
_INK_DARK  = (6, 8, 20)
_IVORY     = (244, 236, 216)
_SEAL_RED  = (182, 38, 36)


def _lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def _lum(c):
    return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]


def _vgrad(W, H, top, bot, gamma=1.0):
    from PIL import Image
    strip = Image.new("RGB", (1, H))
    strip.putdata([_lerp(top, bot, (y / (H - 1)) ** gamma) for y in range(H)])
    return strip.resize((W, H), Image.BILINEAR)


def _glow(W, H, cx, cy, r, color, strength):
    """软光晕：用 L 蒙版在纯色层上合成。"""
    from PIL import Image, ImageDraw, ImageFilter
    m = Image.new("L", (W, H), 0)
    ImageDraw.Draw(m).ellipse([cx - r, cy - r, cx + r, cy + r], fill=int(255 * strength))
    return Image.new("RGB", (W, H), color), m.filter(ImageFilter.GaussianBlur(r * 0.6))


def _ridge(rng, W, base, amp, n=5):
    """山脊线：几条正弦叠加，越高频振幅越小。"""
    comps = [(rng.uniform(0.6, 1.4) * (k + 1), rng.uniform(0, math.tau), amp / (k + 1) ** 1.3)
             for k in range(n)]
    pts = []
    for x in range(0, W + 8, 8):
        t = x / W * math.tau
        y = base - sum(a * (0.5 + 0.5 * math.sin(f * t + p)) for f, p, a in comps)
        pts.append((x, y))
    return pts


def _render_avatar_a(idx: int) -> bytes:
    """风格 A：山水时辰——远山云雾 + 日月随时辰移动 + 宋体生肖 + 朱印，512×512 PNG。"""
    from PIL import Image, ImageDraw, ImageFilter
    S = 2                                   # 2x 超采样，最后缩回 512 抗锯齿
    W = H = 512 * S
    name, animal, trange, top, bot, body, (bx, by), nstars = _SHICHEN[idx]
    rng = _random.Random(1000 + idx)
    night = _lum(top) < 60
    img = _vgrad(W, H, top, bot, 1.25)

    # 星
    if nstars:
        d = ImageDraw.Draw(img)
        for _ in range(nstars):
            x, y = rng.uniform(0, W), rng.uniform(0, H * 0.55) ** 1.0
            r = rng.choice([1.0, 1.2, 1.5, 2.0, 2.6]) * S * 0.8
            a = rng.uniform(0.35, 1.0) * (1 - y / (H * 0.62))
            c = _lerp(_lerp(top, bot, y / H), (235, 238, 255), a)
            d.ellipse([x - r, y - r, x + r, y + r], fill=c)

    # 天体
    cx, cy = bx * W, by * H
    if body in ("sun", "sun_low"):
        R = (30 if body == "sun" else 62) * S
        warm = (255, 236, 196) if body == "sun" else (255, 196, 140)
        layer, m = _glow(W, H, cx, cy, R * 3.2, warm, 0.55)
        img.paste(layer, (0, 0), m)
        layer, m = _glow(W, H, cx, cy, R * 1.6, (255, 246, 226), 0.65)
        img.paste(layer, (0, 0), m)
        disc = (255, 250, 238) if body == "sun" else (255, 222, 170)
        ImageDraw.Draw(img).ellipse([cx - R, cy - R, cx + R, cy + R], fill=disc)
    elif body in ("moon", "crescent"):
        R = 26 * S
        layer, m = _glow(W, H, cx, cy, R * 3.0, (190, 205, 255), 0.30)
        img.paste(layer, (0, 0), m)
        moon = Image.new("L", (W, H), 0)
        md = ImageDraw.Draw(moon)
        md.ellipse([cx - R, cy - R, cx + R, cy + R], fill=255)
        if body == "crescent":
            o = R * 0.46
            md.ellipse([cx - R + o, cy - R - o * 0.35, cx + R + o, cy + R - o * 0.35], fill=0)
        img.paste((246, 240, 222), (0, 0), moon)
    elif body == "venus":
        layer, m = _glow(W, H, cx, cy, 30 * S, (255, 240, 230), 0.6)
        img.paste(layer, (0, 0), m)
        r = 4 * S
        ImageDraw.Draw(img).ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 250, 240))

    # 远山四层 + 山间雾
    ink = _INK_DARK if night else (34, 54, 72)
    layers = 4
    for k in range(layers):
        t = (k + 1) / layers
        base = H * (0.60 + 0.085 * k)
        amp = H * (0.10 - 0.012 * k)
        ridge = _ridge(rng, W, base, amp)
        col = _lerp(bot, ink, 0.20 + 0.72 * t ** 1.2)
        m = Image.new("L", (W, H), 0)
        ImageDraw.Draw(m).polygon(ridge + [(W, H), (0, H)], fill=255)
        if k < layers - 1:
            m = m.filter(ImageFilter.GaussianBlur((layers - k) * 1.2 * S))
        # 山体自上而下渐深
        mtn = _vgrad(W, H, _lerp(col, bot, 0.18), col, 1.0)
        img.paste(mtn, (0, 0), m)
        # 雾：每层山脚一层淡雾
        fog = Image.new("L", (W, H), 0)
        fy = base + amp * 0.2
        ImageDraw.Draw(fog).rectangle([0, fy, W, fy + H * 0.05], fill=int(46 * (1 - t) + 10))
        fog = fog.filter(ImageFilter.GaussianBlur(H * 0.03))
        img.paste(_lerp(bot, (255, 255, 255), 0.25), (0, 0), fog)

    # 生肖大字（宋体/衬线）+ 柔和投影
    d = ImageDraw.Draw(img)
    fbig = _find_serif(188 * S)
    txt_col = _IVORY if night or _lum(bot) < 150 else (30, 36, 52)
    if not night and _lum(top) > 110:
        txt_col = (28, 34, 52)
    if fbig:
        bb = fbig.getbbox(animal)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        tx, ty = (W - tw) / 2 - bb[0], H * 0.40 - th / 2 - bb[1]
        sh = Image.new("L", (W, H), 0)
        ImageDraw.Draw(sh).text((tx, ty + 6 * S), animal, font=fbig, fill=120 if night else 80)
        sh = sh.filter(ImageFilter.GaussianBlur(10 * S))
        img.paste((0, 0, 0) if txt_col == _IVORY else (255, 255, 255), (0, 0), sh)
        d.text((tx, ty), animal, font=fbig, fill=txt_col)

        # 朱红印章：时辰名竖排，贴在大字右下
        fs = _find_serif(19 * S)
        sw, shh = 34 * S, 60 * S
        sx = tx + bb[2] + 6 * S
        sy = ty + bb[3] - shh
        seal = Image.new("RGBA", (sw, shh), (0, 0, 0, 0))
        sd = ImageDraw.Draw(seal)
        sd.rounded_rectangle([0, 0, sw - 1, shh - 1], radius=4 * S, fill=_SEAL_RED + (235,))
        for i, ch in enumerate(name):
            cb = fs.getbbox(ch)
            sd.text(((sw - (cb[2] - cb[0])) / 2 - cb[0], 5 * S + i * 25 * S - cb[1] + 1 * S),
                    ch, font=fs, fill=_IVORY + (255,))
        img.paste(seal, (int(sx), int(sy)), seal)

    # 时段小字，字距拉开，落在近山上
    fsm = _find_serif(19 * S)
    if fsm:
        s = trange
        sp = 2 * S
        widths = [fsm.getbbox(c)[2] - fsm.getbbox(c)[0] if c != " " else 6 * S for c in s]
        total = sum(widths) + sp * (len(s) - 1)
        x = (W - total) / 2
        y = H * 0.855
        for c, w in zip(s, widths):
            if c != " ":
                b = fsm.getbbox(c)
                d.text((x - b[0], y - b[1]), c, font=fsm, fill=_lerp(_IVORY, bot, 0.15))
            x += w + sp

    img = img.resize((512, 512), Image.LANCZOS)
    buf = io.BytesIO(); img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ═══════════════════════════════════════════════════════════════
#  风格 B：柔和网格渐变（Mesh Gradient），每小时一换
# ═══════════════════════════════════════════════════════════════

_B_PALETTES = [
    # (底色, [4 个色团])  —— 低饱和底 + 高饱和色团，避免“彩虹糖”感
    ((246, 238, 244), [(255, 94, 120), (255, 170, 110), (150, 110, 255), (255, 214, 226)]),
    ((236, 242, 250), [(80, 140, 255), (150, 220, 255), (190, 120, 255), (255, 255, 255)]),
    ((240, 246, 240), [(70, 200, 150), (180, 236, 120), (40, 150, 200), (250, 250, 220)]),
    ((250, 240, 230), [(255, 140, 60), (255, 200, 90), (240, 90, 120), (255, 236, 210)]),
    ((238, 236, 250), [(120, 100, 240), (240, 120, 200), (110, 200, 255), (250, 240, 255)]),
    ((244, 244, 238), [(255, 196, 0), (255, 120, 80), (90, 190, 170), (255, 250, 230)]),
    ((24, 22, 40),    [(110, 70, 255), (255, 70, 150), (40, 160, 255), (20, 18, 36)]),
    ((16, 26, 36),    [(0, 200, 180), (60, 120, 255), (160, 255, 200), (14, 22, 32)]),
    ((32, 18, 26),    [(255, 90, 70), (255, 170, 60), (200, 40, 120), (30, 14, 22)]),
    ((240, 240, 246), [(170, 180, 255), (255, 190, 220), (190, 240, 230), (255, 255, 255)]),
    ((250, 236, 236), [(255, 110, 110), (255, 180, 200), (255, 220, 150), (255, 246, 240)]),
    ((230, 240, 246), [(40, 120, 200), (100, 210, 210), (240, 200, 140), (246, 250, 252)]),
]


def _render_avatar_b(seed: int) -> bytes:
    """风格 B：柔和网格渐变 + 细磨砂，512×512 PNG。seed = 北京时间 epoch_hours。"""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter
    rng = _random.Random(seed)
    n = 160                                     # 小画布上合成，放大后天然平滑
    base, cols = _B_PALETTES[seed % len(_B_PALETTES)]
    img = Image.new("RGB", (n, n), base)
    a0 = rng.uniform(0, math.tau)
    for i, c in enumerate(cols):
        a = a0 + i * math.tau / len(cols) + rng.uniform(-0.6, 0.6)
        d = rng.uniform(0.18, 0.42) * n
        cx, cy = n / 2 + math.cos(a) * d, n / 2 + math.sin(a) * d
        r = rng.uniform(0.30, 0.50) * n
        m = Image.new("L", (n, n), 0)
        ImageDraw.Draw(m).ellipse([cx - r, cy - r * rng.uniform(0.7, 1.0), cx + r, cy + r], fill=255)
        m = m.filter(ImageFilter.GaussianBlur(r * 0.42))
        img.paste(c, (0, 0), m)
    img = img.filter(ImageFilter.GaussianBlur(n * 0.035))
    img = img.resize((512, 512), Image.BICUBIC)

    # 细磨砂：单像素噪声轻微柔化，强度 ±6
    gs = 7
    noise = Image.frombytes("L", (512, 512), rng.randbytes(512 * 512))
    noise = noise.point(lambda v: 128 - gs + (v * (2 * gs + 1)) // 256)
    noise = noise.filter(ImageFilter.GaussianBlur(0.6))
    img = ImageChops.add(img, Image.merge("RGB", (noise,) * 3), 1.0, -128)

    buf = io.BytesIO(); img.save(buf, "PNG", optimize=True)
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

_C_SS = 2                    # 超采样倍数：在 1024 上渲染再缩回 512，消除折射/边环锯齿
_C_SIZE = 512 * _C_SS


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

    bg = bg.filter(ImageFilter.GaussianBlur(radius=rng.uniform(2.0, 3.5) * _C_SS))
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
                        W / 2 + math.cos(a) * d + rng.uniform(-8, 8) * _C_SS,
                        H / 2 + math.sin(a) * d + rng.uniform(-8, 8) * _C_SS))
    if rng.random() < 0.55:                  # 偶尔加一枚小卫星泡
        a = a0 + rng.uniform(0, math.tau)
        d = ring_d * rng.uniform(1.35, 1.75)
        bubbles.append((base_r * rng.uniform(0.48, 0.62),
                        W / 2 + math.cos(a) * d, H / 2 + math.sin(a) * d))

    bubbles.sort(key=lambda b: -b[0])        # 大泡在下，小泡压上
    for R, cx, cy in bubbles:
        _c_shadow(img, cx, cy, R, R * 0.10, rng.randint(52, 78))
        _c_bubble(img, cx, cy, R, lx, ly, rng)

    from PIL import Image
    img = img.resize((512, 512), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# ═══════════════════════════════════════════════════════════════
#  风格 D–I（2026-12-29 新增）
#    D 节气圆相：宣纸 + 一笔水墨圆相 + 当前节气 + 干支朱印（每小时墨迹微变）
#    E 包豪斯几何：3×3 色块拼贴，每小时重组
#    F 极光雪山：流动极光帘幕 + 雪线山脊，每小时变形
#    G 真实月相：按当天真实月相画月亮 + 地照，每天一换
#    H 毛玻璃时钟：网格渐变底 + 毛玻璃圆盘 + 当前整点数字，每小时
#    I 行星轨道：八大行星按当天真实平黄经摆放，每天一换
#  统一 2x 超采样后缩回 512。
# ═══════════════════════════════════════════════════════════════

_X_S = 2
_X_W = _X_H = 512 * _X_S


def _x_lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def _x_vgrad(top, bot, g=1.0, w=_X_W, h=_X_H):
    from PIL import Image, ImageChops, ImageFilter
    st = Image.new("RGB", (1, h)); st.putdata([_x_lerp(top, bot, (y / (h - 1)) ** g) for y in range(h)])
    return st.resize((w, h), Image.BILINEAR)


def _x_grain(img, rng, gs=6):
    from PIL import Image, ImageChops, ImageFilter
    n = Image.frombytes("L", img.size, rng.randbytes(img.size[0] * img.size[1]))
    n = n.point(lambda v: 128 - gs + (v * (2 * gs + 1)) // 256).filter(ImageFilter.GaussianBlur(0.7))
    return ImageChops.add(img, Image.merge("RGB", (n,) * 3), 1.0, -128)


def _x_finish(img) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    img.resize((512, 512), Image.LANCZOS).save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _x_text(d, cx, cy, txt, font, fill):
    b = font.getbbox(txt)
    d.text((cx - (b[0] + b[2]) / 2, cy - (b[1] + b[3]) / 2), txt, font=font, fill=fill)


# ── D 节气圆相 ────────────────────────────────────────────────
_JIEQI = [(1, 6, "小寒"), (1, 20, "大寒"), (2, 4, "立春"), (2, 19, "雨水"), (3, 6, "惊蛰"), (3, 21, "春分"),
          (4, 5, "清明"), (4, 20, "谷雨"), (5, 6, "立夏"), (5, 21, "小满"), (6, 6, "芒种"), (6, 21, "夏至"),
          (7, 7, "小暑"), (7, 23, "大暑"), (8, 8, "立秋"), (8, 23, "处暑"), (9, 8, "白露"), (9, 23, "秋分"),
          (10, 8, "寒露"), (10, 23, "霜降"), (11, 7, "立冬"), (11, 22, "小雪"), (12, 7, "大雪"), (12, 22, "冬至")]
_GAN, _ZHI = "甲乙丙丁戊己庚辛壬癸", "子丑寅卯辰巳午未申酉戌亥"


def _x_jieqi(now):
    cur = "冬至"
    for m, d, n in _JIEQI:
        if (now.month, now.day) >= (m, d):
            cur = n
    return cur


def _render_avatar_d(now: datetime) -> bytes:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter  # noqa: F401
    seed = int(now.timestamp() // 3600)
    rng = _random.Random(seed)
    paper = (240, 233, 216)
    img = Image.new("RGB", (_X_W, _X_H), paper)
    # 宣纸纤维：低频斑驳
    fib = Image.frombytes("L", (_X_W // 2, _X_H // 2), rng.randbytes(_X_W * _X_H // 4)).resize((_X_W, _X_H), Image.BICUBIC)
    fib = fib.filter(ImageFilter.GaussianBlur(1.5)).point(lambda v: 128 + (v - 128) // 12)
    img = ImageChops.add(img, Image.merge("RGB", (fib,) * 3), 1.0, -128)

    # 一笔圆相：沿圆弧铺“笔触”，起笔重、收笔轻并飞白
    cx, cy, R = _X_W / 2, _X_H * 0.47, _X_W * 0.33
    a0 = rng.uniform(-2.4, -1.6)
    span = math.radians(rng.uniform(318, 340))
    ink = Image.new("L", (_X_W, _X_H), 0)
    d = ImageDraw.Draw(ink)
    steps = 900
    bristles = [(rng.uniform(-1, 1), rng.uniform(0.55, 1.0)) for _ in range(26)]
    for i in range(steps):
        t = i / steps
        a = a0 + span * t
        rr = R * (1 + 0.025 * math.sin(t * 5.3 + 1) + 0.012 * math.sin(t * 13))
        width = _X_W * (0.085 * (1 - t) ** 0.7 * (0.85 + 0.15 * math.sin(t * 9)) + 0.006)
        if t < 0.04:
            width *= 0.6 + 10 * t
        px, py = cx + math.cos(a) * rr, cy + math.sin(a) * rr
        nx, ny = math.cos(a), math.sin(a)
        for off, strength in bristles:
            dry = t > 0.55 and rng.random() < (t - 0.55) * 1.6 * (1 - strength + 0.3)
            if dry:
                continue
            bx, by = px + nx * off * width / 2, py + ny * off * width / 2
            r = width * 0.09
            d.ellipse([bx - r, by - r, bx + r, by + r], fill=int(255 * strength))
    ink = ink.filter(ImageFilter.GaussianBlur(1.2 * _X_S))
    bleed = ink.filter(ImageFilter.GaussianBlur(5 * _X_S)).point(lambda v: v // 4)
    ink = ImageChops.lighter(ink, bleed)
    img.paste((28, 26, 24), (0, 0), ink)

    dd = ImageDraw.Draw(img)
    name = _x_jieqi(now)
    f = _find_serif(96 * _X_S)
    _x_text(dd, cx, cy, name, f, (36, 32, 30))
    # 朱印：干支年
    # 干支纪年以立春（约 2 月 4 日）为界，不是元旦
    yr = now.year if (now.month, now.day) >= (2, 4) else now.year - 1
    gz = _GAN[(yr - 4) % 10] + _ZHI[(yr - 4) % 12]
    fs = _find_serif(18 * _X_S)
    sw, sh = 30 * _X_S, 54 * _X_S
    sx, sy = int(cx + R * 0.62), int(cy + R * 0.70)
    seal = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    sd = ImageDraw.Draw(seal)
    sd.rounded_rectangle([0, 0, sw - 1, sh - 1], radius=3 * _X_S, fill=(180, 36, 34, 230))
    for i, ch in enumerate(gz):
        _x_text(sd, sw / 2, sh * (0.28 + 0.44 * i), ch, fs, (246, 236, 220, 255))
    img.paste(seal, (sx, sy), seal)
    return _x_finish(img)


# ── E 包豪斯几何 ──────────────────────────────────────────────
_E_PAL = [
    ((238, 230, 214), [(222, 160, 46), (196, 76, 52), (32, 50, 88), (44, 120, 118)]),
    ((236, 232, 222), [(226, 106, 74), (246, 196, 80), (60, 96, 150), (28, 30, 36)]),
    ((240, 234, 222), [(120, 150, 110), (220, 140, 80), (180, 70, 70), (40, 52, 70)]),
]


def _render_avatar_e(now: datetime) -> bytes:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter  # noqa: F401
    seed = int(now.timestamp() // 3600)
    """逐格独立绘制再拼贴，避免四分之一圆越界。"""
    rng = _random.Random(seed)
    bg, cols = _E_PAL[seed % len(_E_PAL)]
    img = Image.new("RGB", (_X_W, _X_H), bg)
    n, m = 3, int(_X_W * 0.12)
    cell = (_X_W - 2 * m) // n
    for gy in range(n):
        for gx in range(n):
            c1, c2 = rng.sample(cols + [bg], 2)
            t = Image.new("RGB", (cell, cell), c1)
            d = ImageDraw.Draw(t)
            kind = rng.choice(["quarter", "quarter", "half", "circle", "stripes", "dot"])
            rot = rng.randrange(4)
            C = cell
            if kind == "quarter":
                cx, cy = [(0, 0), (C, 0), (C, C), (0, C)][rot]
                d.ellipse([cx - C, cy - C, cx + C, cy + C], fill=c2)
            elif kind == "half":
                d.ellipse([0, -C / 2, C, C / 2], fill=c2)
                t = t.rotate(90 * rot)
            elif kind == "circle":
                p = C * 0.1; d.ellipse([p, p, C - p, C - p], fill=c2)
            elif kind == "stripes":
                for i in range(0, 5, 2):
                    d.rectangle([0, i * C / 5, C, (i + 1) * C / 5], fill=c2)
                t = t.rotate(90 * rot)
            else:
                p = C * 0.3; d.ellipse([p, p, C - p, C - p], fill=c2)
            img.paste(t, (m + gx * cell, m + gy * cell))
    return _x_finish(_x_grain(img, rng, 5))


# ── F 极光雪山 ────────────────────────────────────────────────
def _render_avatar_f(now: datetime) -> bytes:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter  # noqa: F401
    seed = int(now.timestamp() // 3600)
    rng = _random.Random(seed)
    img = _x_vgrad((4, 8, 22), (14, 30, 52), 1.1)
    d = ImageDraw.Draw(img)
    for _ in range(110):
        x, y = rng.uniform(0, _X_W), rng.uniform(0, _X_H * 0.7)
        r = rng.choice([1, 1, 1.4, 2]) * _X_S * 0.7
        a = rng.uniform(0.3, 1)
        d.ellipse([x - r, y - r, x + r, y + r], fill=_x_lerp((14, 24, 44), (230, 240, 255), a))

    # 极光帘幕
    col = _x_vgrad((170, 60, 220), (40, 255, 150), 0.7)
    for band in range(2):
        mask = Image.new("L", (_X_W, _X_H), 0)
        md = ImageDraw.Draw(mask)
        ph1, ph2 = rng.uniform(0, 6.3), rng.uniform(0, 6.3)
        base = _X_H * (0.50 + 0.07 * band)
        amp = _X_H * rng.uniform(0.06, 0.10)
        for x in range(0, _X_W, 2):
            t = x / _X_W
            y = base + amp * math.sin(t * 5.0 + ph1) + amp * 0.5 * math.sin(t * 11 + ph2)
            h = _X_H * (0.20 + 0.12 * (0.5 + 0.5 * math.sin(t * 7 + ph2)))
            inten = 0.5 + 0.5 * math.sin(t * 23 + ph1 * 3)
            v = int((150 + 105 * inten) * (0.75 if band else 1.0))
            # 底部最亮，向上渐隐
            for k in range(12):
                yy = y - h * k / 12
                md.line([(x, yy), (x, yy - h / 12)], fill=int(v * (1 - k / 12) ** 1.4), width=2)
        mask = mask.filter(ImageFilter.GaussianBlur(6 * _X_S))
        lift = ImageChops.screen(img, col)
        img = Image.composite(lift, img, mask)
    glow = img.filter(ImageFilter.GaussianBlur(28 * _X_S))
    img = ImageChops.screen(img, glow.point(lambda v: v // 3))

    # 雪山：深色山体 + 迎光侧雪
    def ridge(base, amp, npk):
        """尖峰山脊：若干三角山峰取上包络，再叠细碎起伏。"""
        peaks = [(rng.uniform(-0.1, 1.1) * _X_W, rng.uniform(0.40, 1.0) * amp, rng.uniform(0.55, 0.95))
                 for _ in range(npk)]
        ph_ = rng.uniform(0, 6.3)
        pts = []
        for x in range(0, _X_W + 4, 4):
            h = max(max(0.0, ph * 1.0 - abs(x - px) * sl * amp / (_X_W * 0.18)) for px, ph, sl in peaks)
            h += amp * 0.025 * math.sin(x / _X_W * 60 + ph_) + amp * 0.015 * math.sin(x / _X_W * 137)
            pts.append((x, base - h))
        return pts

    for k, (base, amp, npk, colr) in enumerate([(_X_H * 0.86, _X_H * 0.30, 8, (30, 44, 68)),
                                                (_X_H * 0.98, _X_H * 0.20, 9, (8, 12, 22))]):
        pts = ridge(base, amp, npk)
        m = Image.new("L", (_X_W, _X_H), 0)
        ImageDraw.Draw(m).polygon(pts + [(_X_W, _X_H), (0, _X_H)], fill=255)
        body = _x_vgrad(_x_lerp(colr, (150, 175, 205), 0.30 if k == 0 else 0.12), colr, 0.6)
        img.paste(body, (0, 0), m)
        # 雪：只覆盖山脊往下一小段，边缘轻柔化，越高越白
        snow = Image.new("L", (_X_W, _X_H), 0)
        sd = ImageDraw.Draw(snow)
        depth = _X_H * (0.045 if k == 0 else 0.02)
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            hgt = (base - min(y1, y2)) / amp
            sd.polygon([(x1, y1), (x2, y2), (x2, y2 + depth * hgt), (x1, y1 + depth * hgt)],
                       fill=int((170 if k == 0 else 70) * min(1, hgt * 1.3)))
        snow = ImageChops.multiply(snow.filter(ImageFilter.GaussianBlur(1.5 * _X_S)), m)
        img.paste((214, 228, 244), (0, 0), snow)
    return _x_finish(_x_grain(img, rng, 4))


# ── G 真实月相 ────────────────────────────────────────────────
def _x_moon_phase(now):
    ref = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    days = (now - ref).total_seconds() / 86400
    return (days % 29.530588) / 29.530588


def _render_avatar_g(now: datetime) -> bytes:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter  # noqa: F401
    seed = int(now.timestamp() // 3600)
    rng = _random.Random(seed)
    p = _x_moon_phase(now)
    img = _x_vgrad((6, 8, 20), (22, 26, 50), 1.2)
    d = ImageDraw.Draw(img)
    for _ in range(80):
        x, y = rng.uniform(0, _X_W), rng.uniform(0, _X_H)
        r = rng.choice([1, 1, 1.5]) * _X_S * 0.7
        d.ellipse([x - r, y - r, x + r, y + r], fill=_x_lerp((20, 24, 46), (220, 228, 255), rng.uniform(0.3, 0.9)))
    cx, cy, R = _X_W / 2, _X_H / 2, _X_W * 0.30
    lit_frac = (1 - math.cos(2 * math.pi * p)) / 2
    halo = Image.new("L", (_X_W, _X_H), 0)
    ImageDraw.Draw(halo).ellipse([cx - R * 1.5, cy - R * 1.5, cx + R * 1.5, cy + R * 1.5], fill=int(40 + 120 * lit_frac))
    halo = halo.filter(ImageFilter.GaussianBlur(R * 0.5))
    img.paste((150, 170, 220), (0, 0), halo)

    # 月面纹理：浅色底 + 几片“月海” + 小陨坑
    tex = Image.new("RGB", (_X_W, _X_H), (232, 228, 214))
    td = ImageDraw.Draw(tex)
    for _ in range(9):
        a, dist = rng.uniform(0, 6.3), rng.uniform(0, 0.6) * R
        rr = rng.uniform(0.15, 0.35) * R
        x, y = cx + math.cos(a) * dist, cy + math.sin(a) * dist
        td.ellipse([x - rr, y - rr * 0.8, x + rr, y + rr * 0.8], fill=(196, 194, 184))
    tex = tex.filter(ImageFilter.GaussianBlur(R * 0.08))
    td = ImageDraw.Draw(tex)
    for _ in range(40):
        a, dist = rng.uniform(0, 6.3), rng.uniform(0, 0.92) * R
        rr = rng.uniform(0.015, 0.05) * R
        x, y = cx + math.cos(a) * dist, cy + math.sin(a) * dist
        td.ellipse([x - rr, y - rr, x + rr, y + rr], outline=(210, 206, 194), width=max(1, _X_S))
    disk = Image.new("L", (_X_W, _X_H), 0)
    ImageDraw.Draw(disk).ellipse([cx - R, cy - R, cx + R, cy + R], fill=255)
    # 球面明暗（边缘略暗）
    limb = Image.new("L", (_X_W, _X_H), 0)
    ImageDraw.Draw(limb).ellipse([cx - R * 0.95, cy - R * 0.95, cx + R * 0.95, cy + R * 0.95], fill=255)
    limb = limb.filter(ImageFilter.GaussianBlur(R * 0.25)).point(lambda v: 150 + v * 105 // 255)
    tex = ImageChops.multiply(tex, Image.merge("RGB", (limb,) * 3))

    # 受光区
    k = math.cos(2 * math.pi * p)
    lit = Image.new("L", (_X_W, _X_H), 0)
    ld = ImageDraw.Draw(lit)
    for yy in range(int(cy - R), int(cy + R) + 1):
        dy = yy - cy
        w = math.sqrt(max(0, R * R - dy * dy))
        if p < 0.5:
            xa, xb = cx + k * w, cx + w
        else:
            xa, xb = cx - w, cx - k * w
        if xb > xa:
            ld.line([(xa, yy), (xb, yy)], fill=255)
    lit = lit.filter(ImageFilter.GaussianBlur(R * 0.03))
    dark = tex.point(lambda v: int(v * 0.10))      # 地照
    moon = Image.composite(tex, dark, lit)
    img.paste(moon, (0, 0), disk)
    names = [(0.03, "朔"), (0.22, "蛾眉月"), (0.28, "上弦月"), (0.47, "盈凸月"), (0.53, "望"),
             (0.72, "亏凸月"), (0.78, "下弦月"), (0.97, "残月"), (1.01, "朔")]
    nm = next(n for th, n in names if p < th)
    f = _find_serif(22 * _X_S)
    dd = ImageDraw.Draw(img)
    _x_text(dd, cx, _X_H * 0.88, f"{nm} · {lit_frac * 100:.0f}%", f, (200, 206, 228))
    return _x_finish(img)


# ── _X_H 毛玻璃时钟 ──────────────────────────────────────────────
def _render_avatar_h(now: datetime) -> bytes:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter  # noqa: F401
    seed = int(now.timestamp() // 3600)
    bg = Image.open(io.BytesIO(_render_avatar_b(seed))).convert("RGB").resize((_X_W, _X_H), Image.BICUBIC)
    cx, cy, R = _X_W / 2, _X_H / 2, _X_W * 0.34
    # 投影
    sh = Image.new("L", (_X_W, _X_H), 0)
    ImageDraw.Draw(sh).ellipse([cx - R, cy - R + 18 * _X_S, cx + R, cy + R + 18 * _X_S], fill=90)
    sh = sh.filter(ImageFilter.GaussianBlur(24 * _X_S))
    bg.paste((20, 20, 40), (0, 0), sh)
    frosted = bg.filter(ImageFilter.GaussianBlur(26 * _X_S))
    frosted = Image.blend(frosted, Image.new("RGB", (_X_W, _X_H), (255, 255, 255)), 0.28)
    disk = Image.new("L", (_X_W, _X_H), 0)
    ImageDraw.Draw(disk).ellipse([cx - R, cy - R, cx + R, cy + R], fill=255)
    img = Image.composite(frosted, bg, disk)
    # 边缘高光 + 左上反光
    rim = Image.new("L", (_X_W, _X_H), 0)
    ImageDraw.Draw(rim).ellipse([cx - R, cy - R, cx + R, cy + R], outline=200, width=2 * _X_S)
    rim = rim.filter(ImageFilter.GaussianBlur(0.8 * _X_S))
    hl = Image.new("L", (_X_W, _X_H), 0)
    ImageDraw.Draw(hl).arc([cx - R + 6 * _X_S, cy - R + 6 * _X_S, cx + R - 6 * _X_S, cy + R - 6 * _X_S], 190, 260, fill=170, width=5 * _X_S)
    hl = hl.filter(ImageFilter.GaussianBlur(3 * _X_S))
    img.paste((255, 255, 255), (0, 0), ImageChops.lighter(rim, hl))
    d = ImageDraw.Draw(img)
    f = _find_font(150 * _X_S)
    txt = f"{now.hour:02d}"
    dark = _lum(bg.resize((1, 1)).getpixel((0, 0))) < 110
    colr = (255, 255, 255) if dark else (40, 44, 60)
    _x_text(d, cx, cy - 10 * _X_S, txt, f, colr)
    fs = _find_font(20 * _X_S)
    _x_text(d, cx, cy + R * 0.58, "BEIJING", fs, _x_lerp(colr, (128, 128, 128), 0.3))
    return _x_finish(img)


# ── I 行星轨道 ────────────────────────────────────────────────
# (名, J2000 平黄经°, 周期(天), 颜色, 半径px)
_PLANETS = [
    ("水", 252.25, 87.97, (180, 172, 160), 3.0), ("金", 181.98, 224.70, (236, 210, 150), 4.2),
    ("地", 100.46, 365.26, (90, 160, 240), 4.4), ("火", 355.45, 686.98, (226, 110, 70), 3.6),
    ("木", 34.40, 4332.6, (220, 180, 140), 8.0), ("土", 49.94, 10759.2, (230, 205, 150), 7.0),
    ("天", 313.23, 30688.5, (150, 220, 230), 5.2), ("海", 304.88, 60182.0, (90, 120, 240), 5.0),
]


def _render_avatar_i(now: datetime) -> bytes:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter  # noqa: F401
    seed = int(now.timestamp() // 3600)
    rng = _random.Random(seed)
    img = _x_vgrad((8, 10, 20), (16, 18, 34), 1.0)
    d = ImageDraw.Draw(img)
    for _ in range(90):
        x, y = rng.uniform(0, _X_W), rng.uniform(0, _X_H)
        r = rng.choice([1, 1, 1.4]) * _X_S * 0.6
        d.ellipse([x - r, y - r, x + r, y + r], fill=_x_lerp((16, 18, 34), (200, 205, 230), rng.uniform(0.2, 0.7)))
    cx, cy = _X_W / 2, _X_H / 2
    days = (now - datetime(2000, 1, 1, 12, tzinfo=timezone.utc)).total_seconds() / 86400
    orbit = Image.new("L", (_X_W, _X_H), 0)
    od = ImageDraw.Draw(orbit)
    radii = [_X_W * (0.075 + 0.047 * i) for i in range(8)]
    for r in radii:
        od.ellipse([cx - r, cy - r, cx + r, cy + r], outline=70, width=max(1, _X_S))
    img.paste((170, 180, 220), (0, 0), orbit)
    # 太阳
    glow = Image.new("L", (_X_W, _X_H), 0)
    ImageDraw.Draw(glow).ellipse([cx - 60 * _X_S, cy - 60 * _X_S, cx + 60 * _X_S, cy + 60 * _X_S], fill=170)
    img.paste((255, 190, 90), (0, 0), glow.filter(ImageFilter.GaussianBlur(26 * _X_S)))
    rs = 16 * _X_S
    d.ellipse([cx - rs, cy - rs, cx + rs, cy + rs], fill=(255, 226, 150))
    for (nm, L0, per, colr, pr), r in zip(_PLANETS, radii):
        L = math.radians((L0 + 360 * days / per) % 360)
        x, y = cx + math.cos(L) * r, cy - math.sin(L) * r
        pr *= _X_S
        if nm == "土":
            d.ellipse([x - pr * 2.0, y - pr * 0.6, x + pr * 2.0, y + pr * 0.6], outline=(220, 200, 150), width=max(1, _X_S))
        g = Image.new("L", (_X_W, _X_H), 0)
        ImageDraw.Draw(g).ellipse([x - pr * 2.5, y - pr * 2.5, x + pr * 2.5, y + pr * 2.5], fill=90)
        img.paste(colr, (0, 0), g.filter(ImageFilter.GaussianBlur(pr)))
        d.ellipse([x - pr, y - pr, x + pr, y + pr], fill=colr)
        # 背光侧暗面
        d.chord([x - pr, y - pr, x + pr, y + pr], math.degrees(-L) + 90, math.degrees(-L) + 270,
                fill=_x_lerp(colr, (10, 10, 20), 0.55))
    return _x_finish(_x_grain(img, rng, 3))



# ═══════════════════════════════════════════════════════════════
#  字体下载
# ═══════════════════════════════════════════════════════════════

def _download(url: str, dst: Path, timeout: float = 30.0):
    with urllib.request.urlopen(url, timeout=timeout) as r, open(dst, "wb") as f:
        while chunk := r.read(64 * 1024):
            f.write(chunk)


_FONT_SOURCES = (
    # (缓存路径, 系统里已有的等价字体, 下载地址)
    (_FONT_CACHE_PATH, _SYSTEM_FONTS, (
        "https://cdn.jsdelivr.net/gh/googlefonts/noto-cjk@main/Sans/SubsetOTF/SC/NotoSansSC-Regular.otf",
        "https://github.com/googlefonts/noto-cjk/raw/main/Sans/SubsetOTF/SC/NotoSansSC-Regular.otf",
    )),
    (_SERIF_CACHE_PATH, _SERIF_FONTS[1:], (
        "https://cdn.jsdelivr.net/gh/googlefonts/noto-cjk@main/Serif/SubsetOTF/SC/NotoSerifSC-SemiBold.otf",
        "https://github.com/googlefonts/noto-cjk/raw/main/Serif/SubsetOTF/SC/NotoSerifSC-SemiBold.otf",
    )),
)


async def _ensure_font():
    """缺 CJK 黑体/宋体时后台下载（风格 A 用）；不阻塞插件启动，带超时。"""
    loop = asyncio.get_running_loop()
    for cache, system, urls in _FONT_SOURCES:
        if cache.exists():
            continue
        found = next((p for p in system if Path(p).exists()), None)
        if found:
            logger.info("[ph] 使用系统字体: %s", found)
            continue
        for url in urls:
            tmp = cache.with_suffix(".tmp")
            try:
                logger.info("[ph] 下载字体中: %s", url)
                _FONT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                await loop.run_in_executor(None, _download, url, tmp, 120.0)
                tmp.replace(cache)
                _find_font.cache_clear()          # 让后续渲染用上新字体
                _find_serif.cache_clear()
                logger.info("[ph] 字体已保存: %s", cache)
                break
            except Exception as e:
                logger.warning("[ph] 字体下载失败 (%s): %s", url, e)
                tmp.unlink(missing_ok=True)


# ═══════════════════════════════════════════════════════════════
#  插件主体
# ═══════════════════════════════════════════════════════════════

_MODE_DESC = {
    "a": "山水时辰（2小时/次）",
    "b": "柔和网格渐变（1小时/次）",
    "c": "液态玻璃泡泡碰撞（1小时/次）",
    "d": "节气圆相（1小时/次）",
    "e": "包豪斯几何（1小时/次）",
    "f": "极光雪山（1小时/次）",
    "g": "真实月相（每天一换）",
    "h": "毛玻璃时钟（1小时/次）",
    "i": "行星轨道（每天一换）",
}
_RENDERERS = {"a": _render_avatar_a, "b": _render_avatar_b, "c": _render_avatar_c,
              "d": _render_avatar_d, "e": _render_avatar_e, "f": _render_avatar_f,
              "g": _render_avatar_g, "h": _render_avatar_h, "i": _render_avatar_i}
_DAILY_MODES = {"g", "i"}


def _fmt_wait(secs: float) -> str:
    secs = int(secs)
    if secs >= 3600:
        return f"{secs / 3600:.1f} 小时"
    if secs >= 60:
        return f"{secs // 60} 分钟"
    return f"{secs} 秒"


def _avatar_key(mode: str, now: datetime):
    """
    返回 (去重键, 渲染参数)。去重键相同 = 画面相同，就不必再上传：
    A 一个时辰内、G/I 一天之内不会重复换图。
    """
    if mode == "a":
        idx = _get_shichen_index(now.hour)
        return f"a:{idx}", idx
    if mode in _DAILY_MODES:
        return f"{mode}:{now:%Y-%m-%d}", now
    epoch_hours = int(now.timestamp() // 3600)
    if mode in ("b", "c"):
        return f"{mode}:{epoch_hours}", epoch_hours
    return f"{mode}:{epoch_hours}", now


def _interval_text(mode: str) -> str:
    return "2小时" if mode == "a" else ("天" if mode in _DAILY_MODES else "小时")


class PhPlugin(BasePlugin):
    name        = "ph"
    description = "#ph a~i 整点自动更换头像（9 种风格，#ph 查看帮助见源码头部）"
    version     = "3.1.0"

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
            pattern=rf"(?i)^{prefix}ph(?:\s+(on|off|now|[a-i]))?$",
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
                status = (f"自动换头像：已开启（风格 {self._mode.upper()}，每{_interval_text(self._mode)}）"
                          f"\n{result}")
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
