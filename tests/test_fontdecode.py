"""app.yuketang.fontdecode 的离线测试。

不依赖外网：核心用例只用本仓库的 assets/font_ref.npz 与测试内现场生成的
极小 TTF（fontTools.fontBuilder）以及 127.0.0.1 上的临时 HTTP 服务。
只有 /tmp/ykt_fonts + /tmp/ykt_font_maps.json 夹具存在时，才额外跑真实字体的
全量比对（20 个字体 vs 旧映射）；夹具不存在时这些用例自动 skip。
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen

from app.yuketang import fontdecode as fd

TMP_FONTS_DIR = Path("/tmp/ykt_fonts")
TMP_MAPS_FILE = Path("/tmp/ykt_font_maps.json")
REAL_FONTS = (
    sorted(TMP_FONTS_DIR.glob("exam_font_*.ttf")) if TMP_FONTS_DIR.is_dir() else []
)
needs_tmp_fixtures = pytest.mark.skipif(
    not (REAL_FONTS and TMP_MAPS_FILE.is_file()),
    reason="需要 /tmp/ykt_fonts/exam_font_*.ttf 与 /tmp/ykt_font_maps.json 夹具",
)


# ---------------------------------------------------------------------------
# 测试辅助：现场构造一个只有几个字符的极小 TTF（无需任何外部字体文件）
# ---------------------------------------------------------------------------

def _make_tiny_font(path: Path, chars: list[str]) -> Path:
    """用 fontTools.fontBuilder 生成合法的最小 TTF（1 个 .notdef + 每个字符一个方框字形）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    glyph_order = [".notdef"] + [f"g{i}" for i in range(len(chars))]
    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder(glyph_order)
    fb.setupCharacterMap({ord(c): f"g{i}" for i, c in enumerate(chars)})
    glyphs = {}
    pen = TTGlyphPen(None)
    pen.moveTo((100, 0))
    pen.lineTo((100, 700))
    pen.lineTo((700, 700))
    pen.lineTo((700, 0))
    pen.closePath()
    glyphs[".notdef"] = pen.glyph()
    for i in range(len(chars)):
        pen = TTGlyphPen(None)
        x0 = 100 + 40 * i
        pen.moveTo((x0, 100))
        pen.lineTo((x0, 650))
        pen.lineTo((x0 + 300, 650))
        pen.lineTo((x0 + 300, 100))
        pen.closePath()
        pen.moveTo((x0 + 80, 200))
        pen.lineTo((x0 + 80, 550))
        pen.lineTo((x0 + 220, 550))
        pen.lineTo((x0 + 220, 200))
        pen.closePath()
        glyphs[f"g{i}"] = pen.glyph()
    fb.setupGlyf(glyphs)
    fb.setupHorizontalMetrics({g: (1000, 50) for g in glyph_order})
    fb.setupHorizontalHeader(ascent=900, descent=-200)
    fb.setupNameTable({"familyName": "YktTestFont", "styleName": "Regular"})
    fb.setupOS2(sTypoAscender=900, sTypoDescender=-200, usWinAscent=900, usWinDescent=200)
    fb.setupPost()
    fb.save(str(path))
    return path


# ---------------------------------------------------------------------------
# decode_encrypted
# ---------------------------------------------------------------------------

def test_decode_encrypted_basic_and_unmapped_chars_kept():
    mapping = {"a": "猫", "b": "狗", "c": "鸟"}
    html = (
        '<p class="title">题目：'
        '<span class="xuetangx-com-encrypted-font">ab</span>'
        '，结束 <span class="xuetangx-com-encrypted-font">abz</span></p>'
    )
    out = fd.decode_encrypted(html, mapping)
    assert out == (
        '<p class="title">题目：'
        '<span class="xuetangx-com-encrypted-font">猫狗</span>'
        '，结束 <span class="xuetangx-com-encrypted-font">猫狗z</span></p>'
    )


def test_decode_encrypted_attribute_variants_and_non_encrypted_spans_untouched():
    mapping = {"a": "猫", "b": "狗"}
    html = (
        '<span class="normal">ab</span>'
        '<span data-x="1" class="xuetangx-com-encrypted-font foo" id="s">ab</span>'
        "<span class='encrypted-font'>ba</span>"
        '<div class="not-encrypted">ab</div>'
        "\nplain ab"
    )
    out = fd.decode_encrypted(html, mapping)
    assert out == (
        '<span class="normal">ab</span>'
        '<span data-x="1" class="xuetangx-com-encrypted-font foo" id="s">猫狗</span>'
        "<span class='encrypted-font'>狗猫</span>"
        '<div class="not-encrypted">ab</div>'
        "\nplain ab"
    )


def test_decode_encrypted_none_empty_and_empty_mapping():
    mapping = {"a": "猫"}
    html = '<span class="encrypted-font">a</span>'
    assert fd.decode_encrypted(None, mapping) == ""
    assert fd.decode_encrypted("", mapping) == ""
    assert fd.decode_encrypted(html, {}) == html
    assert fd.decode_encrypted(html, None) == html  # 容错：None 视为空映射


def test_decode_encrypted_nested_spans_mapped_exactly_once():
    # 映射本身是“置换”时（值也可能是别的密文字的 key），绝不能对结果再次映射。
    mapping = {"甲": "乙", "乙": "丙", "a": "猫", "b": "狗", "c": "鸟"}
    html = '<span class="encrypted-font">甲乙 a<span class="inner">b</span>c</span>甲乙'
    out = fd.decode_encrypted(html, mapping)
    assert out == (
        '<span class="encrypted-font">乙丙 猫<span class="inner">狗</span>鸟</span>甲乙'
    )


def test_decode_encrypted_only_text_nodes_not_attributes_or_tags():
    mapping = {"a": "猫", "t": "X"}
    html = '<span class="encrypted-font"><b title="at">a</b><span class="t">a</span></span>'
    out = fd.decode_encrypted(html, mapping)
    assert out == (
        '<span class="encrypted-font"><b title="at">猫</b>'
        '<span class="t">猫</span></span>'
    )


def test_decode_encrypted_unterminated_encrypted_span_left_unchanged():
    html = '<p>前文<span class="encrypted-font">ab'
    assert fd.decode_encrypted(html, {"a": "猫", "b": "狗"}) == html
    # 未闭合的加密 span 之后若还有正常闭合的加密 span，仍能正确解码后者
    html2 = (
        '<span class="encrypted-font">a'
        '<span class="encrypted-font">b</span>'
    )
    out = fd.decode_encrypted(html2, {"a": "猫", "b": "狗"})
    # 外层 span 未闭合 → 原样保留；内层 span 被正确解码
    assert out == '<span class="encrypted-font">a<span class="encrypted-font">狗</span>'


# ---------------------------------------------------------------------------
# html_to_text / decode_plain
# ---------------------------------------------------------------------------

def test_html_to_text_breaks_tags_entities_whitespace():
    html = (
        "<div>题干<br/>第二行<br>第三行</div>"
        "<p>选项&nbsp;A&nbsp; &amp; B</p>"
        "<ul><li>一</li><li>二</li></ul>"
        "<h2>标题</h2>"
        "<p>  a   b\t\tc  </p>"
    )
    # 与旧脚本 /tmp/decode_content.py 的 plain() 输出逐字符一致：
    # 换行后紧跟的缩进会被折叠成一个空格并保留（旧逻辑不删行首空格）。
    assert fd.html_to_text(html) == (
        "题干\n第二行\n第三行\n选项 A & B\n一\n二\n标题\n a b c"
    )


def test_html_to_text_collapses_multiple_newlines_and_strips():
    html = "<p>a</p><p></p><p> </p><div>b<br><br>c</div>  "
    assert fd.html_to_text(html) == "a\nb\nc"
    # 多换行折叠成一个换行；换行前的空格保留（与旧脚本 plain() 一致）。
    assert fd.html_to_text("  \n  " + " x " + "\n\n\n" + "y  ") == "x \ny"
    assert fd.html_to_text(None) == ""
    assert fd.html_to_text("") == ""


def test_html_to_text_strips_remaining_tags_and_unescapes():
    html = "<p>已知 <b>x</b> &lt; y &gt; z &amp; <i>w</i></p>"
    assert fd.html_to_text(html) == "已知 x < y > z & w"


def test_decode_plain_combines_decode_and_plain():
    html = (
        '<p>题干：<span class="xuetangx-com-encrypted-font">ab</span><br>'
        "下一行 &amp; 更多</p>"
    )
    out = fd.decode_plain(html, {"a": "猫", "b": "狗"})
    assert out == "题干：猫狗\n下一行 & 更多"


# ---------------------------------------------------------------------------
# 参考数据资产（font_ref.npz）
# ---------------------------------------------------------------------------

def test_ref_asset_exists_absolute_and_within_size_limit():
    assert fd.REF_PATH == Path(fd.__file__).resolve().parent / "assets" / "font_ref.npz"
    assert fd.REF_PATH.is_absolute()
    assert fd.REF_PATH.is_file()
    assert os.path.getsize(fd.REF_PATH) <= 1_500_000


def test_ref_asset_is_compact_numpy_only_data():
    with np.load(fd.REF_PATH, allow_pickle=False) as data:
        assert {"chars", "ref", "size"} <= set(data.files)
        chars = [str(c) for c in data["chars"].tolist()]
        ref = data["ref"]
        size = int(data["size"])
    assert len(chars) == 882
    assert len(set(chars)) == 882
    assert chars == sorted(chars)
    assert ref.shape == (882, 64, 64)
    assert ref.dtype == np.uint8
    assert size == 64
    # 每个参考字形都有墨迹（不是空图）
    assert all(int(ref[i].max()) > 0 for i in range(len(chars)))


def test_ref_asset_loads_from_other_cwd_with_numpy_only(tmp_path):
    """换到任意 cwd、只 import numpy 也能按 REF_PATH 读到资产（不依赖 cwd）。"""
    code = (
        "import numpy as np; "
        f"d = np.load({str(fd.REF_PATH)!r}, allow_pickle=False); "
        "assert d['ref'].shape == (882, 64, 64); "
        "assert d['ref'].dtype == np.uint8; "
        "print('ok')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "ok"


# ---------------------------------------------------------------------------
# map_font_file：自包含离线用例（极小合成字体）
# ---------------------------------------------------------------------------

def test_map_font_file_tiny_font_offline(tmp_path, monkeypatch):
    font = _make_tiny_font(tmp_path / "tiny.ttf", ["一", "二", "三", "A"])
    # 换到别的 cwd 调用，确认 REF_PATH 解析不依赖 cwd
    monkeypatch.chdir(tmp_path)
    with pytest.warns(UserWarning, match="不在参考字符集"):
        mapping = fd.map_font_file(font)
    assert set(mapping) == {"一", "二", "三"}  # 'A' 不在参考字符集 → 跳过
    with np.load(fd.REF_PATH, allow_pickle=False) as data:
        ref_chars = {str(c) for c in data["chars"].tolist()}
    assert set(mapping.values()) <= ref_chars
    assert mapping["一"] == "一"  # 方框字形与“一”的参考字形最像


def test_map_font_file_empty_cmap_returns_empty_dict(tmp_path):
    font = _make_tiny_font(tmp_path / "empty.ttf", [])
    assert fd.map_font_file(font) == {}


def test_map_font_file_font_with_only_unknown_chars_returns_empty_dict(tmp_path):
    font = _make_tiny_font(tmp_path / "unknown.ttf", ["A", "B"])
    with pytest.warns(UserWarning, match="不在参考字符集"):
        assert fd.map_font_file(font) == {}


def test_map_font_file_corrupt_font_raises_clear_error(tmp_path):
    bad = tmp_path / "bad.ttf"
    bad.write_bytes(b"this is definitely not a font file " * 10)
    with pytest.raises(fd.FontDecodeError) as ei:
        fd.map_font_file(bad)
    assert isinstance(ei.value, ValueError)
    msg = str(ei.value)
    assert "损坏" in msg or "有效" in msg
    assert "bad.ttf" in msg


def test_map_font_file_missing_font_raises_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        fd.map_font_file(tmp_path / "nope.ttf")


def test_map_font_file_bad_ref_path_raises_clear_error(tmp_path):
    font = _make_tiny_font(tmp_path / "tiny.ttf", ["一"])
    with pytest.raises(fd.FontDecodeError, match="参考字形数据"):
        fd.map_font_file(font, ref_path=tmp_path / "missing.npz")


# ---------------------------------------------------------------------------
# map_font_file：真实字体夹具（/tmp 不存在时 skip）
# ---------------------------------------------------------------------------

@needs_tmp_fixtures
def test_map_font_file_real_fonts_exact_match_and_bijection():
    old_maps = json.loads(TMP_MAPS_FILE.read_text(encoding="utf-8"))
    assert len(REAL_FONTS) == 20
    with np.load(fd.REF_PATH, allow_pickle=False) as data:
        ref_chars = {str(c) for c in data["chars"].tolist()}
    for font in REAL_FONTS:
        mapping = fd.map_font_file(font)
        expected = old_maps[font.name]
        assert mapping == expected, font.name
        assert len(mapping) == 882
        assert len(set(mapping.values())) == 882  # 双射
        assert set(mapping) == ref_chars


# ---------------------------------------------------------------------------
# get_font_map：缓存 / 并发 / 下载
# ---------------------------------------------------------------------------

def test_get_font_map_local_file_url_caches_and_reads_mapping(tmp_path, monkeypatch):
    src = tmp_path / "src" / "exam_font_tiny.ttf"
    _make_tiny_font(src, ["一", "二", "三"])
    cache = tmp_path / "cache"

    m1 = asyncio.run(fd.get_font_map(src.as_uri(), cache))
    assert set(m1) == {"一", "二", "三"}

    cached_font = cache / "fonts" / "exam_font_tiny.ttf"
    cached_map = cache / "fonts_maps" / "exam_font_tiny.ttf.json"
    assert cached_font.read_bytes() == src.read_bytes()
    payload = json.loads(cached_map.read_text(encoding="utf-8"))
    assert payload["mapping"] == m1
    assert payload["count"] == 3

    # 第二次：即使源文件消失、map_font_file 被禁用，也必须直接读缓存返回。
    src.unlink()

    def boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("缓存命中时不应重新计算/下载字体")

    monkeypatch.setattr(fd, "map_font_file", boom)
    m2 = asyncio.run(fd.get_font_map(src.as_uri(), cache))
    assert m2 == m1


def test_get_font_map_plain_path_and_cached_ttf_without_mapping(tmp_path):
    src = tmp_path / "src" / "exam_font_plain.ttf"
    _make_tiny_font(src, ["一", "二"])
    cache = tmp_path / "cache"
    m1 = asyncio.run(fd.get_font_map(str(src), cache))
    assert set(m1) == {"一", "二"}
    assert (cache / "fonts" / "exam_font_plain.ttf").is_file()

    # 删掉映射 JSON 与源文件：字体已缓存 → 只靠本地缓存 ttf 重算映射，不报错。
    (cache / "fonts_maps" / "exam_font_plain.ttf.json").unlink()
    src.unlink()
    m2 = asyncio.run(fd.get_font_map(str(src), cache))
    assert m2 == m1
    assert (cache / "fonts_maps" / "exam_font_plain.ttf.json").is_file()


def test_get_font_map_corrupt_mapping_cache_is_recomputed(tmp_path):
    src = tmp_path / "src" / "exam_font_badcache.ttf"
    _make_tiny_font(src, ["一"])
    cache = tmp_path / "cache"
    m1 = asyncio.run(fd.get_font_map(str(src), cache))
    cached_map = cache / "fonts_maps" / "exam_font_badcache.ttf.json"
    cached_map.write_text("{not valid json", encoding="utf-8")
    m2 = asyncio.run(fd.get_font_map(str(src), cache))
    assert m2 == m1
    assert json.loads(cached_map.read_text(encoding="utf-8"))["mapping"] == m1


def test_get_font_map_concurrent_calls_same_font_are_safe(tmp_path, monkeypatch):
    src = tmp_path / "src" / "exam_font_concurrent.ttf"
    _make_tiny_font(src, ["一", "二", "三"])
    cache = tmp_path / "cache"
    real_map_font_file = fd.map_font_file
    calls = []

    def counting_map_font_file(*args, **kwargs):
        calls.append(1)
        return real_map_font_file(*args, **kwargs)

    monkeypatch.setattr(fd, "map_font_file", counting_map_font_file)

    async def run():
        # 同一字体的 URL 形式与普通路径形式混用，仍指向同一缓存路径/同一把锁
        return await asyncio.gather(
            *[fd.get_font_map(src.as_uri(), cache) for _ in range(6)],
            *[fd.get_font_map(str(src), cache) for _ in range(2)],
        )

    results = asyncio.run(run())
    assert len(results) == 8
    assert all(r == results[0] for r in results)
    assert set(results[0]) == {"一", "二", "三"}
    assert len(calls) == 1  # 并发调用只计算一次


def test_get_font_map_corrupt_font_raises_and_is_removed_then_recovers(tmp_path):
    src = tmp_path / "src" / "exam_font_corrupt.ttf"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"garbage bytes, not a font " * 20)
    cache = tmp_path / "cache"
    cached_font = cache / "fonts" / "exam_font_corrupt.ttf"

    with pytest.raises(fd.FontDecodeError):
        asyncio.run(fd.get_font_map(src.as_uri(), cache))
    assert not cached_font.exists()  # 损坏缓存被清掉，避免永久卡死
    assert not (cache / "fonts_maps" / "exam_font_corrupt.ttf.json").exists()

    # 源文件修好之后重试应成功
    _make_tiny_font(src, ["一"])
    m = asyncio.run(fd.get_font_map(src.as_uri(), cache))
    assert set(m) == {"一"}


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - 覆盖基类签名
        pass


def test_get_font_map_http_download_and_cache_without_network(tmp_path):
    webroot = tmp_path / "www"
    font_file = _make_tiny_font(webroot / "exam_font_web.ttf", ["一", "二", "三"])
    handler = partial(_QuietHandler, directory=str(webroot))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}/exam_font_web.ttf"
        cache = tmp_path / "cache"
        m1 = asyncio.run(fd.get_font_map(url, cache))
        assert set(m1) == {"一", "二", "三"}
        cached_font = cache / "fonts" / "exam_font_web.ttf"
        assert cached_font.read_bytes() == font_file.read_bytes()
        assert (cache / "fonts_maps" / "exam_font_web.ttf.json").is_file()

        # 404 → httpx 状态异常，且不留下半成品缓存
        with pytest.raises(Exception) as ei:
            asyncio.run(fd.get_font_map(f"http://127.0.0.1:{port}/missing.ttf", cache))
        assert "404" in str(ei.value)
        assert not (cache / "fonts" / "missing.ttf").exists()
        assert not list((cache / "fonts").glob("*.part"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    # 服务已关停：再次调用必须命中磁盘缓存，不再联网
    m2 = asyncio.run(fd.get_font_map(url, cache))
    assert m2 == m1
