/* DeployKit 前端 · 核心：令牌/构建号、全局状态、接口请求、提示、轮询 */
const TOKEN = "__TOKEN__";
const SERVER_BUILD = Number("__BUILD__") || 0;
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

let logSeq = 0;
let lastState = null;
let authMode = "key";
let profilesSig = "";
let deployersSig = "";
let selectedVersions = {};
let containersSig = "";
let selectedContainers = new Set();
let batchSig = "";
let lastAuditAt = null;
let activeJobId = null;
let notifiedJobId = null;
let connecting = false;
let pickingKey = false;
let pollTimer = null;

/* ---------------- API ---------------- */
async function api(path, body) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Token": TOKEN },
    body: JSON.stringify(body || {}),
  });
  let data = null;
  try { data = await res.json(); } catch (e) { /* ignore */ }
  if (res.status === 404 || (data && data.error === "not found")) {
    throw new Error("服务端版本过旧，请关闭并重新启动 DeployKit GUI 后重试");
  }
  if (!res.ok || !data || data.ok === false) {
    throw new Error((data && data.error) || ("请求失败: HTTP " + res.status));
  }
  return data;
}

function toast(msg, kind = "info") {
  const box = $("toasts");
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 320); }, 4200);
}

/* ---------------- 轮询 ---------------- */
async function refresh() {
  try {
    const res = await fetch("/api/state?since=" + logSeq);
    if (!res.ok) return;
    const st = await res.json();
    render(st);
  } catch (e) { /* 服务退出时静默 */ }
}
async function poll() {
  await refresh();
  pollTimer = setTimeout(poll, 450);
}
