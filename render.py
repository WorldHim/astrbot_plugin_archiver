"""把标准化消息/合并转发渲染为**单张** PNG 长图。

渲染器只负责排版与绘制：不发送、不分页、不改写原始图片字节。纯图片普通消息
由业务层直接引用原图，不会进入这里；只要还包含文字或其他块，才会整条排成图片。
任何缺图、无法解码或超过单张尺寸上限的情况都抛错，不返回半成品。
"""
from __future__ import annotations

import io
import hashlib
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont

from .constants import PLACEHOLDER_EMPTY

ASSET_DIR = Path(__file__).resolve().parent / "assets"
FONT_REGULAR = ASSET_DIR / "NotoSansSC.ttf"
FONT_EMOJI = ASSET_DIR / "NotoEmoji.ttf"

DEFAULT_WIDTH = 720
DEFAULT_MAX_HEIGHT = 16000
PADDING = 24
CARD_PAD = 20
RADIUS = 14

BG = "#eef1f5"
CARD = "#ffffff"
CARD_BORDER = "#dde2e8"
TEXT = "#1f2329"
SUBTEXT = "#66707c"
ACCENT = "#3370ff"
QUOTE_BG = "#f6f8fb"
QUOTE_BORDER = "#e3e8ef"

# 合并转发长图里的发言者头像：非头像侧用首字圆底占位。
AVATAR_SIZE = 46
AVATAR_GAP = 12
AVATAR_PALETTE = (
    ("#dbe7ff", "#2456c9"),
    ("#dff3e4", "#1f7a43"),
    ("#ffe8cc", "#a8590c"),
    ("#f3e0ff", "#7a35a8"),
    ("#ffe0e6", "#b32b4f"),
    ("#d9f1f3", "#1a6e78"),
    ("#e6e9f5", "#3f4a8a"),
    ("#fbe9c8", "#8a6508"),
)

_FORMAT_EXT = {
    "JPEG": "jpg",
    "PNG": "png",
    "WEBP": "webp",
    "GIF": "gif",
    "BMP": "bmp",
}


class RenderError(RuntimeError):
    """图片或文档无法忠实渲染：保存方不得把它降级为成功。"""


class RenderLimitError(RenderError):
    """单张图超过安全尺寸上限：不得自动分页或缩成小图。"""


@dataclass(frozen=True)
class ImageInfo:
    ext: str
    width: int
    height: int
    animated: bool


@dataclass(frozen=True)
class RenderResult:
    png: bytes
    width: int
    height: int


def probe_image(data: bytes) -> ImageInfo:
    """校验原始图片字节。只有能完整解码的图片才允许入库。"""
    if not data:
        raise RenderError("图片数据为空")
    try:
        with PILImage.open(io.BytesIO(data)) as im:
            fmt = (im.format or "").upper()
            animated = bool(getattr(im, "is_animated", False)) or (
                getattr(im, "n_frames", 1) > 1
            )
            width, height = im.size
            im.load()
    except Exception as exc:  # noqa: BLE001 - Pillow 的解码异常类型不统一
        raise RenderError(f"图片无法完整解码：{exc}") from exc
    if not fmt or width < 1 or height < 1:
        raise RenderError("图片缺少有效的格式或尺寸")
    ext = _FORMAT_EXT.get(fmt, fmt.lower() or "bin")
    return ImageInfo(ext=ext, width=int(width), height=int(height), animated=animated)


# ---------- 字体与字符切分 ----------

_FONT_CACHE: dict[tuple[int, bool], ImageFont.FreeTypeFont] = {}
_EMOJI_CACHE: dict[int, ImageFont.FreeTypeFont] = {}


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    key = (size, bold)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    if not FONT_REGULAR.is_file():
        raise RenderError("缺少内置字体 assets/NotoSansSC.ttf，请完整安装插件")
    font = ImageFont.truetype(str(FONT_REGULAR), size=size)
    try:
        font.set_variation_by_name("Bold" if bold else "Regular")
    except Exception:  # noqa: BLE001 - 非可变字体或缺少该命名实例
        pass
    _FONT_CACHE[key] = font
    return font


def _emoji_font(size: int) -> ImageFont.FreeTypeFont:
    cached = _EMOJI_CACHE.get(size)
    if cached is not None:
        return cached
    if not FONT_EMOJI.is_file():
        raise RenderError("缺少内置表情字体 assets/NotoEmoji.ttf，请完整安装插件")
    font = ImageFont.truetype(str(FONT_EMOJI), size=size)
    _EMOJI_CACHE[size] = font
    return font


def _is_emoji(piece: str) -> bool:
    for ch in piece:
        cp = ord(ch)
        if (
            0x1F000 <= cp <= 0x1FAFF
            or 0x2600 <= cp <= 0x27BF
            or cp in (0x2B50, 0x2B55, 0xFE0F)
        ):
            return True
    return False


_JOINERS = ("\u200d",)


def _graphemes(text: str) -> list[str]:
    """按字素簇切分：组合标记、变体选择符、肤色修饰、ZWJ 表情不拆开。"""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        cluster = text[i]
        i += 1
        while i < n:
            ch = text[i]
            cp = ord(ch)
            cat = unicodedata.category(ch)
            prev = cluster[-1]
            if (
                cat in ("Mn", "Me", "Mc")
                or cp in (0xFE0F, 0xFE0E, 0x20E3)
                or 0x1F3FB <= cp <= 0x1F3FF
                or prev in _JOINERS
                or ch in _JOINERS
            ):
                cluster += ch
                i += 1
                continue
            break
        out.append(cluster)
    return out


def _sanitize(text: str) -> str:
    """统一换行并移除控制字符（保留换行/制表符），防止不可见字符撑破排版。"""
    chars: list[str] = []
    for ch in str(text or "").replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\n":
            chars.append(ch)
        elif ch == "\t":
            chars.append("    ")
        elif unicodedata.category(ch) == "Cc" or ch == "\u200b":
            continue
        else:
            chars.append(ch)
    return "".join(chars)


# ---------- 布局与绘制操作 ----------

@dataclass
class _Rect:
    box: tuple[int, int, int, int]
    fill: str
    outline: str = ""
    radius: int = 0
    role: str = ""


@dataclass
class _Text:
    x: int
    y: int
    pieces: list[tuple[str, Any, float]]
    fill: str


@dataclass
class _Img:
    x: int
    y: int
    image: Any


@dataclass
class _Avatar:
    x: int
    y: int
    size: int
    image: Any
    fill: str
    initial: str
    initial_fill: str


class _Layout:
    """向一个虚拟画布追加操作；不立即绘制，以便整体平移嵌套卡片。"""

    def __init__(self, width: int, max_height: int):
        self.width = width
        self.max_height = max_height
        self.ops: list[Any] = []
        self.y = 0

    def _reserve(self, height: int) -> bool:
        if self.y + height > self.max_height:
            return False
        return True

    def _check(self, height: int) -> None:
        if not self._reserve(height):
            raise RenderLimitError(
                f"内容超过单张长图上限（宽 {self.width}px、高 {self.max_height}px）。"
                "为避免自动分页或把文字缩得难以辨认，本次未保存；请精简内容后重试。"
            )

    def gap(self, px: int) -> None:
        self.y += max(0, int(px))

    def _pieces(
        self,
        line: str,
        size: int,
        bold: bool,
        color: str,
    ) -> tuple[list[tuple[str, Any, float]], float]:
        base = _font(size, bold)
        emoji = _emoji_font(size)
        pieces: list[tuple[str, Any, float]] = []
        total = 0.0
        for cluster in _graphemes(line):
            font = emoji if _is_emoji(cluster) else base
            width = float(font.getlength(cluster))
            # 单个字符不能比整行还宽：极端字素直接报错，不裁切。
            if width > self.max_line_width:
                raise RenderError("存在宽度超过整行的不可拆分字素")
            pieces.append((cluster, font, width))
            total += width
        return pieces, total

    def apply_line_width(self, width: int) -> None:
        self.max_line_width = max(1, int(width))

    def text(
        self,
        text: str,
        size: int,
        bold: bool,
        color: str,
        x: int,
        max_width: int,
        line_gap: int = 5,
        paragraph_gap: int = 3,
    ) -> None:
        """按宽度换行写入文字；保留空行但去掉每行尾部多余空白。"""
        self.apply_line_width(max_width)
        font = _font(size, bold)
        ascent, descent = font.getmetrics()
        line_h = ascent + descent + line_gap
        for line in _sanitize(text).split("\n"):
            if not line:
                self._check(line_h // 2)
                self.y += max(2, line_h // 2)
                continue
            pieces, total = self._pieces(line, size, bold, color)
            if total <= max_width:
                lines = [pieces]
            else:
                lines = []
                current: list[tuple[str, Any, float]] = []
                cur_w = 0.0
                for piece in pieces:
                    pw = piece[2]
                    if current and cur_w + pw > max_width:
                        lines.append(current)
                        current = []
                        cur_w = 0.0
                    current.append(piece)
                    cur_w += pw
                if current:
                    lines.append(current)
            for line_pieces in lines:
                self._check(line_h)
                self.ops.append(_Text(x, self.y, line_pieces, color))
                self.y += line_h
            self.gap(paragraph_gap)

    def image(self, data: bytes, x: int, max_width: int, max_height: int) -> None:
        try:
            with PILImage.open(io.BytesIO(data)) as im:
                animated = bool(getattr(im, "is_animated", False)) or (
                    getattr(im, "n_frames", 1) > 1
                )
                if im.mode in ("RGBA", "LA") or (
                    im.mode == "P" and "transparency" in im.info
                ):
                    frame = im.convert("RGBA")
                else:
                    frame = im.convert("RGB")
                w, h = frame.size
        except Exception as exc:  # noqa: BLE001
            raise RenderError(f"嵌入图片无法解码：{exc}") from exc
        scale = min(1.0, max_width / max(1, w), max_height / max(1, h))
        nw = max(1, int(round(w * scale)))
        nh = max(1, int(round(h * scale)))
        if nw != w or nh != h:
            frame = frame.resize((nw, nh), PILImage.LANCZOS)
        self._check(nh + 6)
        self.ops.append(_Img(x, self.y, frame))
        self.y += nh + 6
        if animated:
            self.text(
                "动图，仅显示首帧（原图单独保存）", 19, False, SUBTEXT, x, max_width
            )

    def rectangle(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        fill: str,
        outline: str = "",
        radius: int = 0,
        role: str = "",
    ) -> None:
        self.ops.append(_Rect((x, y, x + w - 1, y + h - 1), fill, outline, radius, role))

    def avatar(self, uin: str, name: str, data: bytes | None, x: int) -> None:
        """在 x 处当前 y 放一个圆形头像（无图时首字圆底占位）；不推进 y。"""
        uin = str(uin or "").strip()
        label = _first_grapheme(name)
        key = (uin or name or "?").encode("utf-8")
        fill, ink = AVATAR_PALETTE[
            int(hashlib.md5(key).hexdigest()[:8], 16) % len(AVATAR_PALETTE)
        ]
        frame = None
        if data:
            try:
                frame = _avatar_frame(data, AVATAR_SIZE)
            except RenderError:
                frame = None
        self.ops.append(
            _Avatar(x, self.y, AVATAR_SIZE, frame, fill, label, ink)
        )

    def draw(self, height: int) -> bytes:
        canvas = PILImage.new("RGB", (self.width, height), BG)
        draw = ImageDraw.Draw(canvas)
        for op in self.ops:
            if isinstance(op, _Rect):
                if op.radius:
                    draw.rounded_rectangle(
                        op.box,
                        radius=op.radius,
                        fill=op.fill or None,
                        outline=op.outline or None,
                    )
                else:
                    draw.rectangle(
                        op.box, fill=op.fill or None, outline=op.outline or None
                    )
            elif isinstance(op, _Text):
                x = op.x
                for piece, font, width in op.pieces:
                    draw.text((x, op.y), piece, font=font, fill=op.fill)
                    x += width
            elif isinstance(op, _Img):
                if op.image.mode == "RGBA":
                    canvas.paste(op.image, (op.x, op.y), op.image)
                else:
                    canvas.paste(op.image, (op.x, op.y))
            elif isinstance(op, _Avatar):
                if op.image is not None:
                    canvas.paste(op.image, (op.x, op.y), op.image)
                else:
                    draw.ellipse(
                        (op.x, op.y, op.x + op.size - 1, op.y + op.size - 1),
                        fill=op.fill,
                    )
                    if op.initial:
                        font = _font(max(14, op.size // 2), True)
                        box = draw.textbbox((0, 0), op.initial, font=font)
                        tw = box[2] - box[0]
                        th = box[3] - box[1]
                        draw.text(
                            (
                                op.x + (op.size - tw) / 2 - box[0],
                                op.y + (op.size - th) / 2 - box[1],
                            ),
                            op.initial,
                            font=font,
                            fill=op.initial_fill,
                        )
        return canvas


def _first_grapheme(name: str) -> str:
    text = str(name or "").strip()
    if not text:
        return "?"
    cluster = _graphemes(text) if text else []
    return cluster[0] if cluster else "?"


def _avatar_frame(data: bytes, size: int) -> Any:
    """把任意头像字节裁成居中正方形并做成圆形 RGBA 位图。"""
    try:
        with PILImage.open(io.BytesIO(data)) as im:
            if getattr(im, "is_animated", False) or getattr(im, "n_frames", 1) > 1:
                im.seek(0)
            frame = im.convert("RGB")
    except Exception as exc:  # noqa: BLE001
        raise RenderError(f"头像图片无法解码：{exc}") from exc
    w, h = frame.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    frame = frame.crop((left, top, left + side, top + side))
    frame = frame.resize((size, size), PILImage.LANCZOS).convert("RGBA")
    scale = 4
    mask = PILImage.new("L", (size * scale, size * scale), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * scale - 1, size * scale - 1), fill=255)
    mask = mask.resize((size, size), PILImage.LANCZOS)
    frame.putalpha(mask)
    return frame


# ---------- 文档绘制 ----------

def _fmt_ts(ts: int, tz: Any = None) -> str:
    if ts <= 0:
        return ""
    try:
        from datetime import datetime

        return datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError, TypeError):
        return ""


def _zone(name: str):
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(str(name or "Asia/Shanghai"))
    except Exception:  # noqa: BLE001
        return None


def _node_name(node: dict) -> str:
    sender = node.get("sender") or {}
    return str(sender.get("name") or sender.get("id") or "未知用户")


def _node_uin(node: dict) -> str:
    sender = node.get("sender") or {}
    return str(sender.get("id") or "").strip()


def _draw_forward_node(
    L: _Layout,
    node: dict,
    images: Mapping[str, bytes],
    avatars: Mapping[str, bytes] | None,
    x: int,
    width: int,
    header_size: int,
    body_size: int,
    depth: int,
    image_max_height: int,
    tz: Any = None,
) -> None:
    """画一个转发子节点；带头像时头像在左，昵称与正文在右。"""
    ts = int(node.get("timestamp") or 0)
    header = _node_name(node) + (f"  ·  {_fmt_ts(ts, tz)}" if ts else "")
    if avatars is None:
        L.text(header, header_size, True, TEXT, x, width)
        L.gap(2)
        _draw_blocks(
            L,
            node.get("content") or [],
            images,
            x,
            width,
            body_size,
            depth,
            image_max_height=image_max_height,
            tz=tz,
        )
        return
    text_x = x + AVATAR_SIZE + AVATAR_GAP
    text_w = max(1, width - AVATAR_SIZE - AVATAR_GAP)
    start_y = L.y
    uin = _node_uin(node)
    data = avatars.get(uin) if uin else None
    # 头像略高于头行：圆顶与昵称行留一点视觉平衡，不覆盖后续节点。
    L.avatar(uin, _node_name(node), data, x)
    L.text(header, header_size, True, TEXT, text_x, text_w)
    L.gap(2)
    _draw_blocks(
        L,
        node.get("content") or [],
        images,
        text_x,
        text_w,
        body_size,
        depth,
        image_max_height=image_max_height,
        tz=tz,
        avatars=avatars,
    )
    # 正文比头像矮时仍给头像留足高度，保证下一个节点不压住头像。
    if L.y < start_y + AVATAR_SIZE:
        L.y = start_y + AVATAR_SIZE


def _draw_blocks(
    L: _Layout,
    blocks: list[dict],
    images: Mapping[str, bytes],
    x: int,
    width: int,
    size: int = 27,
    depth: int = 0,
    image_max_height: int = 640,
    tz: Any = None,
    avatars: Mapping[str, bytes] | None = None,
) -> None:
    if depth > 8:
        raise RenderLimitError("合并转发嵌套超过 8 层，无法安全渲染")
    any_block = False
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            text = str(block.get("text") or "")
            if not text.strip():
                continue
            any_block = True
            L.text(text.rstrip("\n"), size, False, TEXT, x, width)
        elif kind == "mention":
            any_block = True
            label = "@" + str(block.get("name") or block.get("id") or "有人")
            L.text(label, size, False, ACCENT, x, width)
        elif kind == "placeholder":
            any_block = True
            label = str(block.get("label") or "[未渲染内容]")
            L.text(label, size, False, SUBTEXT, x, width)
        elif kind == "image":
            digest = str(block.get("resource") or "")
            data = images.get(digest)
            if not data:
                raise RenderError("存档缺少图片素材，无法渲染")
            any_block = True
            L.image(data, x, width, image_max_height)
            L.gap(4)
        elif kind == "forward":
            any_block = True
            children = block.get("children") or []
            _draw_forward_card(
                L, children, images, x, width, size, depth + 1, tz=tz, avatars=avatars
            )
    if not any_block:
        L.text(PLACEHOLDER_EMPTY, size, False, SUBTEXT, x, width)


def _draw_forward_card(
    L: _Layout,
    children: list[dict],
    images: Mapping[str, bytes],
    x: int,
    width: int,
    size: int,
    depth: int,
    tz: Any = None,
    avatars: Mapping[str, bytes] | None = None,
) -> None:
    if depth > 8:
        raise RenderLimitError("合并转发嵌套超过 8 层，无法安全渲染")
    pad = 14
    inner_w = width - pad * 2
    inner = _Layout(L.width, L.max_height)
    inner.apply_line_width(inner_w)
    inner.rectangle(
        0, 0, inner_w + pad * 2, 10, QUOTE_BG, QUOTE_BORDER, radius=10, role="nested"
    )
    inner.y = pad
    inner.text(
        f"合并转发 · 共 {len(children)} 条", 22, True, ACCENT, pad, inner_w
    )
    inner.gap(6)
    for i, child in enumerate(children):
        if not isinstance(child, dict):
            continue
        if i:
            inner.gap(12)
        _draw_forward_node(
            inner,
            child,
            images,
            avatars,
            pad,
            inner_w,
            22,
            max(20, size - 1),
            depth,
            max(160, min(520, L.max_height // 4)),
            tz=tz,
        )
    inner.gap(pad)
    card_h = inner.y + 4
    L._check(card_h + 10)
    # 修正首个背景矩形的高度（它在子项之前入栈，保证绘制顺序）。
    inner.ops[0].box = (x, L.y, x + width - 1, L.y + card_h - 1)  # type: ignore[union-attr]
    for op in inner.ops[1:]:
        if isinstance(op, _Rect):
            op.box = (
                op.box[0] + x,
                op.box[1] + L.y,
                op.box[2] + x,
                op.box[3] + L.y,
            )
        else:
            op.x += x
            op.y += L.y
    L.ops.extend(inner.ops)
    L.y += card_h
    L.gap(8)


def render_archive(
    doc: dict,
    images: Mapping[str, bytes] | None = None,
    *,
    avatars: Mapping[str, bytes] | None = None,
    width: int = DEFAULT_WIDTH,
    max_height: int = DEFAULT_MAX_HEIGHT,
    tzname: str = "Asia/Shanghai",
) -> RenderResult:
    """渲染一张 PNG 长图；失败抛 RenderError / RenderLimitError。"""
    if width < 320 or width > 1440:
        raise RenderError("渲染宽度不在安全范围内")
    if max_height < 400 or max_height > 30000:
        raise RenderError("渲染高度上限不在安全范围内")
    if not isinstance(doc, dict):
        raise RenderError("文档格式错误")
    images = images or {}
    # 显式传入映射（即使为空）表示「带头像列」的新式转发；None 保持旧版无头像布局。
    avatar_map = avatars
    content_w = width - PADDING * 2
    inner_w = content_w - CARD_PAD * 2
    kind = str(doc.get("kind") or "message")
    L = _Layout(width, max_height)
    L.apply_line_width(inner_w)
    L.y = PADDING

    inner = _Layout(width, max_height)
    inner.apply_line_width(inner_w)
    inner.rectangle(
        0, 0, inner_w + CARD_PAD * 2, 10, CARD, CARD_BORDER, radius=RADIUS, role="main"
    )
    inner.y = CARD_PAD

    tz = _zone(tzname)
    ts = int(doc.get("timestamp") or 0)
    # 有原消息时间显示原时间；旧数据没有时只显示可确定的收录时间（不带“原消息”）。
    ts_text = _fmt_ts(ts, tz) if ts > 0 else _fmt_ts(int(doc.get("archive_time") or 0), tz)
    if kind == "forward":
        inner.text(
            f"合并转发 · 共 {len(doc.get('children') or [])} 条",
            29,
            True,
            TEXT,
            CARD_PAD,
            inner_w,
        )
        if ts_text:
            inner.text(f"{_node_name(doc)}  ·  原消息时间 {ts_text}", 20, False, SUBTEXT, CARD_PAD, inner_w)
        inner.gap(10)
        if not doc.get("children"):
            inner.text(PLACEHOLDER_EMPTY, 27, False, SUBTEXT, CARD_PAD, inner_w)
        for i, child in enumerate(doc.get("children") or []):
            if not isinstance(child, dict):
                continue
            if i:
                inner.gap(14)
            _draw_forward_node(
                inner,
                child,
                images,
                avatar_map,
                CARD_PAD,
                inner_w,
                23,
                27,
                depth=0,
                image_max_height=640,
                tz=tz,
            )
    else:
        inner.text(_node_name(doc), 30, True, TEXT, CARD_PAD, inner_w)
        if ts_text:
            inner.text(ts_text, 20, False, SUBTEXT, CARD_PAD, inner_w)
        inner.gap(10)
        _draw_blocks(
            inner,
            doc.get("content") or [],
            images,
            CARD_PAD,
            inner_w,
            27,
            depth=0,
            image_max_height=680,
            tz=tz,
        )

    inner.gap(CARD_PAD - 2)
    card_h = inner.y
    L._check(card_h + 70)
    card_y = L.y
    inner.ops[0].box = (  # type: ignore[union-attr]
        PADDING,
        card_y,
        PADDING + content_w - 1,
        card_y + card_h - 1,
    )
    for op in inner.ops[1:]:
        if isinstance(op, _Rect):
            op.box = (
                op.box[0] + PADDING,
                op.box[1] + card_y,
                op.box[2] + PADDING,
                op.box[3] + card_y,
            )
        else:
            op.x += PADDING
            op.y += card_y
    L.ops.extend(inner.ops)
    L.y = card_y + card_h
    L.gap(12)

    code = str(doc.get("id") or "")[:8]
    footer = "语录存档" + (f" · 编号 {code}" if code else "")
    L.text(footer, 19, False, SUBTEXT, PADDING + 4, content_w - 8)
    total_h = L.y + PADDING
    # L.text 在检查时用的是当前 L.max_height；页脚加内边距后统一检查一次。
    if total_h > max_height:
        raise RenderLimitError("生成的图片超过单张上限")
    canvas = L.draw(int(total_h))
    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    png = buf.getvalue()
    try:
        with PILImage.open(io.BytesIO(png)) as check:
            if check.format != "PNG" or check.size != (width, int(total_h)):
                raise RenderError("渲染结果自检失败")
    except RenderError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RenderError(f"渲染结果无法重新打开：{exc}") from exc
    return RenderResult(png=png, width=width, height=int(total_h))


def is_pure_image_message(doc: dict) -> bool:
    """普通消息只含图片与空白文本时，发送清单直接指向原图。"""
    if str(doc.get("kind") or "message") != "message":
        return False
    blocks = [b for b in doc.get("content") or [] if isinstance(b, dict)]
    images = [b for b in blocks if b.get("type") == "image"]
    if not images:
        return False
    for block in blocks:
        if block.get("type") == "image":
            if not block.get("resource"):
                return False
        elif block.get("type") == "text":
            if str(block.get("text") or "").strip():
                return False
        else:
            return False
    return True


def document_images(doc: dict) -> list[str]:
    """按文档顺序返回引用的全部资源摘要（包括嵌套转发），可重复。"""
    out: list[str] = []

    def walk_blocks(blocks: list[dict]) -> None:
        for block in blocks or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "image" and block.get("resource"):
                out.append(str(block["resource"]))
            elif block.get("type") == "forward":
                for child in block.get("children") or []:
                    if isinstance(child, dict):
                        walk_blocks(child.get("content") or [])

    if str(doc.get("kind") or "message") == "forward":
        walk_blocks(doc.get("content") or [])
        for child in doc.get("children") or []:
            if isinstance(child, dict):
                walk_blocks(child.get("content") or [])
    else:
        walk_blocks(doc.get("content") or [])
    return out
