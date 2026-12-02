"""LAN MinerU Tasks v1 adapter and export normalization."""

import hashlib
import io
import json
import re
import time
import zipfile
from pathlib import PurePosixPath
from urllib.parse import unquote

import httpx

from .config import atomic_write
from .storage import Problem

FORMATS = frozenset({".pdf", ".doc", ".docx", ".xls", ".xlsx", ".png", ".jpg", ".jpeg"})
MAX_ARCHIVE = 48 * 1024**2
MAX_TEXT = 3 * 1024**2
MAX_IMAGE = 4 * 1024**2
MAX_IMAGES = 50
REF = re.compile(r"(!\[[^\]\n]*\]\(\s*)(<?[^\s)>]+>?)([^\n)]*\))")
ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")


class MinerU:
    def __init__(self, url, key, *, tier="basic", timeout=300, transport=None):
        self.url = httpx.URL(url)
        self.tier = tier
        self.timeout = timeout
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.transport = transport

    def link(self, value, expected_path):
        if not isinstance(value, str):
            raise Problem(503, "MinerU 返回的文件地址无效。")
        target = self.url.join(value)
        same_origin = (target.scheme, target.host, target.port) == (
            self.url.scheme,
            self.url.host,
            self.url.port,
        )
        if not same_origin or target.userinfo or target.fragment or target.path != expected_path:
            raise Problem(503, "MinerU 返回的文件地址超出已配置的服务范围。")
        return target

    @staticmethod
    def check(response):
        status = response.status_code
        if 200 <= status < 300:
            return
        if status in (401, 403):
            raise Problem(503, "MinerU 鉴权失败，请检查服务密钥。")
        if status in (400, 413, 415, 422):
            raise Problem(422, f"MinerU 拒绝解析此文件（HTTP {status}）。")
        raise Problem(503, f"MinerU 服务请求失败（HTTP {status}）。")

    def parse(self, name, raw, destination):
        try:
            with httpx.Client(
                base_url=self.url,
                headers=self.headers,
                timeout=30,
                follow_redirects=False,
                trust_env=False,
                transport=self.transport,
            ) as client:
                archive = self.extract(client, name, raw)
            return normalize_export(archive, raw, name, destination)
        except httpx.HTTPError:
            raise Problem(503, "无法连接 MinerU 或传输超时，请重试。") from None
        except (
            AttributeError,
            KeyError,
            IndexError,
            RuntimeError,
            TypeError,
            ValueError,
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
        ) as error:
            raise Problem(503, "MinerU 返回的任务结果格式无效，请重试。") from error

    def extract(self, client, name, raw):
        submitted = client.post(
            "/v1/tasks",
            json={
                "files": [
                    {
                        "file_name": "source" + PurePosixPath(name).suffix.lower(),
                        "bytes": len(raw),
                        "sha256sum": hashlib.sha256(raw).hexdigest(),
                    }
                ],
                "tier": self.tier,
                "ocr_mode": "auto",
                "output_formats": ["default"],
            },
        )
        self.check(submitted)
        created = submitted.json()
        task_id = created["task_id"]
        (row,) = created["files"]
        file_id = row["file_id"]
        if not ID.fullmatch(task_id) or not ID.fullmatch(file_id):
            raise Problem(503, "MinerU 返回的任务标识无效。")
        task_path = f"/v1/tasks/{task_id}"
        if upload := row.get("upload"):
            upload_url = self.link(upload["url"], f"{task_path}/uploads/{file_id}")
            sent = client.put(
                upload_url,
                content=raw,
                headers={
                    "Content-Type": "application/octet-stream",
                },
            )
            self.check(sent)
        elif row["status"] == "waiting-file":
            raise Problem(503, "MinerU 未返回上传地址，请重试。")

        deadline = time.monotonic() + self.timeout
        while (remaining := deadline - time.monotonic()) > 0:
            response = client.get(task_path, timeout=min(remaining, 30))
            self.check(response)
            (row,) = response.json()["files"]
            if row["file_id"] != file_id:
                raise Problem(503, "MinerU 返回了不匹配的文件结果。")
            status = row["status"]
            if status == "completed":
                url = self.link(row["result_url"], f"/v1/files/{file_id}/content")
                with client.stream("GET", url) as result:
                    self.check(result)
                    body = bytearray()
                    for chunk in result.iter_bytes():
                        if len(body) + len(chunk) > MAX_ARCHIVE:
                            raise Problem(422, "MinerU 解析结果超过 48 MiB，请拆分文件。")
                        body.extend(chunk)
                return body
            if status in ("failed", "canceled"):
                code = (row.get("error") or {}).get("code", "")
                safe_code = f"（{code}）" if re.fullmatch(r"[a-z_]{1,48}", code) else ""
                raise Problem(422, f"MinerU 未能解析此文件{safe_code}。")
            if status not in ("waiting-file", "pending", "running"):
                raise Problem(503, "MinerU 返回的任务状态无效。")
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        try:
            client.post(task_path + "/cancel", timeout=3)
        except httpx.HTTPError:
            pass
        raise Problem(503, "等待 MinerU 解析结果超时，可重试。")


def image_suffix(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


def rewrite_image_links(markdown, assets):
    def link(match):
        key = unquote(match[2].strip("<>")).removeprefix("./")
        return f"{match[1]}{assets.get(key, match[2])}{match[3]}"

    return REF.sub(link, markdown)


def normalize_export(body, raw, name, destination):
    warnings = []
    assets = {}
    images = {}
    pages = {}
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        members = archive.infolist()
        if len(members) > 4096 or len({item.filename for item in members}) != len(members):
            raise Problem(422, "MinerU 结果包含过多或重复文件。")
        markdown_info = archive.getinfo("markdown.md")
        if markdown_info.file_size > MAX_TEXT:
            raise Problem(422, "MinerU 输出的 Markdown 超过 3 MiB，请拆分文件。")
        markdown = archive.read(markdown_info).decode("utf-8-sig")

        total = 0
        for item in members:
            path = PurePosixPath(item.filename)
            if (
                item.is_dir()
                or not item.filename.startswith("images/")
                or ".." in path.parts
                or "\\" in item.filename
            ):
                continue
            if (
                len(images) >= MAX_IMAGES
                or item.file_size > MAX_IMAGE
                or total + item.file_size > 16 * 1024**2
            ):
                warnings.append("MinerU 返回的部分图片超出处理限制。")
                continue
            data = archive.read(item)
            ext = image_suffix(data)
            if not ext:
                warnings.append("MinerU 返回了不支持的图片格式。")
                continue
            normalized = f"figure-{len(images) + 1}.{ext}"
            images[normalized] = data
            assets[item.filename] = normalized
            total += len(data)

        markdown = rewrite_image_links(markdown, assets)
        if name.lower().endswith(".pdf") and "structured_content.json" in archive.namelist():
            info = archive.getinfo("structured_content.json")
            if info.file_size <= 12 * 1024**2:
                structured = json.loads(archive.read(info))
                page_budget = MAX_TEXT
                for page in structured.get("pages", []):
                    index = page.get("page_idx")
                    if type(index) is not int or index < 0:
                        continue
                    lines = [
                        block["content"]
                        for block in page.get("blocks", [])
                        if isinstance(block.get("content"), str) and block["content"].strip()
                    ]
                    if lines:
                        text = rewrite_image_links(
                            f"# PDF 第 {index + 1} 页\n\n" + "\n\n".join(lines), assets
                        ).encode()
                        if len(text) > page_budget:
                            warnings.append("MinerU 分页索引超出处理限制。")
                            break
                        pages[f"page-{index + 1}.md"] = text
                        page_budget -= len(text)

    if name.lower().endswith((".png", ".jpg", ".jpeg")) and not images:
        if (ext := image_suffix(raw)) and len(raw) <= MAX_IMAGE:
            images[f"original.{ext}"] = raw
            markdown = markdown.rstrip() + f"\n\n![上传原图](original.{ext})"
    if not markdown.strip():
        raise Problem(422, "MinerU 未提取到可读内容。")
    destination.mkdir(mode=0o700, exist_ok=True, parents=True)
    atomic_write(destination / "source.md", markdown.encode())
    for filename, data in {**images, **pages}.items():
        atomic_write(destination / filename, data)
    return {
        "parser": "mineru",
        "status": "warning" if warnings else "ready",
        "warnings": list(dict.fromkeys(warnings)),
        "images": list(images),
        "pages": list(pages),
    }
