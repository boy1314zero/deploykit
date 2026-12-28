/* DeployKit 前端 · 交互：表单、连接、部署、容器、批量、加固、事件绑定 */
/* ---------------- 表单交互 ---------------- */
function setAuth(mode) {
  authMode = mode === "password" ? "password" : "key";
  document.querySelectorAll("#authSeg button").forEach((b) => b.classList.toggle("active", b.dataset.auth === authMode));
  $("keyRow").classList.toggle("hidden", authMode !== "key");
  $("pwdRow").classList.toggle("hidden", authMode !== "password");
  $("savePwdRow").classList.toggle("hidden", authMode !== "password" || !$("saveProfile").checked);
}

function fillFromProfile(p) {
  $("host").value = p.host;
  $("port").value = p.port;
  $("user").value = p.user;
  setAuth(p.auth);
  if (p.key_path) $("keyPath").value = p.key_path;
  $("password").value = "";
  $("password").placeholder = p.has_password ? "已保存密码（留空直接使用）" : "登录密码";
  $("profileName").value = p.name;
  $("saveProfile").checked = false;
  $("profileNameRow").classList.add("hidden");
  $("savePwdRow").classList.add("hidden");
}

async function onPickKey() {
  if (pickingKey) return;
  pickingKey = true;
  if (lastState) render(lastState);
  try {
    const data = await api("/api/pick-key", { current: $("keyPath").value.trim() });
    if (data.path) {
      $("keyPath").value = data.path;
      toast("已选择私钥: " + data.path, "ok");
    }
  } catch (e) {
    toast(e.message, "err");
  } finally {
    pickingKey = false;
    if (lastState) render(lastState);
  }
}

async function onConnect() {
  if (connecting) return;
  const payload = {
    host: $("host").value.trim(),
    port: parseInt($("port").value || "22", 10),
    user: $("user").value.trim() || "root",
    auth: authMode,
    key_path: $("keyPath").value.trim(),
    password: $("password").value || null,
    sudo_password: $("sudoPassword").value || null,
    save_profile: $("saveProfile").checked,
    profile_name: $("profileName").value.trim(),
    save_password: $("savePassword").checked,
  };
  if (!payload.host) { toast("请填写服务器地址", "warn"); return; }
  if (payload.auth === "password" && !payload.password) {
    // 允许使用已保存密码：仅当当前选中的配置与表单一致时放行
    const sel = $("profileSelect").value;
    const p = lastState && lastState.profiles.find((x) => x.name === sel);
    if (!(p && p.has_password && p.host === payload.host && p.user === payload.user)) {
      toast("请输入登录密码", "warn");
      return;
    }
  }
  connecting = true;
  if (lastState) render(lastState);
  try {
    await api("/api/connect", payload);
    toast("连接成功", "ok");
    $("password").value = "";
    $("saveProfile").checked = false;
    $("profileNameRow").classList.add("hidden");
    $("savePwdRow").classList.add("hidden");
  } catch (e) {
    toast(e.message, "err");
  } finally {
    connecting = false;
    await refresh();
  }
}

async function onDisconnect() {
  try { await api("/api/disconnect", {}); toast("已断开连接", "info"); }
  catch (e) { toast(e.message, "err"); }
  await refresh();
}

function checkedDeployerIds() {
  return [...$("deployerList").querySelectorAll("input:checked")].map((i) => i.value);
}

async function onDeploy() {
  const ids = checkedDeployerIds();
  if (!ids.length) { toast("请先勾选要部署的环境", "warn"); return; }
  const versions = {};
  $("deployerList").querySelectorAll("select.ver-select").forEach((s) => {
    versions[s.dataset.id] = s.value;
  });
  try {
    await api("/api/deploy", {
      ids,
      mirror: $("mirrorCn").checked ? "cn" : "none",
      node_major: versions.nodejs || "24",
      versions,
    });
    await refresh();
  } catch (e) { toast(e.message, "err"); }
}

async function onContainerDeploy() {
  if ($("ctrBulkMode").checked) {
    const text = $("ctrBulkText").value.trim();
    if (!text) { toast("请填写批量容器列表（每行一个容器）", "warn"); return; }
    try {
      await api("/api/containers/deploy-bulk", { text });
      toast("已开始批量部署容器", "info");
      await refresh();
    } catch (e) { toast(e.message, "err"); }
    return;
  }
  const payload = {
    name: $("ctrName").value.trim(),
    image: $("ctrImage").value.trim(),
    ports: $("ctrPorts").value.trim(),
    volumes: $("ctrVolumes").value.trim(),
    env: $("ctrEnv").value,
    restart: $("ctrRestart").value,
    network: $("ctrNetwork").value.trim(),
  };
  if (!payload.name || !payload.image) { toast("请填写容器名和镜像", "warn"); return; }
  try {
    await api("/api/containers/deploy", payload);
    toast("已开始部署容器 " + payload.name, "info");
    await refresh();
  } catch (e) { toast(e.message, "err"); }
}

async function onContainerBulk(action) {
  const names = [...selectedContainers];
  if (!names.length) { toast("请先勾选要操作的容器", "warn"); return; }
  const labels = { upgrade: "升级", restart: "重启", stop: "停止", start: "启动", rm: "删除" };
  const label = labels[action] || action;
  const listText = names.join("、");
  if (action === "rm") {
    if (!confirm("删除选中的 " + names.length + " 个容器？\n\n" + listText + "\n\n将强制停止并删除容器（挂载的卷 / 宿主机目录不会被删除）。")) return;
  } else if (action === "stop" || action === "restart") {
    if (!confirm("确认" + label + "选中的 " + names.length + " 个容器？\n\n" + listText)) return;
  } else if (action === "upgrade") {
    if (!confirm("批量升级选中的 " + names.length + " 个容器？\n\n" + listText + "\n\n将拉取各自当前镜像最新版并重建；单个失败会自动回滚旧容器，不影响其余容器。")) return;
  }
  try {
    if (action === "upgrade") {
      await api("/api/containers/upgrade", { names, image: "", force: false });
    } else {
      await api("/api/containers/action", { names, action });
    }
    toast("已开始批量" + label + "（" + names.length + " 个容器）", "info");
    await refresh();
  } catch (e) { toast(e.message, "err"); }
}

async function onCancel() {
  if (!confirm("确认取消当前正在执行的任务？\n\n将中断正在运行的远端命令；部署中的环境会尽量自动回滚已做的改动。")) return;
  try {
    await api("/api/cancel", {});
    toast("已发送取消请求，等待当前命令中断 ...", "info");
    await refresh();
  } catch (e) { toast(e.message, "err"); }
}

async function onBatch(action) {
  const targets = $("batchTargets").value.trim();
  if (!targets) { toast("请填写批量主机清单（每行一个）", "warn"); return; }
  const versions = {};
  $("deployerList").querySelectorAll("select.ver-select").forEach((s) => { versions[s.dataset.id] = s.value; });
  const payload = {
    action,
    targets,
    auth: authMode,
    user: $("user").value.trim() || "root",
    port: parseInt($("port").value || "22", 10),
    key_path: $("keyPath").value.trim(),
    password: $("password").value || null,
    sudo_password: $("sudoPassword").value || null,
    mirror: $("mirrorCn").checked ? "cn" : "none",
    node_major: versions.nodejs || "24",
    versions,
    hwclock: $("timeHwclock").checked,
  };
  const titles = { detect: "批量检测", audit: "批量复查", deploy: "批量部署", synctime: "批量同步时间" };
  if (action === "deploy") {
    const ids = checkedDeployerIds();
    if (!ids.length) { toast("请先在「选择部署环境」中勾选要部署的环境", "warn"); return; }
    payload.ids = ids;
    if (!confirm("将在多台主机上部署所选环境：" + ids.join("、") + "\n\n逐台顺序执行，单台失败会自动回滚该台本次改动，不影响其余主机。\n\n确认继续？")) return;
  } else if (action === "synctime") {
    if (!confirm("将把清单中每台服务器的系统时间校准为本机当前时间" + (payload.hwclock ? "（并写入硬件时钟）" : "（不写入硬件时钟）") + "。\n\n确认继续？")) return;
  }
  try {
    await api("/api/batch", payload);
    toast("已开始" + (titles[action] || action), "info");
    await refresh();
  } catch (e) { toast(e.message, "err"); }
}

async function onContainerAct(act, name, image) {
  if (act === "logs") {
    try {
      const res = await fetch("/api/containers/logs", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Token": TOKEN },
        body: JSON.stringify({ name, tail: 200 }),
      });
      let data = null;
      try { data = await res.json(); } catch (e) { /* ignore */ }
      if (!res.ok || !data || data.ok === false) throw new Error((data && data.error) || "获取日志失败");
      $("ctrLogsTitle").textContent = "容器 " + name + " 最近日志（" + (data.at || "") + "）";
      $("ctrLogs").textContent = (data.text && data.text.length) ? data.text : "（暂无日志输出）";
      $("ctrLogsBox").classList.remove("hidden");
      $("ctrLogs").scrollTop = $("ctrLogs").scrollHeight;
    } catch (e) { toast(e.message, "err"); }
    return;
  }
  if (act === "upgrade") {
    const input = prompt("升级容器「" + name + "」\n将拉取新镜像并重建容器（保留端口、挂载卷、环境变量等配置；新容器启动失败会自动回滚旧容器）。\n\n输入新镜像（留空 = 拉取当前镜像最新版本；例如 nginx:1.28）:", "");
    if (input === null) return;
    if (!confirm("确认升级容器「" + name + "」？\n\n升级期间容器会短暂停止。")) return;
    try {
      await api("/api/containers/upgrade", { name, image: input.trim(), force: false });
      await refresh();
    } catch (e) { toast(e.message, "err"); }
    return;
  }
  if (act === "replace") {
    const input = prompt("替换容器「" + name + "」\n将按现有配置重建容器（失败自动回滚）。\n\n输入新镜像（留空 = 保持当前镜像 " + image + "，仅按当前配置重建）:", "");
    if (input === null) return;
    if (!confirm("确认替换容器「" + name + "」？\n\n替换期间容器会短暂停止，容器内未挂载的数据会丢失。")) return;
    try {
      await api("/api/containers/replace", { name, image: input.trim() });
      await refresh();
    } catch (e) { toast(e.message, "err"); }
    return;
  }
  if (act === "rm") {
    if (!confirm("删除容器「" + name + "」？\n\n将强制停止并删除容器（挂载的卷 / 宿主机目录不会被删除）。")) return;
  } else if (act === "stop" || act === "restart") {
    if (!confirm((act === "stop" ? "停止" : "重启") + "容器「" + name + "」？")) return;
  }
  try {
    await api("/api/containers/action", { name, action: act });
    await refresh();
  } catch (e) { toast(e.message, "err"); }
}

async function onAudit() {
  try { await api("/api/audit", {}); await refresh(); }
  catch (e) { toast(e.message, "err"); }
}

async function onHarden(kind) {
  if (kind === "firewall") {
    const ports = $("allowPorts").value.trim();
    const msg = "将启用防火墙：默认拒绝入站，仅放行 SSH 端口" + (ports ? " 与额外端口 " + ports : "（未填写额外端口）") + "。\n\n注意：已部署的 Web 服务端口（如 80/443）若未填写会被拦截。确认继续？";
    if (!confirm(msg)) return;
    try { await api("/api/harden", { firewall: true, ssh: false, allow_ports: ports }); await refresh(); }
    catch (e) { toast(e.message, "err"); }
  } else {
    const msg = "将加固 SSH：禁止 root 密码登录、MaxAuthTries 4、关闭 X11 转发；\n若检测到 authorized_keys 公钥，会同时关闭密码登录（仅允许密钥）。\n\n请确认当前已有可用的密钥登录方式，否则可能无法再次登录。确认继续？";
    if (!confirm(msg)) return;
    try { await api("/api/harden", { firewall: false, ssh: true }); await refresh(); }
    catch (e) { toast(e.message, "err"); }
  }
}

async function onTimeSync() {
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const local = now.getFullYear() + "-" + pad(now.getMonth() + 1) + "-" + pad(now.getDate()) + " "
    + pad(now.getHours()) + ":" + pad(now.getMinutes()) + ":" + pad(now.getSeconds());
  const hwclock = $("timeHwclock").checked;
  const msg = "将把服务器系统时间校准为本机当前时间：" + local + "（本机时间）。\n\n"
    + (hwclock ? "同时写入硬件时钟（hwclock --systohc）。\n" : "不写入硬件时钟（未勾选该选项）。\n")
    + "并重启正在运行的 NTP / chrony / timesyncd 服务继续自动校时。\n"
    + "修改系统时间需要 root 或 sudo 权限，且以本机时间为准（请确保本机时间准确）。确认继续？";
  if (!confirm(msg)) return;
  try { await api("/api/sync-time", { hwclock: hwclock }); await refresh(); }
  catch (e) { toast(e.message, "err"); }
}

function bindEvents() {
  $("authSeg").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-auth]");
    if (btn) setAuth(btn.dataset.auth);
  });
  $("profileSelect").addEventListener("change", () => {
    const name = $("profileSelect").value;
    if (!name || !lastState) return;
    const p = lastState.profiles.find((x) => x.name === name);
    if (p) fillFromProfile(p);
  });
  $("deleteProfileBtn").addEventListener("click", async () => {
    const name = $("profileSelect").value;
    if (!name) { toast("请先在下拉框中选择要删除的配置", "warn"); return; }
    if (!confirm("删除已保存的连接配置「" + name + "」？")) return;
    try {
      await api("/api/profile/delete", { name });
      toast("已删除配置: " + name, "ok");
      $("profileSelect").value = "";
      profilesSig = "";
      await refresh();
    } catch (e) { toast(e.message, "err"); }
  });
  $("saveProfile").addEventListener("change", () => {
    const on = $("saveProfile").checked;
    $("profileNameRow").classList.toggle("hidden", !on);
    $("savePwdRow").classList.toggle("hidden", !on || authMode !== "password");
  });
  $("pickKeyBtn").addEventListener("click", onPickKey);
  $("connectBtn").addEventListener("click", onConnect);
  $("disconnectBtn").addEventListener("click", onDisconnect);
  $("deployBtn").addEventListener("click", onDeploy);
  $("ctrToggleDeploy").addEventListener("click", () => {
    const form = $("ctrDeployForm");
    const open = form.classList.toggle("hidden") === false;
    $("ctrToggleDeploy").textContent = open ? "收起部署表单" : "部署新容器";
  });
  $("ctrRefreshBtn").addEventListener("click", async () => {
    try { await api("/api/containers/refresh", {}); await refresh(); }
    catch (e) { toast(e.message, "err"); }
  });
  $("ctrDeployBtn").addEventListener("click", onContainerDeploy);
  $("ctrBulkMode").addEventListener("change", () => {
    const on = $("ctrBulkMode").checked;
    $("ctrSingleFields").classList.toggle("hidden", on);
    $("ctrBulkRow").classList.toggle("hidden", !on);
    if (lastState) render(lastState);
  });
  $("ctrList").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-ctr-act]");
    if (btn) onContainerAct(btn.dataset.ctrAct, btn.dataset.name, btn.dataset.image || "");
  });
  $("ctrList").addEventListener("change", (e) => {
    const cb = e.target.closest("input.ctr-check");
    if (!cb) return;
    if (cb.checked) selectedContainers.add(cb.dataset.name);
    else selectedContainers.delete(cb.dataset.name);
    updateCtrBulkUI(lastState);
  });
  $("ctrSelectAll").addEventListener("change", () => {
    const on = $("ctrSelectAll").checked;
    selectedContainers.clear();
    if (on && lastState && Array.isArray(lastState.containers)) {
      for (const c of lastState.containers) selectedContainers.add(c.name);
    }
    updateCtrBulkUI(lastState);
  });
  $("ctrBulkUpgrade").addEventListener("click", () => onContainerBulk("upgrade"));
  $("ctrBulkRestart").addEventListener("click", () => onContainerBulk("restart"));
  $("ctrBulkStop").addEventListener("click", () => onContainerBulk("stop"));
  $("ctrBulkStart").addEventListener("click", () => onContainerBulk("start"));
  $("ctrBulkRm").addEventListener("click", () => onContainerBulk("rm"));
  $("ctrLogsClose").addEventListener("click", () => { $("ctrLogsBox").classList.add("hidden"); });
  $("auditBtn").addEventListener("click", onAudit);
  $("firewallBtn").addEventListener("click", () => onHarden("firewall"));
  $("sshBtn").addEventListener("click", () => onHarden("ssh"));
  $("timeSyncBtn").addEventListener("click", onTimeSync);
  $("cancelBtn").addEventListener("click", onCancel);
  $("clearLogBtn").addEventListener("click", () => { $("logBox").innerHTML = ""; });
  $("batchDetectBtn").addEventListener("click", () => onBatch("detect"));
  $("batchAuditBtn").addEventListener("click", () => onBatch("audit"));
  $("batchDeployBtn").addEventListener("click", () => onBatch("deploy"));
  $("batchSyncBtn").addEventListener("click", () => onBatch("synctime"));
  $("batchTargets").addEventListener("input", () => { if (lastState) render(lastState); });
  $("deployerList").addEventListener("change", () => { if (lastState) render(lastState); });
}
