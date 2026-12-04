"""Validate and unpack one self-hosted skill package."""

from __future__ import annotations

import re
import shutil
import stat
from lzma import LZMAError
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile
from zlib import error as DeflateError

import yaml

SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_SKILL_BYTES = 64 * 1024 * 1024
MAX_SKILL_FILES = 512
MAX_SKILL_TEXT_BYTES = 10 * 1024 * 1024


def validate_skill(text: str, expected_name: str | None = None) -> tuple[str, str]:
    lines = text.splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("请在 SKILL.md 第一行写 ---，填写 name 和 description 后另起一行写 ---。")
    try:
        fields = yaml.safe_load("\n".join(lines[1 : lines.index("---", 1)]))
    except (yaml.YAMLError, ValueError, RecursionError):
        raise ValueError(
            "SKILL.md 开头的 YAML 格式有误，请检查冒号后的空格、缩进和引号。"
        ) from None
    if not isinstance(fields, dict):
        raise ValueError(
            '请在 SKILL.md 开头分别填写技能名称和用途，例如 name: "customer-faq" 和 description: "回答客户常见问题"。'
        )
    name, description = fields.get("name"), fields.get("description")
    errors = []
    name_example = expected_name or "customer-faq"
    if name is None or name == "":
        errors.append(f'请填写技能名称，例如 name: "{name_example}"')
    elif not isinstance(name, str):
        errors.append(
            f'name 必须是文本，纯数字名称请加英文双引号，例如 name: "{expected_name or "1111"}"'
        )
    if description is None or (isinstance(description, str) and not description.strip()):
        errors.append('请填写技能用途，例如 description: "回答客户常见问题"')
    elif not isinstance(description, str):
        errors.append('description 必须是文本，纯数字描述请加英文双引号，例如 description: "2222"')
    if errors:
        raise ValueError("SKILL.md： " + "。".join(errors) + "。")
    if len(name) > 64 or not SKILL_NAME.fullmatch(name):
        raise ValueError(
            'SKILL.md 的 name 须为 1–64 个字符，可用小写英文字母和数字，单词之间可用连字符，例如 name: "customer-faq"。'
        )
    if expected_name is not None and name != expected_name:
        raise ValueError(f'SKILL.md 的 name 必须与技能名称一致，请改为 name: "{expected_name}"。')
    if len(description) > 1024:
        raise ValueError("SKILL.md 的 description 太长，请将技能用途说明缩短到 1024 个字符以内。")
    return name, description


def read_skill_text(path: Path) -> str:
    if path.stat().st_size > MAX_SKILL_TEXT_BYTES:
        raise ValueError("SKILL.md 最大 10 MiB")
    return path.read_bytes().decode("utf-8")


def skill_description(path: Path, name: str) -> str:
    return validate_skill(read_skill_text(path), name)[1]


def extract_skill(stream: BinaryIO, destination: Path, name: str | None = None) -> str:
    """Accept a skill ZIP rooted at either SKILL.md or <name>/SKILL.md."""
    try:
        with ZipFile(stream) as archive:
            entries = archive.infolist()
            if (
                len(entries) > MAX_SKILL_FILES
                or sum(e.file_size for e in entries) > MAX_SKILL_BYTES
            ):
                raise ValueError("技能 ZIP 最多包含 512 个文件或目录，解压后最大 64 MiB")
            wrapper = None
            if not any(entry.filename == "SKILL.md" for entry in entries):
                folders = {
                    entry.filename.split("/")[0]
                    for entry in entries
                    if entry.filename.count("/") == 1 and entry.filename.endswith("/SKILL.md")
                }
                if len(folders) != 1:
                    raise ValueError("技能 ZIP 须在根目录或一个同名顶层目录内包含 SKILL.md")
                wrapper = folders.pop()
            seen: set[PurePosixPath] = set()
            for entry in entries:
                raw = entry.orig_filename.removesuffix("/")
                reserved = {".", "..", "__MACOSX", ".DS_Store", ".git", "__pycache__"}
                if (
                    len(raw.encode("utf-8")) > 1024
                    or any(
                        part in reserved
                        or part.startswith(".env")
                        or not part
                        or len(part.encode("utf-8")) > 255
                        for part in raw.split("/")
                    )
                    or any(ord(char) < 32 or char in "\\:" for char in raw)
                ):
                    raise ValueError("技能 ZIP 包含不支持的文件路径")
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if mode not in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG):
                    raise ValueError("技能 ZIP 仅支持普通文件和目录")
                parts = PurePosixPath(raw).parts
                if wrapper is not None:
                    if parts[0] != wrapper:
                        raise ValueError("技能 ZIP 的文件须位于同一个顶层目录")
                    parts = parts[1:]
                if not parts:
                    if entry.is_dir():
                        continue
                    raise ValueError("技能 ZIP 的顶层目录与文件重名")
                relative = PurePosixPath(*parts)
                if relative in seen:
                    raise ValueError("技能 ZIP 包含重复的文件路径")
                seen.add(relative)
                target = destination.joinpath(*parts)
                if entry.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(entry) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)
            manifest = destination / "SKILL.md"
            if not manifest.is_file():
                raise ValueError("技能 ZIP 缺少 SKILL.md 文件")
            skill_name, _ = validate_skill(read_skill_text(manifest), name)
            if wrapper is not None and wrapper != skill_name:
                raise ValueError(f"技能 ZIP 的顶层目录须与 SKILL.md 的 name「{skill_name}」一致")
            return skill_name
    except (
        BadZipFile,
        DeflateError,
        EOFError,
        LZMAError,
        RuntimeError,
        NotImplementedError,
        UnicodeError,
        FileExistsError,
        FileNotFoundError,
        NotADirectoryError,
        IsADirectoryError,
        RecursionError,
    ) as exc:
        raise ValueError("无法读取技能 ZIP，请检查压缩包及 SKILL.md 的 UTF-8 编码") from exc
