# 企业产品内容助手

员工上传产品定义、规格表或说明书，在聊天中选择要生成的内容。产品详情页交付可预览及离线打开的 HTML，运营与客服培训资料交付可编辑的 Word。两者均提供 Markdown 源稿，使用源图时额外提供带图片的 Markdown ZIP。会话可继续补充资料、修订和下载历史版本。

同一个 Deep Agents 流程支持 Web Console、A2A 1.0 和可选的飞书私聊与群聊。A2A 可以注册到现有 Nacos 3.3 Agent 目录。

## 本地启动

需要 Python 3.12 或 3.13、uv 和可访问 Docker daemon 的 Linux 主机。Docker 负责运行技能脚本和生成 Word，也提供基础解析。配置 MinerU 后，PDF、图片及 Office 文档由宿主转交内网 MinerU。

```bash
cp -n .env.example .env
chmod 600 .env
uv sync
docker build -t product-agent-sandbox:local sandbox
uv run product-agent create-admin admin
uv run product-agent serve
```

普通安装请在本机 `.env` 中填写 `DEEPSEEK_API_KEY`，或由部署环境注入。默认使用 `openai:deepseek-flash` 和 `https://api.deepseek.com`，即 DeepSeek V4.1 Flash。先打开 [Web Console](http://127.0.0.1:8780)，管理员在「管理配置 → 员工账号」创建账号，员工使用自己的账号上传资料。HTTP 服务提供 [Swagger](http://127.0.0.1:8780/docs) 和 [健康状态](http://127.0.0.1:8780/health)。

生产部署在公司 HTTPS 反向代理后，设置 `PRODUCT_AGENT_PUBLIC_URL` 和 `PRODUCT_AGENT_SECURE_COOKIE=true`。一个数据目录由一个服务进程使用。代理应允许所需上传大小和长任务连接。应用内发起生成后可关闭页面，重新打开同一会话可继续查看进度。进程退出时运行中的任务可在新进程启动后重试。

## 文档与管理

- 输入支持 PDF（含扫描页）、DOC/DOCX、XLS/XLSX、TXT、Markdown、CSV、PNG 与 JPEG。单文件最大 25 MiB，每批最多 10 份，每个会话最多 50 份。使用本地基础解析时，PDF 最多 150 页，Excel 最多 25 个工作表，每个工作表最多解析 1,000 行、60 列。超预算或部分解析会显示结果和原因，用户可决定是否使用已解析资料继续。
- 管理页可查看、新建和在线编辑 `SKILL.md`，或上传带脚本与素材的完整 skill ZIP。系统从包内 `SKILL.md` 的 `name` 读取技能名称。ZIP 可从根目录提供 `SKILL.md`，也可包含同名顶层目录。同名时，确认替换会用新包覆盖整个技能目录，旧包中未包含在新包里的脚本和素材会被移除。在线编辑只更新 `SKILL.md`。容器中的 skill 文件位于 `/workspace/skills/<name>/`，脚本可通过 `python` 或 `bash` 执行。额外系统依赖应加入沙箱镜像。
- 管理页可编辑 `instructions.md`、MCP TOML、模型 ID、Base URL 和只写 API key。全部设置持久化到 `data/config`，与技能改动一样在下次启动时加载。MCP 独立启用，配置 Streamable HTTP URL、允许使用的工具及可选请求头环境变量。服务器连接失败时在管理页显示，其他 MCP 或基本功能可继续使用。
- 管理员保存改动后，可在「管理配置 → 应用重启」确认重启，并查看服务恢复状态。由 systemd 用户服务托管时，在服务器环境中将 `PRODUCT_AGENT_RESTART_UNIT` 设为本应用的单元名称，例如 `product-content-agent.service`。页面会显示对应的 `systemctl --user restart product-content-agent.service` 命令。未设置该变量时，由部署方手动重启。
- 资料会经已配置的模型提供商处理。MCP 工具按配置享有网络访问，由部署方管理工具权限和用途。模型及 MCP 凭据由服务端读取，Docker 沙箱仅获得执行所需资料。
- 每个会话以不可猜测的会话 ID 分配独立容器和卷。不同员工的会话通过授权隔离，同一员工的不同会话也各有沙箱。脚本以非 root 在无网络容器中运行。宿主进程运行 Agent 和模型调用，读取容器生成的文件并保存交付物。
- 沙箱默认空闲 10 分钟自动停止，停止 3 天后自动删除容器及其工作卷。维护每 30 秒扫描一次，正在运行任务的会话受保护。保留时间可通过 `PRODUCT_AGENT_SANDBOX_RETENTION_SECONDS` 调整，设为 0 保留停止后的卷。卷回收不影响宿主保存的资料和历史成品，下次打开任务会按需重建沙箱并重新挂载所需资料。每个部署使用独立的 `PRODUCT_AGENT_SANDBOX_PREFIX`。
- 备份时先停止服务，保存 `PRODUCT_AGENT_DATA_DIR` 和宿主配置。数据目录含原件、解析素材、成品、会话、检查点与管理配置。需要保留旧会话在 graph 中的归档上下文时，同时保留以 `PRODUCT_AGENT_SANDBOX_PREFIX` 命名的 Docker 卷。归档操作保留历史文件。宿主资料保留与清理由部署方按企业要求安排。

中央管理门户从 Nacos 中实例的 A2A 运行地址取得源地址，并读取同源的 `/openapi.json` 来生成操作表单。实例同源提供 `/docs`（Swagger UI）和 `/web_console`（应用控制台）。在门户私有配置的 `web_apis` 中授权该实例的源地址，例如 `http://192.168.60.110:8780`，即可从实例行打开 Web API。

外部客户端调用 Swagger 中 **Agent customizations** 分组的接口时，使用 `Authorization: Bearer <token>`。部署方通过 `PRODUCT_AGENT_CUSTOMIZATIONS_TOKEN` 配置至少 32 个字符的令牌。若实例仅能由可信客户端访问，且门户已核验管理员权限，可在未配置令牌时设置 `PRODUCT_AGENT_CUSTOMIZATIONS_ALLOW_UNAUTHENTICATED=true`，允许门户直接调用。内置管理台使用管理员会话 Cookie，登录及写请求携带 `X-Product-Console: 1`。

| 方法和路径 | 请求或返回内容 |
| --- | --- |
| `GET /api/customizations` | `prompt`、`mcp`、`skills`、`model`、`restart_required` |
| `PUT /api/customizations/prompt` | JSON `{"text":"<instructions.md>"}` |
| `PUT /api/customizations/mcp` | JSON `{"text":"<MCP TOML>"}` |
| `PUT /api/customizations/model` | JSON `{"model":"openai:deepseek-flash","base_url":null,"api_key":"<key>"}`，API key 仅写入 |
| `PUT /api/customizations/skills/{name}` | multipart `file` 字段上传技能 ZIP |
| `GET /api/customizations/skills/{name}/text` | 读取现有 `SKILL.md` 的 `text` 和 `revision` |
| `PUT /api/customizations/skills/{name}/text` | 提交 `{text, revision}`，只更新 `SKILL.md`。版本冲突返回 HTTP 409 |
| `DELETE /api/customizations/prompt` 或 `DELETE /api/customizations/mcp` | 清空指令或 MCP 配置 |
| `DELETE /api/customizations/skills/{name}` | 删除自定义技能 |

`/admin/customizations` 也接受相同的子路径和请求格式。写入后可通过管理台重启。各实例使用各自的 `PRODUCT_AGENT_DATA_DIR` 存储可写配置。此应用支持 Streamable HTTP，并要求设置 `include_tools`。

MCP 配置示例

```toml
[servers.knowledge]
url = "https://mcp.example.com/mcp"
include_tools = ["search"]
headers_env = { Authorization = "PRODUCT_AGENT_MCP_KNOWLEDGE_AUTH" }
```

将实际授权头（如 `Bearer …`）写入宿主环境变量或本机 `.env`。`headers_env` 使用 `PRODUCT_AGENT_MCP_` 专用环境变量，便于区分模型及其他服务凭据。

## 内网 MinerU

在应用的本机 `.env` 写入 `MINERU_API_URL` 和 `MINERU_API_KEY` 后重启。宿主调用自建服务的 `/v1/tasks`，上传原件、轮询并下载 Markdown 和图片。使用内网地址时，资料走内网端点。应用仍保存原件和成品，Docker 继续负责技能脚本与输出。

默认 `PRODUCT_AGENT_MINERU_TIER=basic`，按服务支持调整为 `flash`、`standard` 或 `advanced`。默认等待 300 秒，可用 `PRODUCT_AGENT_MINERU_TIMEOUT_SECONDS` 调整。PDF、Office 与图片使用已配置的 MinerU，TXT、Markdown 和 CSV 用基础解析。有 OCR 结果但服务未返回插图时，PDF 源稿仍包含页码定位。Excel 图表以 MinerU 返回的数据表为准。远端失败会显示原因，便于补传或重试。

## A2A 与 Nacos

用 `PRODUCT_AGENT_A2A_TOKENS` 设置 JSON 对象，键为调用方 ID，值为该调用方的独立令牌。JSON-RPC 使用 `/a2a`，接口及版本见 `/.well-known/agent-card.json`。以下示例需要已配置的 `A2A_TOKEN`，并有一份公开可用的 `产品定义.txt`，需要安装 curl 和 jq。

```bash
BASE=http://127.0.0.1:8780
FILE_ID=$(curl -fsS -H "Authorization: Bearer $A2A_TOKEN" \
  -F 'file=@产品定义.txt' "$BASE/api/a2a/uploads" | jq -r .id)

jq -n --arg id "$FILE_ID" '{
  jsonrpc:"2.0",id:1,method:"SendMessage",params:{
    message:{messageId:"document-upload",role:"ROLE_USER",
      parts:[{text:"请处理这份产品定义"}],
      metadata:{"urn:product-content-agent:uploads:v1":{fileIds:[$id]}}}
  }
}' | curl -fsS -H "Authorization: Bearer $A2A_TOKEN" -H 'A2A-Version: 1.0' \
  -H 'Content-Type: application/json' --data-binary @- "$BASE/a2a"
```

在 `TASK_STATE_INPUT_REQUIRED` 时，把返回的 `result.task.id` 和 `result.task.contextId` 放在下一条 `message.taskId` 和 `message.contextId`；保持相同令牌，换一个 `messageId`，文本填写「产品详情页」或「培训资料」。也可在附件元数据直接给出 `kind: "detail"` 或 `kind: "training"`。部分资料解析失败时，确认使用已解析资料可设置 `acceptPartial: true`。`TASK_STATE_COMPLETED` 返回成品的 `artifacts[].parts[].url`，下载使用同一 Bearer 令牌。可用 `GetTask` 查询任务，或使用 A2A 的流式及非阻塞模式。

启用 Nacos 时配置 `PRODUCT_AGENT_A2A_URL`、`PRODUCT_AGENT_NACOS_URL`、命名空间、注册账号及密码。`PRODUCT_AGENT_A2A_NAME` 默认为 `product-listing-and-staff-training-agent`，对应的 Nacos 运行时服务名为 `rad-product-listing-and-staff-training-agent-a2a`。调用方须能访问 `A2A_URL`。定义、实例、心跳和正常注销由应用维护。修改已发布的 Card 时提高 `PRODUCT_AGENT_A2A_VERSION`。

**当前部署限制。** `PRODUCT_AGENT_A2A_URL` 同时用于生成 Agent Card 的接口 URL、文档 URL 和 Nacos 运行端点。第一个副本发布定义后，另一个使用不同地址的同名同版本副本会因 Card 内容不同而无法注册。当前要让多个副本各自注册并接受 Portal 管理，请使用不同的 `PRODUCT_AGENT_A2A_NAME`，并为每个副本分配独立的 origin 和 `PRODUCT_AGENT_DATA_DIR`。若要让副本共享同一名称和版本，应用需要让 Card 使用共享的稳定地址，并为各副本单独登记运行端点。

## 飞书私聊与群聊

在本机 `.env` 设置 `PRODUCT_AGENT_FEISHU_APP_ID` 和 `PRODUCT_AGENT_FEISHU_APP_SECRET` 后启动服务。应用由飞书官方 SDK 主动连接飞书，使用 `GET /health` 的 `feishu.connected` 检查连接。如果需要限定租户，可设置 `PRODUCT_AGENT_FEISHU_TENANT_KEY`。

配置 `PRODUCT_AGENT_PREPROCESSOR_API_URL`（例如 `http://192.168.60.110:8000`）和该服务的用户密钥 `BRFP_API_KEY` 后，每条飞书消息的附件会提交到同一个预处理任务，同时支持 PPT、PPTX 和 ZIP。ZIP 原件直接提交给预处理服务，服务解压并保留包内目录，再按文件解析。ZIP 仍计作一份飞书附件，单份上传上限为 25 MiB，解压后的文件数量和大小受预处理服务限制。加密或损坏的 ZIP 会显示解压失败，包内个别文件解析失败时可使用其余资料。任务默认最多等待 1,800 秒，可通过 `PRODUCT_AGENT_PREPROCESSOR_TIMEOUT_SECONDS` 调整。智能体先读每批资料的 `wiki-index.md` 和相关 `.brief.md`，再从 `.export.md`、表格和图片核实事实。

可在上传附件时一起发送「请分析这些文件中的内容，看能否形成一个产品」，或在资料上传后发送「生成产品分析报告」。应用向原会话发送 HTML 和 Markdown 报告。部分文件处理失败时，产品分析报告使用可用资料并说明缺口。如果服务暂不可用，已保存的附件可在同一会话再次发送生成要求后处理。

机器人会在原私聊或群话题更新一张处理进度卡片。卡片显示资料下载、解析和索引核验、报告撰写及文件发送等实际步骤，耗时较长时会继续更新用时。需要选择交付物或补充资料时，卡片会标明等待状态，具体要求由机器人另行回复。

在飞书开放平台启用机器人，在「事件与回调」选择「使用长连接接收事件」，添加「接收消息 v2.0」（`im.message.receive_v1`）。开通获取机器人私聊消息（`im:message.p2p_msg:readonly`）、以应用身份发消息（`im:message:send_as_bot`）及获取与上传图片或文件资源（`im:resource`）权限。发布应用版本并将使用者纳入可用范围。员工可以在私聊上传资料，选择产品详情页或培训资料，并接收生成的文件。私聊会话按飞书租户与用户隔离。

在私聊单独发送 `/new`，后续消息和上传会进入新会话。原会话的资料和产出保留，已提交的任务会继续执行，完成后仍通过原私聊发送结果。

群聊还需为应用开通「接收群聊中 @ 机器人消息事件」（`im:message.group_at_msg:readonly`），发布版本后将机器人加入群。在群里 @ 机器人并带上文字或资料，机器人会在该消息的话题内回复和交付文件。每个话题使用独立于私聊和其他话题的会话。在群里发一条新消息并 @ 机器人即可开启新话题。只有群聊 @ 权限时，飞书可能只推送带 @ 的消息。可在同一话题中继续 @ 机器人，或在含 @ 的富文本消息里附上资料。若应用另有接收群消息的权限，已开启话题内的后续消息也可以直接处理。

机器人会为收到的消息或附件添加「已收」表情。要启用表情，请开通 `im:message.reactions:write_only`。调用模型后，回复会附上本次输入、输出和缓存命中的 token 数。使用官方 DeepSeek Flash 接口时，费用按官方闲时与高峰价显示人民币估算区间。

如果桌面端「+」将文件单独发送到群里，请在该文件消息上点击「回复」，在回复中 @ 机器人并说明需求，例如「请分析这个 ZIP 并生成产品报告」。机器人会读取被直接回复的文件，在该文件的话题中返回进度和成品。应用须有权通过飞书「获取指定消息的内容」接口读取该群的文件消息。

## 验证

```bash
uv run python -m pytest -q
uv run ruff check product_agent sandbox tests
node --check product_agent/web/app.js
PRODUCT_AGENT_TEST_DOCKER=1 uv run python -m pytest -q tests/test_docker_lifecycle.py
```

合约测试覆盖两类交付、文件与会话隔离、管理员配置读写及重启标记、A2A 任务续接和独立调用者权限。真实浏览器验收应启动带 Docker 和模型的应用，再用两个浏览器上下文测试管理员与员工。如需以 Chrome 有界面模式重复这些操作，使用 [有界面验收脚本](tests/headed_acceptance.py)，并使用独立测试数据目录启动服务。

Web 管理 API 使用登录返回的同源会话 Cookie。直接调用写接口时加上 `X-Product-Console: 1`，应用会检查登录状态及管理员角色。

在有桌面的测试主机运行有界面 Chrome 验收。先创建 `qa-admin`，启动独立测试实例，再用环境变量或安全的交互方式传入测试密码。

```bash
PRODUCT_AGENT_DATA_DIR=/tmp/product-agent-qa uv run product-agent create-admin qa-admin
PRODUCT_AGENT_DATA_DIR=/tmp/product-agent-qa uv run product-agent serve
# 在第二个终端执行，先为当前终端设置 PRODUCT_AGENT_QA_ADMIN_PASSWORD
uv run --with playwright python tests/headed_acceptance.py --admin qa-admin
```
