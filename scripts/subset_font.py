#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
YiPuzzles 字体子集化 & 内嵌（介绍页 website/ + 网页版 h5-demo/）

  pip install fonttools brotli

  python3 scripts/subset_font.py                     # 就地更新 website/ 和 h5-demo/ 两个页面
  python3 scripts/subset_font.py --check             # 只报告，不写入
  python3 scripts/subset_font.py --verify            # CI 用：子集已过期则退出码为 1，不写入
  python3 scripts/subset_font.py --html h5-demo/index.html   # 只处理指定页面（可重复）
  python3 scripts/subset_font.py -o out.woff2        # 另外导出（所有页面字符并集的）独立子集字体
  python3 scripts/subset_font.py --all-text          # 保守模式：文件里出现的字符全收
  python3 scripts/subset_font.py --extra-chars glyphs.txt

幂等性：只要「内嵌子集的字形集合」与需要的一致，就不会改动页面
（不比较字节，所以不同 fonttools 版本不会造成无意义的 diff）。
页面里没有 Nebulove 的 @font-face 时会自动在 </head> 前补一个；
已有的（包括指向 CDN 的旧写法）会被替换成内嵌版本。
"""
import argparse
import base64
import html as htmllib
import io
import os
import re
import sys
import tempfile
import urllib.request

# 依次尝试，前一个失败就用下一个。
FONT_URLS = [
    "https://raw.githubusercontent.com/lingyicute/Nebulove/main/Nebulove.woff2",
    "https://nebulove.92li.uk/Nebulove.woff2",
]
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_PAGES = [
    os.path.join(ROOT, "website", "index.html"),
    os.path.join(ROOT, "h5-demo", "index.html"),
]
ASCII = {chr(c) for c in range(32, 127)}
PUNCT = set("：，。！？；‘’“”（）【】—…·《》×＝÷＋－、")

# 同时吃掉由本脚本生成的注释块，否则每次重跑都会在文件里多插一份注释
GEN_COMMENT_RE = r'/\* ===== Nebulove 子集（内嵌，离线可用）=====.*?===== \*/\s*'
FONT_FACE_RE = re.compile(
    r'(?:' + GEN_COMMENT_RE + r')?@font-face\s*\{[^}]*?Nebulove[^}]*\}', re.S)
DATA_URI_RE = re.compile(r'data:font/woff2;base64,([A-Za-z0-9+/=]+)')


def _js_unescape(s):
    """还原 JS 字符串里的 \\uXXXX / \\u{X} / \\xNN 转义，保证动态生成的文字也被收录。"""
    s = re.sub(r'\\u\{([0-9a-fA-F]{1,6})\}', lambda m: chr(int(m.group(1), 16)), s)
    s = re.sub(r'\\u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16)), s)
    return re.sub(r'\\x([0-9a-fA-F]{2})', lambda m: chr(int(m.group(1), 16)), s)


def _css_content_strings(css):
    """取出 CSS 里 content: "..." 的字符串（伪元素文字会被渲染）。"""
    css = re.sub(r'/\*.*?\*/', ' ', css, flags=re.S)
    out = []
    for m in re.finditer(r'content\s*:\s*("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')', css):
        v = m.group(1)[1:-1]
        v = re.sub(r'\\([0-9a-fA-F]{1,6})\s?', lambda mm: chr(int(mm.group(1), 16)), v)
        out.append(v)
    return "".join(out)


def strip_non_render_text(page):
    """剔除不会渲染的文字：HTML 注释、<style>、<script> 里的注释；保留 CSS content 与 JS 字符串。"""
    page = re.sub(r'<!--.*?-->', '', page, flags=re.S)
    css_text = "".join(_css_content_strings(m.group(1))
                       for m in re.finditer(r'<style\b[^>]*>(.*?)</style>', page, flags=re.S | re.I))
    page = re.sub(r'<style\b[^>]*>.*?</style>', '', page, flags=re.S | re.I)

    def _js(m):
        s = re.sub(r'/\*.*?\*/', ' ', m.group(1), flags=re.S)      # 块注释
        s = re.sub(r'(?m)^[ \t]*//.*$', ' ', s)                    # 行注释
        return _js_unescape(s)

    page = re.sub(r'<script\b[^>]*>(.*?)</script>', _js, page, flags=re.S | re.I)
    # &gt; &middot; &#x2713; 之类的实体，渲染出来的是对应字符
    return htmllib.unescape(page) + css_text


def collect_chars(page, all_text=False, extra=""):
    chars = set(_js_unescape(page)) if all_text else set(strip_non_render_text(page))
    chars |= ASCII | PUNCT | set(extra)
    for c in "\n\r\t":
        chars.discard(c)
    return chars


def load_font(path):
    from fontTools.ttLib import TTFont
    return TTFont(path, recalcTimestamp=False)   # 不写 head.modified，保证同样输入 → 同样字节


def build_subset(chars, ttf_path):
    from fontTools.subset import Subsetter, Options

    font = load_font(ttf_path)
    subsetter = Subsetter(options=Options())
    subsetter.populate(text="".join(sorted(chars)))
    subsetter.subset(font)
    font.flavor = "woff2"
    buf = io.BytesIO()
    font.save(buf)
    data = buf.getvalue()
    covered = set(font.getBestCmap().keys())
    return data, covered


def embedded_codepoints(face_text):
    """读出页面里已内嵌子集的字符集合；没有内嵌（或损坏）则返回 None。"""
    m = DATA_URI_RE.search(face_text or "")
    if not m:
        return None
    try:
        from fontTools.ttLib import TTFont
        font = TTFont(io.BytesIO(base64.b64decode(m.group(1))), recalcTimestamp=False)
        return set(font.getBestCmap().keys())
    except Exception:
        return None


def download(urls, path):
    last = None
    for url in urls:
        try:
            print("下载完整字体：%s" % url)
            with urllib.request.urlopen(url, timeout=60) as r, open(path, "wb") as f:
                f.write(r.read())
            return
        except Exception as e:  # noqa: BLE001 — 任何网络错误都换下一个源
            last = e
            print("  失败：%s" % e)
    sys.exit("所有字体源都下载失败：%s" % last)


def make_font_face(b64, source_kb, woff_kb, b64_kb, count, mode):
    return (
        "/* ===== Nebulove 子集（内嵌，离线可用）=====\n"
        "   由 scripts/subset_font.py 生成：只保留本页会用到的 %d 个字形（%s 模式）。\n"
        "   %.0f KB 完整字体 → %.1f KB woff2（base64 后 %.1f KB），随页面一起加载、无网络请求。 ===== */\n"
        "@font-face {\n"
        "  font-family: 'Nebulove';\n"
        '  src: url("data:font/woff2;base64,%s") format("woff2");\n'
        "  font-weight: normal;\n"
        "  font-style: normal;\n"
        "  font-display: swap;\n"
        "}" % (count, mode, source_kb, woff_kb, b64_kb, b64)
    )


def apply_face(page, new_face):
    """替换已有的 Nebulove @font-face；没有就在 </head> 前补一个 <style>。"""
    if FONT_FACE_RE.search(page):
        return FONT_FACE_RE.sub(lambda _m: new_face, page, count=1)
    block = "<style>\n" + new_face + "\n</style>\n"
    idx = page.lower().find("</head>")
    if idx < 0:
        sys.exit("页面里既没有 Nebulove 的 @font-face，也没有 </head>，无法插入。")
    return page[:idx] + block + page[idx:]


def rel(path):
    try:
        return os.path.relpath(path, ROOT)
    except ValueError:
        return path


def main():
    ap = argparse.ArgumentParser(description="为 YiPuzzles 的介绍页与演示页内嵌 Nebulove 子集")
    ap.add_argument("--html", action="append",
                    help="要处理的页面（可重复；默认 website/index.html 与 h5-demo/index.html）")
    ap.add_argument("--font-url", help="完整字体地址（默认依次尝试 GitHub raw 与 nebulove.92li.uk）")
    ap.add_argument("--ttf", help="本地字体路径（不下载）；默认下载 Nebulove.woff2")
    ap.add_argument("-o", "--output", help="按需导出独立子集 woff2 文件的路径（所有页面字符并集；默认不导出）")
    ap.add_argument("--extra-chars", help="追加字符集合所在的文本文件")
    ap.add_argument("--all-text", action="store_true", help="保守模式：文件里出现的字符全收")
    ap.add_argument("--check", action="store_true", help="只报告，不写入")
    ap.add_argument("--verify", action="store_true", help="只检查：任何页面的子集已过期则退出码 1，不写入")
    args = ap.parse_args()

    pages = args.html or DEFAULT_PAGES
    for p in pages:
        if not os.path.exists(p):
            sys.exit("找不到页面文件：%s" % p)

    extra = ""
    if args.extra_chars:
        with open(args.extra_chars, encoding="utf-8") as f:
            extra = f.read()

    mode = "全文本" if args.all_text else "可渲染文本"
    sources = {}
    for p in pages:
        with open(p, encoding="utf-8") as f:
            sources[p] = f.read()

    stale = []
    # Keep downloads out of the repository and remove them on every exit path.
    with tempfile.TemporaryDirectory(prefix="yipuzzles-font-") as tmpdir:
        ttf = args.ttf or os.path.join(tmpdir, "Nebulove.woff2")
        if not args.ttf:
            download([args.font_url] if args.font_url else FONT_URLS, ttf)
        source_size = os.path.getsize(ttf)
        print("完整字体：%.0f KB（%s）" % (source_size / 1024, os.path.basename(ttf)))

        union = set()
        for p in pages:
            page = sources[p]
            chars = collect_chars(page, all_text=args.all_text, extra=extra)
            union |= chars
            print("\n[%s] 需要保留的字符：%d 个（%s）" % (rel(p), len(chars), mode))

            woff, covered = build_subset(chars, ttf)
            missing = {c for c in chars if ord(c) not in covered}
            print("  子集：%.2f KB woff2（%.1f%% 于原字体）" % (len(woff) / 1024, len(woff) / source_size * 100))
            if missing:
                print("  ⚠️ 字体本身不含这些字符（将回退到系统字体）：%s" %
                      " ".join("U+%04X" % ord(c) for c in sorted(missing)))

            m = FONT_FACE_RE.search(page)
            current = embedded_codepoints(m.group(0)) if m else None
            if current is not None and current == covered:
                print("  已是最新：内嵌子集的字形集合与页面文字一致，未改动。")
                continue

            if current is None:
                why = "尚未内嵌子集（缺少 @font-face 或仍指向外链）"
            else:
                why = "内嵌子集已过期（缺 %d 个、多 %d 个字形）" % (
                    len(covered - current), len(current - covered))
            stale.append(p)
            print("  ⚠️ %s" % why)

            if args.check or args.verify:
                continue

            b64 = base64.b64encode(woff).decode("ascii")
            new_face = make_font_face(b64, source_size / 1024, len(woff) / 1024,
                                      len(b64) / 1024, len(covered), mode)
            new_page = apply_face(page, new_face)
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(new_page)
            print("  已更新 %s" % rel(p))
            print("  页面大小：%.0f KB → %.0f KB" % (len(page.encode()) / 1024, len(new_page.encode()) / 1024))

        if args.output and not (args.check or args.verify):
            woff, _ = build_subset(union, ttf)
            out_dir = os.path.dirname(args.output)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            with open(args.output, "wb") as f:
                f.write(woff)
            print("\n子集文件（并集 %d 字符）：%s" % (len(union), args.output))

    if args.check:
        print("\n--check：未写入字体或页面。")
    if args.verify:
        if stale:
            print("\n✗ 以下页面的 Nebulove 子集需要重新生成：")
            for p in stale:
                print("  - %s" % rel(p))
            print("请运行：python3 scripts/subset_font.py")
            sys.exit(1)
        print("\n✓ 所有页面的 Nebulove 子集都是最新的。")


if __name__ == "__main__":
    main()
