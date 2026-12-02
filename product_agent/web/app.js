"use strict";

const $ = (id) => document.getElementById(id);
const kinds = { detail: "产品详情页", training: "培训资料" };
const stages = { queued: "排队中…", parsing: "正在解析资料…", generating: "正在生成成品…" };
const sourceStatus = { pending: "待解析", parsing: "解析中", ready: "已就绪", warning: "部分解析", failed: "解析失败" };
let sid = null;
let current = null;
let pending = false;
let poll = null;
let lastMessages = "";
let dialogAction;
let skillSelection = 0;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function control(text, action) {
  const button = element("button", text);
  button.type = "button";
  button.addEventListener("click", action);
  return button;
}

function showMessage(id, message) {
  $(id).textContent = message || "";
  $(id).hidden = !message;
}

async function api(path, method = "GET", body) {
  const options = { method, headers: { "X-Product-Console": "1" } };
  if (body instanceof FormData) {
    options.body = body;
  } else if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api" + path, options);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const error = new Error(data.detail || "请求失败，请稍后重试。");
    error.status = response.status;
    throw error;
  }
  return response.json();
}

async function showShell(user) {
  $("login-view").hidden = true;
  $("shell").hidden = false;
  $("account-name").textContent = user.username;
  $("admin-link").hidden = user.role !== "admin";
  if (location.pathname === "/admin" && user.role !== "admin") {
    location.replace("/");
    return;
  }
  if (location.pathname === "/admin") {
    $("admin-view").hidden = false;
    selectPanel("skills");
    await loadAdmin();
  } else {
    $("workspace").hidden = false;
    await loadSessions(true);
  }
}

async function loadSessions(restore = false) {
  const sessions = await api("/sessions");
  if (restore) {
    const saved = sessionStorage.getItem("product-agent-thread");
    const initial = sessions.find((session) => session.id === saved)
      || sessions.find((session) => !session.archived);
    if (initial) await openSession(initial.id);
  }
  const active = sessions.filter((session) => !session.archived);
  const archived = sessions.filter((session) => session.archived);
  const entries = [];
  for (const group of [active, archived]) {
    if (group === archived && archived.length) entries.push(element("div", "已归档", "archived-list"));
    for (const session of group) {
      const button = control(session.title, () => runUI(async () => {
        if (location.pathname === "/admin") {
          sessionStorage.setItem("product-agent-thread", session.id);
          location.assign("/");
          return;
        }
        await openSession(session.id);
        await loadSessions();
      }));
      button.className = "session-entry";
      button.title = session.title;
      if (session.id === sid) button.setAttribute("aria-current", "true");
      entries.push(button);
    }
  }
  $("session-list").replaceChildren(...entries);
}

async function createSession() {
  const session = await api("/sessions", "POST");
  if (location.pathname === "/admin") {
    sessionStorage.setItem("product-agent-thread", session.id);
    location.assign("/");
    return;
  }
  $("chat-text").value = "";
  await openSession(session.id);
  await loadSessions();
}

async function openSession(id) {
  if (sid !== id) {
    $("chat-text").value = "";
    lastMessages = "";
    current = null;
  }
  sid = id;
  sessionStorage.setItem("product-agent-thread", id);
  showMessage("notice", "");
  await refresh(id);
}

async function refresh(id = sid) {
  if (!id) return;
  const data = await api("/sessions/" + id);
  if (id !== sid) return;
  current = data;
  renderSession(data);
  clearTimeout(poll);
  if (data.run?.state === "running") {
    poll = setTimeout(() => runUI(async () => {
      if (id !== sid) return;
      await refresh(id);
      if (current?.run?.state !== "running") await loadSessions();
    }), 800);
  }
}

function renderSession(data) {
  const running = data.run?.state === "running";
  const locked = running || data.archived || pending;
  const useful = data.sources.some((file) => ["ready", "warning"].includes(file.status));
  const warned = data.sources.some((file) => ["warning", "failed"].includes(file.status));
  $("session-title").textContent = data.title;
  $("session-kind").textContent = kinds[data.kind] || "";
  $("session-kind").hidden = !data.kind;
  $("session-actions").hidden = false;
  $("archive-session").textContent = data.archived ? "恢复会话" : "归档";
  $("archive-session").disabled = running;
  $("empty-chat").hidden = Boolean(data.messages.length || data.sources.length);
  $("chat-text").disabled = locked;
  $("send").disabled = locked;
  $("upload").disabled = locked;
  $("empty-upload").disabled = locked;
  $("choices").hidden = locked || !useful || Boolean(data.kind);
  $("retry").hidden = !["failed", "interrupted"].includes(data.run?.state);
  $("accept-partial").hidden = !(useful && warned && data.kind && data.run?.state === "input_required");
  $("run-options").hidden = locked || ($("retry").hidden && $("accept-partial").hidden);
  showMessage("run-status", data.archived ? "此会话已归档。" : running ? stages[data.run.stage] : "");

  const signature = data.id + ":" + data.messages.map((msg) => msg.seq).join(",");
  if (lastMessages !== signature) {
    lastMessages = signature;
    const messages = data.messages.map((msg) => {
      const card = element("article", null, "message " + msg.role);
      card.append(element("p", msg.role === "user" ? "你" : "内容助手", "author"),
        element("p", msg.text, "text"));
      return card;
    });
    $("messages").replaceChildren(...messages);
    $("conversation").scrollTop = $("conversation").scrollHeight;
  }

  const sources = data.sources.map((file) => {
    const card = element("div", null, "item");
    card.append(element("strong", file.name), element("span", sourceStatus[file.status], "muted"));
    if (file.note) card.append(element("span", file.note));
    return card;
  });
  $("source-list").replaceChildren(...(sources.length ? sources : [element("p", "尚未上传资料", "muted")]));
  const outputs = data.outputs.map((file) => {
    const card = element("div", null, "item");
    const label = element("strong", file.name);
    const actions = element("div", null, "row");
    const anchor = element("a", "下载");
    anchor.href = "/api/files/" + file.id;
    anchor.download = file.name;
    anchor.setAttribute("aria-label", "下载 " + file.name);
    if (file.media === "text/html") {
      actions.append(control("预览", () => {
        $("preview-frame").src = "/api/files/" + file.id + "/preview";
        $("preview-dialog").showModal();
      }));
    }
    actions.append(anchor);
    card.append(label, actions);
    return card;
  });
  $("output-list").replaceChildren(...(outputs.length ? outputs : [element("p", "尚未生成文件", "muted")]));
}

async function ensureSession() {
  if (!sid) await createSession();
  return sid;
}

async function runUI(action, notice = "notice") {
  showMessage(notice, "");
  try {
    await action();
  } catch (error) {
    if (error.status === 401 && notice !== "login-error") {
      location.reload();
      return;
    }
    showMessage(notice, error.message);
  }
}

async function startTurn(body) {
  if (pending) return;
  pending = true;
  try {
    const id = await ensureSession();
    await api("/sessions/" + id + "/turns", "POST", body);
    if (sid === id && body.text) $("chat-text").value = "";
    await refresh(id);
    await loadSessions();
  } finally {
    pending = false;
    if (current) renderSession(current);
  }
}

function openDialog(title, value, action, password = false) {
  $("dialog-title").textContent = title;
  const input = $("dialog-input");
  input.type = password ? "password" : "text";
  input.minLength = password ? 12 : 1;
  input.maxLength = password ? 128 : 100;
  input.value = value;
  dialogAction = action;
  $("dialog").showModal();
  input.select();
}

function selectPanel(panel) {
  for (const button of $("admin-tabs").querySelectorAll("button")) {
    button.setAttribute("aria-current", button.dataset.panel === panel ? "true" : "false");
    $("panel-" + button.dataset.panel).hidden = button.dataset.panel !== panel;
  }
}

async function loadAdmin() {
  const data = await api("/admin/config");
  $("restart-notice").hidden = !data.restart_required;
  $("mcp-text").value = data.mcp;
  $("instructions-text").value = data.instructions;
  $("model-id").value = data.model.model || "";
  $("model-url").value = data.model.base_url || "";
  $("model-key").value = "";
  $("key-status").textContent = data.model.key_set ? "凭据已设置" : "尚未设置凭据";
  showMessage("mcp-status", data.mcp_unavailable.length
    ? "当前运行中不可用的 MCP 服务：" + data.mcp_unavailable.join("、") : "");
  $("skill-list").replaceChildren(...data.skills.map((skill) => {
    const row = element("div", null, "skill-entry");
    const info = element("div");
    info.append(element("strong", skill.name), element("p", skill.description, "muted"));
    row.append(info, control("查看与编辑", () => runUI(async () => {
      const selection = ++skillSelection;
      $("skill-form").hidden = true;
      const source = await api("/admin/skills/" + encodeURIComponent(skill.name));
      if (selection === skillSelection) openSkill(source);
    }, "admin-notice")));
    return row;
  }));
  await loadUsers();
}

async function loadUsers() {
  const users = await api("/admin/users");
  $("user-list").replaceChildren(...users.map((user) => {
    const row = element("div", null, "user-entry");
    const description = user.username + " · " + (user.role === "admin" ? "管理员" : "员工")
      + " · " + (user.enabled ? "已启用" : "已禁用");
    const actions = element("div", null, "row");
    actions.append(control("重置密码", () => openDialog("重置 " + user.username + " 的密码", "",
      (password) => saveUser(user.username, { password }), true)));
    if (user.username !== $("account-name").textContent) {
      actions.append(control(user.enabled ? "禁用" : "启用", () => runUI(
        () => saveUser(user.username, { enabled: !user.enabled }), "admin-notice")));
    }
    row.append(element("span", description), actions);
    return row;
  }));
}

async function saveUser(username, value) {
  await api("/admin/users/" + encodeURIComponent(username), "PATCH", value);
  await loadUsers();
  showMessage("admin-notice", "账号已更新。");
}

function openSkill(skill) {
  $("skill-form").hidden = false;
  $("skill-name").value = skill?.name || "";
  $("skill-name").readOnly = Boolean(skill);
  $("skill-text").value = skill?.text || "---\nname: \ndescription: \n---\n# 技能说明\n";
  $("skill-files").textContent = skill ? "文件：" + skill.files.join("、") : "";
  (skill ? $("skill-text") : $("skill-name")).focus();
}

function bindForm(id, handler, notice = "admin-notice") {
  $(id).addEventListener("submit", (event) => {
    event.preventDefault();
    runUI(handler, notice);
  });
}

bindForm("login-form", async () => {
  const data = Object.fromEntries(new FormData($("login-form")));
  await api("/login", "POST", data);
  $("login-form").reset();
  await showShell(await api("/me"));
}, "login-error");

bindForm("chat-form", async () => {
  const text = $("chat-text").value.trim();
  if (text) await startTurn({ text });
}, "notice");

$("chat-text").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("chat-form").requestSubmit();
  }
});

$("new-session").addEventListener("click", () => runUI(createSession));
$("logout").addEventListener("click", () => runUI(async () => {
  await api("/logout", "POST");
  sessionStorage.removeItem("product-agent-thread");
  location.reload();
}));
$("rename-session").addEventListener("click", () => openDialog("重命名会话", current.title,
  async (title) => {
    await api("/sessions/" + sid, "PATCH", { title });
    await refresh();
    await loadSessions();
  }));
$("archive-session").addEventListener("click", () => runUI(async () => {
  await api("/sessions/" + sid, "PATCH", { archived: !current.archived });
  await refresh();
  await loadSessions();
}));
$("dialog-cancel").addEventListener("click", () => $("dialog").close());
$("dialog-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const value = $("dialog-input").value;
  $("dialog").close();
  runUI(() => dialogAction(value), location.pathname === "/admin" ? "admin-notice" : "notice");
});
$("close-preview").addEventListener("click", () => $("preview-dialog").close());
$("preview-dialog").addEventListener("close", () => $("preview-frame").removeAttribute("src"));

for (const id of ["upload", "empty-upload"]) {
  $(id).addEventListener("click", () => $("uploads").click());
}
$("uploads").addEventListener("change", () => runUI(async () => {
  const files = Array.from($("uploads").files);
  $("uploads").value = "";
  if (!files.length || pending) return;
  if (files.length > 10) throw new Error("每次最多上传 10 份文件。");
  pending = true;
  try {
    const id = await ensureSession();
    const data = new FormData();
    for (const file of files) data.append("files", file);
    showMessage("run-status", "正在上传资料…");
    $("upload").disabled = true;
    $("empty-upload").disabled = true;
    const request = new XMLHttpRequest();
    request.upload.addEventListener("progress", (event) => {
      if (id === sid && event.lengthComputable) {
        showMessage("run-status", "正在上传资料… " + Math.round(event.loaded * 100 / event.total) + "%");
      }
    });
    await new Promise((resolve, reject) => {
      request.open("POST", "/api/sessions/" + id + "/uploads");
      request.setRequestHeader("X-Product-Console", "1");
      request.responseType = "json";
      request.onload = () => {
        if (request.status === 202) resolve();
        else reject(Object.assign(new Error(request.response?.detail || "资料上传失败。"),
          { status: request.status }));
      };
      request.onerror = () => reject(new Error("资料上传失败，请检查网络后重试。"));
      request.send(data);
    });
    await refresh(id);
    await loadSessions();
  } finally {
    pending = false;
    if (current) renderSession(current);
  }
}));

for (const button of $("choices").querySelectorAll("button")) {
  button.addEventListener("click", () => runUI(() => startTurn({
    kind: button.dataset.kind, text: $("chat-text").value.trim()
  })));
}
$("accept-partial").addEventListener("click", () => runUI(
  () => startTurn({ accept_partial: true, text: "用已解析资料继续" })));
$("retry").addEventListener("click", () => runUI(() => startTurn({ retry: true })));

for (const button of $("admin-tabs").querySelectorAll("button")) {
  button.addEventListener("click", () => selectPanel(button.dataset.panel));
}
$("new-skill").addEventListener("click", () => {
  skillSelection += 1;
  openSkill();
});
bindForm("skill-form", async () => {
  const name = $("skill-name").value.trim();
  const text = $("skill-text").value;
  const selection = ++skillSelection;
  await api("/admin/skills/" + encodeURIComponent(name) + "/text", "PUT", { text });
  await loadAdmin();
  const saved = await api("/admin/skills/" + encodeURIComponent(name));
  if (selection === skillSelection) openSkill(saved);
  showMessage("admin-notice", "技能已保存。");
});
bindForm("skill-zip-form", async () => {
  const data = new FormData();
  data.append("file", $("zip-file").files[0]);
  await api("/admin/skills/" + encodeURIComponent($("zip-name").value.trim()), "PUT", data);
  $("skill-zip-form").reset();
  await loadAdmin();
  showMessage("admin-notice", "技能包已保存。");
});
bindForm("mcp-form", async () => {
  await api("/admin/mcp", "PUT", { text: $("mcp-text").value });
  $("restart-notice").hidden = false;
  showMessage("admin-notice", "MCP 配置已保存。");
});
bindForm("instructions-form", async () => {
  await api("/admin/instructions", "PUT", { text: $("instructions-text").value });
  $("restart-notice").hidden = false;
  showMessage("admin-notice", "指令已保存。");
});
bindForm("model-form", async () => {
  await api("/admin/model", "PUT", { model: $("model-id").value.trim(),
    base_url: $("model-url").value.trim() || null, api_key: $("model-key").value });
  $("restart-notice").hidden = false;
  $("model-key").value = "";
  $("key-status").textContent = "凭据已设置";
  showMessage("admin-notice", "模型配置已保存。");
});
bindForm("user-form", async () => {
  await api("/admin/users", "POST", { username: $("new-username").value.trim(),
    password: $("new-password").value });
  $("user-form").reset();
  await loadUsers();
  showMessage("admin-notice", "员工账号已创建。");
});

(async () => {
  try {
    await showShell(await api("/me"));
  } catch (error) {
    if (error.status !== 401) showMessage("login-error", error.message);
    $("login-view").hidden = false;
  }
})();
