"""Validate and unpack one self-hosted skill package."""

from __future__ import annotations

import re
import shutil
import stat
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile

import yaml

SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_SKILL_BYTES = 64 * 1024 * 1024
MAX_SKILL_FILES = 512


def skill_description(path: Path, name: str) -> str:
    if path.stat().st_size > 10 * 1024 * 1024:
        raise ValueError("SKILL.md exceeds the skill loader limit of 10 MiB")
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("SKILL.md requires YAML frontmatter")
    fields = yaml.safe_load("\n".join(lines[1 : lines.index("---", 1)]))
    if not isinstance(fields, dict) or fields.get("name") != name:
        raise ValueError("SKILL.md name must match the skill name in the URL")
    description = fields.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ValueError("SKILL.md requires a description of up to 1024 characters")
    return description


def extract_skill(stream: BinaryIO, destination: Path, name: str) -> None:
    """Accept a skill ZIP rooted at either SKILL.md or <name>/SKILL.md."""
    try:
        with ZipFile(stream) as archive:
            entries = archive.infolist()
            if (
                len(entries) > MAX_SKILL_FILES
                or sum(e.file_size for e in entries) > MAX_SKILL_BYTES
            ):
                raise ValueError("Skill ZIP exceeds the file count or unpacked size limit")
            wrapped = not any(entry.filename == "SKILL.md" for entry in entries)
            seen: set[PurePosixPath] = set()
            for entry in entries:
                raw = entry.orig_filename.removesuffix("/")
                reserved = {".", "..", "__MACOSX", ".DS_Store", ".git", "__pycache__"}
                if (
                    len(raw.encode("utf-8")) > 1024
                    or any(
                        part in reserved or part.startswith(".env") or not part
                        for part in raw.split("/")
                    )
                    or any(ord(char) < 32 or char in "\\:" for char in raw)
                ):
                    raise ValueError("Skill ZIP contains an unsupported path")
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if mode not in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG):
                    raise ValueError("Skill ZIP must contain regular files and directories")
                parts = PurePosixPath(raw).parts
                if wrapped:
                    if parts[0] != name:
                        raise ValueError(
                            "Skill ZIP must contain SKILL.md at its root or in a matching folder"
                        )
                    parts = parts[1:]
                if not parts:
                    if entry.is_dir():
                        continue
                    raise ValueError("Skill ZIP contains a file at the expected folder path")
                relative = PurePosixPath(*parts)
                if relative in seen:
                    raise ValueError("Skill ZIP contains duplicate paths")
                seen.add(relative)
                target = destination.joinpath(*parts)
                if entry.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(entry) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)
            skill_description(destination / "SKILL.md", name)
    except (
        BadZipFile,
        EOFError,
        RuntimeError,
        NotImplementedError,
        yaml.YAMLError,
        UnicodeError,
        FileExistsError,
        FileNotFoundError,
        NotADirectoryError,
        IsADirectoryError,
        RecursionError,
    ) as exc:
        raise ValueError("Skill ZIP could not be read or has invalid SKILL.md frontmatter") from exc
