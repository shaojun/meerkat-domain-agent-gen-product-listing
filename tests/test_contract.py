import asyncio
import io
import subprocess
import zipfile

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from product_agent.a2a import ATTACHMENT_KEY
from product_agent.app import create_app
from product_agent.config import Settings
from product_agent.render import deliver
from product_agent.storage import Storage
from sandbox.parse_document import convert

HEADERS = {"X-Product-Console": "1"}
PASSWORD = "qa-password-please-change"
MODEL = "# 测试产品\n\n## 规格\n\n| 项目 | 数值 |\n| --- | --- |\n| 续航 | 16 小时 |\n"


class FixtureRuntime:
    """Replace external model and Docker while testing the running FastAPI app."""

    def __init__(self, settings, assets, checkpointer):
        self.available = False
        self.graph = object()
        self.mcp_failures = []
        self.price_deepseek = True
        self.requests = []

    async def start(self):
        pass

    def parse(self, sid, row, raw, destination):
        if raw.startswith(b"damaged"):
            return {"status": "failed", "warnings": ["测试损坏文件"]}
        destination.mkdir(parents=True)
        (destination / "source.md").write_bytes(raw)
        return {"status": "ready", "warnings": [], "images": [], "pages": []}

    async def generate(self, sid, rid, kind, text, rows, normalized, *, callbacks=()):
        self.requests.append((kind, text, [r["id"] for r in rows]))
        generation = ChatGeneration(
            message=AIMessage(
                content="Done",
                response_metadata={"model_name": "deepseek-flash"},
                usage_metadata={
                    "input_tokens": 1000,
                    "output_tokens": 100,
                    "total_tokens": 1100,
                    "input_token_details": {"cache_read": 500},
                },
            )
        )
        for callback in callbacks:
            for _ in range(2):
                callback.on_llm_end(LLMResult(generations=[[generation]]))

        def docx(_html, _assets):
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w") as archive:
                archive.writestr("word/document.xml", "<document/>")
            return output.getvalue()

        return "成品已生成。", deliver(kind, MODEL.encode(), {}, docx)


def run(action):
    async def drive():
        # Keep the event loop moving on runners that filter thread wakeup socket writes.
        loop = asyncio.get_running_loop()

        def tick():
            loop.call_later(0.02, tick)

        tick()
        await action()

    asyncio.run(drive())


async def client_login(client, name):
    login = await client.post(
        "/api/login", headers=HEADERS, json={"username": name, "password": PASSWORD}
    )
    assert login.status_code == 200, login.text


def make_app(tmp_path, *, restart_unit=None, customizations_token=None):
    settings = Settings(
        data_dir=tmp_path,
        a2a_tokens={"first": "first-token", "other": "other-token"},
        feishu_app_id=None,
        feishu_app_secret=None,
        restart_unit=restart_unit,
        customizations_token=customizations_token,
    )
    db = Storage(tmp_path)
    for username, role in (("admin", "admin"), ("employee", "employee"), ("other", "employee")):
        db.put_user(username, PASSWORD, role)
    return create_app(settings, runtime_factory=FixtureRuntime)


def test_employee_workflow_privacy_and_artifacts(tmp_path):
    async def scenario():
        app = make_app(tmp_path)
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://local", headers=HEADERS
            ) as employee:
                await client_login(employee, "employee")
                assert (await employee.get("/api/admin/config")).status_code == 403
                session = await employee.post("/api/sessions")
                sid = session.json()["id"]
                route = f"/api/sessions/{sid}"
                received = await employee.post(
                    route + "/uploads",
                    files=[
                        ("files", ("产品定义.txt", MODEL.encode(), "text/plain")),
                        ("files", ("损坏.txt", b"damaged", "text/plain")),
                    ],
                )
                assert received.status_code == 202, received.text
                first = await app.state.service.wait(received.json()["run_id"])
                assert first["state"] == "input_required" and "请选择" in first["reply"]
                handoff = await employee.post(
                    route + "/turns", json={"kind": "detail", "text": "按实际续航编写"}
                )
                result = await app.state.service.wait(handoff.json()["run_id"])
                assert result["state"] == "input_required" and "解析" in result["reply"]
                selected = await employee.post(route + "/turns", json={"accept_partial": True})
                result = await app.state.service.wait(selected.json()["run_id"])
                assert result["state"] == "completed"
                assert "实际续航" in app.state.runtime.requests[-1][1]
                data = (await employee.get(route)).json()
                assert len(data["outputs"]) == 2
                html_id = data["outputs"][0]["id"]
                preview = await employee.get(f"/api/files/{html_id}/preview")
                assert "sandbox" in preview.headers["Content-Security-Policy"]
                assert "16 小时" in preview.text and "<table>" in preview.text
                download = await employee.get(f"/api/files/{html_id}")
                assert "attachment" in download.headers["Content-Disposition"]
                revised = await employee.post(
                    route + "/turns", json={"kind": "training", "accept_partial": True}
                )
                assert (await app.state.service.wait(revised.json()["run_id"]))[
                    "state"
                ] == "completed"
                assert len((await employee.get(route)).json()["outputs"]) == 4
                assert (await employee.patch(route, json={"title": "我的产品"})).status_code == 200
                assert (await employee.patch(route, json={"archived": True})).status_code == 200
                assert (
                    await employee.post(route + "/turns", json={"text": "修改"})
                ).status_code == 409
            async with AsyncClient(
                transport=transport, base_url="http://local", headers=HEADERS
            ) as other:
                await client_login(other, "other")
                assert (await other.get(route)).status_code == 404
                assert (await other.get(f"/api/files/{html_id}")).status_code == 404

    run(scenario)


def test_admin_reads_adds_edits_and_restarts(tmp_path):
    async def scenario():
        app = make_app(tmp_path)
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://local", headers=HEADERS
            ) as admin:
                await client_login(admin, "admin")
                result = (await admin.get("/api/admin/config")).json()
                assert not result["restart_required"]
                assert result["restart_command"] is None
                assert (await admin.post("/api/admin/restart")).status_code == 503
                instance_id = (await admin.get("/api/admin/restart")).json()["instance_id"]
                assert result["model"]["model"] == "openai:deepseek-flash"
                assert "api_key" not in result["model"]
                skill = "/api/admin/skills/qa-skill"
                assert (await admin.get(skill)).status_code == 404
                body = "---\nname: qa-skill\ndescription: QA skill\n---\n# QA\n"
                assert (await admin.put(skill + "/text", json={"text": body})).status_code == 200
                assert (await admin.get(skill)).json()["text"] == body
                assert (
                    await admin.put(skill + "/text", json={"text": body + "修订"})
                ).status_code == 200
                assert (await admin.get(skill)).json()["text"].endswith("修订")
                package = io.BytesIO()
                with zipfile.ZipFile(package, "w") as archive:
                    archive.writestr("qa-skill/SKILL.md", body)
                    archive.writestr("qa-skill/scripts/check.py", "print('ok')")
                assert (
                    await admin.put(skill, files={"file": ("skill.zip", package.getvalue())})
                ).status_code == 200
                assert "scripts/check.py" in (await admin.get(skill)).json()["files"]
                mcp = '[servers.qa]\nurl="https://example.invalid/mcp"\ninclude_tools=["lookup"]\n'
                assert (await admin.put("/api/admin/mcp", json={"text": mcp})).status_code == 200
                amended = mcp.replace("lookup", "search")
                assert (
                    await admin.put("/api/admin/mcp", json={"text": amended})
                ).status_code == 200
                assert (await admin.put("/api/admin/mcp", json={"text": "bad"})).status_code == 422
                assert (
                    await admin.put("/api/admin/instructions", json={"text": "# 新指令"})
                ).status_code == 200
                secret = "qa-placeholder-private-key"
                model = {
                    "model": "openai:deepseek-flash",
                    "base_url": "https://api.deepseek.com",
                    "api_key": secret,
                }
                assert (await admin.put("/api/admin/model", json=model)).status_code == 200
                result = await admin.get("/api/admin/config")
                assert secret not in result.text and result.json()["restart_required"]
                assert (
                    result.json()["mcp"] == amended and result.json()["instructions"] == "# 新指令"
                )
                assert (
                    await admin.post(
                        "/api/admin/users",
                        json={
                            "username": "created",
                            "password": PASSWORD,
                        },
                    )
                ).status_code == 201
                assert (
                    await admin.patch("/api/admin/users/created", json={"enabled": False})
                ).status_code == 200
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://local", headers=HEADERS
            ) as admin:
                await client_login(admin, "admin")
                assert not (await admin.get("/api/admin/config")).json()["restart_required"]
                assert (await admin.get("/api/admin/restart")).json()["instance_id"] != instance_id

    run(scenario)


def test_shared_customizations_contract(tmp_path):
    async def scenario():
        app = make_app(tmp_path)
        prefix = "/api/customizations"
        alias = "/admin/customizations"
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://local", headers=HEADERS
            ) as client:
                for path in (prefix, alias):
                    assert (await client.get(path)).status_code == 401
                await client_login(client, "employee")
                for path in (prefix, alias):
                    assert (await client.get(path)).status_code == 403
                    assert (await client.delete(path + "/prompt")).status_code == 403
                await client_login(client, "admin")
                for path in (prefix, alias):
                    cross_site = await client.delete(
                        path + "/prompt", headers={"Sec-Fetch-Site": "cross-site"}
                    )
                    assert cross_site.status_code == 403
                original = (await client.get(prefix)).json()
                assert set(original) == {"prompt", "mcp", "model", "skills", "restart_required"}
                assert set(original["model"]) == {"model", "base_url"}
                assert all(
                    set(skill) == {"name", "description", "editable"}
                    for skill in original["skills"]
                )
                assert not original["restart_required"]
                changed = {"restart_required": True}
                assert (
                    await client.put(prefix + "/prompt", json={"text": "# Shared prompt"})
                ).json() == changed
                mcp = '[servers.qa]\ntransport="http"\nurl="https://example.invalid/mcp"\ninclude_tools=["search"]\n'
                assert (await client.put(alias + "/mcp", json={"text": mcp})).json() == changed
                assert (
                    await client.put(
                        prefix + "/model",
                        json={"model": "openai:qa", "base_url": None, "api_key": "fixture-key"},
                    )
                ).json() == changed
                bundle = io.BytesIO()
                with zipfile.ZipFile(bundle, "w") as archive:
                    archive.writestr("SKILL.md", "---\nname: qa\ndescription: QA fixture\n---\n")
                skill = "/skills/qa"
                assert (
                    await client.put(prefix + skill, files={"file": ("qa.zip", bundle.getvalue())})
                ).json() == changed
                saved = (await client.get(alias)).json()
                assert saved == (await client.get(prefix)).json()
                assert saved["prompt"] == "# Shared prompt" and saved["mcp"] == mcp
                assert saved["model"] == {"model": "openai:qa", "base_url": None}
                assert {"name": "qa", "description": "QA fixture", "editable": True} in saved[
                    "skills"
                ]
                assert saved["restart_required"]
                for suffix in ("/prompt", "/mcp", skill):
                    assert (await client.delete(prefix + suffix)).json() == changed
                cleared = (await client.get(prefix)).json()
                assert cleared["prompt"] == cleared["mcp"] == ""
                assert cleared["skills"] == original["skills"]

    run(scenario)


def test_customizations_bearer_is_scoped_to_the_shared_api(tmp_path):
    async def scenario():
        token = "fixture-management-token-for-customizations"
        app = make_app(tmp_path, customizations_token=token)
        operation = app.openapi()["paths"]["/api/customizations/prompt"]["put"]
        assert {"HTTPBearer": []} in operation["security"]
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://local"
            ) as client:
                headers = {"Authorization": "Bearer " + token}
                for prefix in ("/api/customizations", "/admin/customizations"):
                    assert (await client.get(prefix, headers=headers)).status_code == 200
                    for invalid_headers in ({}, {"Authorization": "Bearer wrong"}):
                        rejected = await client.put(
                            prefix + "/prompt", headers=invalid_headers, json={"text": "shared"}
                        )
                        assert rejected.status_code == 401
                        assert rejected.headers["WWW-Authenticate"] == "Bearer"
                    assert (
                        await client.put(
                            prefix + "/prompt", headers=headers, json={"text": "shared"}
                        )
                    ).status_code == 200
                    assert (await client.get(prefix, headers=headers)).json()["restart_required"]
                response = await client.put(
                    "/api/customizations/model",
                    headers=headers,
                    json={"model": "openai:deepseek-flash", "api_key": "fixture", "base_url": None},
                )
                assert response.status_code == 200
                assert (await client.get("/api/customizations", headers=headers)).json()[
                    "model"
                ] == {
                    "model": "openai:deepseek-flash",
                    "base_url": None,
                }
                for path in ("/api/admin/restart", "/api/admin/users"):
                    assert (await client.get(path, headers=headers)).status_code == 401
                assert (
                    await client.post("/api/admin/restart", headers={**headers, **HEADERS})
                ).status_code == 401

    run(scenario)


def test_restart_requires_same_origin_admin_and_queues_only_configured_unit(tmp_path, monkeypatch):
    calls = []

    def systemctl(command, **options):
        calls.append(command)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(1, command, stderr="unit unavailable")

    monkeypatch.setattr("product_agent.app.subprocess.run", systemctl)

    async def scenario():
        app = make_app(tmp_path, restart_unit="product-content-agent.service")
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://local", headers=HEADERS
            ) as client:
                route = "/api/admin/restart"
                assert (await client.post(route)).status_code == 401
                await client_login(client, "employee")
                assert (await client.post(route)).status_code == 403
                await client_login(client, "admin")
                assert (
                    await client.post(route, headers={"Sec-Fetch-Site": "cross-site"})
                ).status_code == 403
                config = (await client.get("/api/admin/config")).json()
                assert (
                    config["restart_command"]
                    == "systemctl --user restart product-content-agent.service"
                )
                assert not calls
                failure = await client.post(route)
                assert failure.status_code == 503
                assert "unit unavailable" not in failure.text
                queued = await client.post(route, json={"unit": "another.service"})
                assert queued.status_code == 202
                assert queued.json() == (await client.get(route)).json()
                assert (await client.post(route)).json() == queued.json()

    run(scenario)
    assert (
        calls
        == [
            [
                "/usr/bin/systemctl",
                "--user",
                "--no-block",
                "restart",
                "product-content-agent.service",
            ]
        ]
        * 2
    )


def test_a2a_upload_input_required_resume_and_ownership(tmp_path):
    def envelope(method, params):
        return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}

    async def scenario():
        app = make_app(tmp_path)
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://local",
                headers={"authorization": "Bearer first-token", "a2a-version": "1.0"},
            ) as client:
                card = await client.get("/.well-known/agent-card.json")
                assert card.status_code == 200
                file = await client.post("/api/a2a/uploads", files={"file": ("spec.txt", b"spec")})
                sent = await client.post(
                    "/a2a",
                    json=envelope(
                        "SendMessage",
                        {
                            "message": {
                                "messageId": "first",
                                "role": "ROLE_USER",
                                "parts": [{"text": "请处理资料"}],
                                "metadata": {ATTACHMENT_KEY: {"fileIds": [file.json()["id"]]}},
                            }
                        },
                    ),
                )
                reply = sent.json()
                assert "result" in reply, reply
                task = reply["result"]["task"]
                assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
                resumed = await client.post(
                    "/a2a",
                    json=envelope(
                        "SendMessage",
                        {
                            "message": {
                                "messageId": "second",
                                "taskId": task["id"],
                                "contextId": task["contextId"],
                                "role": "ROLE_USER",
                                "parts": [{"text": "产品详情页"}],
                            }
                        },
                    ),
                )
                completed = resumed.json()["result"]["task"]
                assert completed["status"]["state"] == "TASK_STATE_COMPLETED"
                fid = completed["artifacts"][0]["parts"][0]["url"].rsplit("/", 1)[1]
                assert (await client.get(f"/api/a2a/files/{fid}")).status_code == 200
                other = {"authorization": "Bearer other-token"}
                assert (await client.get(f"/api/a2a/files/{fid}", headers=other)).status_code == 404
                isolated = await client.post(
                    "/a2a",
                    headers=other,
                    json=envelope(
                        "GetTask",
                        {
                            "id": task["id"],
                        },
                    ),
                )
                assert "error" in isolated.json()

    run(scenario)


def test_local_text_csv_and_safe_html(tmp_path):
    csv = tmp_path / "spec.csv"
    csv.write_text('规格,备注\n续航,"16 小时\n实验室"\n')
    output = tmp_path / "parsed"
    assert convert(csv, output)["status"] == "ready"
    assert "16 小时 实验室" in (output / "source.md").read_text()
    text = tmp_path / "产品.txt"
    text.write_bytes("中文产品".encode("gb18030"))
    assert convert(text, output)["status"] == "ready"
    assert (output / "source.md").read_text() == "中文产品"
    files = deliver(
        "detail",
        b"# Title\n\n<script>bad()</script>\n\n![Pic](https://example.invalid/p.png)",
        {},
        None,
    )
    rendered = files[0][2]
    assert b"<script>" not in rendered and b"https://example.invalid" not in rendered


def test_mcp_loads_only_configured_tools(tmp_path, monkeypatch):
    from fastmcp import FastMCP
    from fastmcp.client import transports

    from product_agent.config import Assets
    from product_agent.runtime import load_mcp

    server = FastMCP("fixture")

    @server.tool
    def search(query: str) -> str:
        return query

    @server.tool
    def disabled() -> str:
        return "disabled"

    def transport(url, headers):
        assert url == "https://knowledge.invalid/mcp"
        assert headers == {"Authorization": "Bearer fixture"}
        return transports.FastMCPTransport(server)

    monkeypatch.setenv("PRODUCT_AGENT_MCP_QA_AUTH", "Bearer fixture")
    monkeypatch.setattr(transports, "StreamableHttpTransport", transport)

    async def scenario():
        assets = Assets(Settings(data_dir=tmp_path))
        assets.mcp.write_text(
            '[servers.qa]\nurl="https://knowledge.invalid/mcp"\n'
            'include_tools=["search"]\nheaders_env={Authorization="PRODUCT_AGENT_MCP_QA_AUTH"}'
        )
        tools, failed = await load_mcp(assets)
        assert failed == []
        assert [tool.name for tool in tools] == ["qa_search"]
        result = await tools[0].ainvoke({"query": "产品规格"})
        assert "产品规格" in str(result)

    run(scenario)


@pytest.mark.parametrize("file_kind", ["file", "post", "localized_post"])
def test_feishu_routes_private_upload_reply_and_deduplicates(tmp_path, file_kind):
    import json

    from product_agent.feishu import Feishu
    from product_agent.feishu_client import FeishuError

    async def scenario():
        app = make_app(tmp_path)
        async with app.router.lifespan_context(app):
            settings = Settings(
                data_dir=tmp_path,
                feishu_app_id="cli_test",
                feishu_app_secret="fixture-secret",
                feishu_tenant_key=None,
            )
            adapter = Feishu(settings, app.state.service)
            events = []
            reactions = []
            adapter.client.close()

            class Client:
                def react(self, mid):
                    reactions.append(mid)
                    if file_kind == "file":
                        raise FeishuError("fixture_denied")

                def download(self, mid, key, kind):
                    assert (mid, key, kind) == ("msg_first", "file_fixture", "file")
                    return b"product specifications"

                def send(self, chat, root, kind, content, **kwargs):
                    assert chat == "chat_fixture" and root == "dm"
                    events.append((kind, content))

                def upload(self, name, content):
                    assert content
                    return "file_" + str(len(events))

            adapter.client = Client()

            def event(mid, kind, payload, chat_type="p2p"):
                return {
                    "header": {"app_id": "cli_test", "tenant_key": "tenant_fixture"},
                    "event": {
                        "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_fixture"}},
                        "message": {
                            "chat_id": "chat_fixture",
                            "chat_type": chat_type,
                            "message_id": mid,
                            "message_type": kind,
                            "content": json.dumps(payload),
                        },
                    },
                }

            resource = {"file_name": "fixture.xlsx", "file_key": "file_fixture"}
            content = (
                resource
                if file_kind == "file"
                else {
                    "title": "",
                    "content": [[{"tag": "text", "text": "产品规格表"}]],
                    "content_v2": [[{"tag": "text", "text": "产品规格表"}]],
                    "files": [{**resource, "is_folder": False}],
                }
            )
            if file_kind == "localized_post":
                content = {"zh_cn": content}
            file = event("msg_first", "file" if file_kind == "file" else "post", content)
            await adapter.handle(file)
            assert reactions == ["msg_first"]
            assert any("请选择" in content["text"] for kind, content in events if kind == "text")
            if file_kind == "file":
                assert "正在下载" in events[0][1]["text"]
            else:
                assert len(events) == 1
            assert "tokens" not in events[-1][1]["text"]
            with app.state.service.storage.connect() as db:
                source = db.execute("SELECT name, status FROM sources").fetchone()
                assert tuple(source) == ("fixture.xlsx", "ready")
                if file_kind != "file":
                    run_text = db.execute("SELECT text FROM runs").fetchone()[0]
                    assert run_text == "产品规格表"
            before = len(events)
            await adapter.handle(file)
            await adapter.handle(event("msg_group", "text", {"text": "培训资料"}, "group"))
            wrong_app = event("msg_wrong_app", "text", {"text": "培训资料"})
            wrong_app["header"]["app_id"] = "cli_other"
            await adapter.handle(wrong_app)
            settings.feishu_tenant_key = "tenant_other"
            await adapter.handle(event("msg_wrong_tenant", "text", {"text": "培训资料"}))
            assert len(events) == before
            assert reactions == ["msg_first"]
            settings.feishu_tenant_key = "tenant_fixture"
            if file_kind != "post":
                await adapter.handle(event("msg_second", "text", {"text": "培训资料"}))
                assert len([content for kind, content in events if kind == "file"]) == 2
                assert any(
                    "输入 2,000 tokens（缓存命中 1,000），输出 200 tokens" in content["text"]
                    and "¥0.0018–¥0.0036" in content["text"]
                    for kind, content in events
                    if kind == "text"
                )
                return

            runtime = app.state.runtime
            generate = runtime.generate
            started, release = asyncio.Event(), asyncio.Event()

            async def pending_generate(*args, **kwargs):
                started.set()
                await release.wait()
                return await generate(*args, **kwargs)

            runtime.generate = pending_generate
            task = asyncio.create_task(
                adapter.handle(event("msg_second", "text", {"text": "培训资料"}))
            )
            try:
                await asyncio.wait_for(started.wait(), 2)
                reset = event("msg_reset", "text", {"text": " /new "})
                await asyncio.wait_for(adapter.handle(reset), 2)
                assert "已开始新会话" in events[-1][1]["text"]
                assert not task.done()

                # Reload the adapter to prove routing and command dedup survive restart.
                reloaded = Feishu(settings, app.state.service)
                reloaded.client.close()
                reloaded.client = adapter.client
                before = len(events)
                await reloaded.handle(reset)
                assert len(events) == before
                await reloaded.handle(event("msg_next", "text", {"text": "hi"}))
                assert "请先上传" in events[-1][1]["text"]
                with app.state.service.storage.connect() as db:
                    sessions = db.execute("SELECT id, external, kind FROM sessions").fetchall()
                    old, new = sorted(sessions, key=lambda row: row["external"] or "")
                    assert (old["external"], old["kind"]) == (None, "training")
                    assert (new["external"], new["kind"]) == ("dm", None)
                    assert db.execute("SELECT session_id FROM sources").fetchone()[0] == old["id"]
                    assert not db.execute("SELECT 1 FROM runs WHERE text LIKE '%/new%'").fetchone()
            finally:
                release.set()
                await task
            assert len([content for kind, content in events if kind == "file"]) == 2

    run(scenario)
