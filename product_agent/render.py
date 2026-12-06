"""Render only Markdown and approved source images into portable deliverables."""

import base64
import html
import io
import mimetypes
import re
import zipfile
from pathlib import PurePosixPath

from markdown_it import MarkdownIt

from .storage import Problem

MAX_DRAFT = 768 * 1024
MAX_OUTPUT = 29 * 1024**2
IMAGE_PATH = re.compile(
    r"(?:assets/[0-9a-f]{32}/[a-z0-9-]+|"
    r"prepared/[0-9a-f]{32}/_preprocessor/assets/[0-9a-f]{64}/[1-9][0-9]*)\.(png|jpe?g|webp)"
)
MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table")
PAGE_CSS = """
:root { color-scheme: light; color: #202620; background: #f6f6f0;
  font-family: "Noto Sans CJK SC","Microsoft YaHei",sans-serif; line-height: 1.76; }
body { margin: 0; }
main { max-width: 62rem; margin: 0 auto; padding: clamp(1.25rem, 6vw, 5rem); background: #fff; }
h1 { font-size: clamp(2rem, 6vw, 4rem); line-height: 1.16; color: #18382b; margin-top: .3em; }
h2 { margin-top: 2em; border-bottom: 1px solid #dbe5dd; color: #22553d; padding-bottom: .25em; }
img { max-width: 100%; height: auto; border-radius: .5rem; display: block; }
table { display: block; max-width: 100%; overflow-x: auto; border-collapse: collapse; }
th, td { border: 1px solid #dbe5dd; padding: .4em .75em; text-align: left; }
th { background: #edf5ee; } pre { overflow: auto; } a { color: #255c42; }
"""


def render_page(markdown, assets):
    tokens = MARKDOWN.parse(markdown)
    title = "产品详情页"
    for i, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h1":
            title = tokens[i + 1].content[:120]
            break
    for token in tokens:
        for child in token.children or []:
            if child.type == "image":
                path = child.attrGet("src")
                if path not in assets:
                    child.type, child.tag = "text", ""
                    child.content = child.content or "图片不可用"
                    continue
                encoded = base64.b64encode(assets[path]).decode()
                media, _ = mimetypes.guess_type(path)
                child.attrSet("src", f"data:{media};base64,{encoded}")
            if child.type == "link_open" and not (child.attrGet("href") or "").startswith("#"):
                child.attrSet("href", "#")
    body = MARKDOWN.renderer.render(tokens, MARKDOWN.options, {})
    return (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{html.escape(title)}</title><style>{PAGE_CSS}</style>"
        f"<body><main>{body}</main></body></html>"
    ).encode()


def source_images(markdown, all_assets):
    found = {}
    total = 0
    for token in MARKDOWN.parse(markdown):
        for child in token.children or []:
            if child.type == "image":
                path = child.attrGet("src")
                if path and IMAGE_PATH.fullmatch(path) and path in all_assets and path not in found:
                    source = all_assets[path]
                    data = source if isinstance(source, bytes) else source.read_bytes()
                    total += len(data)
                    if total > 20 * 1024**2:
                        raise Problem(422, "成品引用图片过多，请减少插图后重试。")
                    found[path] = data
    return found


def word_html(markdown, assets):
    """Give Pandoc safe HTML with local paths for the same approved images."""
    tokens = MARKDOWN.parse(markdown)
    for token in tokens:
        for child in token.children or []:
            if child.type == "image" and child.attrGet("src") not in assets:
                child.type, child.tag = "text", ""
                child.content = child.content or "图片不可用"
            if child.type == "link_open" and not (child.attrGet("href") or "").startswith("#"):
                child.attrSet("href", "#")
    return MARKDOWN.renderer.render(tokens, MARKDOWN.options, {}).encode()


def deliver(kind, raw, assets, make_docx):
    if len(raw) > MAX_DRAFT:
        raise Problem(422, "交付源稿过大，请缩小范围后重试。")
    markdown = raw.decode("utf-8")
    if not markdown.strip() or not any(t.type == "heading_open" for t in MARKDOWN.parse(markdown)):
        raise Problem(422, "源稿缺少可用正文或章节，请重试。")
    figures = source_images(markdown, assets)
    if kind in {"detail", "assessment"}:
        name = "产品详情页.html" if kind == "detail" else "产品分析报告.html"
        media = "text/html"
        rendered = render_page(markdown, figures)
    else:
        name = "运营与客服培训资料.docx"
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        rendered = make_docx(word_html(markdown, figures), figures)
        try:
            with zipfile.ZipFile(io.BytesIO(rendered)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise ValueError
        except (zipfile.BadZipFile, ValueError):
            raise Problem(422, "Word 文件生成失败，请重试。") from None
    result = [(name, media, rendered), (PurePosixPath(name).stem + ".md", "text/markdown", raw)]
    if figures:
        package = io.BytesIO()
        with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(result[1][0], raw)
            for path, data in figures.items():
                archive.writestr(path, data)
        result.append(("Markdown 与图片.zip", "application/zip", package.getvalue()))
    if any(len(data) > MAX_OUTPUT for _, _, data in result):
        raise Problem(422, "成品超出 29 MiB，请减少插图或拆分任务。")
    return result
