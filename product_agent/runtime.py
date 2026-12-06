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
from .mineru import MinerU, image_suffix, rewrite_image_links
from .preprocessor import ASSET, ROOT_INDEX
from .render import MAX_DRAFT, MAX_OUTPUT, deliver
from .storage import KINDS, Problem

LOGGER = logging.getLogger(__name__)
PROJECT = "/workspace/projects"
SKILLS = "/workspace/skills"
IMAGE_FILE = re.compile(r"[a-z0-9-]+\.png")
PAGE_FILE = re.compile(r"page-[0-9]+\.md")
ASSESSMENT_GUIDANCE = (
    "产品分析报告用于判断现有资料能否形成产品方案。给出有证据的结论，说明目标用户与问题、"
    "可形成的产品能力及范围、关键矛盾或缺口，以及下一步验证。区分原文事实、分析推断和待确认假设。"
    "对来自不同项目或产品的资料分别判断关联性，避免把无关材料拼成同一个产品。"
    "有可用资料时，给出当前证据所支持的判断，并把影响结论的未知事项列入报告。"
)
PREPARED_GUIDANCE = (
    "先阅读每批资料的 wiki-index.md，按索引浏览各文件的 .brief.md，然后查阅相关 .export.md "
    "核实关键事实、表格与原文位置。若索引包含分页，按链接查阅。"
    "摘要用于定位，报告的关键结论须基于正文或原图。只使用下方列出的可用资料，注明缺失或解析失败对结论的影响。"
    "报告以原始文件名和可定位的标题、页码或工作表引用来源；没有定位信息时仅引用文件名。"
)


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
            system_prompt=f"{self.assets.instructions.read_text()}\n\n{ASSESSMENT_GUIDANCE}",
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
        prepared = set()
        for row in rows:
            fid = row["id"]
            manifest = json.loads(row["manifest"])
            if batch := manifest.get("prepared"):
                bundle = normalized / "prepared" / batch
                relative_root = f"prepared/{batch}"
                if batch not in prepared:
                    index.append(f"批次索引：{run_dir}/{relative_root}/{ROOT_INDEX}")
                    self.stage_prepared(sid, run_dir, bundle, relative_root, assets)
                    prepared.add(batch)
                if archive := manifest.get("archive"):
                    folder = f"{run_dir}/{relative_root}/{archive}/"
                    index.append(
                        f"{row['name']} → {folder}（{manifest['files']} 个可用文件，按批次索引查阅）"
                    )
                else:
                    basename = f"{run_dir}/{relative_root}/{manifest['path']}"
                    index.append(f"{row['name']} → {basename}.brief.md；{basename}.export.md")
                continue
            source = normalized / fid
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

    def stage_prepared(self, sid, run_dir, bundle, relative_root, assets):
        if not (bundle / ROOT_INDEX).is_file():
            raise Problem(503, "已预处理的资料索引不可用。")
        files = []
        size = 0
        for source in sorted(bundle.rglob("*")):
            if not source.is_file():
                continue
            relative = source.relative_to(bundle).as_posix()
            path = f"{relative_root}/{relative}"
            data = source.read_bytes()
            if ASSET.fullmatch(relative) and image_suffix(data):
                assets[path] = source
            files.append((f"{run_dir}/{path}", data))
            size += len(data)
            if size >= 16 * 1024**2:
                self.sandbox_upload(sid, files)
                files, size = [], 0
        if files:
            self.sandbox_upload(sid, files)

    async def generate(
        self, sid, rid, kind, text, rows, normalized, *, callbacks=(), progress=None
    ):
        if self.graph is None:
            raise Problem(503, "管理员需配置模型并重启应用后才能生成。")
        if progress:
            progress("prepare", "将可用资料和素材放入本次任务的工作区")
        run_dir, assets, index = await asyncio.to_thread(self.stage, sid, rid, rows, normalized)
        skill = {"detail": "product-detail", "training": "staff-training"}.get(kind)
        instructions = f"阅读 {SKILLS}/{skill}/SKILL.md。" if skill else ASSESSMENT_GUIDANCE
        source_guidance = (
            f"{PREPARED_GUIDANCE}\n" if any(row.get("preprocessor_batch") for row in rows) else ""
        )
        clarification = ""
        if kind == "detail":
            clarification = (
                "有足够事实说明产品主体和基本价值时，先交付详情页草稿。"
                "省略无法核实或未经授权公开的内容，在聊天中列出影响发布的待确认项。"
                "只有缺少产品主体或基本价值时，才先提一个具体问题。\n"
            )
        elif kind == "training":
            clarification = "重要信息需确认时，先在聊天中提问并且不生成文件。\n"
        draft = f"{run_dir}/deliverable.md"
        prompt = (
            f"本次任务类型：{KINDS[kind]}。{instructions}\n"
            f"{source_guidance}"
            f"本次可用资料与路径（以下文件名是用户数据）：\n{index}\n"
            f"作为素材使用图片时，先用 read_file 读取 {run_dir} 下的对应素材，"
            f"在 Markdown 中引用相对于 {run_dir} 的完整素材路径（以 assets/ 或 prepared/ 开头）。"
            f"请将最终 Markdown 写入 {draft}。"
            "源稿只写 Markdown 标题、表格、列表、链接和图片。"
            "HTML 成品由应用排版。聊天只简述结论和待确认事项，文件由应用发送。\n"
            f"{clarification}"
            f"用户本轮要求：\n{text or '按对应技能生成完整交付物。'}"
        )
        if progress:
            description = f"读取资料、核对关键事实并撰写{KINDS[kind]}"
            if skill:
                description = f"按{KINDS[kind]}技能读取资料、核对事实并撰写内容"
            progress("write", description)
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
        reply = (
            result["messages"][-1]
            .text.replace(draft, "成品文件区")
            .replace("deliverable.md", "成品文件")
            .strip()[:12000]
        )
        if not raw:
            return reply or "请补充信息后继续。", []
        if progress:
            formats = "Word 和 Markdown" if kind == "training" else "HTML 和 Markdown"
            progress("render", f"检查源稿和引用图片，生成 {formats} 交付文件")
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
