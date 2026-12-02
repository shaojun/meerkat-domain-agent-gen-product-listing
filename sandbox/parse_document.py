"""Convert one uploaded document into bounded Markdown, page text and images."""

import csv
import json
import re
import subprocess
import sys
from io import StringIO
from pathlib import Path
from urllib.parse import unquote
from zipfile import ZipFile

MAX_PAGES = 150
MAX_TEXT_BYTES = 3 * 1024**2
MAX_IMAGES = 50
MAX_IMAGE_BYTES = 16 * 1024**2


def text_file(path):
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise ValueError("文本编码无效")


def normalize_office(path, output):
    suffix = {".doc": "docx", ".xls": "xlsx"}.get(path.suffix)
    if suffix is None:
        return path
    convert_office(path, output, suffix)
    normalized = output / f"{path.stem}.{suffix}"
    if not normalized.is_file():
        raise ValueError("Office 文件无法转换，可能已加密或损坏")
    return normalized


def convert_office(path, output, target):
    return subprocess.run(
        [
            "soffice",
            f"-env:UserInstallation={(output / 'profile').as_uri()}",
            "--headless",
            "--convert-to",
            target,
            "--outdir",
            str(output),
            str(path),
        ],
        capture_output=True,
        timeout=80,
        check=False,
    )


def cell(value):
    return str(value if value is not None else "").replace("\n", " ").replace("|", "\\|")[:4000]


def table(rows):
    width = max((len(row) for row in rows), default=0)
    if not width:
        return ""
    lines = ["| " + " | ".join(row + [""] * (width - len(row))) + " |" for row in rows]
    lines.insert(1, "| " + " | ".join(["---"] * width) + " |")
    return "\n".join(lines)


def spreadsheet(path, output, warnings):
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    chunks = []
    with ZipFile(path) as archive:
        has_drawings = any(
            name.startswith(("xl/drawings/", "xl/charts/")) for name in archive.namelist()
        )
    if has_drawings:
        target = 'pdf:calc_pdf_Export:{"SinglePageSheets":{"type":"boolean","value":"true"}}'
        convert_office(path, output, target)
    preview_file = output / f"{path.stem}.pdf"
    preview = preview_file.exists() and pdf_pages(preview_file) == len(book.worksheets)
    if has_drawings and not preview:
        warnings.append("Excel 图表未完整转换，原始工作簿仍可供核对。")
    try:
        for index, sheet in enumerate(book.worksheets[:25]):
            width = min(sheet.max_column or 60, 60)
            if (sheet.max_row or 0) > 1000 or (sheet.max_column or 0) > width:
                warnings.append(f"工作表 {sheet.title} 超过 1000 行或 60 列，已截取。")
            chunks.append(f"## 工作表 {sheet.title}")
            for first in range(1, min(sheet.max_row or 1000, 1000) + 1, 50):
                last = min(first + 49, sheet.max_row or 1000, 1000)
                values = list(
                    sheet.iter_rows(min_row=first, max_row=last, max_col=width, values_only=True)
                )
                if any(any(value is not None for value in row) for row in values):
                    columns = ["行号"] + [get_column_letter(c) for c in range(1, width + 1)]
                    rows = [
                        [str(n)] + [cell(v) for v in row] for n, row in enumerate(values, first)
                    ]
                    chunks.append(
                        f"### A{first}:{get_column_letter(width)}{last}\n\n"
                        + table([columns, *rows])
                    )
            if preview:
                name = render_pdf_page(preview_file, output, index + 1, f"sheet-{index + 1}")
                chunks.append(f"![工作表 {sheet.title} 图表预览]({name})")
        if len(book.worksheets) > 25:
            warnings.append("工作簿超过 25 个工作表，已截取。")
    finally:
        book.close()
    return "\n\n".join(chunks)


def command(args, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, timeout=60, check=True)
    return result.stdout.decode("utf-8", errors="replace")


def pdf_pages(path):
    info = command(["pdfinfo", str(path)])
    count = re.search(r"^Pages:\s+(\d+)", info, re.MULTILINE)
    if not count:
        raise ValueError("无法读取 PDF 页数")
    return int(count[1])


def render_pdf_page(path, output, page, stem):
    command(
        [
            "pdftoppm",
            "-f",
            str(page),
            "-l",
            str(page),
            "-singlefile",
            "-scale-to",
            "2000",
            "-png",
            str(path),
            str(output / stem),
        ]
    )
    return f"{stem}.png"


def ocr(path):
    return command(["tesseract", str(path), "stdout", "-l", "chi_sim+eng"]).strip()


def pdf_markdown(path, output, warnings):
    total = pdf_pages(path)
    last = min(total, MAX_PAGES)
    if total > last:
        warnings.append(f"PDF 共 {total} 页，仅处理前 {last} 页。")
    text = command(["pdftotext", "-layout", "-f", "1", "-l", str(last), str(path), "-"])
    page_texts = text.split("\f")
    sections = []
    lost_text = 0
    for page in range(1, last + 1):
        content = page_texts[page - 1].strip() if page <= len(page_texts) else ""
        preview = None
        if page <= MAX_IMAGES or not content:
            preview = render_pdf_page(path, output, page, f"pdf-page-{page:03d}")
        if not content and preview:
            content = ocr(output / preview)
        if not content:
            lost_text += 1
        section = f"## PDF 第 {page} 页"
        if content:
            section += f"\n\n````text\n{content}\n````"
        if page <= MAX_IMAGES and preview:
            section += f"\n\n![PDF 第 {page} 页]({preview})"
        elif preview:
            (output / preview).unlink()
        (output / f"page-{page}.md").write_text(section)
        sections.append(section)
    if last > MAX_IMAGES:
        warnings.append(f"保留前 {MAX_IMAGES} 页的页面预览。")
    if lost_text:
        warnings.append(f"{lost_text} 页未识别到文字，可查看已保留的页面图。")
    return "\n\n".join(sections)


def write_png(path, destination):
    from PIL import Image

    with Image.open(path) as image:
        image.thumbnail((1700, 1700))
        image.convert("RGB").save(destination)


def word_markdown(path, output, warnings):
    markdown = command(
        ["pandoc", "--from=docx", "--to=gfm", "--wrap=none", "--extract-media=media", str(path)],
        cwd=output,
    )
    remapped = {}
    for image in sorted((output / "media").rglob("*")):
        if not image.is_file():
            continue
        if len(remapped) >= MAX_IMAGES:
            warnings.append("Word 图片超出数量限制。")
            break
        name = f"figure-{len(remapped) + 1}.png"
        try:
            write_png(image, output / name)
        except (OSError, ValueError):
            warnings.append("部分 Word 图形无法提取，可在原始文件中核对。")
            continue
        remapped[image.relative_to(output).as_posix()] = name

    def local_figure(match):
        name = unquote(match[1])
        return f"]({remapped[name]})" if name in remapped else match[0]

    return re.sub(r"\]\(([^)]+)\)", local_figure, markdown)


def convert(path, output):
    output.mkdir(parents=True, exist_ok=True)
    warnings = []
    path = normalize_office(path, output)
    if path.suffix == ".xlsx":
        markdown = spreadsheet(path, output, warnings)
    elif path.suffix == ".csv":
        rows = list(csv.reader(StringIO(text_file(path))))
        if len(rows) > 1000 or any(len(row) > 60 for row in rows):
            warnings.append("CSV 超过 1000 行或 60 列，已截取。")
        rows = [[cell(v) for v in row[:60]] for row in rows[:1000]]
        markdown = (
            table(
                [
                    ["行号", *(rows[0] if rows else [])],
                    *[[str(n), *row] for n, row in enumerate(rows[1:], 2)],
                ]
            )
            if rows
            else ""
        )
    elif path.suffix in (".md", ".txt"):
        markdown = text_file(path)
    elif path.suffix == ".pdf":
        markdown = pdf_markdown(path, output, warnings)
    elif path.suffix == ".docx":
        markdown = word_markdown(path, output, warnings)
    elif path.suffix in (".png", ".jpg", ".jpeg"):
        write_png(path, output / "original.png")
        markdown = ocr(path) + "\n\n![原图](original.png)"
    else:
        raise ValueError("不支持此文件格式")
    if not markdown.strip():
        raise ValueError("未提取到可读内容")
    data = markdown.encode()
    if len(data) > MAX_TEXT_BYTES:
        warnings.append("正文超过 3 MiB，已截取。")
        markdown = data[:MAX_TEXT_BYTES].decode(errors="ignore")
    (output / "source.md").write_text(markdown)
    images, pages = [], []
    total = 0
    for file in sorted(output.glob("*.png")):
        if file.stat().st_size + total > MAX_IMAGE_BYTES:
            warnings.append("图像超过 16 MiB 的解析预算，已截取。")
            break
        total += file.stat().st_size
        images.append(file.name)
    total = 0
    for file in sorted(output.glob("page-*.md"), key=lambda p: int(p.stem.split("-")[1])):
        if total + file.stat().st_size > MAX_TEXT_BYTES:
            warnings.append("分页文本超过 3 MiB，已截取。")
            break
        total += file.stat().st_size
        pages.append(file.name)
    return {
        "status": "warning" if warnings else "ready",
        "warnings": warnings,
        "images": images,
        "pages": pages,
    }


if __name__ == "__main__":
    try:
        result = convert(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
    except (ValueError, UnicodeError) as error:
        result = {"status": "failed", "warnings": [str(error)[:240]]}
    except Exception as error:
        result = {"status": "failed", "warnings": [f"无法解析此文件（{type(error).__name__}）"]}
    print(json.dumps(result, ensure_ascii=False))
