"""Stitch covers into one shareable image (#137).

Pure layout and drawing: no database, no routes. ``layout`` turns a number of
covers and the chosen options into sizes, ``render`` draws them. The preview
is the same drawing at a smaller size, so it is what gets saved.

Gap and borders mirror the grid's own controls. A cover that's missing or won't
open is drawn as a plain tile with the game's title.
"""

from __future__ import annotations

import io
import math
import os
import warnings
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

from . import artcache

SHAPES = {"v": (600, 900), "h": (920, 430)}  # full-size art, also the largest a tile gets
CARD_W = {"v": 170, "h": 280}  # the grid's default card, which gap and corners are measured against
SIZES = {"standard": 2400, "high": 4800}  # image width
FORMATS = {"png": "PNG", "jpg": "JPEG"}
MAX_PER_ROW = 40
MAX_GAP = 96  # the grid's widest gap on its smallest covers
_PREVIEW_WIDTH = 1200
_PREVIEW_TILE = 200
_MAX_PIXELS = 60_000_000
_MAX_HEIGHT = 16_000
_BACKGROUND = "#11111b"
_TILE = "#313244"
_EDGE = "#45475a"
_CORNER = 6
_TEXT = "#cdd6f4"
_FONTS = ("HelveticaNeue.ttc", "segoeui.ttf", "DejaVuSans.ttf")


@dataclass(frozen=True)
class Cover:
    title: str
    urls: tuple[str, ...]  # tried in order


@dataclass(frozen=True)
class Layout:
    shape: str
    count: int
    per_row: int
    rows: int
    tile_w: int
    tile_h: int
    strip_h: int
    gap: int = 0
    align: str = "left"
    borders: bool = False

    @property
    def width(self) -> int:
        return self.tile_w * self.per_row + self.gap * (self.per_row + 1)

    @property
    def height(self) -> int:
        return self.tile_h * self.rows + self.gap * (self.rows + 1) + self.strip_h

    @property
    def last_row(self) -> int:
        return self.count - (self.rows - 1) * self.per_row

    def position(self, i: int) -> tuple[int, int]:
        """Top left corner of a cover. Only a short last row has anywhere to move."""
        row, col = divmod(i, self.per_row)
        x, y = self.tile_w + self.gap, self.tile_h + self.gap
        free = (self.per_row - self.last_row) * x if row == self.rows - 1 else 0
        inset = {"left": 0, "center": free // 2, "right": free}[self.align]
        return self.gap + inset + col * x, self.strip_h + self.gap + row * y


def even_rows(count: int, shape: str) -> list[int]:
    """Up to five row lengths that leave no gap, nearest the suggested one.
    None that would make a ribbon: 695 games in fives is 139 rows."""
    best = suggested_per_row(count, shape)
    w, h = SHAPES[shape]
    fits = [n for n in range(3, min(MAX_PER_ROW, count) + 1) if count % n == 0 and 0.2 <= n * n * w / (count * h) <= 5]
    return sorted(sorted(fits, key=lambda n: abs(math.log(n / best)))[:5])


def suggested_per_row(count: int, shape: str) -> int:
    """Close to 16:9 overall, preferring full rows."""
    w, h = SHAPES[shape]

    def cost(n: int) -> float:
        rows = math.ceil(count / n)
        gap = 1 - (count - (rows - 1) * n) / n
        return abs(math.log(n * w / (rows * h) / (16 / 9))) + 0.6 * gap

    return min(range(1, min(MAX_PER_ROW, max(count, 1)) + 1), key=cost)


def layout(
    count: int, shape: str, per_row: int, width: int, title: bool, gap: int = 0, align: str = "left", borders: bool = False
) -> Layout:
    """``gap`` is in the grid's pixels, and scales with the covers."""
    if count < 1:
        raise ValueError("no covers")
    per_row = max(1, min(per_row or suggested_per_row(count, shape), MAX_PER_ROW, count))
    rows = math.ceil(count / per_row)
    full_w, full_h = SHAPES[shape]
    ratio = full_h / full_w
    between = gap / CARD_W[shape]
    # The image's width and height, counted in covers' widths.
    across, down = per_row + (per_row + 1) * between, rows * ratio + (rows + 1) * between
    w = max(1, int(min(width / across, full_w, _MAX_HEIGHT / down, math.sqrt(_MAX_PIXELS / (across * down)))))
    h = max(1, round(w * ratio))
    strip = max(24, round(min(w * per_row, h * rows * 2) * 0.05)) if title else 0
    return Layout(shape, count, per_row, rows, w, h, strip, int(w * between), align, borders)


def preview_width(count: int, shape: str, per_row: int) -> int:
    return min(_PREVIEW_WIDTH, _PREVIEW_TILE * layout(count, shape, per_row, 1, False).per_row)


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in _FONTS:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def _open(urls: tuple[str, ...], size: tuple[int, int], client: httpx.Client) -> Image.Image | None:
    """The first of these covers that opens, cropped to fill the tile."""
    for url in urls:
        data = artcache.read(url, client)
        if data is None:
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                im = Image.open(io.BytesIO(data))
                im.draft("RGB", size)  # decode a large JPEG at a smaller scale
                # An animated cover opens on its first frame.
                rgba = im.convert("RGBA")
            flat = Image.new("RGB", rgba.size, _TILE)
            flat.paste(rgba, mask=rgba.getchannel("A"))
            return ImageOps.fit(flat, size, Image.Resampling.LANCZOS)
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            continue
    return None


class _NoCover(Exception):
    """Raised, not returned, so _thumb's cache never remembers a miss."""


@lru_cache(maxsize=200)
def _thumb(urls: tuple[str, ...], size: tuple[int, int]) -> Image.Image:
    with artcache.new_client() as client:
        im = _open(urls, size, client)
    if im is None:
        raise _NoCover
    return im


def _placeholder(title: str, size: tuple[int, int]) -> Image.Image:
    im = Image.new("RGB", size, _TILE)
    draw = ImageDraw.Draw(im)
    font = _font(max(8, size[0] // 10))
    lines: list[str] = []
    for word in title.split():
        joined = f"{lines[-1]} {word}" if lines else word
        if lines and draw.textlength(joined, font=font) <= size[0] * 0.86:
            lines[-1] = joined
        else:
            lines.append(word)
    draw.multiline_text((size[0] / 2, size[1] / 2), "\n".join(lines[:6]), fill=_TEXT, font=font, anchor="mm", align="center")
    return im


def _frame(plan: Layout) -> tuple[Image.Image, Image.Image]:
    """Masks for the grid's rounded corners and thin edge, drawn large and
    scaled down so the curve is smooth."""
    big = (plan.tile_w * 4, plan.tile_h * 4)
    scale = plan.tile_w / CARD_W[plan.shape]
    box, radius = (0, 0, big[0] - 1, big[1] - 1), round(_CORNER * scale * 4)
    inside, edge = Image.new("L", big), Image.new("L", big)
    ImageDraw.Draw(inside).rounded_rectangle(box, radius, fill=255)
    ImageDraw.Draw(edge).rounded_rectangle(box, radius, outline=255, width=max(4, round(scale * 4)))
    size = (plan.tile_w, plan.tile_h)
    return inside.resize(size, Image.Resampling.LANCZOS), edge.resize(size, Image.Resampling.LANCZOS)


def render(covers: Sequence[Cover], plan: Layout, title: str = "", preview: bool = False) -> Image.Image:
    size = (plan.tile_w, plan.tile_h)
    canvas = Image.new("RGB", (plan.width, plan.height), _BACKGROUND)
    if plan.strip_h and title:
        size_px = plan.strip_h // 2
        draw = ImageDraw.Draw(canvas)
        font = _font(size_px)
        while size_px > 8 and draw.textlength(title, font=font) > plan.width * 0.94:
            size_px -= 1
            font = _font(size_px)
        draw.text((plan.width / 2, plan.strip_h / 2), title, fill=_TEXT, font=font, anchor="mm")

    frame = _frame(plan) if plan.borders else None

    def place(i: int, im: Image.Image | None) -> None:
        x, y = plan.position(i)
        im = im or _placeholder(covers[i].title, size)
        if frame:
            canvas.paste(im, (x, y), frame[0])
            canvas.paste(_EDGE, (x, y, x + size[0], y + size[1]), frame[1])
        else:
            canvas.paste(im, (x, y))

    with artcache.new_client() as client, ThreadPoolExecutor(4) as pool:

        def load(cover: Cover) -> Image.Image | None:
            if not preview:
                return _open(cover.urls, size, client)
            base = SHAPES[plan.shape]
            try:
                small = _thumb(cover.urls, (_PREVIEW_TILE, round(_PREVIEW_TILE * base[1] / base[0])))
            except _NoCover:
                return None
            return small.resize(size, Image.Resampling.LANCZOS)

        # A batch at a time, so a long list never holds every cover at once.
        for start in range(0, len(covers), 24):
            for i, im in enumerate(pool.map(load, covers[start : start + 24]), start):
                place(i, im)
    return canvas


def encode(im: Image.Image, fmt: str) -> bytes:
    out = io.BytesIO()
    if fmt == "jpg":
        im.save(out, "JPEG", quality=92, subsampling=0, optimize=True)
    else:
        im.save(out, "PNG")
    return out.getvalue()


def save(data: bytes, folder: str, name: str, fmt: str) -> str:
    """Write under a name nothing else has, and return that name."""
    for n in range(1, 1000):
        filename = f"{name}{f' ({n})' if n > 1 else ''}.{fmt}"
        try:
            with open(os.path.join(folder, filename), "xb") as f:
                f.write(data)
            return filename
        except FileExistsError:
            continue
    raise OSError("too many files with that name")
