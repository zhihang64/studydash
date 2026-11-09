#!/usr/bin/env python3
"""生成字形位图表 ``src/studydash/data/glyph_bits.bin``。

学习通把题面文字换成形近字的码位，再用内联字体渲染。``studydash.cxfont`` 靠「字形
位图」反查真实字符，参考位图就是本脚本离线生成的。

参考字形来自 SIL OFL 授权的 Noto Sans SC（与思源黑体同源设计，学习通内联字体的字形
即出自该家族），因此生成的表不含任何第三方版权数据，随 MIT 一起分发没有问题。

用法::

    pip install fonttools                     # 仅开发期需要，运行时零依赖
    python tools/build_glyph_table.py --font .tmp_fonts/NotoSansSC.ttf

    # 换字体 / 换字重 / 指定输出
    python tools/build_glyph_table.py \
        --font .tmp_fonts/NotoSansSC.ttf --weight 500 \
        --out src/studydash/data/glyph_bits.bin

脚本与 :mod:`studydash.cxfont` 共用同一套展平（:data:`cxfont.FLAT_STEPS`）和光栅化
（:func:`cxfont._raster`）代码，两边不会漂。
"""

from __future__ import annotations

import argparse
import struct
import sys
import time
import urllib.request
import zlib
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from studydash.cxfont import (  # noqa: E402
    _GLYPH_MAGIC,
    _GLYPH_VERSION,
    BITMAP,
    FLAT_STEPS,
    _raster,
)

#: 不传 ``--font`` 时自动下载的参考字体（Noto Sans SC 可变字体，SIL OFL 1.1）
NOTO_URL = (
    "https://raw.githubusercontent.com/google/fonts/main/ofl/notosanssc/"
    "NotoSansSC%5Bwght%5D.ttf"
)
#: 下载缓存目录（已在 .gitignore 里）
FONT_CACHE = ROOT / "build" / "fonts"

#: 默认收录的码位区间：ASCII、拉丁补充、通用标点、CJK 标点、扩展 A、基本区、全角
DEFAULT_RANGES: tuple[tuple[int, int], ...] = (
    (0x0020, 0x007E),
    (0x00A0, 0x00FF),
    (0x2000, 0x206F),
    (0x3000, 0x303F),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xFF00, 0xFFEF),
)


def _charset(ranges: Iterable[tuple[int, int]]) -> list[int]:
    codes: list[int] = []
    for lo, hi in ranges:
        codes.extend(range(lo, hi + 1))
    return codes


def _flat_pen_class():
    """延迟导入 fontTools，构造一个展平成折线的 pen。

    qCurveTo 的展平公式与 :func:`studydash.cxfont._flatten_one` 完全一致（同样
    :data:`cxfont.FLAT_STEPS` 等分），保证生成期与运行期的位图可比。
    """
    from fontTools.pens.basePen import BasePen

    class FlatPen(BasePen):
        def __init__(self, glyphSet, steps: int = FLAT_STEPS) -> None:
            super().__init__(glyphSet)
            self.steps = max(1, steps)
            self.contours: list[list[tuple[float, float]]] = []
            self._cur: list[tuple[float, float]] | None = None

        # -- 内部 ---------------------------------------------------------- #
        def _flush(self) -> None:
            if self._cur is not None and len(self._cur) >= 3:
                self.contours.append(self._cur)
            self._cur = None

        def _start(self, pt: tuple[float, float]) -> None:
            self._flush()
            self._cur = [(float(pt[0]), float(pt[1]))]

        def _push(self, pt: tuple[float, float]) -> None:
            assert self._cur is not None
            self._cur.append((float(pt[0]), float(pt[1])))

        # -- BasePen 钩子 -------------------------------------------------- #
        def _moveTo(self, pt) -> None:
            self._start(pt)

        def _lineTo(self, pt) -> None:
            self._push(pt)

        def _qCurveToOne(self, p1, p2) -> None:
            assert self._cur is not None
            p0 = self._cur[-1]
            for s in range(1, self.steps + 1):
                t = s / self.steps
                mt = 1.0 - t
                self._cur.append(
                    (
                        mt * mt * p0[0] + 2 * mt * t * p1[0] + t * t * p2[0],
                        mt * mt * p0[1] + 2 * mt * t * p1[1] + t * t * p2[1],
                    )
                )

        def _curveToOne(self, p1, p2, p3) -> None:
            assert self._cur is not None
            p0 = self._cur[-1]
            for s in range(1, self.steps + 1):
                t = s / self.steps
                mt = 1.0 - t
                self._cur.append(
                    (
                        mt**3 * p0[0] + 3 * mt * mt * t * p1[0] + 3 * mt * t * t * p2[0] + t**3 * p3[0],
                        mt**3 * p0[1] + 3 * mt * mt * t * p1[1] + 3 * mt * t * t * p2[1] + t**3 * p3[1],
                    )
                )

        def _closePath(self) -> None:
            self._flush()

        def _endPath(self) -> None:
            self._flush()

    return FlatPen


def _glyph_set(font, weight: int, use_weight: bool):
    """取字形集：可变字体按 ``weight`` 实例化，静态字体直接用。"""
    if use_weight:
        return font.getGlyphSet(location={"wght": weight})
    return font.getGlyphSet()


def _render(glyph_set, name: str, FlatPen, frame) -> int | None:
    pen = FlatPen(glyph_set)
    try:
        glyph_set[name].draw(pen)
    except Exception:
        return None
    pen._flush()
    if not pen.contours:
        return None
    return _raster(pen.contours, frame=frame) or None


def build(
    fonts: list[Path],
    out: Path,
    *,
    weight: int = 400,
    ranges: tuple[tuple[int, int], ...] = DEFAULT_RANGES,
    limit: int = 0,
    quiet: bool = False,
) -> dict[str, object]:
    """渲染所有码位并写出位图表，返回统计信息。"""
    try:
        from fontTools.ttLib import TTFont
    except ImportError as exc:  # pragma: no cover - 开发期依赖
        raise SystemExit("需要 fontTools：pip install fonttools") from exc

    FlatPen = _flat_pen_class()
    codes = _charset(ranges)
    if limit:
        codes = codes[:limit]

    loaded = []
    for path in fonts:
        font = TTFont(str(path), lazy=True)
        use_weight = "fvar" in font
        cmap = font.getBestCmap()
        gset = _glyph_set(font, weight, use_weight)
        upem = float(font["head"].unitsPerEm)
        loaded.append((path, cmap, gset, use_weight, None))
        if not quiet:
            print(f"字体 {path.name}: {len(cmap)} 个码位可映射, 可变={use_weight}, upem={upem:.0f}")

    started = time.monotonic()
    got: list[tuple[int, int]] = []
    missing = 0
    for i, code in enumerate(codes):
        bm = None
        for _path, cmap, gset, _uw, frame in loaded:
            name = cmap.get(code)
            if name is None:
                continue
            bm = _render(gset, name, FlatPen, frame)
            if bm:
                break
        if bm:
            got.append((code, bm))
        else:
            missing += 1
        if not quiet and (i + 1) % 2000 == 0:
            print(f"  {i + 1}/{len(codes)} ... 已有 {len(got)}")
    elapsed = time.monotonic() - started

    got.sort()
    step = BITMAP * BITMAP // 8
    body = b"".join(bm.to_bytes(step, "little") for _code, bm in got)
    payload = zlib.compress(body, 9)
    head = (
        _GLYPH_MAGIC
        + bytes([_GLYPH_VERSION, BITMAP])
        + struct.pack("<I", len(got))
        + b"".join(struct.pack("<I", code) for code, _bm in got)
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(head + payload)

    stats = {
        "glyphs": len(got),
        "missing": missing,
        "bytes": out.stat().st_size,
        "seconds": round(elapsed, 1),
        "out": str(out),
    }
    if not quiet:
        print(
            f"写出 {stats['out']}：{stats['glyphs']} 个字形，缺 {missing}，"
            f"{stats['bytes'] / 1024:.0f} KiB，用时 {stats['seconds']}s"
        )
    return stats


def _download_font(dest: Path, quiet: bool = False) -> Path:
    """下载参考字体到缓存目录（只下一次，约 17 MB）。"""
    if dest.exists() and dest.stat().st_size > 1_000_000:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not quiet:
        print(f"下载参考字体 {NOTO_URL} …（约 17 MB，只需一次）")
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(NOTO_URL, timeout=120) as resp:
        tmp.write_bytes(resp.read())
    tmp.replace(dest)
    return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成学习通字体解码用的字形位图表")
    parser.add_argument(
        "--font",
        action="append",
        help="参考字体路径（可重复，按顺序回退）；不传就自动下载 Noto Sans SC",
    )
    parser.add_argument(
        "--out",
        default=str(ROOT / "src" / "studydash" / "data" / "glyph_bits.bin"),
        help="输出路径",
    )
    parser.add_argument("--weight", type=int, default=400, help="可变字体的字重（默认 400）")
    parser.add_argument("--limit", type=int, default=0, help="只渲染前 N 个码位（调试用）")
    parser.add_argument("--quiet", action="store_true", help="不打印进度")
    args = parser.parse_args(argv)

    paths = [Path(p).expanduser() for p in (args.font or [])]
    if not paths:
        paths = [_download_font(FONT_CACHE / "NotoSansSC[wght].ttf", quiet=args.quiet)]
    for path in paths:
        if not path.exists():
            raise SystemExit(f"字体不存在：{path}")
    build(
        paths,
        Path(args.out),
        weight=args.weight,
        limit=args.limit,
        quiet=args.quiet,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
