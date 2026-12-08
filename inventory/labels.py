"""T50-oriented QR and Code 128 label PNGs (203 dpi, black on white)."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import segno
from PIL import Image, ImageDraw, ImageFont

from inventory.code128 import code128_bits

# T50 is 203 dpi = 8 dots/mm. The print head covers 48 mm of a 50 mm tape.
DPI = 203
DOTS_PER_MM = 8
LABEL_SIZE_SESSION_KEY = "qr_label_size"
LABEL_CODE_SESSION_KEY = "label_code_kind"
DEFAULT_SIZE_KEY = "40x30"
CODE_QR = "qr"
CODE_BARCODE = "barcode"

# First match wins: DejaVu on Debian/Ubuntu (fonts-dejavu-core) or Fedora
# (dejavu-sans-fonts), then Liberation and Noto. Without any of them Pillow's own
# scalable font is used; it lacks some symbols (→, ×), so install DejaVu.
_FONT_CANDIDATES = {
    False: (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/liberation-sans-fonts/LiberationSans-Regular.ttf",
        "/usr/share/fonts/google-noto/NotoSans-Regular.ttf",
    ),
    True: (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/liberation-sans-fonts/LiberationSans-Bold.ttf",
        "/usr/share/fonts/google-noto/NotoSans-Bold.ttf",
    ),
}


def _font_path(bold: bool) -> Path | None:
    return next((Path(p) for p in _FONT_CANDIDATES[bold] if Path(p).exists()), None)


_FONT_REGULAR = _font_path(False)
_FONT_BOLD = _font_path(True)

# Inner inset, ~3× the previous values, so die-cut / head margins do not clip.
MARGIN_LARGE_MM = 9.0
MARGIN_MEDIUM_MM = 4.2
MARGIN_COMPACT_MM = 3.6
# The cable flag's faces are only 15 mm deep: keep the edge narrow so the code and
# the type can be large. 1.5 mm is still a 4-module quiet zone at 3 dots/module.
MARGIN_CABLE_MM = 1.5


def mm_to_px(mm: float) -> int:
    return max(1, round(mm * DOTS_PER_MM))


def _px(mm: float, scale: int) -> int:
    return mm_to_px(mm) * scale


@dataclass(frozen=True)
class LabelSize:
    key: str
    name: str
    hint: str
    layout: str
    width_mm: float
    height_mm: float

    @property
    def width_px(self) -> int:
        return mm_to_px(self.width_mm)

    @property
    def height_px(self) -> int:
        return mm_to_px(self.height_mm)

    @property
    def default_code(self) -> str:
        return CODE_BARCODE if self.layout in {"compact", "cable"} else CODE_QR

    @property
    def sil_box_style(self) -> str:
        """Picker size at the shared mm scale (must match app.css; no inline styles)."""
        w, h = sil_rem(self.width_mm, self.height_mm)
        return f"width:{w:.3f}rem;height:{h:.3f}rem;"


LABEL_SIZES: dict[str, LabelSize] = {
    "50x80": LabelSize(
        "50x80",
        "50 × 80 mm",
        "QR, name, number, and location",
        "large",
        50,
        80,
    ),
    "40x30": LabelSize(
        "40x30",
        "40 × 30 mm",
        "Large QR, inventory number and name beside",
        "medium",
        40,
        30,
    ),
    "40x20": LabelSize(
        "40x20",
        "40 × 20 mm",
        "Compact: barcode recommended",
        "compact",
        40,
        20,
    ),
    "30x20": LabelSize(
        "30x20",
        "30 × 20 mm",
        "Small parts: barcode recommended",
        "compact",
        30,
        20,
    ),
    "cable-flag": LabelSize(
        "cable-flag",
        "Cable flag",
        "45 × 65 mm: two 45 × 15 mm faces + 35 mm tail; barcode recommended",
        "cable",
        45,
        30,
    ),
}

LABEL_SIZE_LIST = tuple(LABEL_SIZES.values())

# Picker silhouettes share one mm scale so 50×80 is larger than 40×30, not a thin bar.
SIL_FIT_W_REM = 5.5
SIL_FIT_H_REM = 4.0
# Cable flag (width across the head x length along the tape), leading edge first
# (feed order checked on the roll, 2026-12-07): a 45 x 30 mm printable flag,
# folded in the middle into two 45 x 15 mm faces, then the 7 x 35 mm tail that
# wraps round the cable. The page is the flag only: with the blank tail on it
# (a full 65 mm page) the T50 pushed out a second label (tested 2026-12-08).
CABLE_FLAG_MM = (45.0, 30.0)
CABLE_FACE_MM = (45.0, 15.0)
CABLE_TAB_MM = (7.0, 35.0)


def silhouette_scale() -> float:
    max_w = max(s.width_mm for s in LABEL_SIZES.values())
    max_h = max(s.height_mm for s in LABEL_SIZES.values())
    return min(SIL_FIT_W_REM / max_w, SIL_FIT_H_REM / max_h)


def sil_rem(width_mm: float, height_mm: float) -> tuple[float, float]:
    scale = silhouette_scale()
    return width_mm * scale, height_mm * scale


def get_label_size(key: str | None) -> LabelSize:
    if key and key in LABEL_SIZES:
        return LABEL_SIZES[key]
    return LABEL_SIZES[DEFAULT_SIZE_KEY]


def get_label_code(key: str | None, size: LabelSize | None = None) -> str:
    if key in {CODE_QR, CODE_BARCODE}:
        return key
    if size is not None:
        return size.default_code
    return CODE_QR


_PROBE = ImageDraw.Draw(Image.new("RGB", (1, 1)))
_PROBE.fontmode = "1"


def _font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = _FONT_BOLD if bold else _FONT_REGULAR
    if path is not None:
        try:
            return ImageFont.truetype(str(path), max(1, size))
        except OSError:
            pass
    # Scalable (Pillow >= 10.1), unlike the old fixed 11 px bitmap default.
    return ImageFont.load_default(max(1, size))


def _fit_font(text: str, max_width: int, max_px: int, *, bold: bool = False, min_px: int = 8):
    lo, hi = min_px, max(min_px, max_px)
    best = min_px
    sample = text or " "
    while lo <= hi:
        mid = (lo + hi) // 2
        font = _font(mid, bold=bold)
        if _PROBE.textlength(sample, font=font) <= max_width:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return _font(best, bold=bold)


def _qr(url: str, box_px: int, *, border: int | None = None, error: str = "m") -> Image.Image:
    """Integer-module QR, centered in box_px so thermal dots stay aligned."""
    qr = segno.make(url, error=error)
    if border is None:
        # Small boxes: the label pad is the quiet zone; extra modules steal scan size.
        border = 2 if box_px >= mm_to_px(24) else 0
    modules = qr.symbol_size(scale=1, border=border)[0]
    scale = max(1, box_px // modules)
    buf = BytesIO()
    qr.save(buf, kind="png", scale=scale, border=border, dark="#000000", light="#ffffff")
    buf.seek(0)
    tile = Image.open(buf).convert("RGB")
    if tile.size[0] > box_px:
        tile = tile.resize((box_px, box_px), Image.Resampling.NEAREST)
    canvas = Image.new("RGB", (box_px, box_px), "white")
    x = (box_px - tile.size[0]) // 2
    y = (box_px - tile.size[1]) // 2
    canvas.paste(tile, (x, y))
    return canvas


def _ellipsize(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> str:
    text = text or ""
    if draw.textlength(text, font=font) <= max_width:
        return text
    ell = "…"
    if not text:
        return ""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi) // 2
        trial = text[:mid].rstrip() + ell
        if draw.textlength(trial, font=font) <= max_width:
            lo = mid + 1
        else:
            hi = mid
    cut = max(1, lo - 1)
    return text[:cut].rstrip() + ell


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int, max_lines: int) -> list[str]:
    words = (text or "").split()
    if not words:
        return []
    lines: list[str] = []
    current = ""
    truncated = False
    for i, word in enumerate(words):
        trial = word if not current else f"{current} {word}"
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
            continue
        if current:
            lines.append(current)
        current = word
        if len(lines) == max_lines:
            truncated = True
            break
    if current and len(lines) < max_lines:
        lines.append(current)
    if len(lines) == max_lines:
        last = lines[-1] + (" …" if truncated else "")
        lines[-1] = _ellipsize(draw, last, font, max_width)
    return lines[:max_lines]


def _paste_qr(
    canvas: Image.Image, url: str, box: int, xy: tuple[int, int], *, error: str = "m"
) -> None:
    canvas.paste(_qr(url, box, error=error), xy)


def _barcode_image(data: str, width: int, height: int) -> Image.Image:
    bits = code128_bits(data or "0")
    quiet = 10
    modules = quiet * 2 + len(bits)
    module_px = max(1, width // modules)
    bar_w = module_px * modules
    img = Image.new("RGB", (max(width, bar_w), max(1, height)), "white")
    draw = ImageDraw.Draw(img)
    x = (img.size[0] - bar_w) // 2 + quiet * module_px
    y1 = img.size[1] - 1
    for bit in bits:
        if bit == "1":
            draw.rectangle((x, 0, x + module_px - 1, y1), fill=0)
        x += module_px
    if img.size[0] > width:
        left = (img.size[0] - width) // 2
        img = img.crop((left, 0, left + width, img.size[1]))
    return img


def _paste_barcode(canvas: Image.Image, data: str, box: tuple[int, int, int, int]) -> None:
    x, y, w, h = box
    if w < 8 or h < 4:
        return
    canvas.paste(_barcode_image(data, w, h), (x, y))


def _draw_text_block(draw, lines, font, x, y, line_gap=4, fill=0, max_y=None):
    for line in lines:
        bbox = draw.textbbox((x, y), line, font=font)
        if max_y is not None and bbox[3] > max_y:
            break
        draw.text((x, y), line, font=font, fill=fill)
        y = bbox[3] + line_gap
    return y


def _sharp_text_image(width: int, height: int, painter) -> Image.Image:
    """Paint hinted 1-bit type at native 203 dpi (same pixel grid as barcode bars)."""
    layer = Image.new("RGB", (max(1, width), max(1, height)), "white")
    draw = ImageDraw.Draw(layer)
    draw.fontmode = "1"
    painter(draw, 1)
    return layer


def render_label_png(
    url: str,
    title: str,
    subtitle: str,
    extra: str,
    size: LabelSize,
    *,
    code: str = CODE_QR,
    barcode_data: str = "",
) -> bytes:
    code = get_label_code(code, size)
    payload = barcode_data or subtitle or title
    if size.layout == "cable":
        img = _render_cable(url, title, subtitle, code=code, barcode_data=payload)
    elif size.layout == "large":
        img = _render_large(url, title, subtitle, extra, size, code=code, barcode_data=payload)
    elif size.layout == "medium":
        img = _render_medium(url, title, subtitle, size, code=code, barcode_data=payload)
    else:
        img = _render_compact(url, title, subtitle, size, code=code, barcode_data=payload)
    buf = BytesIO()
    img.save(buf, format="PNG", dpi=(DPI, DPI), optimize=True)
    return buf.getvalue()


def _render_large(url, title, subtitle, extra, size: LabelSize, *, code, barcode_data) -> Image.Image:
    img = Image.new("RGB", (size.width_px, size.height_px), "white")
    pad = mm_to_px(MARGIN_LARGE_MM)
    if code == CODE_BARCODE:
        bar_h = min(mm_to_px(14), size.height_px // 4)
        _paste_barcode(
            img, barcode_data, (pad, pad, size.width_px - 2 * pad, bar_h)
        )
        text_y = pad + bar_h + mm_to_px(2)
    else:
        qr_box = min(size.width_px - 2 * pad, mm_to_px(36))
        _paste_qr(img, url, qr_box, ((size.width_px - qr_box) // 2, pad))
        text_y = pad + qr_box + mm_to_px(2)
    text_h = size.height_px - pad - text_y
    text_w = size.width_px - 2 * pad
    if text_w > 4 and text_h > 4:
        img.paste(
            _sharp_text_image(
                text_w,
                text_h,
                lambda draw, s: _paint_stacked_text(
                    draw,
                    s,
                    text_w,
                    text_h,
                    title,
                    subtitle,
                    extra,
                    title_px=26,
                    sub_px=20,
                    extra_px=18,
                    title_lines=3,
                    extra_lines=2,
                ),
            ),
            (pad, text_y),
        )
    return img


def _paint_stacked_text(
    draw,
    s,
    width,
    height,
    title,
    subtitle,
    extra,
    *,
    title_px,
    sub_px,
    extra_px,
    title_lines,
    extra_lines,
):
    pad = s
    x = pad
    y = pad
    max_w = width * s - 2 * pad
    max_y = height * s - pad
    gap = 4 * s
    title_font = _font(title_px * s, bold=True)
    y = _draw_text_block(
        draw, _wrap(draw, title, title_font, max_w, title_lines), title_font, x, y, gap, max_y=max_y
    )
    if subtitle:
        sub_font = _font(sub_px * s, bold=True)
        y = _draw_text_block(draw, [subtitle], sub_font, x, y, gap, max_y=max_y)
    if extra:
        extra_font = _font(extra_px * s)
        _draw_text_block(
            draw, _wrap(draw, extra, extra_font, max_w, extra_lines), extra_font, x, y, gap, max_y=max_y
        )


def _render_medium(url, title, subtitle, size: LabelSize, *, code, barcode_data) -> Image.Image:
    """QR uses the full printable height; barcode uses the full printable width."""
    img = Image.new("RGB", (size.width_px, size.height_px), "white")
    pad = mm_to_px(MARGIN_MEDIUM_MM)
    if code == CODE_BARCODE:
        inner_w = size.width_px - 2 * pad
        inner_h = size.height_px - 2 * pad
        bar_h = max(mm_to_px(8), int(inner_h * 0.42))
        _paste_barcode(img, barcode_data, (pad, pad, inner_w, bar_h))
        text_y = pad + bar_h + mm_to_px(1.2)
        text_h = size.height_px - pad - text_y
        if inner_w > 4 and text_h > 4:
            img.paste(
                _sharp_text_image(
                    inner_w,
                    text_h,
                    lambda draw, s: _paint_number_name(
                        draw, s, inner_w, text_h, title, subtitle, 18, 14
                    ),
                ),
                (pad, text_y),
            )
        return img
    qr_box = size.height_px - 2 * pad
    gap = mm_to_px(2.0)
    _paste_qr(img, url, qr_box, (pad, pad))
    col_x = pad + qr_box + gap
    col_w = size.width_px - col_x - pad
    col_h = qr_box
    if col_w > 4 and col_h > 4:
        strip = _sharp_text_image(
            col_h,
            col_w,
            lambda draw, s: _paint_medium_spine(draw, s, col_h, col_w, title, subtitle),
        )
        # Paint along the QR height, flip 180°, then stand the strip beside the QR.
        placed = strip.rotate(180, fillcolor="white").rotate(-90, expand=True, fillcolor="white")
        img.paste(placed, (col_x, pad))
    return img


def _paint_medium_spine(draw, s, width, height, title, subtitle):
    number = subtitle or title
    name = title if title and title != number else ""
    inset = max(s, _px(0.3, s))
    max_w = width * s - 2 * inset
    max_h = height * s - 2 * inset
    if name:
        num_font = _fit_font(number, max_w, int(max_h * 0.55), bold=True, min_px=max(8, 10 * s))
        name_font = _fit_font("Hg", max_w, int(max_h * 0.34), bold=False, min_px=max(8, 8 * s))
        num = number
        label = _ellipsize(draw, name, name_font, max_w)
        nb = draw.textbbox((0, 0), num, font=num_font)
        nmb = draw.textbbox((0, 0), label, font=name_font)
        gap = max(s, _px(0.35, s))
        block = (nb[3] - nb[1]) + gap + (nmb[3] - nmb[1])
        y0 = inset + max(0, (max_h - block) // 2)
        draw.text((inset, y0 - nb[1]), num, font=num_font, fill=0)
        y1 = y0 + (nb[3] - nb[1]) + gap
        draw.text((inset, y1 - nmb[1]), label, font=name_font, fill=0)
    else:
        num_font = _fit_font(number, max_w, int(max_h * 0.92), bold=True, min_px=max(8, 10 * s))
        nb = draw.textbbox((0, 0), number, font=num_font)
        y = inset + (max_h - (nb[3] - nb[1])) // 2 - nb[1]
        draw.text((inset, y), number, font=num_font, fill=0)


def _render_compact(url, title, subtitle, size: LabelSize, *, code, barcode_data) -> Image.Image:
    img = Image.new("RGB", (size.width_px, size.height_px), "white")
    pad = mm_to_px(MARGIN_COMPACT_MM)
    if code == CODE_BARCODE:
        inner_w = size.width_px - 2 * pad
        inner_h = size.height_px - 2 * pad
        bar_h = max(mm_to_px(6), int(inner_h * 0.52))
        _paste_barcode(img, barcode_data, (pad, pad, inner_w, bar_h))
        text_y = pad + bar_h + mm_to_px(0.8)
        text_h = size.height_px - pad - text_y
        if inner_w > 4 and text_h > 4:
            img.paste(
                _sharp_text_image(
                    inner_w,
                    text_h,
                    lambda draw, s: _paint_number_name(
                        draw, s, inner_w, text_h, title, subtitle, 14, 11
                    ),
                ),
                (pad, text_y),
            )
        return img
    qr_box = size.height_px - 2 * pad
    _paste_qr(img, url, qr_box, (pad, pad))
    x = pad + qr_box + mm_to_px(1.5)
    text_w = size.width_px - x - pad
    text_h = qr_box
    if text_w > 4 and text_h > 4:
        img.paste(
            _sharp_text_image(
                text_w,
                text_h,
                lambda draw, s: _paint_number_name(draw, s, text_w, text_h, title, subtitle, 16, 13),
            ),
            (x, pad),
        )
    return img


def _paint_number_name(draw, s, width, height, title, subtitle, num_px, name_px):
    number = subtitle or title
    inset = s
    max_w = width * s - 2 * inset
    max_y = height * s - inset
    y = inset
    num_font = _fit_font(number, max_w, num_px * s, bold=True, min_px=max(8, 8 * s))
    num = _ellipsize(draw, number, num_font, max_w)
    draw.text((inset, y), num, font=num_font, fill=0)
    bbox = draw.textbbox((inset, y), num, font=num_font)
    y = bbox[3] + 2 * s
    if title and title != number and y + 10 * s < max_y:
        name_font = _font(name_px * s)
        for line in _wrap(draw, title, name_font, max_w, 2):
            bbox = draw.textbbox((inset, y), line, font=name_font)
            if bbox[3] > max_y:
                break
            draw.text((inset, y), line, font=name_font, fill=0)
            y = bbox[3] + s


def _render_cable(url: str, title: str, number: str, *, code, barcode_data) -> Image.Image:
    """The 45 × 30 mm flag in print orientation (top = leading edge, fits the head).

    Face A, then face B turned 180° so both read upright once folded along the
    middle. The printer feeds the blank 35 mm tail on its own.
    """
    size = LABEL_SIZES["cable-flag"]
    canvas = Image.new("RGB", (size.width_px, size.height_px), "white")
    face_w, face_h = mm_to_px(CABLE_FACE_MM[0]), mm_to_px(CABLE_FACE_MM[1])
    face = _cable_face(
        url, title, number, face_w, face_h, code=code, barcode_data=barcode_data
    )
    canvas.paste(face, (0, 0))
    canvas.paste(face.rotate(180), (0, face_h))
    draw = ImageDraw.Draw(canvas)
    for x in range(0, face_w, 6):  # dotted fold line
        draw.point((x, face_h), fill=0)
        draw.point((x + 1, face_h), fill=0)
    return canvas


def _cable_face(
    url: str, title: str, number: str, width: int, height: int, *, code, barcode_data
) -> Image.Image:
    """One 45 × 15 mm face: as large a code and as large a type as the face allows."""
    face = Image.new("RGB", (width, height), "white")
    pad = mm_to_px(MARGIN_CABLE_MM)
    inner_w = width - 2 * pad
    inner_h = height - 2 * pad
    if code == CODE_BARCODE:
        # Bars across the whole face (3 dots per module for a short number),
        # number and name underneath.
        bar_h = mm_to_px(5.5)
        _paste_barcode(face, barcode_data, (pad, pad, inner_w, bar_h))
        text_y = pad + bar_h + mm_to_px(0.5)
        text_h = height - pad - text_y
        face.paste(
            _sharp_text_image(
                inner_w,
                text_h,
                lambda draw, s: _paint_cable_text(
                    draw, inner_w, text_h, title, number, num_px=26, name_px=19, name_lines=1
                ),
            ),
            (pad, text_y),
        )
        return face
    # QR over the full face depth. Level L keeps short URLs at version 3, so the
    # modules stay 3 dots (0.375 mm) wide instead of 2.
    _paste_qr(face, url, inner_h, (pad, pad), error="l")
    x = pad + inner_h + mm_to_px(1.5)
    text_w = width - x - pad
    face.paste(
        _sharp_text_image(
            text_w,
            inner_h,
            lambda draw, s: _paint_cable_text(
                draw, text_w, inner_h, title, number, num_px=34, name_px=20, name_lines=3
            ),
        ),
        (x, pad),
    )
    return face


def _paint_cable_text(draw, width, height, title, number, *, num_px, name_px, name_lines):
    """Inventory number in bold, then as much of the name as fits below it."""
    num_font = _fit_font(number, width, num_px, bold=True, min_px=12)
    top = draw.textbbox((0, 0), number, font=num_font)
    draw.text((0, -top[1]), number, font=num_font, fill=0)
    y = top[3] - top[1] + mm_to_px(0.5)
    if not title or title == number:
        return
    name_font = _font(name_px)
    line_h = draw.textbbox((0, 0), "Hg", font=name_font)
    line_h = line_h[3] - line_h[1] + 2
    fits = min(name_lines, (height - y) // line_h)
    if fits < 1:
        return
    for line in _wrap(draw, title, name_font, width, fits):
        bbox = draw.textbbox((0, 0), line, font=name_font)
        draw.text((0, y - bbox[1]), line, font=name_font, fill=0)
        y += line_h


def png_filename(stem: str, size: LabelSize, code: str = CODE_QR) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in stem).strip("-")
    extra = "" if get_label_code(code, size) == CODE_QR else "-barcode"
    return f"{safe}-{size.key}{extra}.png"

