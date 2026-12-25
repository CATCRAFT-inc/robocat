"""Портреты Котовасии. Внешность сохраняется один раз, картинка собирается по слоям."""

import secrets
from functools import cache, lru_cache
from io import BytesIO
from itertools import product
from pathlib import Path
from typing import NamedTuple

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

# Центр и доступная область для глаз и рта у каждой формы, в координатах Aseprite.
HEADS = (
    (128, 150, 137, 79), (130, 151, 144, 84), (128, 151, 111, 70),
    (124, 150, 114, 75), (130, 147, 124, 84), (129, 145, 140, 88),
    (125, 142, 135, 80), (123, 148, 143, 88), (128, 159, 126, 80),
    (128, 150, 133, 87), (132, 165, 148, 88),
)
FACES = (11, *range(14, 35))
# Шерсть, отметины, светлая шерсть. Номера вариантов стабильны между версиями.
COATS = (
    ("ffb65c", "ed713e", "fff0ce"), ("ffdb9e", "ad6245", "fff5da"),
    ("ceb198", "956c62", "fff0da"), ("adbed1", "65718e", "f7f5ff"),
    ("e3d5ff", "9a7be4", "fff2ff"), ("ff9fb2", "e05178", "ffebdd"),
    ("8ee2cb", "369d99", "ebfff0"), ("fc865f", "b44246", "ffe3b7"),
    ("c89b76", "72404c", "ffdfaa"), ("efeddf", "9d9fb5", "ffffff"),
    ("8392b2", "515674", "ecedff"), ("a5d6ff", "5287d6", "eeffff"),
    ("efd475", "d48b35", "fff5c8"), ("dfaaec", "975cb3", "fff1ee"),
    ("ede1cf", "78545c", "fff9ef"), ("c2d881", "769948", "fff4c6"),
)
PATTERNS = ("plain", "tabby", "patch", "tuxedo", "calico")
# Небо, дальние облака, ближние облака, звёзды и тень.
SKIES = (
    ("80caff", "afe7ff", "ecffff", "fff8a5", "5490d4"),
    ("9273dc", "c0a3f4", "ffcfde", "fff8ba", "543f98"),
    ("ff987a", "ffbd83", "ffe2b3", "fff4be", "dd5a62"),
    ("395387", "5a79b0", "809bd0", "ffe993", "283861"),
    ("6fd1be", "a6ebc6", "e4fbd2", "fffac2", "36938d"),
    ("ed92bc", "fcb4ca", "ffe3d9", "fff5a8", "b95389"),
)
INK = "#271e32"


class Look(NamedTuple):
    head: int
    face: int
    coat: int
    pattern: str
    sky: int


def new_look(used: set[Look]) -> Look:
    """Независимые броски. При совпадении меняем кота, а не только фон."""
    taken = {look[:4] for look in used}
    for _ in range(32):
        look = Look(secrets.randbelow(len(HEADS)), secrets.choice(FACES),
                    secrets.randbelow(len(COATS)), secrets.choice(PATTERNS), secrets.randbelow(len(SKIES)))
        if look[:4] not in taken:
            return look
    # Плотно заселённый чат или исчерпание вариантов. Бесконечного цикла нет.
    for parts in product(range(len(HEADS)), FACES, range(len(COATS)), PATTERNS):
        if parts not in taken:
            return Look(*parts, secrets.randbelow(len(SKIES)))
    for parts in product(range(len(HEADS)), FACES, range(len(COATS)), PATTERNS, range(len(SKIES))):
        if parts not in used:
            return Look(*parts)
    raise ValueError("Исчерпаны все сочетания внешности")


@cache
def _atlas() -> Image.Image:
    with Image.open(Path(__file__).resolve().parents[1] / "data" / "cats.png") as atlas:
        return atlas.convert("RGBA")


def _tile(index: int) -> Image.Image:
    x, y = index % 8 * 256, index // 8 * 256
    tile = _atlas().crop((x, y, x + 256, y + 256))
    # Сохраняем авторские румяна, язык, блики и зубы.
    black = tile.convert("L").point(lambda v: 255 if v == 0 else 0)
    tile.paste(INK, (0, 0, 256, 256), ImageChops.multiply(black, tile.getchannel("A")))
    return tile


@cache
def _head(index: int):
    line = _tile(index)
    regions = line.getchannel("A")
    # Шерсть и внутренности ушей — разные замкнутые области.
    ImageDraw.floodfill(regions, (128, 148), 128)
    ImageDraw.floodfill(regions, (0, 0), 64)
    fur = regions.point(lambda v: 255 if v == 128 else 0)
    ears = regions.point(lambda v: 255 if v == 0 else 0)
    line.paste("#fd8790", (0, 0, 256, 256), ears)
    return line, fur, fur.filter(ImageFilter.MinFilter(9))


def _coat(look: Look, fur: Image.Image) -> Image.Image:
    base, dark, light = ("#" + color for color in COATS[look.coat])
    colors = Image.new("RGB", fur.size, base)
    draw = ImageDraw.Draw(colors)
    cx, cy, _, _ = HEADS[look.head]
    if look.pattern == "tabby":
        for dx in (-30, 0, 30):
            x = cx + dx
            draw.polygon([(x-14, 40), (x+14, 40), (x, cy-28+(dx == 0)*10)], dark)
        for y in (cy+4, cy+21):
            draw.polygon([(0, y-15), (cx-47, y), (0, y+5)], dark)
            draw.polygon([(256, y-15), (cx+47, y), (256, y+5)], dark)
    elif look.pattern == "patch":
        draw.ellipse((cx-138, cy-121, cx-8, cy+13), dark)
        draw.ellipse((cx-27, cy+17, cx+51, cy+95), light)
    elif look.pattern == "tuxedo":
        draw.ellipse((cx-54, cy-3, cx+54, cy+98), light)
        draw.ellipse((cx-19, cy-38, cx+19, cy+47), light)
        draw.ellipse((cx+44, cy-160, cx+152, cy-24), dark)
    elif look.pattern == "calico":
        draw.rectangle((0, 0, 255, 255), light)
        draw.ellipse((cx-188, cy-129, cx-8, cy+4), dark)
        draw.ellipse((cx+10, cy-104, cx+158, cy+20), base)
        draw.ellipse((cx+32, cy+14, cx+128, cy+128), dark)
    # Короткий блик и тень идут вдоль настоящего контура каждой головы.
    colors.paste("#fff8cf", (0, 0, 256, 256), ImageChops.subtract(fur, ImageChops.offset(fur, 4, 6)).point(lambda v: v//2))
    colors.paste("#582651", (0, 0, 256, 256), ImageChops.subtract(fur, ImageChops.offset(fur, -5, -12)).point(lambda v: v//4))
    colors.putalpha(fur)
    return colors


@lru_cache(maxsize=256)
def _expression(head: int, face: int) -> tuple[Image.Image, tuple[int, int]]:
    tile = _tile(face)
    part = tile.crop(tile.getbbox())
    cx, cy, width, height = HEADS[head]
    # У нескольких выражений есть только глаза, их линия чуть выше середины.
    if face in (11, 21):
        cy -= 10
    scale = min(1.0, width / part.width, height / part.height)
    # Ушки, чёлки и усы у всех разные. Вписываем сами пиксели лица
    # в маску шерсти с отступом в четыре пикселя от каждой линии.
    _, _, safe = _head(head)
    while scale >= 0.3:
        dims = round(part.width * scale), round(part.height * scale)
        face_im = part.resize(dims, Image.Resampling.NEAREST)
        alpha = face_im.getchannel("A")
        for dy in (0, 3, -3, 6, -6, 9):
            x, y = cx - dims[0]//2, cy - dims[1]//2 + dy
            area = safe.crop((x, y, x + dims[0], y + dims[1]))
            if not ImageChops.subtract(alpha, area).getbbox():
                return face_im, (x, y)
        scale -= 0.03
    raise ValueError(f"Лицо {face} не помещается на голове {head}")


def portrait(look: Look) -> Image.Image:
    """Прозрачная мордочка, пригодная и для карточки, и для будущих аксессуаров."""
    line, fur, _ = _head(look.head)
    cat = _coat(look, fur)
    cat.alpha_composite(line)
    face, origin = _expression(look.head, look.face)
    cat.alpha_composite(face, origin)
    return cat.crop(cat.getbbox())


def _star(draw: ImageDraw.ImageDraw, x: int, y: int, r: int, color: str) -> None:
    draw.rectangle((x-1, y-r, x+1, y+r), color)
    draw.rectangle((x-r, y-1, x+r, y+1), color)
    if r > 4:
        draw.rectangle((x-2, y-2, x+2, y+2), color)


@cache
def _sky(index: int) -> Image.Image:
    top, back, front, glow, _ = ("#" + color for color in SKIES[index])
    im = Image.new("RGB", (160, 120), top)
    draw = ImageDraw.Draw(im)
    for x, y, r in ((12, 14, 3), (29, 26, 2), (143, 42, 3), (16, 62, 1),
                    (123, 10, 1), (48, 9, 1), (108, 48, 2), (147, 86, 2)):
        _star(draw, x, y, r, glow)
    for x, y in ((7, 37), (38, 17), (119, 30), (69, 7), (150, 19), (9, 69), (132, 65)):
        draw.point((x, y), "#ffffff")
    for color, offset in ((back, 0), (front, 18)):
        for x, y, r in ((-6, 82, 27), (24, 97, 25), (49, 104, 22), (77, 114, 30),
                        (108, 105, 23), (134, 97, 27), (162, 85, 24)):
            draw.ellipse((x-r, y-r+offset, x+r, y+r+offset), color)
            draw.rectangle((x-r, y+offset, x+r, 154), color)
    return im.resize((320, 240), Image.Resampling.NEAREST)


def _sticker(canvas: Image.Image, cat: Image.Image, x: int, y: int, shade: str) -> None:
    cat = ImageOps.expand(cat, 7)
    border = cat.getchannel("A").filter(ImageFilter.MaxFilter(11))
    x -= cat.width // 2
    y -= cat.height // 2
    canvas.paste(shade, (x + 3, y + 7, x + 3 + cat.width, y + 7 + cat.height), border)
    canvas.paste("#fffdf3", (x, y, x + cat.width, y + cat.height), border)
    canvas.paste(cat, (x, y), cat)


def _badge(canvas: Image.Image, layer: int, x: int, y: int, size: int) -> None:
    obj = _tile(layer)
    obj = obj.crop(obj.getbbox())
    obj.thumbnail((size, size), Image.Resampling.NEAREST)
    _sticker(canvas, obj, x, y, INK)


def _scene(look: Look) -> Image.Image:
    canvas = _sky(look.sky).copy()
    cat = portrait(look)
    scale = min(220 / cat.width, 166 / cat.height)
    cat = cat.resize((round(cat.width * scale), round(cat.height * scale)), Image.Resampling.NEAREST)
    _sticker(canvas, cat, 160, 120, "#" + SKIES[look.sky][-1])
    draw = ImageDraw.Draw(canvas)
    for sx, sy, radius in ((48, 45, 10), (28, 62, 5), (278, 158, 9), (292, 143, 4)):
        _star(draw, sx, sy, radius, "#fffdf2")
    return canvas


def _png(canvas: Image.Image, scale: int) -> bytes:
    output = BytesIO()
    canvas.resize((canvas.width*scale, canvas.height*scale), Image.Resampling.NEAREST).save(output, "PNG")
    return output.getvalue()


@lru_cache(maxsize=96)
def render(look: Look, *, angry: bool = False) -> bytes:
    canvas = _scene(look)
    if angry:
        _badge(canvas, 12, 251, 55, 60)  # «agressive» из исходного Aseprite
    return _png(canvas, 3)


def render_result(winner: Look, loser: Look) -> bytes:
    """Слева победитель с искрами, справа проигравший с каплей пота."""
    canvas = Image.new("RGB", (580, 240))
    canvas.paste(_scene(winner), (-12, 0))
    right = _scene(loser)
    mask = Image.new("L", right.size)
    ImageDraw.Draw(mask).polygon(((49, 0), (319, 0), (319, 239), (0, 239)), 255)
    canvas.paste(right, (266, 0), mask)
    draw = ImageDraw.Draw(canvas)
    draw.line((315, 0, 266, 240), fill="#fffdf3", width=5)
    _badge(canvas, 36, 57, 57, 62)
    _badge(canvas, 35, 510, 64, 40)
    _badge(canvas, 13, 290, 128, 70)
    return _png(canvas, 2)
