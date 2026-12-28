/* DeployKit 前端 · 渲染：日志、配置、部署项、容器、系统状态、复查结果、批量结果 */
/* ---------------- 渲染 ---------------- */
function appendLogs(logs) {
  if (!logs || !logs.length) return;
  const box = $("logBox");
  const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  for (const l of logs) {
    const div = document.createElement("div");
    div.className = "log-line " + l.level;
    div.innerHTML = '<span class="lt">' + esc(l.t) + '</span><span class="lx">' + esc(l.text) + '</span>';
    box.appendChild(div);
  }
  while (box.childNodes.length > 1500) box.removeChild(box.firstChild);
  if (stick) box.scrollTop = box.scrollHeight;
}

function renderProfiles(st) {
  const sig = JSON.stringify(st.profiles.map((p) => [p.name, p.host, p.port, p.user, p.auth, p.key_path, p.has_password]));
  if (sig === profilesSig) return;
  profilesSig = sig;
  const sel = $("profileSelect");
  const cur = sel.value;
  sel.innerHTML = '<option value="">— 新建连接 —</option>';
  for (const p of st.profiles) {
    const opt = document.createElement("option");
    opt.value = p.name;
    opt.textContent = p.name + "  (" + p.user + "@" + p.host + ":" + p.port + ")";
    sel.appendChild(opt);
  }
  if (st.profiles.some((p) => p.name === cur)) sel.value = cur;
}

function deployerBadge(d) {
  if (!d.installed && !d.version) return "";
  const title = esc(d.version || "已安装");
  if (d.running === true) return '<span class="ver" title="' + title + '">已安装 · 运行中</span>';
  if (d.running === false) return '<span class="ver stopped" title="' + title + ' · 服务未启动，部署时会自动启动">已安装 · 未启动</span>';
  return '<span class="ver" title="' + title + '">已安装</span>';
}

function renderDeployers(st) {
  const sig = JSON.stringify(st.deployers.map((d) => [
    d.id, d.version, d.running, d.default_version,
    (d.versions || []).map((v) => [v.value, v.label]),
  ]));
  if (sig === deployersSig) return;
  deployersSig = sig;
  const box = $("deployerList");
  const checked = new Set([...box.querySelectorAll("input:checked")].map((i) => i.value));
  box.innerHTML = "";
  for (const d of st.deployers) {
    const row = document.createElement("div");
    row.className = "dep-item";
    const main = document.createElement("label");
    main.className = "dep-main";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.value = d.id;
    cb.checked = checked.has(d.id);
    const body = document.createElement("div");
    body.className = "dep-body";
    body.innerHTML =
      '<div class="dep-title"><span class="dep-name">' + esc(d.name) + '</span><code>' + esc(d.id) + '</code>' +
      deployerBadge(d) + '</div>' +
      '<div class="dep-desc">' + esc(d.description) + '</div>';
    if (d.versions && d.versions.length > 1) {
      const verRow = document.createElement("div");
      verRow.className = "dep-ver";
      const verLabel = document.createElement("span");
      verLabel.textContent = "版本";
      const sel = document.createElement("select");
      sel.className = "ver-select";
      sel.dataset.id = d.id;
      sel.title = "选择部署版本";
      for (const opt of d.versions) {
        const o = document.createElement("option");
        o.value = opt.value;
        o.textContent = opt.label;
        sel.appendChild(o);
      }
      const want = (d.id in selectedVersions) ? selectedVersions[d.id] : (d.default_version || "");
      sel.value = want;
      if (sel.selectedIndex < 0) sel.value = d.default_version || "";
      selectedVersions[d.id] = sel.value;
      sel.addEventListener("change", () => { selectedVersions[d.id] = sel.value; });
      verRow.appendChild(verLabel);
      verRow.appendChild(sel);
      body.appendChild(verRow);
    }
    main.addEventListener("click", (e) => {
      if (e.target.closest("select")) e.preventDefault();
    });
    main.appendChild(cb);
    main.appendChild(body);
    row.appendChild(main);
    box.appendChild(row);
  }
}

function updateCtrBulkUI(st) {
  if (!st) return;
  const list = (st.connected && st.docker_installed && !st.containers_error && Array.isArray(st.containers)) ? st.containers : [];
  const valid = new Set(list.map((c) => c.name));
  for (const n of [...selectedContainers]) if (!valid.has(n)) selectedContainers.delete(n);
  const bar = $("ctrBulkBar");
  bar.classList.toggle("hidden", list.length === 0);
  const boxes = [...$("ctrList").querySelectorAll("input.ctr-check")];
  let checked = 0;
  for (const b of boxes) {
    const on = selectedContainers.has(b.dataset.name);
    b.checked = on;
    if (on) checked++;
  }
  $("ctrSelCount").textContent = "已选 " + checked + " 个";
  const all = $("ctrSelectAll");
  all.checked = boxes.length > 0 && checked === boxes.length;
  all.indeterminate = checked > 0 && checked < boxes.length;
  all.disabled = boxes.length === 0;
  const locked = !!(st.job && st.job.running);
  for (const id of ["ctrBulkUpgrade", "ctrBulkRestart", "ctrBulkStop", "ctrBulkStart", "ctrBulkRm"]) {
    $(id).disabled = checked === 0 || locked;
  }
}

function renderContainers(st) {
  const box = $("ctrList");
  const dockerOk = !!st.docker_installed;
  if (!st.connected) {
    if (containersSig !== "disconnected") {
      containersSig = "disconnected";
      box.innerHTML = '<div class="empty">连接服务器后显示 Docker 容器（需已安装 Docker）。</div>';
    }
    updateCtrBulkUI(st);
    return;
  }
  if (!dockerOk) {
    if (containersSig !== "nodocker") {
      containersSig = "nodocker";
      box.innerHTML = '<div class="empty">当前服务器未检测到 Docker，请先在左侧部署 Docker 环境。</div>';
    }
    updateCtrBulkUI(st);
    return;
  }
  const sig = JSON.stringify([st.containers, st.containers_error]);
  if (sig === containersSig) { updateCtrBulkUI(st); return; }
  containersSig = sig;
  if (st.containers_error) {
    box.innerHTML = '<div class="empty">获取容器列表失败: ' + esc(st.containers_error) + '</div>';
    updateCtrBulkUI(st);
    return;
  }
  if (!st.containers || !st.containers.length) {
    box.innerHTML = '<div class="empty">暂无容器，点击右上角「部署新容器」创建第一个。</div>';
    updateCtrBulkUI(st);
    return;
  }
  let html = "";
  for (const c of st.containers) {
    const state = String(c.state || "").toLowerCase();
    const cls = state === "running" ? "running" : (state === "exited" || state === "dead" ? "exited" : (state === "paused" || state === "restarting" ? "paused" : ""));
    const name = esc(c.name);
    const image = esc(c.image);
    html += '<div class="ctr-item">' +
      '<div class="ctr-head"><input type="checkbox" class="ctr-check" data-name="' + name + '" title="选择容器">' +
      '<span class="ctr-name">' + name + '</span>' +
      '<span class="ctr-state ' + cls + '">' + esc(c.state || "unknown") + '</span>' +
      '<span class="ctr-image">' + image + '</span></div>' +
      '<div class="ctr-meta">' + esc(c.status || "") + (c.ports ? ' · 端口 ' + esc(c.ports) : '') + '</div>' +
      '<div class="ctr-actions">' +
        '<button data-ctr-act="upgrade" data-name="' + name + '" data-image="' + image + '">升级</button>' +
        '<button data-ctr-act="replace" data-name="' + name + '" data-image="' + image + '">替换</button>' +
        '<button data-ctr-act="logs" data-name="' + name + '">日志</button>' +
        (state === "running"
          ? '<button data-ctr-act="restart" data-name="' + name + '">重启</button>' +
            '<button data-ctr-act="stop" data-name="' + name + '">停止</button>'
          : '<button data-ctr-act="start" data-name="' + name + '">启动</button>') +
        '<button class="danger" data-ctr-act="rm" data-name="' + name + '">删除</button>' +
      '</div></div>';
  }
  box.innerHTML = html;
  updateCtrBulkUI(st);
}

function fmtKb(kb) {
  const n = Math.max(Number(kb) || 0, 0);
  if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + " GB";
  if (n >= 1024) return (n / 1024).toFixed(1) + " MB";
  return Math.round(n) + " KB";
}

function resCell(label, usedKb, totalKb, pct, extra) {
  if (!totalKb) {
    return '<div class="res"><span>' + label + '</span><div class="res-line"><b>—</b><i>暂无数据</i></div></div>';
  }
  const p = Math.max(0, Math.min(100, Number(pct) || 0));
  const cls = p >= 90 ? "danger" : (p >= 75 ? "warn" : "");
  const pctText = (Math.round(p * 10) / 10) + "%";
  return '<div class="res"><span>' + label + '</span>' +
    '<div class="res-line"><b>' + fmtKb(usedKb) + ' / ' + fmtKb(totalKb) + '</b><i>' + pctText + '</i></div>' +
    '<div class="res-bar ' + cls + '"><em style="width:' + p + '%"></em></div>' +
    (extra ? '<div class="res-sub">' + extra + '</div>' : '') +
    '</div>';
}

function fmtUptime(sec) {
  const n = Math.floor(Number(sec) || 0);
  if (n <= 0) return "—";
  const d = Math.floor(n / 86400);
  const h = Math.floor((n % 86400) / 3600);
  const m = Math.floor((n % 3600) / 60);
  if (d > 0) return d + " 天 " + h + " 小时";
  if (h > 0) return h + " 小时 " + m + " 分";
  return m + " 分";
}

function cpuCell(rs) {
  if (rs.load1 === undefined && rs.cpu_cores === undefined) {
    return '<div class="res"><span>CPU 负载</span><div class="res-line"><b>—</b><i>暂无数据</i></div></div>';
  }
  const cores = Number(rs.cpu_cores) || 0;
  const l1 = Number(rs.load1) || 0;
  const l5 = Number(rs.load5) || 0;
  const l15 = Number(rs.load15) || 0;
  const per = cores > 0 ? l1 * 100 / cores : 0;
  const p = Math.max(0, Math.min(100, per));
  const cls = p >= 90 ? "danger" : (p >= 75 ? "warn" : "");
  const right = cores > 0
    ? cores + " 核 · " + (Math.round(per * 10) / 10) + "%"
    : "核数未知";
  return '<div class="res"><span>CPU 负载</span>' +
    '<div class="res-line"><b>' + l1.toFixed(2) + ' / ' + l5.toFixed(2) + ' / ' + l15.toFixed(2) + '</b><i>' + right + '</i></div>' +
    '<div class="res-bar ' + cls + '"><em style="width:' + p + '%"></em></div>' +
    '<div class="res-sub">1 / 5 / 15 分钟平均负载</div></div>';
}

function renderSystem(st) {
  const card = $("sysCard");
  if (!st.connected || !st.system) {
    card.innerHTML = '<div class="sys-empty">尚未连接服务器。填写左侧信息后点击「连接」。</div>';
    return;
  }
  const s = st.system;
  const total = st.deployers.length;
  const installed = st.deployers.filter((d) => d.installed || d.version).length;
  const running = st.deployers.filter((d) => d.running === true).length;
  const rs = st.stats;
  let resHtml;
  if (rs) {
    const swap = rs.swap_total_kb > 0
      ? "Swap " + fmtKb(rs.swap_used_kb) + " / " + fmtKb(rs.swap_total_kb) + "（" + (Math.round(Number(rs.swap_percent) || 0)) + "%）"
      : "";
    resHtml =
      resCell("运行内存", rs.mem_used_kb, rs.mem_total_kb, rs.mem_percent, swap) +
      resCell("存储（" + esc(rs.disk_mount || "/") + " 分区）", rs.disk_used_kb, rs.disk_total_kb, rs.disk_percent, "") +
      cpuCell(rs);
  } else if (st.stats_error) {
    resHtml = '<div class="res"><span>运行内存 / 存储 / CPU</span><div class="res-line"><b>读取失败</b><i>' + esc(st.stats_error) + '</i></div></div>';
  } else if (st.stats === undefined) {
    resHtml = '<div class="res"><span>运行内存 / 存储 / CPU</span><div class="res-line"><b>—</b><i>服务端版本过旧，重启 GUI 后显示</i></div></div>';
  } else {
    resHtml = '<div class="res"><span>运行内存 / 存储 / CPU</span><div class="res-line"><b>读取中…</b></div></div>';
  }
  const upHtml = '<div><span>运行时长</span>' + (rs && rs.uptime_sec !== undefined ? fmtUptime(rs.uptime_sec) : "—") + '</div>';
  card.innerHTML =
    '<div class="sys-title"><span class="dot ok"></span>' + esc(st.target) + '</div>' +
    '<div class="sys-grid">' +
      '<div><span>系统</span>' + esc(s.os_name) + '</div>' +
      '<div><span>主机名</span>' + esc(s.hostname) + '</div>' +
      '<div><span>架构 / 内核</span>' + esc(s.arch) + ' / ' + esc(s.kernel) + '</div>' +
      '<div><span>包管理器 / init</span>' + esc(s.pkg) + ' / ' + esc(s.init) + '</div>' +
      '<div><span>SSH 端口</span>' + (st.ssh_port ? esc(String(st.ssh_port)) : "复查后显示") + '</div>' +
      '<div><span>已安装环境</span>' + installed + ' / ' + total + (running ? '（' + running + ' 个服务运行中）' : '') + '</div>' +
      upHtml +
      resHtml +
    '</div>';
}

function renderAudit(a) {
  const sum = $("summary");
  const box = $("findings");
  if (!a) {
    sum.innerHTML = "";
    box.innerHTML = '<div class="empty">连接后点击「开始复查」，检查监听端口、SSH 配置与防火墙状态。</div>';
    lastAuditAt = null;
    return;
  }
  const c = a.counts;
  sum.innerHTML =
    '<span class="chip pass">' + c.PASS + ' 通过</span>' +
    '<span class="chip warn">' + c.WARN + ' 警告</span>' +
    '<span class="chip fail">' + c.FAIL + ' 失败</span>' +
    '<span class="chip info">' + c.INFO + ' 信息</span>' +
    '<span class="audit-time">复查于 ' + esc(a.at) + '</span>';
  let html = "";
  if (a.notes && a.notes.length) {
    html += '<div class="notes">' + a.notes.map((n) => "<div>✓ " + esc(n) + "</div>").join("") + "</div>";
  }
  if (!a.findings.length) {
    html += '<div class="empty">暂无复查结果</div>';
  }
  for (const f of a.findings) {
    const lv = String(f.level).toLowerCase();
    html += '<div class="finding ' + lv + '">' +
      '<div class="f-head"><span class="badge ' + lv + '">' + esc(f.level) + '</span><span class="f-item">' + esc(f.item) + '</span></div>' +
      '<div class="f-detail">' + esc(f.detail) + '</div>' +
      (f.advice ? '<div class="f-advice">→ ' + esc(f.advice) + '</div>' : "") +
      '</div>';
  }
  box.innerHTML = html;
}

function batchItemState(b, x) {
  if (x.ok) return { cls: "b-ok", text: "成功" };
  if (x.error === "已取消") return { cls: "b-run", text: "已取消" };
  if (x.error) return { cls: "b-fail", text: "失败" };
  return b.running ? { cls: "b-run", text: "进行中" } : { cls: "b-fail", text: "未完成" };
}

function renderBatch(st) {
  const card = $("batchCard");
  const b = st.batch;
  if (!b) {
    if (batchSig !== "") { batchSig = ""; card.classList.add("hidden"); }
    return;
  }
  const sig = JSON.stringify(b);
  if (sig === batchSig) return;
  batchSig = sig;
  card.classList.remove("hidden");
  const items = b.items || [];
  const okN = items.filter((x) => x.ok).length;
  const cancelN = items.filter((x) => !x.ok && x.error === "已取消").length;
  const failN = items.filter((x) => !x.ok && x.error && x.error !== "已取消").length;
  const status = b.running ? "运行中" : (b.cancelled ? "已取消" : "完成");
  $("batchMeta").textContent = b.title + " · " + b.at + " · " + status;
  $("batchSummary").innerHTML =
    '<span class="chip pass">' + okN + ' 成功</span>' +
    '<span class="chip fail">' + failN + ' 失败</span>' +
    (cancelN ? '<span class="chip warn">' + cancelN + ' 已取消</span>' : '') +
    '<span class="chip info">共 ' + items.length + ' 台</span>';
  let html = '<thead><tr><th>主机</th><th>状态</th><th>详情</th><th>错误</th></tr></thead><tbody>';
  for (const x of items) {
    const s = batchItemState(b, x);
    html += '<tr>' +
      '<td>' + esc(x.target) + '</td>' +
      '<td><span class="' + s.cls + '">' + s.text + '</span></td>' +
      '<td>' + esc(x.detail || "") + '</td>' +
      '<td>' + esc(x.error || "") + '</td>' +
      '</tr>';
  }
  if (!items.length) {
    html += '<tr><td colspan="4" class="hint">等待开始 ...</td></tr>';
  }
  html += '</tbody>';
  $("batchTable").innerHTML = html;
}

function handleJobDone(job) {
  if (job.cancelled) {
    toast(job.title + "已取消", "warn");
    return;
  }
  if (job.error) {
    toast(job.title + "失败: " + job.error, "err");
    return;
  }
  if (job.kind === "deploy") {
    const outs = (job.result && job.result.outcomes) || [];
    const failed = outs.filter((o) => !o.ok);
    const rolled = outs.filter((o) => o.rolled_back);
    const cancelled = outs.some((o) => o.cancelled);
    if (cancelled && failed.length === 0) {
      toast("部署已取消", "warn");
    } else if (failed.length === 0) {
      toast("部署完成：共 " + outs.length + " 项", "ok");
    } else {
      toast("部署结束：" + (outs.length - failed.length) + " 成功 / " + failed.length + " 失败" +
        (rolled.length ? "，" + rolled.length + " 项已自动回滚" : "") + "，详见日志", "warn");
    }
  } else if (job.kind === "audit") {
    toast("端口防护复查完成", "ok");
  } else if (job.kind === "harden") {
    toast("基础加固完成，已重新复查", "ok");
  } else if (job.kind === "timesync") {
    const r = job.result || {};
    if (r.changed) {
      const d = Number(r.drift_before) || 0;
      const desc = d > 0 ? "原偏快 " + d + " 秒" : "原偏慢 " + Math.abs(d) + " 秒";
      toast("服务器时间已同步（" + desc + "）", "ok");
    } else {
      toast("服务器时间与本机一致，无需校准", "ok");
    }
  } else if (job.kind === "batch") {
    const r = job.result || {};
    const items = r.items || [];
    const okN = items.filter((x) => x.ok).length;
    const cancelN = items.filter((x) => !x.ok && x.error === "已取消").length;
    const failN = items.length - okN - cancelN;
    if (r.cancelled || cancelN) {
      toast(job.title + "已取消：成功 " + okN + " / 共 " + items.length + " 台", "warn");
    } else if (failN === 0) {
      toast(job.title + "完成：全部成功（" + okN + " 台）", "ok");
    } else {
      toast(job.title + "结束：成功 " + okN + " / 失败 " + failN + " / 共 " + items.length + " 台，详见批量结果", "warn");
    }
  } else if (job.kind === "container") {
    const r = job.result || {};
    if (Array.isArray(r.items)) {
      const okN = typeof r.ok_count === "number" ? r.ok_count : r.items.filter((x) => x.ok).length;
      const failN = typeof r.fail_count === "number" ? r.fail_count : (r.items.length - okN);
      if (failN === 0) toast(job.title + "完成：全部成功（" + okN + " 个）", "ok");
      else toast(job.title + "结束：成功 " + okN + " / 失败 " + failN + "，详见日志", "warn");
    } else {
      toast(job.title + "完成", "ok");
    }
  } else if (job.kind === "containers") {
    toast("容器列表已刷新", "ok");
  }
}

function render(st) {
  lastState = st;
  if (SERVER_BUILD && st.server_build && st.server_build !== SERVER_BUILD) {
    $("staleBar").classList.remove("hidden");
  }
  $("ver").textContent = "v" + st.version;
  appendLogs(st.logs);
  if (typeof st.log_seq === "number") logSeq = st.log_seq;

  renderProfiles(st);
  renderDeployers(st);
  renderSystem(st);
  renderContainers(st);
  renderBatch(st);

  if (st.audit && st.audit.at !== lastAuditAt) {
    lastAuditAt = st.audit.at;
    renderAudit(st.audit);
  } else if (!st.audit && lastAuditAt !== null) {
    renderAudit(null);
  }

  const jobRunning = !!(st.job && st.job.running);
  if (st.job) {
    if (st.job.id !== activeJobId) { activeJobId = st.job.id; notifiedJobId = null; }
    if (!st.job.running && notifiedJobId !== st.job.id) {
      notifiedJobId = st.job.id;
      handleJobDone(st.job);
      setTimeout(refresh, 300); // 拉取任务结束后的最新状态
    }
  }

  /* 顶栏状态 */
  const pill = $("connPill");
  pill.classList.toggle("on", !!st.connected && !jobRunning);
  pill.classList.toggle("busy", jobRunning || connecting);
  if (connecting) $("connText").textContent = "连接中 ...";
  else if (jobRunning) $("connText").textContent = "执行中: " + st.job.title;
  else if (st.connected) $("connText").textContent = "已连接 " + st.target;
  else $("connText").textContent = "未连接";

  /* 按钮可用状态 */
  const locked = connecting || jobRunning;
  $("connectBtn").disabled = locked;
  $("connectBtn").textContent = connecting ? "连接中..." : (st.connected ? "重新连接" : "连接");
  $("pickKeyBtn").disabled = locked || pickingKey;
  $("pickKeyBtn").textContent = pickingKey ? "选择中..." : "选择…";
  $("disconnectBtn").classList.toggle("hidden", !st.connected);
  $("disconnectBtn").disabled = locked;
  $("deployBtn").disabled = !st.connected || locked;
  $("auditBtn").disabled = !st.connected || locked;
  $("firewallBtn").disabled = !st.connected || locked;
  $("sshBtn").disabled = !st.connected || locked;
  $("timeSyncBtn").disabled = !st.connected || locked;
  const dockerOk = !!st.docker_installed;
  $("ctrRefreshBtn").disabled = !st.connected || !dockerOk || locked;
  $("ctrDeployBtn").disabled = !st.connected || !dockerOk || locked;
  $("ctrToggleDeploy").disabled = !st.connected || locked;
  document.querySelectorAll("#ctrList button").forEach((b) => { b.disabled = locked; });
  $("deployBtn").textContent = jobRunning && st.job.kind === "deploy" ? "部署中..." : "部署所选环境";
  $("auditBtn").textContent = jobRunning && st.job.kind === "audit" ? "复查中..." : (st.audit ? "重新复查" : "开始复查");

  /* 取消任务按钮 */
  const cancelBtn = $("cancelBtn");
  cancelBtn.classList.toggle("hidden", !jobRunning);
  const cancelling = !!(st.job && st.job.cancel_requested);
  cancelBtn.disabled = !jobRunning || cancelling;
  cancelBtn.textContent = cancelling ? "取消中..." : "取消任务";

  /* 批量主机按钮 */
  const hasTargets = !!$("batchTargets").value.trim();
  const hasDeploySel = !!$("deployerList").querySelector("input:checked");
  $("batchDetectBtn").disabled = locked || !hasTargets;
  $("batchAuditBtn").disabled = locked || !hasTargets;
  $("batchDeployBtn").disabled = locked || !hasTargets || !hasDeploySel;
  $("batchSyncBtn").disabled = locked || !hasTargets;

  /* 容器批量模式 / 批量操作栏 */
  $("ctrDeployBtn").textContent = $("ctrBulkMode").checked ? "批量拉取并启动" : "拉取镜像并启动";
  updateCtrBulkUI(st);
}
