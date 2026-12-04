"""Run both roles against a fresh live deployment with a real headed Google Chrome.

Usage: PRODUCT_AGENT_QA_ADMIN_PASSWORD=... uv run --with playwright python
       tests/headed_acceptance.py --admin qa-admin --url http://127.0.0.1:8780
"""

import argparse
import io
import os
import re
import secrets
import zipfile
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def login(page, username, password):
    page.get_by_label("账号", exact=True).fill(username)
    page.get_by_label("密码", exact=True).fill(password)
    page.get_by_role("button", name="登录", exact=True).click()


def admin_flow(page, base, username, password, suffix, employees):
    page.goto(base + "/admin")
    login(page, username, password)
    expect(page.get_by_role("heading", name="管理配置")).to_be_visible()

    page.get_by_role("button", name="新增技能").click()
    skill = "qa-skill-" + suffix
    text = f"---\nname: {skill}\ndescription: Chrome 验收技能\n---\n# 回归验收\n"
    page.get_by_label("技能名称", exact=True).fill(skill)
    page.get_by_label("SKILL.md", exact=True).fill(text)
    page.get_by_role("button", name="保存技能").click()
    expect(page.get_by_text(skill, exact=True)).to_be_visible()
    expect(page.get_by_text("技能已保存。", exact=True)).to_be_visible()
    expect(page.get_by_label("SKILL.md", exact=True)).to_have_value(text)
    entry = page.locator(".skill-entry").filter(has_text=skill)
    with page.expect_response(lambda response: response.url.endswith("/skills/" + skill)):
        entry.get_by_role("button", name="查看与编辑").click()
    amended = text + "\n核对规格与来源。\n"
    page.get_by_label("SKILL.md", exact=True).fill(amended)
    page.get_by_role("button", name="保存技能").click()
    expect(page.get_by_text("技能已保存。", exact=True)).to_be_visible()
    expect(page.get_by_label("SKILL.md", exact=True)).to_have_value(amended)

    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("SKILL.md", amended)
        archive.writestr("scripts/check.py", "print('ok')\n")
    page.get_by_label("ZIP 文件", exact=True).set_input_files(
        {"name": "skill.zip", "mimeType": "application/zip", "buffer": bundle.getvalue()}
    )
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="导入技能包").click()
    expect(page.get_by_text(f"技能「{skill}」已替换。", exact=True)).to_be_visible()
    entry.get_by_role("button", name="查看与编辑").click()
    expect(page.get_by_text("文件：SKILL.md、scripts/check.py", exact=True)).to_be_visible()

    delete = entry.get_by_role("button", name=f"删除技能 {skill}")
    page.once("dialog", lambda dialog: dialog.dismiss())
    delete.click()
    expect(entry).to_be_visible()
    page.once("dialog", lambda dialog: dialog.accept())
    delete.click()
    expect(page.get_by_text(f"技能「{skill}」已删除。", exact=True)).to_be_visible()
    expect(page.locator("#restart-notice")).to_be_visible()
    expect(entry).to_have_count(0)
    expect(page.get_by_label("SKILL.md", exact=True)).to_be_hidden()
    page.reload()
    expect(page.get_by_text("product-detail", exact=True)).to_be_visible()
    expect(entry).to_have_count(0)
    for name in ("product-detail", "staff-training"):
        expect(page.get_by_role("button", name=f"删除技能 {name}")).to_have_count(0)

    page.get_by_role("button", name="MCP", exact=True).click()
    editor = page.get_by_label("MCP TOML", exact=True)
    original = editor.input_value()
    mcp = (
        original + f'\n[servers.qa_{suffix}]\nurl = "https://example.invalid/mcp"\n'
        'include_tools = ["search"]\n'
    )
    editor.fill(mcp)
    page.get_by_role("button", name="保存 MCP").click()
    expect(page.get_by_text("MCP 配置已保存。", exact=True)).to_be_visible()
    page.reload()
    page.get_by_role("button", name="MCP", exact=True).click()
    expect(editor).to_have_value(mcp)
    amended_mcp = mcp.replace('include_tools = ["search"]', 'include_tools = ["lookup"]')
    editor.fill(amended_mcp)
    page.get_by_role("button", name="保存 MCP").click()
    expect(page.get_by_text("MCP 配置已保存。", exact=True)).to_be_visible()
    page.reload()
    page.get_by_role("button", name="MCP", exact=True).click()
    expect(editor).to_have_value(amended_mcp)
    expect(page.get_by_text("配置已保存。请手动重启应用以生效。", exact=True)).to_be_visible()
    editor.fill(original)
    page.get_by_role("button", name="保存 MCP").click()
    expect(page.get_by_text("MCP 配置已保存。", exact=True)).to_be_visible()
    page.get_by_role("button", name="模型", exact=True).click()
    expect(page.get_by_label("模型 ID")).to_have_value("openai:deepseek-flash")
    expect(page.get_by_label("API Key")).to_have_value("")
    expect(page.get_by_text("凭据已设置", exact=True)).to_be_visible()

    page.get_by_role("button", name="员工账号", exact=True).click()
    for employee, employee_password in employees:
        page.get_by_label("员工账号", exact=True).fill(employee)
        page.get_by_label("初始密码", exact=True).fill(employee_password)
        page.get_by_role("button", name="创建账号").click()
        expect(page.get_by_text(f"{employee} · 员工 · 已启用", exact=True)).to_be_visible()


def employee_flow(page, base, employee):
    page.goto(base)
    login(page, *employee)
    expect(page.get_by_role("heading", name="上传产品定义资料")).to_be_visible()
    expect(page.get_by_role("link", name="管理配置")).to_be_hidden()
    page.locator("#uploads").set_input_files(
        {
            "name": "公开产品定义.txt",
            "mimeType": "text/plain",
            "buffer": (
                "# 星芽台灯公开产品定义\n所有本文件内容均可对外公开。\n"
                "星芽台灯为家庭桌面照明使用，支持三档亮度，续航 16 小时（低亮度）。\n"
                "内置 USB-C 充电口。按一次电源键切换亮度，长按两秒关灯。\n"
                "仅适用于室内干燥环境。包装包含台灯、充电线和说明书。\n"
            ).encode(),
        }
    )
    expect(page.get_by_text("请选择本次要生成的内容", exact=False)).to_be_visible(timeout=60_000)
    page.get_by_role("button", name="产品详情页", exact=True).click()
    expect(page.get_by_text("产品详情页.html", exact=True)).to_be_visible(timeout=500_000)
    page.get_by_role("button", name="预览", exact=True).click()
    expect(
        page.frame_locator("#preview-frame").get_by_text(re.compile(r"16\s*小时")).first
    ).to_be_visible()
    page.get_by_role("button", name="关闭", exact=True).click()
    with page.expect_download() as detail:
        page.get_by_role("link", name="下载 产品详情页.html").click()
    assert "星芽" in detail.value.path().read_text()
    page.get_by_label("消息", exact=True).fill("请生成培训资料，给运营和客服，包含练习与答案。")
    page.get_by_role("button", name="发送", exact=True).click()
    expect(page.get_by_text("运营与客服培训资料.docx", exact=True)).to_be_visible(timeout=500_000)
    with page.expect_download() as training:
        page.get_by_role("link", name="下载 运营与客服培训资料.docx").click()
    with zipfile.ZipFile(training.value.path()) as archive:
        assert "星芽" in archive.read("word/document.xml").decode()
    page.reload()
    expect(page.get_by_text("运营与客服培训资料.docx", exact=True)).to_be_visible()
    page.get_by_role("button", name="重命名", exact=True).click()
    page.get_by_label("新名称", exact=True).fill("星芽台灯验收")
    page.get_by_role("button", name="确认", exact=True).click()
    expect(page.get_by_role("heading", name="星芽台灯验收", exact=True)).to_be_visible()
    page.get_by_role("button", name="归档", exact=True).click()
    expect(page.get_by_role("textbox", name="消息", exact=True)).to_be_disabled()
    page.get_by_role("button", name="恢复会话", exact=True).click()
    expect(page.get_by_role("textbox", name="消息", exact=True)).to_be_enabled()
    return page.get_by_role("link", name="下载 产品详情页.html").get_attribute("href")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8780")
    parser.add_argument("--admin", default="qa-admin")
    parser.add_argument("--chrome")
    args = parser.parse_args()
    base = args.url.rstrip("/")
    password = os.environ["PRODUCT_AGENT_QA_ADMIN_PASSWORD"]
    suffix = secrets.token_hex(3)
    employees = [
        (f"qa-{suffix}-one", secrets.token_urlsafe(15)),
        (f"qa-{suffix}-two", secrets.token_urlsafe(15)),
    ]
    with sync_playwright() as playwright:
        options = {"executable_path": args.chrome} if args.chrome else {"channel": "chrome"}
        with playwright.chromium.launch(headless=False, **options) as browser:
            admin = browser.new_page()
            admin_flow(admin, base, args.admin, password, suffix, employees)
            print(
                "Admin UI: skill view/add/edit/ZIP/delete, MCP view/add/edit/reload, model and accounts OK"
            )
            employee = browser.new_page()
            file_path = employee_flow(employee, base, employees[0])
            other = browser.new_page()
            other.goto(base)
            login(other, *employees[1])
            expect(other.get_by_role("heading", name="上传产品定义资料")).to_be_visible()
            origin = urlsplit(base)
            assert other.request.get(f"{origin.scheme}://{origin.netloc}{file_path}").status == 404
            assert other.request.get(base + "/api/admin/config").status == 403
            print("Employee UI: upload, selection, real HTML and Word, download and isolation OK")


if __name__ == "__main__":
    main()
