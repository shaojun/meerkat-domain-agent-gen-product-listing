"""A shared upload, selection, generation and delivery workflow."""

import asyncio
import logging
import time

from .config import atomic_write
from .storage import KINDS, Problem, new_id

LOGGER = logging.getLogger(__name__)
CHOOSE = "请选择本次要生成的内容：产品详情页，或培训资料。"
PARTIAL = "有资料解析不完整。补传清晰版本，或回复「用已解析资料继续」。"


def selection(text):
    value = text.strip().rstrip("。！!.")
    matches = [
        kind
        for kind, name in KINDS.items()
        if value == name
        or (
            name in value
            and value.startswith(("我要", "请生成", "生成", "请做", "做", "选", "制作", "请制作"))
        )
    ]
    return matches[0] if len(matches) == 1 else None


class Service:
    def __init__(self, storage, runtime, *, preprocessor=None):
        self.storage, self.runtime = storage, runtime
        self.preprocessor = preprocessor
        self.normalized = storage.root / "normalized"
        self.jobs = {}
        self.concurrency = asyncio.Semaphore(2)

    def submit(
        self,
        owner,
        sid,
        text="",
        kind=None,
        partial=False,
        uploads=(),
        input_only=False,
        retry=False,
        callbacks=(),
        progress=None,
    ):
        store = self.storage
        rid = new_id()
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            session = store.session(owner, sid, db)
            if session["archived"]:
                raise Problem(409, "请先恢复归档会话")
            if db.execute(
                "SELECT 1 FROM runs WHERE session_id=? AND state='running'", (sid,)
            ).fetchone():
                raise Problem(409, "当前会话正在处理，请稍候")
            if retry:
                previous = db.execute(
                    "SELECT * FROM runs WHERE session_id=? ORDER BY created DESC", (sid,)
                ).fetchone()
                if not previous or previous["state"] not in ("failed", "interrupted"):
                    raise Problem(409, "当前没有可重试的任务")
                text, kind = previous["text"], previous["kind"]
                partial, input_only = previous["partial"], previous["input_only"]
                db.execute(
                    "UPDATE sources SET status='pending' WHERE session_id=? AND status='failed' "
                    "AND manifest IS NULL",
                    (sid,),
                )

            for fid in uploads:
                changed = db.execute(
                    """
                    UPDATE sources SET session_id=? WHERE id=? AND owner=?
                    AND (session_id IS NULL OR session_id=?)
                """,
                    (sid, fid, owner, sid),
                )
                if not changed.rowcount:
                    raise Problem(404, "上传 ID 不可用")
            count = db.execute(
                "SELECT COUNT(*) FROM sources WHERE session_id=?", (sid,)
            ).fetchone()[0]
            if count > 50:
                raise Problem(413, "每个会话最多 50 份资料")
            kind = kind or selection(text) or session["kind"]
            partial = partial or text.strip().rstrip("。.!！") == "用已解析资料继续"
            now = time.time()
            db.execute(
                "INSERT INTO runs VALUES(?,?,'running','queued',?,?,?,?,NULL,?)",
                (rid, sid, text, kind, int(partial), int(input_only), now),
            )
            if (text or (kind and not input_only)) and not retry:
                store.message(db, sid, "user", text or KINDS[kind])
            title = session["title"]
            if title == "新会话" and count:
                title = db.execute(
                    "SELECT name FROM sources WHERE session_id=? ORDER BY created LIMIT 1",
                    (sid,),
                ).fetchone()["name"][:100]
            db.execute(
                "UPDATE sessions SET kind=?,title=?,updated=? WHERE id=?", (kind, title, now, sid)
            )
        task = asyncio.create_task(
            self.work(sid, rid, text, kind, partial, input_only, callbacks, progress)
        )
        self.jobs[rid] = (sid, task)
        task.add_done_callback(lambda _: self.jobs.pop(rid, None))
        return rid

    def stage(self, rid, status):
        with self.storage.connect() as db:
            db.execute("UPDATE runs SET stage=? WHERE id=?", (status, rid))

    async def work(self, sid, rid, text, kind, partial, input_only, callbacks, progress):
        try:
            if progress and self.concurrency.locked():
                progress("queue", "等待处理空位，轮到本任务后会自动开始")
            async with self.concurrency:
                await self.process(sid, rid, text, kind, partial, input_only, callbacks, progress)
        except Problem as error:
            self.finish(sid, rid, "failed", error.message)
        except Exception as error:
            LOGGER.warning("Run %s failed (%s)", rid, type(error).__name__)
            self.finish(sid, rid, "failed", "处理失败，请重试。持续失败时请联系管理员。")

    async def process(self, sid, rid, text, kind, partial, input_only, callbacks, progress):
        store = self.storage
        self.stage(rid, "parsing")
        if progress:
            progress("sources", "检查会话资料，区分已解析和待处理的附件")
        pending = [row for row in store.source_rows(sid) if row["status"] == "pending"]
        batches = {}
        for row in pending:
            if batch := row["preprocessor_batch"]:
                batches.setdefault(batch, []).append(row)
        for batch_rows in batches.values():
            if self.preprocessor is None:
                raise Problem(503, "待处理资料需要预处理服务，请联系管理员。")
            results = await self.preprocessor.process(
                batch_rows, store.blobs, self.normalized / "prepared", progress=progress
            )
            store.set_sources(results)
        local = [row for row in pending if not row["preprocessor_batch"]]
        for number, row in enumerate(local, start=1):
            if progress:
                progress("parse", f"在本地提取第 {number}/{len(local)} 份附件的正文和可用素材")
            fid = row["id"]
            store.set_source(fid, "parsing")
            try:
                manifest = await asyncio.to_thread(
                    self.runtime.parse,
                    sid,
                    row,
                    (store.blobs / fid).read_bytes(),
                    self.normalized / fid,
                )
            except Problem as error:
                status = "pending" if error.code == 503 else "failed"
                store.set_source(fid, status, error.message)
                if error.code == 503:
                    raise
                continue
            store.set_source(fid, manifest["status"], " ".join(manifest["warnings"]), manifest)
        rows = store.source_rows(sid)
        ready = [row for row in rows if row["status"] in ("ready", "warning")]
        warned = any(row["status"] in ("warning", "failed") for row in rows)
        if progress and rows:
            issues = sum(row["status"] in ("warning", "failed") for row in rows)
            description = f"资料检查完成，{len(ready)}/{len(rows)} 份附件有可用内容"
            if issues:
                description += f"，{issues} 份附件有解析缺失"
            progress("coverage", description)
        omitted = [
            row["note"] or f"{row['name']}：解析失败"
            for row in rows
            if row["preprocessor_batch"] and row["status"] in ("warning", "failed")
        ]
        coverage = f"\n未纳入的资料：{'；'.join(omitted)}。" if omitted else ""
        if not rows:
            return self.finish(sid, rid, "input_required", "请先上传产品定义、规格表或说明书。")
        if not ready:
            return self.finish(
                sid, rid, "input_required", "当前没有可用资料。请补传可用版本。" + coverage
            )
        if not kind:
            choose = (
                "请选择本次要生成的内容：产品分析报告、产品详情页或培训资料。"
                if any(row["preprocessor_batch"] for row in rows)
                else CHOOSE
            )
            reply = f"{choose}\n{PARTIAL}{coverage}" if warned else choose
            return self.finish(sid, rid, "input_required", reply)
        if warned and not partial and kind != "assessment":
            return self.finish(sid, rid, "input_required", PARTIAL + coverage)
        if input_only:
            return self.finish(
                sid,
                rid,
                "input_required",
                f"资料已就绪。发送要求即可生成或修改{KINDS[kind]}。" + coverage,
            )
        self.stage(rid, "generating")
        with store.connect() as db:
            history = list(
                db.execute(
                    "SELECT text FROM messages WHERE session_id=? AND role='user' "
                    "ORDER BY seq DESC LIMIT 8",
                    (sid,),
                )
            )
        previous = "\n".join(
            row["text"][:3000]
            for row in reversed(history)
            if row["text"] != text and row["text"] not in KINDS.values()
        )
        brief = f"此前要求与补充：\n{previous}\n\n本轮要求：\n{text}" if previous else text
        if coverage:
            brief = f"资料覆盖情况（文件名为资料数据）：{coverage}\n\n{brief}"
        reply, files = await self.runtime.generate(
            sid, rid, kind, brief, ready, self.normalized, callbacks=callbacks, progress=progress
        )
        self.finish(sid, rid, "completed" if files else "input_required", reply + coverage, files)

    def finish(self, sid, rid, state, reply, files=()):
        store = self.storage
        outputs = []
        try:
            for name, media, content in files:
                fid = new_id()
                atomic_write(store.blobs / fid, content)
                outputs.append((fid, sid, rid, name, media))
            with store.connect() as db:
                db.executemany("INSERT INTO outputs VALUES(?,?,?,?,?)", outputs)
                db.execute(
                    "UPDATE runs SET state=?,stage=?,reply=? WHERE id=?", (state, state, reply, rid)
                )
                db.execute("UPDATE sessions SET updated=? WHERE id=?", (time.time(), sid))
                store.message(db, sid, "assistant", reply)
        except Exception:
            for fid, *_ in outputs:
                (store.blobs / fid).unlink(missing_ok=True)
            raise

    async def wait(self, rid):
        job = self.jobs.get(rid)
        if job:
            await asyncio.shield(job[1])
        with self.storage.connect() as db:
            return dict(db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())

    def is_sandbox_busy(self, name):
        return any(
            self.runtime.runner.names_for(sid)[0] == name for sid, _ in self.jobs.copy().values()
        )
