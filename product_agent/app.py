"""Same-origin console, management API and optional channel adapters."""

import asyncio
import contextlib
import io
import logging
import shutil
import tempfile
import zipfile
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel, Field

from . import a2a
from .config import (
    DEEPSEEK_ENDPOINT,
    DEEPSEEK_MODEL,
    Assets,
    ModelConfig,
    Settings,
    atomic_write,
    parse_mcp,
)
from .feishu import Feishu
from .nacos import NacosRegistry
from .runtime import Runtime
from .service import Service
from .skill_upload import MAX_SKILL_BYTES, SKILL_NAME, extract_skill, skill_description
from .storage import MAX_FILES, MAX_UPLOAD, Problem, Storage, token_hash

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).parent
COOKIE = "product_agent_session"
WEB_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class Login(BaseModel):
    username: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")
    password: str = Field(min_length=1, max_length=128)


class CreateUser(Login):
    password: str = Field(min_length=12, max_length=128)


class UserChange(BaseModel):
    enabled: bool | None = None
    password: str | None = Field(default=None, min_length=12, max_length=128)


class Rename(BaseModel):
    title: str | None = Field(default=None, max_length=100)
    archived: bool | None = None


class Turn(BaseModel):
    text: str = Field(default="", max_length=20000)
    kind: Literal["detail", "training"] | None = None
    accept_partial: bool = False
    retry: bool = False


class Text(BaseModel):
    text: str = Field(max_length=250000)


def create_app(settings=None, *, runtime_factory=Runtime):
    settings = settings or Settings()
    store = Storage(settings.data_dir)
    assets = Assets(settings)
    feishu_settings = (
        settings.feishu_app_id,
        settings.feishu_app_secret.get_secret_value() if settings.feishu_app_secret else None,
    )
    feishu_enabled = all(feishu_settings)
    if any(feishu_settings) and not feishu_enabled:
        LOGGER.warning("Feishu disabled: both app ID and secret are required")
    if settings.nacos_url and not all(
        (settings.a2a_url, settings.nacos_username, settings.nacos_password)
    ):
        raise ValueError("Nacos 需要 A2A_URL、NACOS_USERNAME 和 NACOS_PASSWORD")

    @asynccontextmanager
    async def lifespan(app):
        import fcntl

        with (store.root / "app.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            async with AsyncExitStack() as stack:
                store.recover()
                task_store.recover()
                checkpointer = await stack.enter_async_context(
                    AsyncSqliteSaver.from_conn_string(str(store.root / "checkpoints.sqlite"))
                )
                runtime = runtime_factory(settings, assets, checkpointer)
                service = Service(store, runtime)
                app.state.runtime, app.state.service = runtime, service
                app.state.active_revision = assets.revision()
                await runtime.start()
                registry = NacosRegistry(settings, card) if settings.nacos_url else None
                app.state.registry = registry
                if registry:
                    registry.start()
                    stack.push_async_callback(registry.aclose)
                feishu = Feishu(settings, service) if feishu_enabled else None
                app.state.feishu = feishu
                if feishu:
                    feishu.start()
                upkeep = asyncio.create_task(
                    maintain(service, settings.sandbox_reap_interval_seconds)
                )
                try:
                    yield
                finally:
                    upkeep.cancel()
                    await asyncio.gather(upkeep, return_exceptions=True)
                    if feishu:
                        await feishu.close()
                    jobs = [task for _, task in service.jobs.values()]
                    for task in jobs:
                        task.cancel()
                    await asyncio.gather(*jobs, return_exceptions=True)
                    if runtime.available:
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(runtime.runner.stop_all)

    app = FastAPI(title="企业产品内容助手", version="0.1.0", lifespan=lifespan)
    card, task_store = a2a.install(app, settings, store)
    assets_lock = asyncio.Lock()

    @app.middleware("http")
    async def web_security(request, call_next):
        path = request.url.path
        if path.startswith("/api/") and not path.startswith("/api/a2a/"):
            if request.method not in ("GET", "HEAD", "OPTIONS") and (
                request.headers.get("X-Product-Console") != "1"
                or request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site")
            ):
                return JSONResponse({"detail": "需要同源 Web Console 请求"}, status_code=403)
        raw_length = request.headers.get("Content-Length")
        if raw_length and (
            not raw_length.isdecimal() or int(raw_length) > MAX_UPLOAD * MAX_FILES + 1024**2
        ):
            return JSONResponse({"detail": "请求体过大"}, status_code=413)
        response = await call_next(request)
        for name, value in WEB_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(Problem)
    async def problem_handler(_, error):
        return JSONResponse({"detail": error.message}, status_code=error.code)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_, error):
        fields = [".".join(str(part) for part in item["loc"]) for item in error.errors()]
        return JSONResponse({"detail": "请求字段无效：" + "、".join(fields)}, status_code=422)

    def user(request: Request):
        token = request.cookies.get(COOKIE, "")
        row = store.user_for(token) if token else None
        if row is None:
            raise Problem(401, "请先登录")
        return dict(row)

    def admin(account=Depends(user)):
        if account["role"] != "admin":
            raise Problem(403, "需要管理员权限")
        return account

    def owner(account):
        return "web:" + account["username"]

    def file_response(principal, fid, preview=False):
        with store.connect() as db:
            row = db.execute(
                """
                SELECT o.* FROM outputs o JOIN sessions s ON o.session_id=s.id
                WHERE o.id=? AND s.owner=?
            """,
                (fid, principal),
            ).fetchone()
        if not row or (preview and row["media"] != "text/html"):
            raise Problem(404, "文件不存在")
        headers = dict(WEB_HEADERS)
        if preview:
            headers["Content-Security-Policy"] = (
                "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
                "sandbox; form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
            )
        return FileResponse(
            store.blobs / fid,
            media_type=row["media"],
            filename=row["name"],
            headers=headers,
            content_disposition_type="inline" if preview else "attachment",
        )

    @app.get("/", include_in_schema=False)
    @app.get("/admin", include_in_schema=False)
    def console():
        return FileResponse(
            ROOT / "web/index.html",
            headers={
                "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
                "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
            },
        )

    @app.get("/health")
    def health(request: Request):
        runtime, registry, feishu = (
            request.app.state.runtime,
            request.app.state.registry,
            request.app.state.feishu,
        )
        return {
            "ok": True,
            "docker": runtime.available,
            "model_configured": runtime.graph is not None,
            "mineru_configured": bool(settings.mineru_url),
            "nacos": {
                "enabled": registry is not None,
                "registered": bool(registry and registry.registered),
                "error": registry.last_error if registry else None,
            },
            "feishu": {
                "enabled": feishu is not None,
                "connected": bool(feishu and feishu.running),
                "error": feishu.last_error if feishu else None,
            },
        }

    @app.post("/api/login")
    def login(body: Login):
        token = store.login(body.username, body.password)
        response = JSONResponse({"ok": True})
        response.set_cookie(
            COOKIE,
            token,
            httponly=True,
            secure=settings.secure_cookie,
            samesite="strict",
            max_age=12 * 3600,
        )
        return response

    @app.post("/api/logout")
    def logout(request: Request):
        if token := request.cookies.get(COOKIE):
            with store.connect() as db:
                db.execute("DELETE FROM logins WHERE token=?", (token_hash(token),))
        response = JSONResponse({"ok": True})
        response.delete_cookie(
            COOKIE, secure=settings.secure_cookie, httponly=True, samesite="strict"
        )
        return response

    @app.get("/api/me")
    def whoami(account=Depends(user)):
        return account

    @app.get("/api/sessions")
    def sessions(account=Depends(user)):
        with store.connect() as db:
            rows = db.execute(
                "SELECT id,title,kind,archived,updated FROM sessions WHERE owner=? "
                "ORDER BY archived ASC, updated DESC",
                (owner(account),),
            )
            return [dict(row) for row in rows]

    @app.post("/api/sessions", status_code=201)
    def new_session(account=Depends(user)):
        session = store.create_session(owner(account))
        return {"id": session["id"], "title": session["title"]}

    @app.get("/api/sessions/{sid}")
    def session(sid: str, account=Depends(user)):
        with store.connect() as db:
            result = store.session(owner(account), sid, db)
            result["messages"] = [
                dict(row)
                for row in db.execute(
                    "SELECT seq,role,text,created FROM messages WHERE session_id=? ORDER BY seq",
                    (sid,),
                )
            ]
            result["sources"] = [
                dict(row)
                for row in db.execute(
                    "SELECT id,name,status,note FROM sources WHERE session_id=? ORDER BY created",
                    (sid,),
                )
            ]
            result["outputs"] = [
                dict(row)
                for row in db.execute(
                    """
                SELECT o.id,o.run_id,o.name,o.media FROM outputs o JOIN runs r ON o.run_id=r.id
                WHERE o.session_id=? ORDER BY r.created DESC, o.rowid
            """,
                    (sid,),
                )
            ]
            run = db.execute(
                "SELECT id,state,stage,created FROM runs WHERE session_id=? "
                "ORDER BY created DESC LIMIT 1",
                (sid,),
            ).fetchone()
            result["run"] = dict(run) if run else None
            result.pop("owner")
            result.pop("external")
            return result

    @app.patch("/api/sessions/{sid}")
    def rename(sid: str, body: Rename, account=Depends(user)):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = store.session(owner(account), sid, db)
            if (
                db.execute(
                    "SELECT 1 FROM runs WHERE session_id=? AND state='running'", (sid,)
                ).fetchone()
                and body.archived is not None
            ):
                raise Problem(409, "请等待当前任务结束")
            title = row["title"] if body.title is None else body.title.strip()
            if not title:
                raise Problem(422, "会话名称不能为空")
            db.execute(
                "UPDATE sessions SET title=?,archived=? WHERE id=?",
                (title, row["archived"] if body.archived is None else int(body.archived), sid),
            )
        return {"ok": True}

    @app.post("/api/sessions/{sid}/uploads", status_code=202)
    async def upload(sid: str, files: list[UploadFile] = File(...), account=Depends(user)):
        if not 1 <= len(files) <= MAX_FILES:
            raise Problem(422, "每次可提交 1 到 10 个文件")
        principal = owner(account)
        store.session(principal, sid)
        entries = [await read_upload(file) for file in files]
        accepted = store.add_sources(principal, entries, sid)
        rid = app.state.service.submit(principal, sid, input_only=True)
        return {"run_id": rid, "files": accepted}

    @app.post("/api/sessions/{sid}/turns", status_code=202)
    async def turn(sid: str, body: Turn, account=Depends(user)):
        if not (body.text.strip() or body.kind or body.accept_partial or body.retry):
            raise Problem(422, "请输入消息或选择产出类型")
        rid = app.state.service.submit(
            owner(account), sid, body.text.strip(), body.kind, body.accept_partial, retry=body.retry
        )
        return {"run_id": rid}

    @app.get("/api/files/{fid}")
    def download(fid: str, account=Depends(user)):
        return file_response(owner(account), fid)

    @app.get("/api/files/{fid}/preview")
    def preview(fid: str, account=Depends(user)):
        return file_response(owner(account), fid, preview=True)

    @app.post("/api/a2a/uploads", status_code=201)
    async def a2a_upload(request: Request, file: UploadFile = File(...)):
        principal = a2a.caller(request, settings)
        name, raw = await read_upload(file)
        return store.add_source(principal, name, raw)

    @app.get("/api/a2a/files/{fid}")
    def a2a_download(fid: str, request: Request):
        return file_response(a2a.caller(request, settings), fid)

    @app.get("/api/admin/config")
    async def get_assets(_=Depends(admin)):
        async with assets_lock:
            return admin_assets()

    def admin_assets():
        model = assets.model()
        names = []
        for path in sorted(assets.skills.iterdir()):
            if path.is_dir() and SKILL_NAME.fullmatch(path.name):
                names.append(
                    {
                        "name": path.name,
                        "description": skill_description(path / "SKILL.md", path.name),
                    }
                )
        return {
            "instructions": assets.instructions.read_text(),
            "mcp": assets.mcp.read_text(),
            "skills": names,
            "model": {
                "model": model.model if model else settings.model,
                "base_url": model.base_url
                if model
                else (
                    settings.model_base_url
                    or (DEEPSEEK_ENDPOINT if settings.model == DEEPSEEK_MODEL else None)
                ),
                "key_set": model is not None,
            },
            "mcp_unavailable": app.state.runtime.mcp_failures,
            "restart_required": assets.revision() != app.state.active_revision,
        }

    @app.put("/api/admin/instructions")
    async def set_instructions(body: Text, _=Depends(admin)):
        if not body.text.strip():
            raise Problem(422, "请输入指令正文")
        async with assets_lock:
            atomic_write(assets.instructions, body.text.encode())
        return {"restart_required": True}

    @app.put("/api/admin/mcp")
    async def set_mcp(body: Text, _=Depends(admin)):
        try:
            parse_mcp(body.text)
        except ValueError:
            raise Problem(
                422, "MCP TOML 无效，请检查服务 URL、传输类型、工具名单和环境变量"
            ) from None
        async with assets_lock:
            atomic_write(assets.mcp, body.text.encode())
        return {"restart_required": True}

    @app.put("/api/admin/model")
    async def set_model(body: ModelConfig, _=Depends(admin)):
        async with assets_lock:
            assets.save_model(body)
        return {"restart_required": True}

    def skill_path(name):
        if len(name) > 64 or not SKILL_NAME.fullmatch(name):
            raise Problem(422, "技能名称仅支持小写字母、数字和连字符")
        return assets.skills / name

    @app.get("/api/admin/skills/{name}")
    async def get_skill(name: str, _=Depends(admin)):
        async with assets_lock:
            return read_skill(name)

    def read_skill(name):
        path = skill_path(name)
        if not path.is_dir():
            raise Problem(404, "技能不存在")
        return {
            "name": name,
            "text": (path / "SKILL.md").read_text(),
            "files": [
                p.relative_to(path).as_posix() for p in sorted(path.rglob("*")) if p.is_file()
            ],
        }

    @app.put("/api/admin/skills/{name}/text")
    async def edit_skill(name: str, body: Text, _=Depends(admin)):
        path = skill_path(name)
        async with assets_lock:
            with tempfile.TemporaryDirectory(dir=assets.skills, prefix=".edit-") as directory:
                tmp = Path(directory)
                draft = tmp / "SKILL.md"
                draft.write_text(body.text)
                try:
                    skill_description(draft, name)
                except Exception:
                    raise Problem(422, "SKILL.md 需要匹配的 name 和有效的 description") from None
                if not path.exists():
                    tmp.rename(path)
                else:
                    atomic_write(path / "SKILL.md", body.text.encode())
        return {"restart_required": True}

    @app.put("/api/admin/skills/{name}")
    async def put_skill(name: str, file: UploadFile = File(...), _=Depends(admin)):
        path = skill_path(name)
        raw = await file.read(MAX_SKILL_BYTES + 1)
        if len(raw) > MAX_SKILL_BYTES:
            raise Problem(413, "技能包最大 64 MiB")
        async with assets_lock:
            with tempfile.TemporaryDirectory(dir=assets.skills, prefix=".upload-") as directory:
                work = Path(directory)
                draft = work / "new"
                draft.mkdir()
                try:
                    await asyncio.to_thread(extract_skill, io.BytesIO(raw), draft, name)
                except (ValueError, zipfile.BadZipFile, OSError):
                    raise Problem(422, "技能 ZIP 或 SKILL.md 无效") from None
                backup = work / "old"
                if path.exists():
                    path.rename(backup)
                try:
                    draft.rename(path)
                except OSError:
                    if backup.exists():
                        backup.rename(path)
                    raise
        return {"restart_required": True}

    @app.delete("/api/admin/skills/{name}")
    async def delete_skill(name: str, _=Depends(admin)):
        path = skill_path(name)
        if name in ("product-detail", "staff-training"):
            raise Problem(409, "可以编辑此业务技能")
        async with assets_lock:
            if not path.exists():
                raise Problem(404, "技能不存在")
            shutil.rmtree(path)
        return {"restart_required": True}

    @app.get("/api/admin/users")
    def accounts(_=Depends(admin)):
        with store.connect() as db:
            return [
                dict(row)
                for row in db.execute("SELECT username,role,enabled FROM users ORDER BY username")
            ]

    @app.post("/api/admin/users", status_code=201)
    def create_account(body: CreateUser, _=Depends(admin)):
        store.put_user(body.username, body.password)
        return {"ok": True}

    @app.patch("/api/admin/users/{username}")
    def change_account(username: str, body: UserChange, account=Depends(admin)):
        if body.enabled is False and username == account["username"]:
            raise Problem(409, "无法禁用自己的账号")
        if body.password:
            store.put_user(username, body.password, create=False)
        if body.enabled is not None:
            with store.connect() as db:
                changed = db.execute(
                    "UPDATE users SET enabled=? WHERE username=?", (int(body.enabled), username)
                )
                if not changed.rowcount:
                    raise Problem(404, "账号不存在")
                if not body.enabled:
                    db.execute("DELETE FROM logins WHERE username=?", (username,))
        return {"ok": True}

    app.mount("/static", StaticFiles(directory=ROOT / "web"), name="static")
    return app


async def read_upload(file):
    return file.filename or "", await file.read(MAX_UPLOAD + 1)


async def maintain(service, interval):
    def sweep():
        runner = service.runtime.runner
        runner.reap_idle(protected=service.is_sandbox_busy)
        removed = runner.prune_unused(protected=service.is_sandbox_busy)
        if removed:
            LOGGER.info("Reclaimed %s Docker workspace volumes", len(removed))

    while True:
        await asyncio.sleep(interval)
        try:
            if service.runtime.available:
                await asyncio.to_thread(sweep)
        except Exception as error:
            LOGGER.warning("Sandbox upkeep failed (%s)", type(error).__name__)
