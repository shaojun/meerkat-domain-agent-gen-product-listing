"""A2A 1.0 JSON-RPC over the shared session and attachment workflow."""

import hmac
import json
import logging
import re

from a2a.auth.user import User
from a2a.helpers.proto_helpers import new_task, new_text_message
from a2a.server.agent_execution import AgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import (
    ServerCallContextBuilder,
    create_agent_card_routes,
    create_jsonrpc_routes,
)
from a2a.server.tasks import InMemoryTaskStore, TaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Part,
    Role,
    Task,
    TaskState,
)
from a2a.utils.errors import TaskNotCancelableError, TaskNotFoundError
from fastapi.responses import JSONResponse
from google.protobuf.json_format import MessageToDict, ParseDict

from .storage import MAX_FILES, Problem, token_hash

LOGGER = logging.getLogger(__name__)
ATTACHMENT_KEY = "urn:product-content-agent:uploads:v1"


def caller(request, settings):
    auth = request.headers.get("authorization", "")
    scheme, _, presented = auth.partition(" ")
    if scheme.lower() != "bearer" or not presented:
        raise Problem(401, "需要 A2A Bearer 令牌")
    digest = token_hash(presented)
    for name, secret in settings.a2a_tokens.items():
        if hmac.compare_digest(digest, token_hash(secret.get_secret_value())):
            return "a2a:" + name
    raise Problem(401, "A2A Bearer 令牌无效")


class Caller(User):
    def __init__(self, name):
        self.name = name

    @property
    def is_authenticated(self):
        return True

    @property
    def user_name(self):
        return self.name


class CallerContext(ServerCallContextBuilder):
    def build(self, request):
        return ServerCallContext(
            user=Caller(request.state.a2a_caller),
            state={"headers": {"a2a-version": request.headers.get("a2a-version", "")}},
        )


class PersistentTasks(TaskStore):
    def __init__(self, storage):
        self.storage = storage

    async def save(self, task, context):
        with self.storage.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO a2a_tasks VALUES(?,?,?)",
                (context.user.user_name, task.id, json.dumps(MessageToDict(task))),
            )

    async def get(self, task_id, context):
        with self.storage.connect() as db:
            row = db.execute(
                "SELECT payload FROM a2a_tasks WHERE owner=? AND id=?",
                (context.user.user_name, task_id),
            ).fetchone()
        return ParseDict(json.loads(row["payload"]), Task()) if row else None

    async def delete(self, task_id, context):
        with self.storage.connect() as db:
            db.execute(
                "DELETE FROM a2a_tasks WHERE owner=? AND id=?", (context.user.user_name, task_id)
            )

    async def list(self, params, context):
        view = InMemoryTaskStore()
        with self.storage.connect() as db:
            rows = list(
                db.execute("SELECT payload FROM a2a_tasks WHERE owner=?", (context.user.user_name,))
            )
        for row in rows:
            await view.save(ParseDict(json.loads(row["payload"]), Task()), context)
        return await view.list(params, context)

    def recover(self):
        with self.storage.connect() as db:
            rows = list(db.execute("SELECT owner,id,payload FROM a2a_tasks"))
            for row in rows:
                task = ParseDict(json.loads(row["payload"]), Task())
                if task.status.state in (
                    TaskState.TASK_STATE_SUBMITTED,
                    TaskState.TASK_STATE_WORKING,
                ):
                    task.status.state = TaskState.TASK_STATE_FAILED
                    task.status.message.CopyFrom(
                        new_text_message(
                            "任务因服务重启中断，请用同一 context 提交新任务。",
                            task_id=task.id,
                            context_id=task.context_id,
                        )
                    )
                    db.execute(
                        "UPDATE a2a_tasks SET payload=? WHERE owner=? AND id=?",
                        (json.dumps(MessageToDict(task)), row["owner"], row["id"]),
                    )


class Executor(AgentExecutor):
    def __init__(self, app, settings):
        self.app, self.settings = app, settings

    async def execute(self, context, event_queue):
        service = self.app.state.service
        owner = context.call_context.user.user_name
        tid, cid = context.task_id, context.context_id
        updater = TaskUpdater(event_queue, tid, cid)

        def message(text):
            return new_text_message(text, task_id=tid, context_id=cid)

        if context.current_task is None:
            await event_queue.enqueue_event(
                new_task(tid, cid, TaskState.TASK_STATE_SUBMITTED, history=[context.message])
            )
        try:
            msg = context.message
            if (
                not msg
                or msg.role != Role.ROLE_USER
                or any(part.WhichOneof("content") != "text" for part in msg.parts)
            ):
                raise Problem(422, "请发送用户文本及预上传的文件 ID")
            if len(cid) > 200:
                raise Problem(422, "contextId 过长")
            if context.configuration and context.configuration.HasField(
                "task_push_notification_config"
            ):
                raise Problem(422, "此服务使用轮询或流式状态")
            values = MessageToDict(msg.metadata).get(ATTACHMENT_KEY, {})
            if not isinstance(values, dict) or values.keys() - {"fileIds", "kind", "acceptPartial"}:
                raise Problem(422, "上传元数据无效")
            files = values.get("fileIds", [])
            kind = values.get("kind")
            partial = values.get("acceptPartial", False)
            text = context.get_user_input().strip()
            if (
                not isinstance(files, list)
                or len(files) > MAX_FILES
                or any(
                    not isinstance(f, str) or not re.fullmatch(r"[0-9a-f]{32}", f) for f in files
                )
                or kind not in (None, "detail", "training")
                or not isinstance(partial, bool)
                or len(text) > 20000
            ):
                raise Problem(422, "文件 ID、产出类型或消息长度无效")
            if not (text or files or kind):
                raise Problem(422, "请提供文件 ID、产出类型或文本")
            session = service.storage.create_session(owner, external=cid)
            rid = service.submit(owner, session["id"], text, kind, partial, uploads=files)
        except Problem as error:
            await updater.reject(message(error.message))
            return
        try:
            await updater.start_work(message("正在处理资料"))
            run = await service.wait(rid)
            reply = message(run["reply"] or "处理完成")
            if run["state"] == "input_required":
                await updater.requires_input(reply)
            elif run["state"] == "completed":
                for file in service.storage.outputs(rid):
                    await updater.add_artifact(
                        [
                            Part(
                                url=f"{self.settings.origin}/api/a2a/files/{file['id']}",
                                filename=file["name"],
                                media_type=file["media"],
                            )
                        ],
                        name=file["name"],
                    )
                await updater.complete(reply)
            else:
                await updater.failed(reply)
        except Exception as error:
            LOGGER.warning("A2A task failed (%s)", type(error).__name__)
            await updater.failed(message("任务失败，请稍后重试。"))

    async def cancel(self, context, event_queue):
        raise TaskNotCancelableError()


class Handler(DefaultRequestHandler):
    async def on_cancel_task(self, params, context):
        if await self.task_store.get(params.id, context) is None:
            raise TaskNotFoundError()
        raise TaskNotCancelableError()


def install(app, settings, storage):
    card = AgentCard(
        name=settings.a2a_name,
        version=settings.a2a_version,
        description="将企业产品定义资料转成产品详情页或运营与客服培训资料。",
        documentation_url=f"{settings.origin}/docs",
        supported_interfaces=[
            AgentInterface(
                url=f"{settings.origin}/a2a", protocol_binding="JSONRPC", protocol_version="1.0"
            )
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=[
            "text/html",
            "text/markdown",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ],
        skills=[
            AgentSkill(
                id="detail",
                name="产品详情页",
                description="生成可独立打开的 HTML 详情页。",
                tags=["产品", "HTML"],
            ),
            AgentSkill(
                id="training",
                name="培训资料",
                description="生成运营和客服的 Word 自学手册。",
                tags=["培训", "DOCX"],
            ),
        ],
    )
    card.security_schemes["bearer"].http_auth_security_scheme.scheme = "bearer"
    card.security_requirements.add().schemes["bearer"].SetInParent()
    store = PersistentTasks(storage)
    handler = Handler(Executor(app, settings), store, card)
    app.routes.extend(create_agent_card_routes(card))
    app.routes.extend(
        create_jsonrpc_routes(handler, rpc_url="/a2a", context_builder=CallerContext())
    )

    @app.middleware("http")
    async def authenticate(request, call_next):
        if request.url.path.rstrip("/") == "/a2a":
            try:
                request.state.a2a_caller = caller(request, settings)
            except Problem as error:
                return JSONResponse(
                    {"detail": error.message},
                    status_code=error.code,
                    headers={"WWW-Authenticate": "Bearer"},
                )
        return await call_next(request)

    return card, store
