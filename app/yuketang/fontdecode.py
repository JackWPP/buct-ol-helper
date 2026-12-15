"""雨课堂私有字体解密（离线字形匹配）。

雨课堂作业/考试题库的题干与选项使用私有字体加密：HTML 中形如::

    <span class="xuetangx-com-encrypted-font">乱码</span>

页面上的“乱码”其实仍是普通中文码位，但字体把这些码位的字形替换成了另外的
字。因此需要把密文字符（目标字体 cmap 中的码位）逐个渲染，再与参考字体
（思源黑体 Source Han Sans SC）同一字符的渲染结果做余弦相似度匹配，取最相似
的参考字符作为真实字符，得到 ``{密文字符: 真实字符}`` 映射。

运行时只需要本模块 + 随仓库分发的 ``assets/font_ref.npz`` + 目标小字体文件，
不需要 36MB 的参考字体，也不需要联网（下载目标字体除外）。依赖：
numpy（读取 npz）、pillow + fonttools（仅在 ``map_font_file`` 中按需导入）、
httpx（仅在 ``get_font_map`` 真正需要下载时按需导入）。

参考数据（``app/yuketang/assets/font_ref.npz``）
------------------------------------------------
格式（``np.load`` 可读，只依赖 numpy；不使用 pickle）::

    chars : np.ndarray[str]   (882,)        参考字符（也是密文字符全集，按码位升序）
    ref   : np.uint8          (882, 64, 64) 每个参考字符渲染后的 64x64 灰度图，0..255
    size  : np.int32 标量                    渲染边长 64（格式校验用）

生成方式（渲染逻辑与旧的一次性脚本 /tmp/decode_content.py 完全一致）：

1. 取 /tmp/ykt_fonts/exam_font_*.ttf 全部 20 个作业题库字体 cmap 的并集。
   （这 20 个字体的 cmap 完全相同，共 882 个字符，码位范围 19968..40657。）
2. 用 PIL 以 /tmp/SourceHanSansSC-VF.ttf（思源黑体可变字体，默认实例）在 96px
   字号渲染每个字符到 140x140 的 L 模式画布（起点 (10, 0)），按像素值 > 0.05
   的 bbox 裁切，再 resize 到 64x64（BILINEAR），得到 0..1 的浮点灰度向量。
3. 量化：``q = np.rint(v * 255).astype(np.uint8)``；运行时按 ``q / 255.0``
   还原并做 L2 归一化，再与同样 L2 归一化的目标字形向量做点积（即余弦相似度），
   argmax 对应的字符即真实字符。经验证“目标浮点 + 参考 uint8”即可完全复现旧映射。
4. ``np.savez_compressed`` 压缩存储：882x64x64 uint8 → 约 0.75 MB（上限 1.5 MB）。
5. 精度校验：20 个真实字体逐个调用 ``map_font_file`` 与 /tmp/ykt_font_maps.json
   对比，20/20 完全一致（每个 882 条、且为双射），全部字符的最低余弦相似度
   约 0.7697（旧 float32 参考向量得到的最低值约 0.77）。

复现命令（在仓库根目录执行；需先准备好 /tmp 下的字体与旧映射文件）::

    # 生成参考数据（自动扫描 fonts-dir 下 exam_font_*.ttf 的 cmap 并集）
    .venv/bin/python -m app.yuketang.fontdecode build-ref \\
        --ref-font /tmp/SourceHanSansSC-VF.ttf \\
        --fonts-dir /tmp/ykt_fonts \\
        --out app/yuketang/assets/font_ref.npz

    # 全量校验（20 个字体 vs /tmp/ykt_font_maps.json）
    .venv/bin/python -m app.yuketang.fontdecode verify \\
        --fonts-dir /tmp/ykt_fonts --maps /tmp/ykt_font_maps.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import html as _html
import json
import logging
import os
import posixpath
import re
import tempfile
import urllib.parse
import urllib.request
import warnings
import weakref
from functools import lru_cache
from pathlib import Path

import numpy as np

LOG = logging.getLogger(__name__)

# 参考数据位置：相对本文件解析，不依赖 cwd，也不依赖进程启动目录。
REF_PATH = Path(__file__).resolve().parent / "assets" / "font_ref.npz"

# 渲染参数（必须与生成参考数据时以及旧脚本保持一致，改动会导致映射漂移）
RENDER_SIZE = 64          # 字形图边长（像素）
RENDER_CANVAS = 140       # PIL 画布边长
RENDER_ORIGIN = (10, 0)   # 绘制起点，与旧脚本一致
RENDER_FONT_SIZE = 96     # 渲染字号（像素）
INK_THRESHOLD = 0.05      # bbox 裁切阈值（> 0.05 视为墨迹）


class FontDecodeError(ValueError):
    """字体文件损坏/不受支持，或参考字形数据缺失/损坏。"""


# ---------------------------------------------------------------------------
# 字形渲染
# ---------------------------------------------------------------------------

def _render_char(font, ch: str) -> np.ndarray:
    """把一个字符渲染成 64x64 的 0..1 灰度数组（与旧脚本逐行等价）。"""
    from PIL import Image, ImageDraw

    img = Image.new("L", (RENDER_CANVAS, RENDER_CANVAS), 0)
    ImageDraw.Draw(img).text(RENDER_ORIGIN, ch, font=font, fill=255)
    a = np.asarray(img, dtype=np.float32) / 255.0
    ys, xs = np.where(a > INK_THRESHOLD)
    if len(xs) == 0:
        return np.zeros((RENDER_SIZE, RENDER_SIZE), dtype=np.float32)
    crop = a[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    im = Image.fromarray((crop * 255).astype(np.uint8)).resize(
        (RENDER_SIZE, RENDER_SIZE), Image.BILINEAR
    )
    return np.asarray(im, dtype=np.float32) / 255.0


# ---------------------------------------------------------------------------
# 参考数据加载
# ---------------------------------------------------------------------------

@lru_cache(maxsize=4)
def _load_reference_cached(ref_path_str: str, mtime_ns: int, size: int):
    """按 (路径, mtime, size) 缓存参考数据；返回 (chars, 归一化后的向量矩阵)。"""
    del mtime_ns, size  # 只用于缓存键
    try:
        with np.load(ref_path_str, allow_pickle=False) as data:
            files = set(data.files)
            if "chars" not in files or "ref" not in files:
                raise FontDecodeError(
                    f"参考字形数据格式错误（缺少 chars/ref）: {ref_path_str}"
                )
            chars = tuple(str(c) for c in data["chars"].tolist())
            raw = np.asarray(data["ref"])
    except FontDecodeError:
        raise
    except Exception as exc:  # noqa: BLE001 - 任何读取失败都转成清晰错误
        raise FontDecodeError(f"无法读取参考字形数据 {ref_path_str}: {exc}") from exc

    if raw.dtype == np.uint8:
        ref = raw.astype(np.float32) / 255.0
    else:
        ref = raw.astype(np.float32)
    if ref.ndim == 2:
        ref = ref.reshape(len(chars), -1)
    if ref.ndim != 3 or ref.shape[0] != len(chars):
        raise FontDecodeError(
            f"参考字形数据形状不匹配: chars={len(chars)}, ref.shape={raw.shape}"
        )
    ref = ref.reshape(len(chars), -1)
    norms = np.linalg.norm(ref, axis=1, keepdims=True)
    # 零向量保持为零（相似度为 0），避免 NaN。
    ref = ref / np.where(norms > 0, norms, 1.0).astype(np.float32)
    return chars, ref.astype(np.float32, copy=False)


def _load_reference(ref_path: Path = REF_PATH):
    p = Path(ref_path)
    try:
        st = p.stat()
    except OSError as exc:
        raise FontDecodeError(f"参考字形数据不存在或不可读: {p}") from exc
    return _load_reference_cached(str(p), st.st_mtime_ns, st.st_size)


# ---------------------------------------------------------------------------
# 核心：字体文件 -> 字符映射
# ---------------------------------------------------------------------------

def map_font_file(font_path: str | Path, ref_path: Path = REF_PATH) -> dict[str, str]:
    """把目标字体文件的 cmap 字符映射成真实字符。

    参数
    ----
    font_path : 目标字体文件（.ttf/.otf，私有加密字体）路径。
    ref_path  : 参考数据 npz 路径，默认随包分发的 ``REF_PATH``。

    返回
    ----
    dict[str, str] : ``{密文字符: 真实字符}``。只包含目标字体 cmap 中、且存在于
    参考字符集里的字符；参考字符集之外的 cmap 字符会被跳过并发出 UserWarning
    （``decode_encrypted`` 对映射里没有的字符原样保留）。空 cmap → ``{}``。

    异常
    ----
    FileNotFoundError : 字体文件不存在。
    FontDecodeError   : 字体损坏/不是有效字体、缺少可用 cmap，或参考数据损坏。

    说明：对每个目标字符，argmax 都在完整参考字符集（882 个字）上计算，
    而不是只在目标 cmap 的子集里选——真实字符可能不在目标 cmap 中。
    """
    font_path = Path(font_path)
    if not font_path.is_file():
        raise FileNotFoundError(f"字体文件不存在: {font_path}")

    from PIL import ImageFont
    from fontTools.ttLib import TTFont

    try:
        tt = TTFont(str(font_path))
    except Exception as exc:  # noqa: BLE001 - TTLibError / struct.error / ...
        raise FontDecodeError(
            f"字体文件损坏或不是有效的 TTF/OTF 字体: {font_path}: {exc}"
        ) from exc
    try:
        try:
            cmap_table = tt["cmap"]
        except KeyError:
            cmap_table = None
        if cmap_table is None:
            cmap: dict = {}
        else:
            try:
                cmap = cmap_table.getBestCmap() or {}
            except Exception as exc:  # noqa: BLE001
                raise FontDecodeError(
                    f"字体缺少可用的 Unicode cmap: {font_path}: {exc}"
                ) from exc
    finally:
        try:
            tt.close()
        except Exception:  # noqa: BLE001
            pass

    # 与旧脚本一致：按码位升序遍历 cmap（仅跳过代理项，chr() 无法安全编码）。
    target_all = [
        chr(cp) for cp in sorted(cmap) if not (0xD800 <= int(cp) <= 0xDFFF)
    ]
    if not target_all:
        return {}

    ref_chars, ref_norm = _load_reference(ref_path)
    ref_index = {ch: i for i, ch in enumerate(ref_chars)}
    target_chars: list[str] = []
    unknown: list[str] = []
    for ch in target_all:
        if ch in ref_index:
            target_chars.append(ch)
        else:
            unknown.append(ch)
    if unknown:
        warnings.warn(
            f"字体 {font_path.name}: {len(unknown)} 个 cmap 字符不在参考字符集"
            f"（共 {len(ref_chars)} 字）中，已跳过（不参与映射）",
            UserWarning,
            stacklevel=2,
        )
    if not target_chars:
        return {}

    try:
        pil_font = ImageFont.truetype(str(font_path), RENDER_FONT_SIZE)
    except Exception as exc:  # noqa: BLE001 - OSError / FreeType 解析失败
        raise FontDecodeError(
            f"无法加载字体用于字形渲染: {font_path}: {exc}"
        ) from exc

    # 分块做相似度矩阵乘法，避免字体 cmap 很大时一次性占用过多内存。
    chunk_size = 1024
    mapping: dict[str, str] = {}
    for start in range(0, len(target_chars), chunk_size):
        part = target_chars[start:start + chunk_size]
        try:
            rendered = np.stack(
                [_render_char(pil_font, ch).ravel() for ch in part]
            ).astype(np.float32)
        except Exception as exc:  # noqa: BLE001
            raise FontDecodeError(
                f"字形渲染失败（字体损坏或缺少字形）: {font_path}: {exc}"
            ) from exc
        norms = np.linalg.norm(rendered, axis=1, keepdims=True)
        rendered = rendered / np.where(norms > 0, norms, 1.0).astype(np.float32)
        sims = rendered @ ref_norm.T  # (n_target, n_ref) 余弦相似度
        best = sims.argmax(axis=1)
        for ch, idx in zip(part, best.tolist()):
            mapping[ch] = ref_chars[idx]
    return mapping


# ---------------------------------------------------------------------------
# HTML 解码与纯文本化
# ---------------------------------------------------------------------------

_SPAN_TAG_RE = re.compile(r"<(/?)span\b[^>]*>", re.IGNORECASE)
_CLASS_ATTR_RE = re.compile(
    r"""\bclass\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""", re.IGNORECASE
)
_ANY_TAG_RE = re.compile(r"<[^>]*>", re.DOTALL)

_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_BLOCK_END_RE = re.compile(
    r"</p\s*>|</div\s*>|</li\s*>|</h[1-6]\s*>", re.IGNORECASE
)
_TAG_RE = re.compile(r"<[^>]+>", re.DOTALL)


def _tag_is_encrypted(tag: str) -> bool:
    m = _CLASS_ATTR_RE.search(tag)
    if not m:
        return False
    cls = m.group(1) or m.group(2) or m.group(3) or ""
    return "encrypted-font" in cls


def _map_chars(text: str, mapping: dict[str, str]) -> str:
    return "".join(mapping.get(ch, ch) for ch in text)


def _map_text_nodes(inner: str, mapping: dict[str, str]) -> str:
    """只替换 inner 中文本节点里的字符，标签（含属性）原样保留。"""
    parts: list[str] = []
    pos = 0
    for m in _ANY_TAG_RE.finditer(inner):
        if m.start() > pos:
            parts.append(_map_chars(inner[pos:m.start()], mapping))
        parts.append(m.group(0))
        pos = m.end()
    if pos < len(inner):
        parts.append(_map_chars(inner[pos:], mapping))
    return "".join(parts)


def decode_encrypted(html: str, mapping: dict[str, str]) -> str:
    """解码 HTML 中 ``<span class="...encrypted-font...">`` 内的密文字符。

    - 只替换加密 span 内部文本节点里的字符（按 ``mapping`` 逐字符替换，
      映射中没有的字符原样保留）；标签本身及属性不变。
    - 通过配对 ``</span>`` 确定 span 边界，支持加密 span 内部嵌套 span/加粗等
      标签（内部所有文本节点都只映射一次，不会重复映射）。
    - 未闭合的加密 span 不做替换。
    - ``html`` 为 None/空串 → ``""``；``mapping`` 为空 → 原样返回。
    """
    if not html:
        return ""
    if not mapping:
        return html

    out: list[str] = []
    pos = 0          # 已输出到 html 的哪个位置
    search_from = 0  # 下一个待查找的加密 span 起点
    while True:
        m = _SPAN_TAG_RE.search(html, search_from)
        if m is None:
            out.append(html[pos:])
            break
        if m.group(1) == "/" or not _tag_is_encrypted(m.group(0)):
            search_from = m.end()
            continue

        # 从开标签之后开始做深度配对，找与之匹配的 </span>。
        depth = 1
        close_start = close_end = -1
        scan = m.end()
        while True:
            t = _SPAN_TAG_RE.search(html, scan)
            if t is None:
                break
            if t.group(1) == "/":
                depth -= 1
                if depth == 0:
                    close_start, close_end = t.start(), t.end()
                    break
            else:
                depth += 1
            scan = t.end()
        if close_start < 0:
            # 未闭合：不替换，继续从开标签之后查找其它（可能正常闭合的）span。
            search_from = m.end()
            continue

        out.append(html[pos:m.end()])
        out.append(_map_text_nodes(html[m.end():close_start], mapping))
        out.append(html[close_start:close_end])
        pos = close_end
        search_from = close_end
    return "".join(out)


def html_to_text(html: str) -> str:
    """把（已解码的）HTML 片段转成纯文本。

    规则（沿用旧脚本 /tmp/decode_content.py 的经验逻辑）：
    ``<br>`` → 换行；``</p> </div> </li> </hN>`` → 换行；去掉其余标签；
    还原 HTML 实体；``\\xa0`` → 空格；连续空格/制表符折叠为一个空格；
    多个换行（含夹在中间的空格）折叠为一个换行；首尾空白 strip。
    """
    if not html:
        return ""
    s = _BR_RE.sub("\n", html)
    s = _BLOCK_END_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    s = _html.unescape(s)
    s = s.replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def decode_plain(html: str, mapping: dict[str, str]) -> str:
    """便捷函数：``html_to_text(decode_encrypted(html, mapping))``。"""
    return html_to_text(decode_encrypted(html, mapping))


# ---------------------------------------------------------------------------
# 运行时获取字体映射（下载/缓存）
# ---------------------------------------------------------------------------

# 每个事件循环、每个缓存路径一把锁：同一字体的并发调用只会下载/计算一次，
# 其余调用等待后直接读缓存。WeakKeyDictionary 避免事件循环关闭后泄漏。
_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _lock_for(key: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per_loop = _LOCKS.get(loop)
    if per_loop is None:
        per_loop = {}
        _LOCKS[loop] = per_loop
    lock = per_loop.get(key)
    if lock is None:
        lock = per_loop[key] = asyncio.Lock()
    return lock


def _font_basename(font_url: str) -> str:
    """从 URL/本地路径取一个安全的缓存文件名（只取 basename，防路径穿越）。"""
    parsed = urllib.parse.urlparse(font_url)
    if parsed.scheme in ("http", "https", "file"):
        raw = posixpath.basename(urllib.parse.unquote(parsed.path))
    else:
        raw = Path(font_url).name
    raw = raw.replace("\\", "_").replace("\x00", "").strip()
    if raw in ("", ".", ".."):
        digest = hashlib.sha256(font_url.encode("utf-8")).hexdigest()[:16]
        raw = f"font_{digest}.ttf"
    return raw


def _local_font_source(font_url: str) -> "Path | None":
    """若 font_url 指向本地文件（file:// 或普通路径），返回 Path；否则 None。"""
    parsed = urllib.parse.urlparse(font_url)
    if parsed.scheme == "file":
        path = urllib.request.url2pathname(parsed.path)
        if parsed.netloc and parsed.netloc not in ("", "localhost"):
            path = f"//{parsed.netloc}{path}"
        return Path(path)
    if parsed.scheme and "://" in font_url:
        return None
    return Path(font_url)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_mapping_file(path: Path) -> "dict[str, str] | None":
    """读取映射缓存；文件不存在/损坏时返回 None（调用方会重新计算）。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        LOG.warning("字体映射缓存不可读，将重新计算: %s (%s)", path, exc)
        return None
    if isinstance(raw, dict) and isinstance(raw.get("mapping"), dict):
        raw = raw["mapping"]
    if not isinstance(raw, dict):
        return None
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        return None
    return {str(k): str(v) for k, v in raw.items()}


def _write_mapping_file(path: Path, mapping: dict[str, str], font_name: str) -> None:
    payload = {
        "font": font_name,
        "count": len(mapping),
        "mapping": mapping,
    }
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    _atomic_write_bytes(path, data)


async def _download_font(font_url: str, dest: Path) -> None:
    """用 httpx 流式下载字体到临时文件，成功后原子替换到 dest。"""
    import httpx

    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=dest.name + ".", suffix=".part", dir=str(dest.parent)
    )
    try:
        with os.fdopen(fd, "wb") as f:
            # trust_env=False：不走系统代理（字体 CDN 直连）；与旧运行时行为一致。
            async with httpx.AsyncClient(
                trust_env=False, timeout=30, follow_redirects=True
            ) as client:
                async with client.stream("GET", font_url) as resp:
                    resp.raise_for_status()
                    async for chunk in resp.aiter_bytes():
                        if chunk:
                            f.write(chunk)
            f.flush()
            os.fsync(f.fileno())
        if os.path.getsize(tmp) == 0:
            raise FontDecodeError(f"下载到的字体文件为空: {font_url}")
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


async def get_font_map(font_url: str, cache_dir: str | Path) -> dict[str, str]:
    """异步获取某个加密字体的 ``{密文字符: 真实字符}`` 映射（带磁盘缓存）。

    参数
    ----
    font_url  : 字体地址。支持 http(s) URL；也支持 ``file://`` URL 或本地文件
                路径（测试/离线场景），会复制到缓存目录。
    cache_dir : 缓存根目录。字体保存为 ``cache_dir/fonts/<basename>``，映射保存为
                ``cache_dir/fonts_maps/<basename>.json``。

    行为
    ----
    - 映射 JSON 已存在 → 直接返回（不需要字体文件，也不联网）。
    - 映射不存在但字体已缓存 → 只做本地字形匹配，不联网。
    - 都没有 → 下载（或复制本地文件）字体后计算并写缓存；写入均为原子替换。
    - 同一字体（同一缓存路径）的并发调用用 per-loop asyncio.Lock 串行化，
      只会下载/计算一次；不同字体的调用互不阻塞。
    - 缓存字体损坏 → 抛出 FontDecodeError，并删除这份损坏的缓存字体，
      下次调用会重新下载/复制。

    异常：下载失败抛 httpx 异常；字体损坏抛 FontDecodeError（ValueError 子类）。
    """
    cache_root = Path(cache_dir)
    basename = _font_basename(font_url)
    font_path = cache_root / "fonts" / basename
    map_path = cache_root / "fonts_maps" / (basename + ".json")
    lock = _lock_for(str(map_path.resolve()))
    async with lock:
        cached = _read_mapping_file(map_path)
        if cached is not None:
            return cached

        if not font_path.is_file():
            local = _local_font_source(font_url)
            if local is not None:
                if not local.is_file():
                    raise FileNotFoundError(f"本地字体文件不存在: {local}")
                data = await asyncio.to_thread(local.read_bytes)
                await asyncio.to_thread(_atomic_write_bytes, font_path, data)
            else:
                scheme = urllib.parse.urlparse(font_url).scheme.lower()
                if scheme not in ("http", "https"):
                    raise ValueError(f"不支持的字体地址: {font_url}")
                await _download_font(font_url, font_path)

        try:
            mapping = await asyncio.to_thread(map_font_file, font_path)
        except FontDecodeError:
            # 缓存字体可能被截断/损坏：删掉，让下次调用重新获取。
            try:
                font_path.unlink()
            except OSError:
                pass
            raise
        await asyncio.to_thread(_write_mapping_file, map_path, mapping, basename)
        return mapping


# ---------------------------------------------------------------------------
# 参考数据生成 / 校验 CLI（仅供维护时使用，运行时不依赖 /tmp 或参考字体）
# ---------------------------------------------------------------------------

def build_reference(
    ref_font_path: str | Path, fonts_dir: str | Path, out_path: str | Path
) -> dict:
    """从参考字体 + 现有密文字体生成 ``font_ref.npz``。

    参考字符集 = ``fonts_dir/exam_font_*.ttf`` 所有字体 cmap 的并集（按码位升序）。
    每个字符用参考字体（96px）渲染、bbox 裁切、resize 64x64 后量化为 uint8。
    """
    from PIL import ImageFont
    from fontTools.ttLib import TTFont

    fonts = sorted(Path(fonts_dir).glob("exam_font_*.ttf"))
    if not fonts:
        raise FontDecodeError(f"在 {fonts_dir} 下没有找到 exam_font_*.ttf")
    all_chars: set[str] = set()
    for p in fonts:
        with TTFont(str(p)) as tt:
            cmap = tt["cmap"].getBestCmap() or {}
        all_chars |= {chr(cp) for cp in cmap}
    chars = sorted(all_chars)
    if not chars:
        raise FontDecodeError("密文字体 cmap 并集为空，无法生成参考数据")

    ref_font = ImageFont.truetype(str(ref_font_path), RENDER_FONT_SIZE)
    vectors = np.stack([_render_char(ref_font, ch).ravel() for ch in chars]).astype(
        np.float32
    )
    quant = np.rint(vectors * 255.0).astype(np.uint8).reshape(
        len(chars), RENDER_SIZE, RENDER_SIZE
    )
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    # 注意：np.savez_compressed 对不带 .npz 后缀的路径会自动追加后缀。
    np.savez_compressed(
        out,
        chars=np.array(chars, dtype=str),
        ref=quant,
        size=np.int32(RENDER_SIZE),
    )
    return {
        "fonts": len(fonts),
        "chars": len(chars),
        "shape": quant.shape,
        "out": str(out) if out.suffix == ".npz" else str(out) + ".npz",
    }


def verify_reference(
    fonts_dir: str | Path, maps_path: str | Path, ref_path: Path = REF_PATH
) -> int:
    """把 fonts_dir 下所有 exam_font_*.ttf 的匹配结果与旧映射 JSON 全量比对。

    返回 0 表示全部一致，1 表示存在不一致。
    """
    old = json.loads(Path(maps_path).read_text(encoding="utf-8"))
    fonts = sorted(Path(fonts_dir).glob("exam_font_*.ttf"))
    ok = 0
    for p in fonts:
        got = map_font_file(p, ref_path)
        exp = old.get(p.name)
        same = got == exp
        ok += int(same)
        uniq = len(set(got.values()))
        print(
            f"{p.name[:28]:28} entries={len(got):3d} unique={uniq:3d} "
            f"exact={'OK' if same else 'MISMATCH'}"
        )
    print(f"exact match: {ok}/{len(fonts)}")
    return 0 if fonts and ok == len(fonts) else 1


def _cli(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.yuketang.fontdecode",
        description="生成/校验雨课堂字体解码的参考字形数据",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build-ref", help="生成 assets/font_ref.npz")
    b.add_argument("--ref-font", default="/tmp/SourceHanSansSC-VF.ttf")
    b.add_argument("--fonts-dir", default="/tmp/ykt_fonts")
    b.add_argument("--out", default=str(REF_PATH))

    v = sub.add_parser("verify", help="用真实字体与旧映射 JSON 全量校验")
    v.add_argument("--fonts-dir", default="/tmp/ykt_fonts")
    v.add_argument("--maps", default="/tmp/ykt_font_maps.json")
    v.add_argument("--ref", default=str(REF_PATH))

    args = parser.parse_args(argv)
    if args.cmd == "build-ref":
        stats = build_reference(args.ref_font, args.fonts_dir, args.out)
        print(stats)
        return 0
    if args.cmd == "verify":
        return verify_reference(args.fonts_dir, args.maps, Path(args.ref))
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli())
