import io
import json
import zipfile

import httpx
import pytest

from product_agent.config import Assets, Settings
from product_agent.mineru import MinerU
from product_agent.render import deliver
from product_agent.runtime import Runtime
from product_agent.storage import Problem

BASE = "http://mineru.invalid"
SOURCE = b"raw-document"
FIGURE = b"\xff\xd8\xfffixture"


def archive(entries):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as results:
        for name, content in entries.items():
            results.writestr(name, content)
    return out.getvalue()


def test_tasks_handshake_and_remote_parse_without_docker(tmp_path, monkeypatch):
    data = archive(
        {
            "markdown.md": '# 星芽台灯\n\n![产品图](images/fixture.jpg "图注")',
            "images/fixture.jpg": FIGURE,
            "structured_content.json": json.dumps(
                {"pages": [{"page_idx": 2, "blocks": [{"content": "QA-LAMP-1 续航 16 小时"}]}]}
            ),
            "images/../../escape": FIGURE,
        }
    )
    requests = []

    def respond(request):
        requests.append(request.method + " " + request.url.path)
        assert request.headers["Authorization"] == "Bearer test-key"
        if request.method == "POST":
            submitted = json.loads(request.content)
            assert submitted["tier"] == "basic" and submitted["output_formats"] == ["default"]
            assert submitted["files"][0]["file_name"] == "source.pdf"
            return httpx.Response(
                202,
                json={
                    "task_id": "job_1",
                    "files": [
                        {
                            "file_id": "file-1",
                            "status": "waiting-file",
                            "upload": {"url": BASE + "/v1/tasks/job_1/uploads/file-1"},
                        }
                    ],
                },
            )
        if request.method == "PUT":
            assert request.content == SOURCE
            assert request.headers["Content-Type"] == "application/octet-stream"
            return httpx.Response(200, json={})
        if request.url.path == "/v1/tasks/job_1":
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "file_id": "file-1",
                            "status": "completed",
                            "result_url": BASE + "/v1/files/file-1/content",
                        }
                    ]
                },
            )
        return httpx.Response(200, content=data)

    settings = Settings(data_dir=tmp_path, mineru_url=BASE, mineru_api_key="test-key")
    runtime = Runtime(settings, Assets(settings), None)
    runtime.mineru.transport = httpx.MockTransport(respond)

    def docker():
        pytest.fail("Remote input parsing should have no Docker dependency")

    monkeypatch.setattr(runtime, "require_docker", docker)
    target = tmp_path / "normalized"
    manifest = runtime.parse("session", {"ext": ".pdf", "name": "产品.pdf"}, SOURCE, target)
    assert manifest["status"] == "ready" and manifest["parser"] == "mineru"
    assert manifest["pages"] == ["page-3.md"]
    assert manifest["images"] == ["figure-1.jpg"]
    assert "16 小时" in (target / "page-3.md").read_text()
    assert '(figure-1.jpg "图注")' in (target / "source.md").read_text()
    assert (target / "figure-1.jpg").read_bytes() == FIGURE
    assert not (tmp_path / "escape").exists()
    assert requests == [
        "POST /v1/tasks",
        "PUT /v1/tasks/job_1/uploads/file-1",
        "GET /v1/tasks/job_1",
        "GET /v1/files/file-1/content",
    ]
    asset = "assets/" + "c" * 32 + "/figure-1.jpg"
    output = deliver("detail", f"# 标题\n\n![图]({asset})".encode(), {asset: FIGURE}, None)
    assert b"data:image/jpeg;base64," in output[0][2]


def test_cross_origin_provider_links_are_rejected(tmp_path):
    def respond(request):
        assert request.method == "POST" and request.url.host == "mineru.invalid"
        return httpx.Response(
            202,
            json={
                "task_id": "job_1",
                "files": [
                    {
                        "file_id": "file-1",
                        "status": "waiting-file",
                        "upload": {"url": "https://other.invalid/v1/tasks/job_1/uploads/file-1"},
                    }
                ],
            },
        )

    mineru = MinerU(BASE, "test-key", transport=httpx.MockTransport(respond))
    with pytest.raises(Problem, match="超出已配置的服务范围") as raised:
        mineru.parse("product.pdf", SOURCE, tmp_path / "normalized")
    assert raised.value.code == 503


@pytest.mark.parametrize("status,app_status", [(401, 503), (415, 422), (503, 503)])
def test_provider_http_error_is_safe(tmp_path, status, app_status):
    mineru = MinerU(
        BASE,
        "test-key",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(status, text="sensitive provider internals")
        ),
    )
    with pytest.raises(Problem) as raised:
        mineru.parse("product.pdf", SOURCE, tmp_path / "normalized")
    assert raised.value.code == app_status
    assert "sensitive" not in raised.value.message
