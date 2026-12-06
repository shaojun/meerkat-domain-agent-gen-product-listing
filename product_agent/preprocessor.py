"""Host client for Bulk Reference Files Preprocessor and its generated-only ZIP."""

import asyncio
import logging
import re
import stat
from collections import Counter
from pathlib import Path, PurePosixPath
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from uuid import UUID
from zipfile import BadZipFile, ZipFile

import httpx

from .storage import Problem

LOGGER = logging.getLogger(__name__)
ROOT_INDEX = "wiki-index.md"
ASSET = re.compile(
    r"_preprocessor/assets/[0-9a-f]{64}/[1-9][0-9]*\.(?:png|jpe?g|webp|gif|bmp|tiff?|jp2)"
)
INDEX_PAGE = re.compile(r"_preprocessor/index/[1-9][0-9]*\.md")
TERMINAL = {"succeeded", "partial", "failed"}
MAX_ZIP = 200 * 1024**2
MAX_EXPANDED = 256 * 1024**2
MAX_ENTRIES = 5000
DEVICE = re.compile(r"con|prn|aux|nul|(?:com|lpt)[1-9]", re.I)
GENERATED_SUFFIXES = (".export.md", ".brief.md")


def input_paths(rows):
    def output_root(row):
        name = row["name"]
        return (name[:-4] if row["ext"] == ".zip" else name).casefold()

    counts = Counter(row["name"].casefold() for row in rows)
    roots = Counter(output_root(row) for row in rows)
    paths = {}
    for row in rows:
        original = name = row["name"]
        is_zip = row["ext"] == ".zip"
        stem = name[:-4] if is_zip else name
        if (
            DEVICE.fullmatch(name.split(".")[0])
            or re.search(r'[<>:"|?*]', name)
            or len(name.encode()) > 245
            or stem.casefold().endswith(GENERATED_SUFFIXES)
            or stem.endswith((".", " "))
        ):
            name = f"资料{row['ext']}"
        if (
            name != original
            or counts[original.casefold()] > 1
            or roots[output_root(row)] > 1
            or stem.casefold() in {ROOT_INDEX, "_preprocessor"}
        ):
            name = f"{row['id']}/{name}"
        paths[name] = row
    return paths


async def list_items(client, endpoint):
    items = {}
    page_size = 500
    for offset in range(0, MAX_ENTRIES + 1, page_size):
        response = await client.get(
            f"{endpoint}/items", params={"limit": page_size, "offset": offset}
        )
        page = response.raise_for_status().json()
        for item in page:
            path = item["path"]
            if path in items or item["state"] not in {"ready", "failed"}:
                raise ValueError("Invalid item in terminal job")
            items[path] = item
        if len(items) > MAX_ENTRIES:
            break
        if len(page) < page_size:
            return items
    raise ValueError("Result contains too many items")


def group_items(paths, items, source_errors):
    archives = {path: path[:-4] + "/" for path, row in paths.items() if row["ext"] == ".zip"}
    grouped = {path: [] for path in paths}
    for path, item in items.items():
        source = next((name for name, prefix in archives.items() if path.startswith(prefix)), path)
        if source not in grouped or source in source_errors or path in archives:
            raise ValueError("Unexpected result item")
        grouped[source].append(item)
    if any(not children and source not in source_errors for source, children in grouped.items()):
        raise ValueError("Result did not describe every input")
    return grouped


def source_result(row, path, items, job_id):
    ready = sum(item["state"] == "ready" for item in items)
    fid, name = row["id"], row["name"]
    if row["ext"] != ".zip":
        if ready:
            return fid, "ready", "", {"prepared": job_id, "path": path}
        stage = "摘要" if items and items[0].get("stage") == "summary" else "解析"
        return fid, "failed", f"{name}：{stage}失败", None
    if not items:
        return fid, "failed", f"{name}：解压失败或压缩包内没有可处理的文件", None
    failed = len(items) - ready
    note = f"{name}：压缩包内 {failed} 个文件处理失败" if failed else ""
    if not ready:
        return fid, "failed", note, None
    manifest = {"prepared": job_id, "archive": path[:-4], "files": ready}
    return fid, "warning" if failed else "ready", note, manifest


def unpack_result(zip_path, destination, paths, ready):
    documents = {f"{path}.{kind}.md" for path in paths for kind in ("brief", "export")}
    required = {ROOT_INDEX} | {
        f"{path}.{kind}.md" for path in ready for kind in ("brief", "export")
    }
    with ZipFile(zip_path) as archive:
        members = archive.infolist()
        if len(members) > MAX_ENTRIES or sum(item.file_size for item in members) > MAX_EXPANDED:
            raise ValueError("Result exceeds archive limits")
        seen = set()
        for item in members:
            name = item.filename
            parts = PurePosixPath(name)
            if (
                item.orig_filename != name
                or parts.as_posix() != name
                or parts.is_absolute()
                or ".." in parts.parts
                or "\\" in name
                or item.flag_bits & 1
                or stat.S_ISLNK(item.external_attr >> 16)
                or name in seen
                or not (
                    name == ROOT_INDEX
                    or name in documents
                    or ASSET.fullmatch(name)
                    or INDEX_PAGE.fullmatch(name)
                )
            ):
                raise ValueError("Unexpected ZIP entry")
            seen.add(name)
            target = destination / parts
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as source, target.open("xb") as output:
                copyfileobj(source, output, 1024**2)
        if not required <= seen or any(
            not (destination / name).stat().st_size for name in required
        ):
            raise ValueError("Result is missing its index or a successful document")


class Preprocessor:
    def __init__(self, settings):
        self.url = settings.preprocessor_api_url
        self.key = settings.preprocessor_api_key.get_secret_value()
        self.timeout = settings.preprocessor_timeout_seconds

    async def process(self, rows, blobs, normalized, *, progress=None):
        paths = input_paths(rows)
        if progress:
            progress("submit", f"将 {len(paths)} 份附件提交给资料预处理服务")
        normalized.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(dir=normalized) as directory:
            scratch = Path(directory)
            try:
                async with (
                    asyncio.timeout(self.timeout),
                    httpx.AsyncClient(
                        base_url=self.url,
                        headers={"Authorization": f"Bearer {self.key}"},
                        timeout=90,
                        trust_env=False,
                    ) as client,
                ):
                    job = (await client.post("/api/v1/jobs")).raise_for_status().json()["id"]
                    job_id = UUID(job).hex
                    if job not in {job_id, str(UUID(job))}:
                        raise ValueError("Invalid job ID")
                    endpoint = f"/api/v1/jobs/{job}"
                    for path, row in paths.items():
                        data = await asyncio.to_thread((blobs / row["id"]).read_bytes)
                        response = await client.put(
                            f"{endpoint}/files",
                            params={"path": path},
                            headers={"Content-Type": "application/octet-stream"},
                            content=data,
                        )
                        response.raise_for_status()
                    (await client.post(f"{endpoint}/commit")).raise_for_status()
                    if progress:
                        progress("preprocessing", "等待预处理服务处理附件，ZIP 会先解压")
                    while True:
                        status = (await client.get(endpoint)).raise_for_status().json()
                        if status["state"] in TERMINAL:
                            break
                        if progress and status["state"] == "running":
                            items = status.get("items", {})
                            total = sum(items.values())
                            done = items.get("ready", 0) + items.get("failed", 0)
                            detail = f"，其中 {done}/{total} 个文件已处理" if total else ""
                            progress("preprocessing", f"预处理服务正在解析正文、表格和图片{detail}")
                        await asyncio.sleep(2)
                    by_path = await list_items(client, endpoint)
                    source_errors = {item["path"] for item in status.get("source_errors", [])}
                    grouped = group_items(paths, by_path, source_errors)
                    ready = {path for path, item in by_path.items() if item["state"] == "ready"}
                    if (
                        (status["state"] == "failed" and ready)
                        or (
                            status["state"] == "succeeded"
                            and (source_errors or ready != by_path.keys())
                        )
                        or (status["state"] == "partial" and not ready)
                    ):
                        raise ValueError("Result state does not match its items")
                    if ready:
                        if not status["download_ready"]:
                            raise ValueError("ZIP unavailable")
                        if progress:
                            progress(
                                "collect",
                                f"下载并核验 {len(ready)} 个文件的摘要、正文导出和资料索引",
                            )
                        zip_path = scratch / "result.zip"
                        async with client.stream("GET", f"{endpoint}/download") as response:
                            response.raise_for_status()
                            size = 0
                            with zip_path.open("wb") as output:
                                async for chunk in response.aiter_bytes():
                                    size += len(chunk)
                                    if size > MAX_ZIP:
                                        raise ValueError("Result ZIP is too large")
                                    output.write(chunk)
            except (httpx.HTTPError, KeyError, ValueError, TypeError, TimeoutError) as error:
                LOGGER.warning("Feishu preprocessing request failed (%s)", type(error).__name__)
                raise Problem(
                    503, "资料预处理服务暂未返回完整结果。资料已保存，可再次发送生成要求。"
                ) from None

            if ready:
                bundle = scratch / "bundle"
                try:
                    await asyncio.to_thread(unpack_result, zip_path, bundle, by_path, ready)
                    bundle.rename(normalized / job_id)
                except (BadZipFile, OSError, RuntimeError, ValueError) as error:
                    LOGGER.warning("Feishu preprocessing ZIP rejected (%s)", type(error).__name__)
                    raise Problem(
                        503, "资料预处理结果不完整。资料已保存，可再次发送生成要求。"
                    ) from None

        return [source_result(row, path, grouped[path], job_id) for path, row in paths.items()]
