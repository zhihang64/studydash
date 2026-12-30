"""学习通题面的「换形字体」解码（纯标准库，不引第三方字体库）。

学习通把题干和选项用一套重命名字形的 TTF 渲染：文字本身还是正常 Unicode，只是码位被
换成了形近字，人眼看到的是「海镐崧青州」这类乱码。页面里 ``<style id="cxSecretStyle">``
内联了那份字体（base64）。

还原办法：字形是唯一的。把内联字体的每个字形光栅化成 :data:`BITMAP` 方阵的二值位图，
再拿位图去比对一张离线生成的参考位图表（:data:`_GLYPH_PATH`），按 IoU 取最像的字符，
最后做一次全局双射（同一页里不同码位必然对应不同字符）消歧。

参考表由 SIL OFL 的 Noto Sans SC（与思源黑体同源设计，学习通内联字体的字形就出自它）
离线渲染生成，可由 ``tools/build_glyph_table.py`` 完整复现，不含第三方版权数据。

只依赖 :mod:`struct` / :mod:`zlib`：真字体解析只做必需的那一小块
（``head`` / ``maxp`` / ``loca`` / ``glyf`` / ``cmap``）。
"""

from __future__ import annotations

import base64
import hashlib
import math
import re
import struct
import unicodedata
import zlib
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

__all__ = [
    "BITMAP",
    "FontDecodeError",
    "clear_cache",
    "decode_text",
    "extract_font_base64",
    "font_table_loaded",
    "glyph_bitmap",
    "page_decoder",
]

_GLYPH_PATH = Path(__file__).resolve().parent / "data" / "glyph_bits.bin"
_GLYPH_MAGIC = b"SDFT"
_GLYPH_VERSION = 1

#: 位图边长（像素）。生成器与运行时必须一致，否则位图对不上。
BITMAP = 32
#: 字形归一化时四边的留白（像素）
PAD = 2
#: 二次贝塞尔展平步数。生成器与运行时必须一致。
FLAT_STEPS = 6
#: 每个码位保留几个候选（供双射消歧）
TOP_K = 8
#: IoU 低于这个值直接不认
MIN_IOU = 0.55

#: 页面样式里内联字体的写法
_RE_FONT = r"base64,([\w\W]+?)'"


class FontDecodeError(Exception):
    """字体加密解不开时抛这个（缺字体、缺参考表、字形对不上）。"""


# --------------------------------------------------------------------------- #
# 字形位图：轮廓 -> 32x32 二值方阵（打包成 int）
# --------------------------------------------------------------------------- #


def _flatten_one(seg: Sequence[tuple[int, int, int]], steps: int = FLAT_STEPS) -> list[tuple[float, float]]:
    """把一个轮廓的 TrueType 点序列展平成折线（二次贝塞尔按 ``steps`` 等分）。"""
    n = len(seg)
    if n < 2:
        return []
    on = [i for i in range(n) if seg[i][2] & 1]
    out: list[tuple[float, float]] = []
    if on:
        rotate = on[0]
        seq = [seg[(rotate + i) % n] for i in range(n)] + [seg[rotate]]
        cur = (float(seq[0][0]), float(seq[0][1]))
    else:
        # 整圈都是控制点：以首尾两点的中点为起点
        cur = ((seg[0][0] + seg[1][0]) / 2.0, (seg[0][1] + seg[1][1]) / 2.0)
        seq = [*list(seg), seg[0]]
    out.append(cur)
    i = 1
    guard = len(seq) + 1
    while i < len(seq) and guard > 0:
        guard -= 1
        p = seq[i]
        if p[2] & 1:
            cur = (float(p[0]), float(p[1]))
            out.append(cur)
            i += 1
            continue
        nxt = seq[i + 1] if i + 1 < len(seq) else seq[0]
        ctrl = (float(p[0]), float(p[1]))
        if nxt[2] & 1:
            endp = (float(nxt[0]), float(nxt[1]))
            i += 2
        else:
            endp = ((p[0] + nxt[0]) / 2.0, (p[1] + nxt[1]) / 2.0)
            i += 1
        for s in range(1, steps + 1):
            t = s / steps
            mt = 1.0 - t
            out.append(
                (
                    mt * mt * cur[0] + 2 * mt * t * ctrl[0] + t * t * endp[0],
                    mt * mt * cur[1] + 2 * mt * t * ctrl[1] + t * t * endp[1],
                )
            )
        cur = endp
    return out


def _contours(points: list[tuple[int, int, int]], ends: list[int]) -> list[list[tuple[float, float]]]:
    """按轮廓端点切段并展平，丢掉退化轮廓。"""
    out: list[list[tuple[float, float]]] = []
    start = 0
    for end in ends:
        seg = points[start : end + 1]
        start = end + 1
        if len(seg) >= 2:
            flat = _flatten_one(seg)
            if len(flat) >= 3:
                out.append(flat)
    return out


def _raster(
    contours: list[list[tuple[float, float]]],
    size: int = BITMAP,
    pad: int = PAD,
    frame: tuple[float, float, float] | None = None,
) -> int:
    """扫描线 + 奇偶规则填充成 ``size x size`` 二值位图，返回打包好的 int。

    位序：``bit = row * size + col``。不能用「逐轮廓多边形填充」——「园/国/回」这类
    带大内框的字，其外框内沿会把内部部件整片涂黑，只剩一个方框。

    ``frame`` 给定时按 ``(原点x, 原点y, 边长)`` 固定映射（字体 em 框），否则按字形
    自身 bbox 拉伸。**em 框映射更准**：它保留了字在字身框里的位置和大小，
    「一」「口」「日」这类同形字不会互相顶掉。
    """
    pts = [p for c in contours for p in c]
    if not pts:
        return 0
    inner = size - pad * 2
    if frame is not None:
        ox, oy, span = frame
        span = max(1e-6, span)
        scale = inner / span
        off_x = pad - ox * scale
        off_y = size - pad + oy * scale
    else:
        x0 = min(p[0] for p in pts)
        x1 = max(p[0] for p in pts)
        y0 = min(p[1] for p in pts)
        y1 = max(p[1] for p in pts)
        span_x = max(1e-6, x1 - x0)
        span_y = max(1e-6, y1 - y0)
        scale = min(inner / span_x, inner / span_y)
        off_x = pad + (inner - span_x * scale) / 2.0 - x0 * scale
        off_y = size - pad - (inner - span_y * scale) / 2.0 + y0 * scale
    edges: list[tuple[float, float, float, float]] = []
    for c in contours:
        mapped = [(off_x + p[0] * scale, off_y - p[1] * scale) for p in c]
        for i in range(len(mapped)):
            ax, ay = mapped[i]
            bx, by = mapped[(i + 1) % len(mapped)]
            if ay != by:
                edges.append((ax, ay, bx, by))
    if not edges:
        return 0
    bits = 0
    for row in range(size):
        yk = row + 0.5
        xs: list[float] = []
        for ax, ay, bx, by in edges:
            if (ay <= yk < by) or (by <= yk < ay):
                xs.append(ax + (yk - ay) * (bx - ax) / (by - ay))
        if len(xs) < 2:
            continue
        xs.sort()
        base = row * size
        for i in range(0, len(xs) - 1, 2):
            # 像素列 col 被判中的条件：lo <= col + 0.5 < hi
            c0 = max(0, math.ceil(xs[i] - 0.5))
            c1 = min(size, math.ceil(xs[i + 1] - 0.5))
            if c1 > c0:
                bits |= ((1 << (c1 - c0)) - 1) << (base + c0)
    return bits


def glyph_bitmap(
    points: list[tuple[int, int, int]],
    ends: list[int],
    frame: tuple[float, float, float] | None = None,
) -> int | None:
    """一组 TrueType 轮廓 -> 二值位图 int（空字形返回 None）。"""
    contours = _contours(points, ends)
    if not contours:
        return None
    bm = _raster(contours, frame=frame)
    return bm or None


# --------------------------------------------------------------------------- #
# 参考位图表：离线生成的「字符 -> 位图」
# --------------------------------------------------------------------------- #

_GLYPHS: tuple[list[int], list[int]] | None = None


def _load_glyphs() -> tuple[list[int], list[int]]:
    """载入参考位图表，返回 ``(升序码位, 对应位图)``。"""
    global _GLYPHS
    if _GLYPHS is not None:
        return _GLYPHS
    if not _GLYPH_PATH.exists():
        raise FontDecodeError(f"缺字形位图表：{_GLYPH_PATH}（跑 tools/build_glyph_table.py 生成）")
    try:
        raw = _GLYPH_PATH.read_bytes()
    except OSError as exc:
        raise FontDecodeError(f"字形位图表读不了：{exc}") from exc
    if len(raw) < 11 or raw[:4] != _GLYPH_MAGIC or raw[4] != _GLYPH_VERSION:
        raise FontDecodeError("字形位图表格式不对（magic/版本）")
    size = raw[5]
    if size != BITMAP:
        raise FontDecodeError(f"字形位图表边长 {size} 与本模块 {BITMAP} 不一致")
    count = struct.unpack_from("<I", raw, 6)[0]
    head_len = 10
    codes = list(struct.unpack_from(f"<{count}I", raw, head_len))
    step = size * size // 8
    try:
        body = zlib.decompress(raw[head_len + count * 4 :])
    except zlib.error as exc:
        raise FontDecodeError(f"字形位图表解压失败：{exc}") from exc
    if len(body) != count * step:
        raise FontDecodeError("字形位图表长度不符")
    bits = [int.from_bytes(body[i * step : (i + 1) * step], "little") for i in range(count)]
    _GLYPHS = (codes, bits)
    return _GLYPHS


def font_table_loaded() -> bool:
    """参考位图表是否已载入内存（给 doctor 用，不触发读盘）。"""
    return _GLYPHS is not None


def _rank(bm: int, codes: list[int], bits: list[int]) -> list[tuple[float, str]]:
    """单个位图对全表的 IoU 排名，返回前 :data:`TOP_K` 个 ``(分数, 字符)``。"""
    scored: list[tuple[float, str]] = []
    for code, ref in zip(codes, bits, strict=False):
        union = (bm | ref).bit_count()
        if not union:
            continue
        score = (bm & ref).bit_count() / union
        if score >= MIN_IOU:
            scored.append((score, chr(code)))
    scored.sort(reverse=True)
    return scored[:TOP_K]


def _bijection(ranked: dict[int, list[tuple[float, str]]]) -> dict[int, str]:
    """全局贪心双射：按分数从高到低，码位与字符都只能用一次。"""
    pairs = [(score, code, ch) for code, cands in ranked.items() for score, ch in cands]
    pairs.sort(reverse=True)
    used: set[str] = set()
    out: dict[int, str] = {}
    for _score, code, ch in pairs:
        if code in out or ch in used:
            continue
        out[code] = ch
        used.add(ch)
    return out


# --------------------------------------------------------------------------- #
# 极简 TTF 解析
# --------------------------------------------------------------------------- #


def _tables(data: bytes) -> dict[str, tuple[int, int]]:
    """读表目录：``tag -> (offset, length)``。"""
    if len(data) < 12:
        raise FontDecodeError("字体数据太短")
    num_tables = struct.unpack_from(">H", data, 4)[0]
    out: dict[str, tuple[int, int]] = {}
    for i in range(num_tables):
        base = 12 + i * 16
        if base + 16 > len(data):
            break
        tag = data[base : base + 4].decode("latin-1")
        offset, length = struct.unpack_from(">II", data, base + 8)
        out[tag] = (offset, length)
    return out


def _cmap_lookup(data: bytes, tables: dict[str, tuple[int, int]]) -> dict[int, int]:
    """建 ``码位 -> 字形号`` 映射。支持 format 4 与 format 12。"""
    entry = tables.get("cmap")
    if entry is None:
        raise FontDecodeError("字体里没有 cmap 表")
    offset, _length = entry
    count = struct.unpack_from(">H", data, offset + 2)[0]
    best: tuple[int, int] | None = None
    for i in range(count):
        rec = offset + 4 + i * 8
        plat, enc, sub = struct.unpack_from(">HHI", data, rec)
        if (plat, enc) in ((3, 1), (3, 10), (0, 3), (0, 4), (0, 6)):
            best = (enc, offset + sub) if best is None or enc > best[0] else best
    if best is None:
        raise FontDecodeError("字体里没有可用的 Unicode cmap 子表")
    sub_offset = best[1]
    fmt = struct.unpack_from(">H", data, sub_offset)[0]
    mapping: dict[int, int] = {}
    if fmt == 4:
        seg_x2 = struct.unpack_from(">H", data, sub_offset + 6)[0]
        seg = seg_x2 // 2
        ends = struct.unpack_from(f">{seg}H", data, sub_offset + 14)
        starts_at = sub_offset + 16 + seg_x2
        starts = struct.unpack_from(f">{seg}H", data, starts_at)
        deltas = struct.unpack_from(f">{seg}h", data, starts_at + seg_x2)
        range_off_pos = starts_at + seg_x2 * 2
        range_offs = struct.unpack_from(f">{seg}H", data, range_off_pos)
        for i in range(seg):
            start, end = starts[i], ends[i]
            if start == 0xFFFF:
                continue
            for code in range(start, min(end, 0xFFFE) + 1):
                if range_offs[i] == 0:
                    gid = (code + deltas[i]) & 0xFFFF
                else:
                    pos = range_off_pos + i * 2 + range_offs[i] + (code - start) * 2
                    if pos + 2 > len(data):
                        continue
                    gid = struct.unpack_from(">H", data, pos)[0]
                    if gid:
                        gid = (gid + deltas[i]) & 0xFFFF
                if gid:
                    mapping[code] = gid
    elif fmt == 12:
        groups = struct.unpack_from(">I", data, sub_offset + 12)[0]
        pos = sub_offset + 16
        for _ in range(groups):
            start, end, gid = struct.unpack_from(">III", data, pos)
            pos += 12
            for code in range(start, min(end, start + 0xFFFF) + 1):
                mapping[code] = gid + (code - start)
    else:
        raise FontDecodeError(f"暂不支持 cmap format {fmt}")
    return mapping


def _glyph_span(
    data: bytes,
    table: dict[str, tuple[int, int]],
    gid: int,
) -> tuple[int, int]:
    """查 ``loca`` 得到字形的 glyf 数据区间。"""
    glyf_off, glyf_len = table["glyf"]
    loca_off, _ = table["loca"]
    short = table.get("_loca_short", 0)
    if short:
        if loca_off + (gid + 1) * 2 > len(data):
            raise FontDecodeError("loca 越界")
        start = struct.unpack_from(">H", data, loca_off + gid * 2)[0] * 2
        end = struct.unpack_from(">H", data, loca_off + (gid + 1) * 2)[0] * 2
    else:
        if loca_off + (gid + 1) * 4 > len(data):
            raise FontDecodeError("loca 越界")
        start = struct.unpack_from(">I", data, loca_off + gid * 4)[0]
        end = struct.unpack_from(">I", data, loca_off + (gid + 1) * 4)[0]
    if end <= start or start >= glyf_len:
        return 0, 0
    return glyf_off + start, glyf_off + min(end, glyf_len)


def _apply(
    points: list[tuple[int, int, int]],
    a: float,
    b: float,
    c: float,
    d: float,
    dx: float,
    dy: float,
) -> list[tuple[int, int, int]]:
    return [
        (round(a * x + c * y + dx), round(b * x + d * y + dy), flag) for x, y, flag in points
    ]


def _glyph_outline(
    data: bytes,
    table: dict[str, tuple[int, int]],
    gid: int,
    depth: int = 0,
) -> tuple[list[tuple[int, int, int]], list[int]]:
    """解析一个字形（含复合字形解引用），返回 ``[(x, y, flag), ...]`` 与轮廓端点。"""
    if depth > 4:
        return [], []
    base, _ = _glyph_span(data, table, gid)
    if not base:
        return [], []
    contours = struct.unpack_from(">h", data, base)[0]
    if contours < 0:
        return _composite(data, table, base, depth)
    if contours == 0:
        return [], []
    pos = base + 10
    ends = list(struct.unpack_from(f">{contours}H", data, pos))
    pos += contours * 2
    ins_len = struct.unpack_from(">H", data, pos)[0]
    pos += 2 + ins_len

    total = ends[-1] + 1
    flags: list[int] = []
    while len(flags) < total:
        flag = data[pos]
        pos += 1
        flags.append(flag)
        if flag & 0x08:
            repeat = data[pos]
            pos += 1
            flags.extend([flag] * repeat)
    flags = flags[:total]

    def read_coords(short_bit: int, same_bit: int) -> list[int]:
        nonlocal pos
        out: list[int] = []
        value = 0
        for flag in flags:
            if flag & short_bit:
                delta = data[pos]
                pos += 1
                value += delta if flag & same_bit else -delta
            elif not flag & same_bit:
                value += struct.unpack_from(">h", data, pos)[0]
                pos += 2
            out.append(value)
        return out

    xs = read_coords(0x02, 0x10)
    ys = read_coords(0x04, 0x20)
    points = [(xs[i], ys[i], flags[i] & 0x01) for i in range(total)]
    return points, ends


def _composite(
    data: bytes,
    table: dict[str, tuple[int, int]],
    base: int,
    depth: int,
) -> tuple[list[tuple[int, int, int]], list[int]]:
    """复合字形：递归取部件并按 2x2 变换 + 偏移拼起来。"""
    points: list[tuple[int, int, int]] = []
    ends: list[int] = []
    pos = base + 10
    guard = 32
    while guard > 0:
        guard -= 1
        flags, child = struct.unpack_from(">HH", data, pos)
        pos += 4
        if flags & 0x0001:
            arg1, arg2 = struct.unpack_from(">hh", data, pos)
            pos += 4
        else:
            arg1, arg2 = struct.unpack_from(">bb", data, pos)
            pos += 2
        dx, dy = (float(arg1), float(arg2)) if flags & 0x0002 else (0.0, 0.0)
        a = d = 1.0
        b = c = 0.0
        if flags & 0x0008:
            a = d = struct.unpack_from(">h", data, pos)[0] / 16384.0
            pos += 2
        elif flags & 0x0040:
            a = struct.unpack_from(">h", data, pos)[0] / 16384.0
            d = struct.unpack_from(">h", data, pos + 2)[0] / 16384.0
            pos += 4
        elif flags & 0x0080:
            a, b, c, d = (v / 16384.0 for v in struct.unpack_from(">hhhh", data, pos))
            pos += 8
        sub_points, sub_ends = _glyph_outline(data, table, child, depth + 1)
        if sub_points:
            offset = len(points)
            points.extend(_apply(sub_points, a, b, c, d, dx, dy))
            ends.extend(offset + e for e in sub_ends)
        if not flags & 0x0020:
            break
    return points, ends


def _glyph_bitmap(
    data: bytes,
    table: dict[str, tuple[int, int]],
    gid: int,
    frame: tuple[float, float, float] | None = None,
) -> int | None:
    """字形号 -> 位图 int。"""
    try:
        points, ends = _glyph_outline(data, table, gid)
    except (struct.error, IndexError):
        return None
    return glyph_bitmap(points, ends, frame)


def _decoder_table(font_bytes: bytes, codes: Iterable[int]) -> dict[int, str]:
    """给需要的码位算出「码位 -> 真实字符」。"""
    tables = _tables(font_bytes)
    if "glyf" not in tables or "loca" not in tables or "head" not in tables:
        raise FontDecodeError("字体缺 glyf/loca/head 表")
    head_off, _ = tables["head"]
    loca_format = struct.unpack_from(">h", font_bytes, head_off + 50)[0]
    tables["_loca_short"] = (1 if loca_format == 0 else 0)  # type: ignore[assignment]
    cmap = _cmap_lookup(font_bytes, tables)

    wanted: dict[int, int] = {}
    for code in codes:
        gid = cmap.get(code)
        if gid:
            bm = _glyph_bitmap(font_bytes, tables, gid)
            if bm:
                wanted[code] = bm
    if not wanted:
        return {}

    ref_codes, ref_bits = _load_glyphs()
    ranked = {code: _rank(bm, ref_codes, ref_bits) for code, bm in wanted.items()}
    return _bijection(ranked)


# --------------------------------------------------------------------------- #
# 对外
# --------------------------------------------------------------------------- #


def extract_font_base64(html: str) -> bytes:
    """从页面 ``<style id="cxSecretStyle">`` 里抠出内联字体（bytes）。"""
    style = re.search(r'<style[^>]*id="cxSecretStyle"[^>]*>([\w\W]*?)</style>', html)
    if not style:
        raise FontDecodeError("页面里没有 cxSecretStyle，可能没开字体加密")
    match = re.search(_RE_FONT, style.group(1))
    if not match:
        raise FontDecodeError("cxSecretStyle 里没有 base64 字体")
    try:
        return base64.b64decode(match.group(1))
    except (TypeError, ValueError) as exc:
        raise FontDecodeError(f"字体 base64 解不开：{exc}") from exc


def _unradical(text: str) -> str:
    """把康熙部首 / CJK 部首补集的字符归一成常用汉字。"""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0x2E80 <= code <= 0x2FDF:
            ch = unicodedata.normalize("NFKC", ch)
        out.append(ch)
    return "".join(out)


_FONT_CACHE: dict[bytes, dict[int, str]] = {}
_LAST_HTML_CACHE: tuple[int, int, dict[int, str]] | None = None


def clear_cache() -> None:
    """清空页面内联字体的解码缓存（供单测统计解析次数用）。"""
    global _LAST_HTML_CACHE
    _FONT_CACHE.clear()
    _LAST_HTML_CACHE = None


def _full_font_mapping(font_bytes: bytes) -> dict[int, str]:
    """对内联子集字体的全部混淆码位一次性做光栅化与整页全局双射消歧，并按字体指纹缓存。"""
    digest = hashlib.sha1(font_bytes).digest()
    cached = _FONT_CACHE.get(digest)
    if cached is not None:
        return cached

    tables = _tables(font_bytes)
    if "glyf" not in tables or "loca" not in tables or "head" not in tables:
        raise FontDecodeError("字体缺 glyf/loca/head 表")
    head_off, _ = tables["head"]
    loca_format = struct.unpack_from(">h", font_bytes, head_off + 50)[0]
    tables["_loca_short"] = (1 if loca_format == 0 else 0)  # type: ignore[assignment]
    cmap = _cmap_lookup(font_bytes, tables)

    wanted: dict[int, int] = {}
    for code, gid in cmap.items():
        if code < 0x80 or not gid:
            continue
        bm = _glyph_bitmap(font_bytes, tables, gid)
        if bm:
            wanted[code] = bm

    if not wanted:
        mapping: dict[int, str] = {}
    else:
        ref_codes, ref_bits = _load_glyphs()
        ranked = {code: _rank(bm, ref_codes, ref_bits) for code, bm in wanted.items()}
        mapping = _bijection(ranked)

    if len(_FONT_CACHE) >= 16:
        _FONT_CACHE.pop(next(iter(_FONT_CACHE)))
    _FONT_CACHE[digest] = mapping
    return mapping


def page_decoder(html: str) -> Callable[[str], str]:
    """为整张测验页构造一次性的解码函数；页面未开字体加密时退化为恒等函数。"""
    if not html or "cxSecretStyle" not in html:
        return lambda text: text
    try:
        font_bytes = extract_font_base64(html)
        mapping = _full_font_mapping(font_bytes)
    except FontDecodeError:
        return lambda text: text

    def _apply_map(text: str) -> str:
        if not text:
            return ""
        out = [mapping.get(ord(ch), ch) for ch in text]
        return _unradical("".join(out))

    return _apply_map


def decode_text(html: str, text: str) -> str:
    """用页面内联字体把 ``text`` 里的加密字还原（解不开的字符原样保留）。"""
    global _LAST_HTML_CACHE
    if not html or not text:
        return text
    cache_state = _LAST_HTML_CACHE
    if cache_state is not None and cache_state[0] == id(html) and cache_state[1] == len(html):
        mapping = cache_state[2]
    else:
        font_bytes = extract_font_base64(html)
        mapping = _full_font_mapping(font_bytes)
        _LAST_HTML_CACHE = (id(html), len(html), mapping)
    out: list[str] = []
    for ch in text:
        out.append(mapping.get(ord(ch), ch))
    return _unradical("".join(out))
