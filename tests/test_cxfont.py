"""``studydash.cxfont`` 的测试。

这个模块解的是学习通章节测验页里的字体混淆：页面把题目文字换成一批没人用的码位
（U+5D27 起连续 96 个），再挂一个只含这 96 个字形的内联子集字体，让正文看起来是乱码。

解法的关键在「生成期与运行期的归一化必须逐比特一致」：两边都做 bbox 归一化、
同样的展平步数、同样的位图边长。任何一处改歪了都不会报错，只会静默解出另一个
**看起来也像汉字**的错字，所以这里钉住真实页面的解码结果。

夹具 ``tests/fixture_cx_font.bin`` 是「石文化与宝玉石鉴赏 / 第一章」那份章节测验页
里抠出来的内联字体（22 KB，96 个字形，源字体 Source Han Sans CN Normal）。
"""

from __future__ import annotations

import base64
import struct
from pathlib import Path

import pytest

from studydash import cxfont

FIXTURE = Path(__file__).with_name("fixture_cx_font.bin")

#: 该页面里真实出现的 96 个混淆码位（U+5D27 起连续，中间有空洞）
CODES = [
    0x5D27, 0x5D28, 0x5D2A, 0x5D2B, 0x5D2C, 0x5D2D, 0x5D2E, 0x5D2F,
    0x5D30, 0x5D31, 0x5D32, 0x5D33, 0x5D34, 0x5D35, 0x5D36, 0x5D37,
    0x5D38, 0x5D39, 0x5D3A, 0x5D3C, 0x5D3D, 0x5D3E, 0x5D40, 0x5D42,
    0x5D43, 0x5D44, 0x5D45, 0x5D47, 0x5D48, 0x5D49, 0x5D4A, 0x5D4B,
    0x5D4D, 0x5D4E, 0x5D4F, 0x5D51, 0x5D53, 0x5D55, 0x5D56, 0x5D57,
    0x5D59, 0x5D5A, 0x5D5C, 0x5D5E, 0x5D5F, 0x5D60, 0x5D61, 0x5D62,
    0x5D63, 0x5D64, 0x5D65, 0x5D66, 0x5D67, 0x5D68, 0x5D69, 0x5D6A,
    0x5D6B, 0x5D6D, 0x5D6E, 0x5D6F, 0x5D70, 0x5D72, 0x5D73, 0x5D75,
    0x5D76, 0x5D77, 0x5D78, 0x5D79, 0x5D7A, 0x5D7B, 0x5D7C, 0x5D7D,
    0x5D7E, 0x5D7F, 0x5D80, 0x5D81, 0x5D83, 0x5D85, 0x5D86, 0x5D88,
    0x5D89, 0x5D8A, 0x5D8B, 0x5D8C, 0x5D8D, 0x5D8E, 0x5D8F, 0x5DB8,
    0x810A, 0x955A, 0x955B, 0x9560, 0x9564, 0x9565, 0x9F4E, 0x9F5A,
]

#: 页面里能对照古籍原文核对的几个字（《尚书·禹贡》「海岱惟青州……岱畎丝枲铅松怪石」）
KNOWN = {
    0x955A: "岱",
    0x5D27: "惟",
    0x5D2A: "铅",
    0x5D28: "松",
    0x5D2C: "怪",
    0x5D2D: "石",
    0x5D2E: "太",
    0x5D2F: "灵",
}


def _font_html(font_bytes: bytes) -> str:
    """拼一个最小的页面：只有加密用的 ``<style id="cxSecretStyle">``。"""
    b64 = base64.b64encode(font_bytes).decode("ascii")
    return f'<html><head><style id="cxSecretStyle">@font-face{{src:url(data:font/ttf;base64,{b64}\')}}</style></head></html>'


@pytest.fixture(scope="module")
def font_bytes() -> bytes:
    if not FIXTURE.exists():
        pytest.skip("缺少 tests/fixture_cx_font.bin")
    return FIXTURE.read_bytes()


# --------------------------------------------------------------------------- #
# 参考表
# --------------------------------------------------------------------------- #


def test_glyph_table_is_installed() -> None:
    """随包发布参考表——缺了它答题功能直接不可用，必须能被发现。"""
    assert cxfont._GLYPH_PATH.exists(), "src/studydash/data/glyph_bits.bin 没随包发布"
    codes, bits = cxfont._load_glyphs()
    assert len(codes) > 20000, f"参考表只有 {len(codes)} 个字形，太小了"
    assert len(codes) == len(bits)
    assert cxfont.font_table_loaded() is True


def test_glyph_table_is_not_the_gpl_one() -> None:
    """上游 GPL-3.0 的 font_map_table.json 必须绝迹，参考表只能是我们自己生成的。"""
    data_dir = cxfont._GLYPH_PATH.parent
    assert not (data_dir / "font_map_table.json").exists()
    head = cxfont._GLYPH_PATH.read_bytes()[:6]
    assert head[:4] == cxfont._GLYPH_MAGIC
    assert head[4] == cxfont._GLYPH_VERSION
    assert head[5] == cxfont.BITMAP


def test_missing_table_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cxfont, "_GLYPH_PATH", tmp_path / "nope.bin")
    monkeypatch.setattr(cxfont, "_GLYPHS", None)
    with pytest.raises(cxfont.FontDecodeError):
        cxfont._load_glyphs()
    assert cxfont.font_table_loaded() is False
    monkeypatch.setattr(cxfont, "_GLYPHS", None)


def test_corrupt_table_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = tmp_path / "bad.bin"
    bad.write_bytes(b"XXXX" + bytes([1, cxfont.BITMAP]) + struct.pack("<I", 0))
    monkeypatch.setattr(cxfont, "_GLYPH_PATH", bad)
    monkeypatch.setattr(cxfont, "_GLYPHS", None)
    with pytest.raises(cxfont.FontDecodeError):
        cxfont._load_glyphs()
    monkeypatch.setattr(cxfont, "_GLYPHS", None)


def test_version_mismatch_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = tmp_path / "old.bin"
    bad.write_bytes(cxfont._GLYPH_MAGIC + bytes([99, cxfont.BITMAP]) + struct.pack("<I", 0))
    monkeypatch.setattr(cxfont, "_GLYPH_PATH", bad)
    monkeypatch.setattr(cxfont, "_GLYPHS", None)
    with pytest.raises(cxfont.FontDecodeError):
        cxfont._load_glyphs()
    monkeypatch.setattr(cxfont, "_GLYPHS", None)


# --------------------------------------------------------------------------- #
# 位图
# --------------------------------------------------------------------------- #


def test_glyph_bitmap_of_a_square() -> None:
    """一个方框的位图：外圈点亮、内部留空。"""
    frame = [(0, 0), (1000, 0), (1000, 1000), (0, 1000)]
    points = [(*p, 1) for p in frame]
    bm = cxfont.glyph_bitmap(points, [3])
    assert bm is not None
    size = cxfont.BITMAP
    assert bm.bit_count() > 0
    # 单个闭合轮廓按 even-odd 规则就是一个实心方块：(size - 2*PAD)^2 个像素
    inner = size - 2 * cxfont.PAD
    assert bm.bit_count() == inner * inner
    assert bm >> ((size // 2) * size + size // 2) & 1


def test_glyph_bitmap_is_position_independent() -> None:
    """平移整个字形不应改变位图——归一化按 bbox 走，与绝对坐标无关。"""
    frame = [(0, 0), (1000, 0), (1000, 1000), (0, 1000)]
    a = cxfont.glyph_bitmap([(*p, 1) for p in frame], [3])
    b = cxfont.glyph_bitmap([(x + 500, y + 700, 1) for x, y in frame], [3])
    assert a == b


def test_glyph_bitmap_empty() -> None:
    assert cxfont.glyph_bitmap([], []) is None
    assert cxfont.glyph_bitmap([(0, 0, 1)], [0]) is None


def test_rank_finds_the_glyph_itself() -> None:
    """把某个参考位图原样拿去排名，它自己必须 1.0 排第一（IoU 自反）。"""
    codes, bits = cxfont._load_glyphs()
    bm = bits[0]
    top = cxfont._rank(bm, codes, bits)
    assert top and top[0] == (1.0, chr(codes[0]))


# --------------------------------------------------------------------------- #
# 从页面里取字体
# --------------------------------------------------------------------------- #


def test_extract_font_base64(font_bytes: bytes) -> None:
    got = cxfont.extract_font_base64(_font_html(font_bytes))
    assert got == font_bytes


def test_extract_font_without_style() -> None:
    with pytest.raises(cxfont.FontDecodeError):
        cxfont.extract_font_base64("<html><body>没有加密</body></html>")


def test_extract_font_without_base64() -> None:
    html = '<style id="cxSecretStyle">@font-face{}</style>'
    with pytest.raises(cxfont.FontDecodeError):
        cxfont.extract_font_base64(html)


# --------------------------------------------------------------------------- #
# 端到端：真实字体 -> 真实字符
# --------------------------------------------------------------------------- #


def test_decode_known_glyphs(font_bytes: bytes) -> None:
    """真实页面字体上的解码结果，逐字对照《尚书·禹贡》原文。"""
    mapping = cxfont._decoder_table(font_bytes, CODES)
    assert len(mapping) >= 90, f"只解出 {len(mapping)} 个，参考表或归一化参数不对"
    for code, want in KNOWN.items():
        assert mapping.get(code) == want, f"U+{code:04X} 应为 {want}，实得 {mapping.get(code)}"


def test_decode_is_a_bijection(font_bytes: bytes) -> None:
    """96 个字形互不相同，解出来的字也必须互不相同（否则是位图撞车）。"""
    mapping = cxfont._decoder_table(font_bytes, CODES)
    chars = list(mapping.values())
    assert len(chars) == len(set(chars))


def test_decode_text_end_to_end(font_bytes: bytes) -> None:
    html = _font_html(font_bytes)
    cipher = "".join(chr(c) for c in (0x955A, 0x5D27, 0x5D2A, 0x5D28, 0x5D2C, 0x5D2D))
    assert cxfont.decode_text(html, cipher) == "岱惟铅松怪石"


def test_decode_text_keeps_plain_text(font_bytes: bytes) -> None:
    """没被混淆的字符（不在内联 cmap 里）必须原样保留，不能变成问号。"""
    html = _font_html(font_bytes)
    plain = "一. 单选题（共26题）"
    assert cxfont.decode_text(html, plain) == plain


def test_decode_text_handles_empty(font_bytes: bytes) -> None:
    html = _font_html(font_bytes)
    assert cxfont.decode_text(html, "") == ""
    assert cxfont.decode_text("", "abc") == "abc"


def test_decode_text_normalizes_kangxi_radicals(font_bytes: bytes) -> None:
    """页面原文里混着康熙部首（U+2F6F ⽯），解完要归一成汉字（U+77F3 石）。"""
    html = _font_html(font_bytes)
    assert cxfont.decode_text(html, "\u2f6f") == "石"
    assert cxfont.decode_text(html, "\u2f00") == "一"
    assert cxfont.decode_text(html, "\u2f18") == "卜"


def test_unradical_leaves_plain_chars() -> None:
    assert cxfont._unradical("石头abc") == "石头abc"


def test_decode_text_caches_page_wide_table_without_reparsing_font(
    font_bytes: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一份页面内联字体连续解 20 次题干和选项，只应做 1 次字形光栅化与全局双射，不能重复算 20 次。"""
    cxfont.clear_cache() if hasattr(cxfont, "clear_cache") else None
    html = _font_html(font_bytes)
    calls = {"n": 0}
    orig_tables = cxfont._tables

    def counted_tables(data: bytes):
        calls["n"] += 1
        return orig_tables(data)

    monkeypatch.setattr(cxfont, "_tables", counted_tables)
    for code, want in KNOWN.items():
        assert cxfont.decode_text(html, chr(code)) == want
    assert calls["n"] == 1, f"同一字体被重复解析了 {calls['n']} 次"
