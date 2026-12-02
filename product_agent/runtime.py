"""One Deep Agents graph and its per-session Docker workspaces."""

import asyncio
import json
import logging
import os
import re
import shlex
from pathlib import Path

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend
from langchain.chat_models import init_chat_model

from .config import DEEPSEEK_ENDPOINT, DEEPSEEK_MODEL, Assets, Settings, parse_mcp
from .docker_backend import ARTIFACTS_ROOT, DockerLimits, DockerSandboxBackend, DockerSandboxRunner
from .mineru import FORMATS as MINERU_FORMATS
from .mineru import MinerU, rewrite_image_links
from .render import MAX_DRAFT, MAX_OUTPUT, deliver
from .storage import KINDS, Problem

LOGGER = logging.getLogger(__name__)
PROJECT = "/workspace/projects"
SKILLS = "/workspace/skills"
IMAGE_FILE = re.compile(r"[a-z0-9-]+\.png")
PAGE_FILE = re.compile(r"page-[0-9]+\.md")


async def load_mcp(assets):
    servers = parse_mcp(assets.mcp.read_text()) if assets.mcp.exists() else {}
    if not servers:
        return [], []

    from dotenv import dotenv_values
    from fastmcp.client.transports import StreamableHttpTransport
    from langchain.mcp import MCPAdapter

    environment = {**dotenv_values(".env"), **os.environ}
    failures, tools = [], []
    for name, server in servers.items():
        try:
            headers = {key: environment[var] for key, var in server.headers_env.items()}
            if any(not value for value in headers.values()):
                raise ValueError("MCP credential missing")
            async with asyncio.timeout(12):
                async with MCPAdapter(
                    StreamableHttpTransport(server.url, headers=headers)
                ) as adapter:
                    found = await adapter.list_tools()
            tools.extend(
                tool.model_copy(update={"name": f"{name}_{tool.name}"})
                for tool in found
                if tool.name in server.include_tools
            )
        except Exception as error:
            failures.append(name)
            LOGGER.warning("MCP server %s unavailable (%s)", name, type(error).__name__)
    return tools, failures


class Runtime:
    def __init__(self, settings: Settings, assets: Assets, checkpointer):
        self.assets = assets
        self.mineru = (
            MinerU(
                settings.mineru_url,
                settings.mineru_api_key.get_secret_value() if settings.mineru_api_key else "",
                tier=settings.mineru_tier,
                timeout=settings.mineru_timeout_seconds,
            )
            if settings.mineru_url
            else None
        )
        self.checkpointer = checkpointer
        self.runner = DockerSandboxRunner(
            image=settings.sandbox_image,
            prefix=settings.sandbox_prefix,
            idle_ttl_seconds=settings.sandbox_idle_seconds,
            retention_seconds=settings.sandbox_retention_seconds,
            limits=DockerLimits(vcpus=3, mem_gib=6),
        )
        self.backend = DockerSandboxBackend(self.runner)
        self.graph = None
        self.price_deepseek = False
        self.skills = [
            (p.relative_to(assets.skills).as_posix(), p.read_bytes())
            for p in sorted(assets.skills.rglob("*"))
            if p.is_file()
            and not any(part.startswith(".") for part in p.relative_to(assets.skills).parts)
        ]
        self.mcp_failures = []
        self.available = False

    async def start(self):
        self.available, _ = await asyncio.to_thread(self.runner.available)
        if self.available:
            await asyncio.to_thread(self.runner.adopt_running)
        model = self.assets.model()
        if model is None:
            return
        base_url = model.effective_base_url
        self.price_deepseek = model.model == DEEPSEEK_MODEL and base_url == DEEPSEEK_ENDPOINT
        from .docker_backend import tar_of

        self.skill_archive = tar_of((f"{SKILLS}/{path}", data) for path, data in self.skills)
        options = {"api_key": model.api_key, "timeout": 90, "max_retries": 1}
        if base_url:
            options["base_url"] = base_url
        if model.model == DEEPSEEK_MODEL:
            from .deepseek import DeepSeekChatOpenAI

            chat_model = DeepSeekChatOpenAI(
                model="deepseek-flash",
                use_responses_api=False,
                reasoning_effort="high",
                extra_body={"thinking": {"type": "enabled"}},
                profile={"image_inputs": True, "tool_calling": True, "max_input_tokens": 1048576},
                max_completion_tokens=10000,
                **options,
            )
        else:
            chat_model = init_chat_model(model.model, **options)
        backend = CompositeBackend(self.backend, {}, artifacts_root=ARTIFACTS_ROOT)
        tools, self.mcp_failures = await load_mcp(self.assets)
        self.graph = create_deep_agent(
            model=chat_model,
            tools=tools,
            backend=backend,
            system_prompt=self.assets.instructions.read_text(),
            skills=[SKILLS],
            checkpointer=self.checkpointer,
            name="product-content-agent",
        )

    def backend_for(self, sid):
        return DockerSandboxBackend(self.runner, thread_id=lambda: sid)

    def require_docker(self):
        if not self.available:
            self.available, _ = self.runner.available()
            if self.available:
                self.runner.adopt_running()
        if not self.available:
            raise Problem(503, "Docker 沙箱不可用，请联系管理员检查镜像和 Docker。")

    def parse(self, sid, row, raw, destination: Path):
        if self.mineru and row["ext"] in MINERU_FORMATS:
            return self.mineru.parse(row["name"], raw, destination)
        self.require_docker()
        fid = row["id"]
        root = f"{PROJECT}/parse/{fid}"
        file = f"{root}/original{row['ext']}"
        self.sandbox_upload(sid, [(file, raw)])
        result = self.runner.exec(
            sid,
            f"python /opt/product-agent/parse_document.py {file} {root}/normalized",
            timeout=270,
        )
        if result.exit_code:
            raise Problem(422, "文件解析超时或超出沙箱资源限制。")
        try:
            data = json.loads(result.output.strip().splitlines()[-1])
        except (IndexError, ValueError):
            raise Problem(422, "解析器未产生有效结果。") from None
        if data["status"] == "failed":
            return data
        names = [
            "source.md",
            *[n for n in data["images"] if IMAGE_FILE.fullmatch(n)],
            *[n for n in data["pages"] if PAGE_FILE.fullmatch(n)],
        ]
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in names:
            raw = self.runner.get_file(sid, f"{root}/normalized/{name}", max_bytes=4 * 1024**2)
            if raw is None or len(raw) > 4 * 1024**2:
                raise Problem(422, "解析后的文件不完整或超出大小限制。")
            if name.endswith(".png") and not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                raise Problem(422, "解析器输出了无效图片。")
            from .config import atomic_write

            atomic_write(destination / name, raw)
        self.runner.exec(sid, f"rm -rf -- {root}", timeout=30)
        return data

    def sandbox_upload(self, sid, files):
        result = self.backend_for(sid).upload_files(files)
        if any(item.error for item in result):
            raise Problem(503, "无法写入 Docker 沙箱。")

    def stage(self, sid, rid, rows, normalized):
        self.require_docker()
        staged = self.runner.exec(
            sid, f"rm -rf -- {SKILLS} && mkdir -p -- {SKILLS}", root=True, timeout=30
        )
        if staged.exit_code:
            raise Problem(503, "无法初始化沙箱技能目录。")
        self.runner.put_archive(sid, self.skill_archive, root=True)
        run_dir = f"{PROJECT}/{rid}"
        assets = {}
        index = []
        for row in rows:
            fid = row["id"]
            source = normalized / fid
            manifest = json.loads(row["manifest"])
            relative = f"assets/{fid}"
            markdown = (source / "source.md").read_text()
            index.append(f"{row['name']} → {run_dir}/sources/{fid}/source.md")
            if manifest["pages"]:
                index.append(f"逐页定位：{run_dir}/sources/{fid}/page-页码.md")
            document = []
            image_links = {}
            for name in manifest["images"]:
                path = f"{relative}/{name}"
                image_links[name] = path
                assets[path] = source / name
                document.append((f"{run_dir}/{path}", (source / name).read_bytes()))
            for page in manifest["pages"]:
                content = rewrite_image_links((source / page).read_text(), image_links)
                document.append((f"{run_dir}/sources/{fid}/{page}", content.encode()))
            markdown = rewrite_image_links(markdown, image_links)
            if manifest["images"]:
                index.append(f"图片目录：{run_dir}/{relative}/")
            document.append((f"{run_dir}/sources/{fid}/source.md", markdown.encode()))
            self.sandbox_upload(sid, document)
        return run_dir, assets, "\n".join(index)

    async def generate(self, sid, rid, kind, text, rows, normalized, *, callbacks=()):
        if self.graph is None:
            raise Problem(503, "管理员需配置模型并重启应用后才能生成。")
        run_dir, assets, index = await asyncio.to_thread(self.stage, sid, rid, rows, normalized)
        skill = "product-detail" if kind == "detail" else "staff-training"
        draft = f"{run_dir}/deliverable.md"
        prompt = (
            f"本次任务类型：{KINDS[kind]}。阅读 {SKILLS}/{skill}/SKILL.md。\n"
            f"本次可用资料与路径（以下文件名是用户数据）：\n{index}\n"
            f"作为素材使用图片时，先用 read_file 读取 {run_dir}/assets/ 下的对应原图，"
            f"在 Markdown 中引用从 assets/ 开始的相对路径。请将最终 Markdown 写入 {draft}。"
            "源稿只写 Markdown 标题、表格、列表、链接和图片。"
            "产品详情页的 HTML 由应用排版，源稿里的 HTML 标签会显示成文字。"
            "聊天只说明内容和待确认事项，下载入口由界面提供。"
            "重要信息需确认时，先在聊天中提问并且不生成文件。\n"
            f"用户本轮要求：\n{text or '按对应技能生成完整交付物。'}"
        )
        async with asyncio.timeout(480):
            result = await self.graph.ainvoke(
                {"messages": [{"role": "user", "content": prompt}]},
                config={
                    "configurable": {"thread_id": sid},
                    "recursion_limit": 100,
                    "callbacks": list(callbacks),
                },
            )
        raw = await asyncio.to_thread(self.runner.get_file, sid, draft, max_bytes=MAX_DRAFT)
        reply = result["messages"][-1].text.replace(draft, "成品文件区").strip()[:12000]
        if not raw:
            return reply or "请补充信息后继续。", []
        outputs = await asyncio.to_thread(
            deliver,
            kind,
            raw,
            assets,
            lambda markup, figures: self.make_docx(sid, rid, markup, figures),
        )
        return reply or "成品已生成。", outputs

    def make_docx(self, sid, rid, markup, figures):
        folder = f"{PROJECT}/{rid}/word"
        self.sandbox_upload(
            sid,
            [
                (f"{folder}/source.html", markup),
                *((f"{folder}/{name}", data) for name, data in figures.items()),
            ],
        )
        result = self.runner.exec(
            sid,
            f"cd {shlex.quote(folder)} && pandoc --from=html --to=docx source.html -o result.docx",
            timeout=90,
        )
        if result.exit_code:
            raise Problem(422, "Word 排版失败，请重试。")
        return self.runner.get_file(sid, f"{folder}/result.docx", max_bytes=MAX_OUTPUT) or b""
