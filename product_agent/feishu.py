"""Feishu private chats and group topics over the official long connection SDK."""

import asyncio
import contextlib
import json
import logging
import re
import threading
from hashlib import sha256
from weakref import WeakValueDictionary

from langchain_core.callbacks import UsageMetadataCallbackHandler

from .feishu_client import FeishuClient, FeishuError, identifier
from .feishu_progress import FeishuProgress
from .service import selection
from .storage import MAX_FILES, Problem

LOGGER = logging.getLogger(__name__)


def usage_footer(usage, price_deepseek):
    if not usage:
        return ""
    inputs = sum(row["input_tokens"] for row in usage.values())
    outputs = sum(row["output_tokens"] for row in usage.values())
    details = [row.get("input_token_details", {}) for row in usage.values()]
    cache_known = all("cache_read" in row for row in details)
    cached = sum(row.get("cache_read", 0) for row in details)
    cache_text = f"（缓存命中 {cached:,}）" if cache_known else ""
    lines = [f"本次用量：输入 {inputs:,} tokens{cache_text}，输出 {outputs:,} tokens"]
    if price_deepseek and cache_known:
        # Official DeepSeek Flash CNY per million tokens. Peak rates are twice off-peak.
        # https://api-docs.deepseek.com/zh-cn/quick_start/pricing/
        off_peak = (cached * 0.02 + (inputs - cached) + outputs * 4) / 1_000_000
        lines.append(f"模型费用估算：¥{off_peak:.4f}–¥{off_peak * 2:.4f}（闲时至高峰价）")
    else:
        lines.append("模型费用：暂无可用估算")
    return "\n\n" + "\n".join(lines)


def message_content(kind, body):
    """Extract text and (resource key, name, type) from a message."""
    if kind == "text":
        return body.get("text", "").strip(), []
    if kind == "file":
        return "", [(identifier(body["file_key"]), body.get("file_name") or "", "file")]
    if kind == "image":
        return "", [(identifier(body["image_key"]), "飞书图片.png", "image")]
    if kind != "post":
        raise Problem(415, "请发送文字，或上传产品定义文档、表格或图片。")

    post = body
    if "content" not in body and "content_v2" not in body:
        post = next(
            (value for value in body.values() if isinstance(value, dict) and "content" in value),
            body,
        )
    lines = [post.get("title") or ""]
    attachments = []
    for resource in body.get("files") or post.get("files") or []:
        if resource.get("is_folder"):
            raise Problem(415, "请上传文件，飞书文件夹暂不支持。")
        attachments.append(
            (identifier(resource["file_key"]), resource.get("file_name") or "", "file")
        )
    for row in post.get("content") or post.get("content_v2") or []:
        words = []
        for node in row:
            if node.get("tag") in ("text", "a"):
                words.append(node.get("text") or "")
            elif node.get("tag") == "img":
                attachments.append((identifier(node["image_key"]), "飞书图片.png", "image"))
        lines.append("".join(words))
    return "\n".join(lines).strip(), list(dict.fromkeys(attachments))


def requested_output(text):
    kind = selection(text)
    if kind:
        return kind
    named = set(re.findall(r"(?:生成|制作|撰写|输出)\s*(产品详情页|培训资料)", text))
    if len(named) == 1:
        return selection(named.pop())
    if re.search(
        r"分析.*(?:资料|文件|产品|内容)|能否形成.*产品|产品.{0,8}(?:分析|评估|可行性|报告)"
        r"|\bproduct (?:assessment|analysis|feasibility|report)\b"
        r"|\banaly[sz]e\b.*\b(?:files|documents)\b.*\bproduct\b",
        text,
        re.S | re.I,
    ):
        return "assessment"
    return None


class Feishu:
    def __init__(self, settings, service):
        self.settings, self.service = settings, service
        self.client = FeishuClient(
            settings.feishu_app_id, settings.feishu_app_secret.get_secret_value()
        )
        self.socket_loop = None
        self.ws_client = None
        self.last_error = None
        self.closed = False
        self.tasks = set()
        self.locks = WeakValueDictionary()
        self.bot_open_id = None
        self.bot_identity_lock = asyncio.Lock()

    @property
    def running(self):
        client = self.ws_client
        return bool(client and client._conn is not None)

    def start(self):
        service_loop = asyncio.get_running_loop()

        def receive(data):
            if not self.closed:
                payload = json.loads(lark.JSON.marshal(data))
                service_loop.call_soon_threadsafe(self.dispatch, payload)

        def run_socket():
            nonlocal lark
            socket_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(socket_loop)
            self.socket_loop = socket_loop
            try:
                import lark_oapi as lark
                from lark_oapi.ws import client as ws

                # The SDK starts its module-level loop synchronously. Own that loop in this thread.
                ws.loop = socket_loop
                if self.closed:
                    return
                handler = (
                    lark.EventDispatcherHandler.builder("", "")
                    .register_p2_im_message_receive_v1(receive)
                    .build()
                )
                self.ws_client = lark.ws.Client(
                    self.settings.feishu_app_id,
                    self.settings.feishu_app_secret.get_secret_value(),
                    event_handler=handler,
                    log_level=lark.LogLevel.CRITICAL,
                )
                self.ws_client.start()
            except Exception as error:
                if not self.closed:
                    code = getattr(error, "code", None)
                    self.last_error = str(code) if isinstance(code, int) else type(error).__name__
                    LOGGER.warning("Feishu long connection stopped (%s)", self.last_error)
            finally:
                tasks = asyncio.all_tasks(socket_loop)
                for task in tasks:
                    task.cancel()
                socket_loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
                if self.ws_client:
                    with contextlib.suppress(Exception):
                        socket_loop.run_until_complete(
                            asyncio.wait_for(self.ws_client._disconnect(), timeout=5)
                        )
                self.ws_client = None
                socket_loop.close()

        lark = None
        self.thread = threading.Thread(
            target=run_socket, name="feishu-long-connection", daemon=True
        )
        self.thread.start()

    def dispatch(self, payload):
        if not self.closed:
            task = asyncio.create_task(self.handle(payload))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def bot_mentions(self, message):
        mentions = message.get("mentions") or []
        if not mentions:
            return ()
        async with self.bot_identity_lock:
            if self.bot_open_id is None:
                self.bot_open_id = await asyncio.to_thread(self.client.identity)
        return tuple(
            mention
            for mention in mentions
            if (mention.get("id") or {}).get("open_id") == self.bot_open_id
        )

    async def handle(self, payload):
        target = None
        progress = None
        delivering = False
        try:
            event = payload["event"]
            header, sender, msg = payload["header"], event["sender"], event["message"]
            tenant = header.get("tenant_key")
            chat_type = msg.get("chat_type")
            if (
                header.get("app_id") != self.settings.feishu_app_id
                or not tenant
                or (self.settings.feishu_tenant_key and tenant != self.settings.feishu_tenant_key)
                or sender.get("sender_type") != "user"
                or sender.get("tenant_key", tenant) != tenant
                or chat_type not in ("p2p", "group")
            ):
                return
            tenant = identifier(tenant)
            chat = identifier(msg["chat_id"])
            mid = identifier(msg["message_id"])
            user = identifier(sender["sender_id"]["open_id"])
            store = self.service.storage
            event_id = f"{tenant}:{mid}"
            direct = chat_type == "p2p"
            root = "dm"
            if direct:
                owner = f"feishu:{tenant}:{user}"
                target = (chat, root)
            else:
                root = identifier(msg.get("root_id") or mid)
                owner = f"feishu-group:{tenant}:{chat}"
                mentions = await self.bot_mentions(msg)
                sid = store.route_feishu_message(
                    owner, event_id, external=root, start=bool(mentions)
                )
                if sid is None:
                    return
                target = (chat, root)
            kind = msg["message_type"]
            text, attachments = message_content(kind, json.loads(msg["content"]))
            resource_message = mid
            if not direct:
                keys = {mention.get("key") for mention in mentions}
                text = re.sub(
                    r"@_user_\d+", lambda match: "" if match[0] in keys else match[0], text
                ).strip()
            parent = msg.get("parent_id")
            lookup_quote = (
                not direct
                and mentions
                and parent
                and parent != mid
                and not attachments
                and text != "/new"
            )
            if len(text) > 20000 or not (text or attachments or lookup_quote):
                raise Problem(422, "请输入 1 到 20000 个字符，或上传资料。")
            if len(attachments) > MAX_FILES:
                raise Problem(413, f"每条消息最多上传 {MAX_FILES} 份资料。")
            reset = kind == "text" and text == "/new"
            if direct:
                sid = store.route_feishu_message(owner, event_id, reset=reset)
                if sid is None:
                    return
            receipt = asyncio.create_task(self.acknowledge(mid))
            self.tasks.add(receipt)
            receipt.add_done_callback(self.tasks.discard)
            if reset:
                await receipt
                if not direct:
                    await self.send(*target, "请在群里发一条新消息并 @ 我，以开始新话题。")
                    return
                await self.send(
                    *target,
                    "已开始新会话。请上传新任务的产品资料。旧会话会保留，已提交的旧任务会继续处理。",
                )
                return
            lock = self.locks.setdefault(sid, asyncio.Lock())
            progress = FeishuProgress(self.client, target)
            if lock.locked():
                progress.update("conversation_queue", "等待本会话的上一项任务结束")
            async with lock:
                if lookup_quote:
                    try:
                        quoted = await asyncio.to_thread(self.client.quoted_file, parent, chat)
                    except FeishuError as error:
                        LOGGER.info("Feishu quoted message lookup unavailable (%s)", error)
                    else:
                        if quoted is not None:
                            _, attachments = message_content("file", quoted)
                            resource_message = parent
                if not (text or attachments):
                    raise Problem(422, "请发送要求，或回复有权读取的文件并 @ 我。")
                LOGGER.info(
                    "Feishu %s message accepted (%s, %d attachments)",
                    chat_type,
                    kind,
                    len(attachments),
                )
                entries = []
                if attachments:
                    step = "下载并核对" if resource_message != mid else "下载并保存"
                    progress.update("download", f"从飞书{step} {len(attachments)} 份附件")
                    for key, name, resource_type in attachments:
                        raw = await asyncio.to_thread(
                            self.client.download, resource_message, key, resource_type
                        )
                        if resource_type == "image" and raw.startswith(b"\xff\xd8"):
                            name = "飞书图片.jpg"
                        entries.append((name, raw))
                    if resource_message != mid:
                        entries = [
                            (name, raw)
                            for name, raw in entries
                            if not any(
                                row["name"] == name
                                and (store.blobs / row["id"]).read_bytes() == raw
                                for row in store.source_rows(sid)
                            )
                        ]
                    store.add_sources(
                        owner, entries, sid, preprocess=self.service.preprocessor is not None
                    )
                usage = UsageMetadataCallbackHandler()
                output = requested_output(text)
                rid = self.service.submit(
                    owner,
                    sid,
                    text,
                    kind=output,
                    input_only=bool(entries) and output is None,
                    callbacks=(usage,),
                    progress=progress.update,
                )
                result = await self.service.wait(rid)
                reply = result["reply"] + usage_footer(
                    usage.usage_metadata, self.service.runtime.price_deepseek
                )
                outputs = store.outputs(rid)
                if not outputs:
                    failed = result["state"] == "failed"
                    if not direct and result["state"] == "input_required":
                        reply += "\n\n请在当前话题的回复框中 @ 我，再发送你的选择或补充要求。"
                    await progress.finish(
                        "处理失败" if failed else "等待你的选择或补充资料", failed=failed
                    )
                    await self.send(*target, reply)
                    return
                delivering = True
                progress.update("delivery", f"向当前会话发送 {len(outputs)} 份成品文件")
                await self.send(*target, reply)
                for item in outputs:
                    key = await asyncio.to_thread(
                        self.client.upload, item["name"], (store.blobs / item["id"]).read_bytes()
                    )
                    uuid = sha256(f"{chat}:{item['id']}".encode()).hexdigest()[:48]
                    await asyncio.to_thread(
                        self.client.send, *target, "file", {"file_key": key}, uuid=uuid
                    )
                await progress.finish(f"已发送 {len(outputs)} 份成品")
        except Exception as error:
            code = str(error) if isinstance(error, FeishuError) else type(error).__name__
            LOGGER.warning("Feishu turn failed (%s)", code)
            if progress:
                await progress.finish("成品发送失败" if delivering else "处理失败", failed=True)
            if target:
                try:
                    await self.send(
                        *target,
                        error.message
                        if isinstance(error, Problem)
                        else "成品已生成，但部分或全部文件未能发送到飞书。"
                        if delivering
                        else "处理未完成，请重发资料或要求。",
                    )
                except Exception as send_error:
                    code = (
                        str(send_error)
                        if isinstance(send_error, FeishuError)
                        else type(send_error).__name__
                    )
                    LOGGER.warning("Feishu error delivery failed (%s)", code)
        finally:
            if progress and not progress.task.done():
                progress.task.cancel()
                await asyncio.gather(progress.task, return_exceptions=True)

    async def acknowledge(self, mid):
        try:
            await asyncio.to_thread(self.client.react, mid)
        except FeishuError as error:
            LOGGER.warning("Feishu receipt reaction unavailable (%s)", error)
            return False
        return True

    async def send(self, chat, root, text):
        await asyncio.to_thread(self.client.send, chat, root, "text", {"text": text})

    async def close(self):
        self.closed = True
        if self.socket_loop and not self.socket_loop.is_closed():
            with contextlib.suppress(RuntimeError):
                self.socket_loop.call_soon_threadsafe(self.socket_loop.stop)
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.client.close()
        await asyncio.to_thread(self.thread.join, 6)
