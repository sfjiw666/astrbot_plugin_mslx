// MSLX 服务器管理视图 —— 通过 AstrBotPluginView bridge 调用插件后端 API
// 注意：受限 iframe 中 alert/confirm/prompt 不可用，统一使用自绘弹层与轻提示。

const bridge = window.AstrBotPluginView;
const $ = (id) => document.getElementById(id);

const STATUS = {
  0: { text: "未启动", cls: "st-0", icon: "⚪" },
  1: { text: "启动中", cls: "st-1", icon: "🟡" },
  2: { text: "运行中", cls: "st-2", icon: "🟢" },
  3: { text: "停止中", cls: "st-3", icon: "🟠" },
  4: { text: "重启中", cls: "st-4", icon: "🔄" },
};

const state = { servers: [], tunnels: [], status: null, timer: null, confirmFn: null, busy: false };

function fmtUptime(seconds) {
  const total = Number(seconds) || 0;
  if (total <= 0) return "-";
  const d = Math.floor(total / 86400);
  const h = Math.floor((total % 86400) / 3600);
  const m = Math.floor((total % 3600) / 60);
  const parts = [];
  if (d) parts.push(`${d}天`);
  if (h) parts.push(`${h}小时`);
  if (m && !d) parts.push(`${m}分钟`);
  return parts.join("") || "刚刚";
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

// ===== 轻提示 =====
let toastTimer = null;
function toast(message, ok = true) {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast ${ok ? "ok" : "err"}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
}

// ===== 确认弹层（替代 confirm()） =====
function confirmAction(title, text, fn) {
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  state.confirmFn = fn;
  $("confirm-modal").classList.remove("hidden");
}
function closeConfirm() {
  state.confirmFn = null;
  $("confirm-modal").classList.add("hidden");
}

// ===== API 包装 =====
// bridge 的 apiGet/apiPost 在后端 error_response 或网络失败时 reject 为 Error（message 为后端 message）。
function apiError(e) {
  toast(e.message || "请求失败", false);
}

// ===== 状态渲染 =====
function renderStatus(d) {
  state.status = d;
  const badge = $("conn-badge");
  const line = $("bridge-line");
  const ok = d.configured && d.bridge && d.bridge.ok;

  badge.textContent = ok ? "桥接正常" : "连接异常";
  badge.className = `badge ${ok ? "badge-ok" : "badge-bad"}`;
  line.textContent = d.base_url ? `面板地址：${d.base_url}` : "尚未配置 MSLX 面板地址";

  const host = d.host || {};
  const cells = [
    { k: "实例总数", v: host.totalInstances ?? "-" },
    { k: "运行中", v: host.runningInstances ?? "-" },
    { k: "启动中", v: host.startingInstances ?? "-" },
    { k: "隧道总数", v: host.totalTunnels ?? "-" },
    { k: "运行中隧道", v: host.runningTunnels ?? "-" },
    { k: "桥接令牌", v: d.token_set ? "已配置" : "未配置" },
    { k: "桥接版本", v: ok && d.bridge.pluginVersion ? `v${d.bridge.pluginVersion}` : "-" },
    {
      k: "事件推送",
      v: d.event_push ? `已开启（${d.push_targets} 个会话）` : "未开启",
    },
    {
      k: "聊天转发",
      v: d.chat_relay ? `已开启（${d.chat_relay_routes ?? 0} 条路由）` : "未开启",
    },
  ];
  $("status-grid").innerHTML = cells
    .map((c) => `<div class="status-item"><div class="k">${esc(c.k)}</div><div class="v">${esc(c.v)}</div></div>`)
    .join("");

  const hint = $("status-hint");
  if (!ok) {
    hint.textContent = d.configured
      ? `桥接连接失败：${d.bridge && d.bridge.error ? d.bridge.error : "未知原因"}。请检查 MSLX 是否在线、令牌是否一致、IP 白名单设置。`
      : "请在 AstrBot WebUI 的插件配置中填写「MSLX 面板地址」与「桥接令牌」（令牌在 MSLX 面板「AstrBot 联动」页面复制）。";
    hint.classList.remove("hidden");
  } else {
    hint.classList.add("hidden");
  }
}

// ===== 实例卡片渲染 =====
function serverActions(s) {
  const running = s.running || s.status === 2;
  const btns = [];
  if (!running) {
    btns.push(`<button class="btn btn-primary btn-sm" data-act="start" data-id="${s.id}">启动</button>`);
  } else {
    btns.push(`<button class="btn btn-sm" data-act="stop" data-id="${s.id}">停止</button>`);
    btns.push(`<button class="btn btn-sm" data-act="restart" data-id="${s.id}">重启</button>`);
    btns.push(`<button class="btn btn-warn btn-sm" data-act="kill" data-id="${s.id}">强杀</button>`);
  }
  btns.push(`<button class="btn btn-outline btn-sm" data-act="logs" data-id="${s.id}">日志</button>`);
  btns.push(`<button class="btn btn-outline btn-sm" data-act="cmd" data-id="${s.id}">指令</button>`);
  return btns.join("");
}

function renderServers(servers) {
  state.servers = servers || [];
  const running = state.servers.filter((s) => s.status === 2).length;
  $("server-summary").textContent = state.servers.length
    ? `共 ${state.servers.length} 个 · 运行中 ${running} 个`
    : "";
  const box = $("server-list");
  if (!state.servers.length) {
    box.innerHTML = '<div class="card placeholder">MSLX 上还没有任何实例</div>';
    return;
  }
  box.innerHTML = state.servers
    .map((s) => {
      const st = STATUS[s.status] || STATUS[0];
      const running = s.status === 2;
      const meta = running
        ? `已运行 ${fmtUptime(s.uptimeSeconds)} · 👤 ${s.onlinePlayers ?? 0}`
        : `核心：${esc(s.core || "-")}`;
      const addrs = (s.publicAddresses || []).filter(Boolean);
      const addrLine = addrs.length
        ? `<span class="mono">🌐 ${esc(addrs.join(" / "))}</span>`
        : `<span>未匹配到内网穿透隧道</span>`;
      return `
        <div class="card server-card">
          <div class="server-head">
            <span>${st.icon}</span>
            <span class="name">${esc(s.name)}</span>
            <span class="sid">ID:${s.id}</span>
            <span class="status-pill ${st.cls}">${st.text}</span>
          </div>
          <div class="server-meta"><span>${meta}</span></div>
          <div class="server-meta">${addrLine}</div>
          <div class="server-actions">${serverActions(s)}</div>
        </div>`;
    })
    .join("");

  // 同步指令服务器选择框（保留当前选择）
  const sel = $("cmd-server");
  const prev = sel.value;
  sel.innerHTML = state.servers
    .map((s) => `<option value="${s.id}">${esc(s.name)} (ID:${s.id})</option>`)
    .join("");
  if (prev && state.servers.some((s) => String(s.id) === prev)) sel.value = prev;
}

// ===== 隧道渲染 =====
function isP2P(proxy) {
  if (typeof proxy.isP2P === "boolean") return proxy.isP2P;
  return String(proxy.type || "").toLowerCase().includes("xtcp");
}

function usableAddress(addr) {
  const s = String(addr ?? "").trim();
  if (!s) return false;
  if (s.includes("未知") || s.toLowerCase().startsWith("unknown")) return false;
  return !(s.endsWith(":?") || s.endsWith(":-"));
}

function renderTunnels(tunnels) {
  state.tunnels = tunnels || [];
  const list = $("tunnel-list");
  const running = state.tunnels.filter((t) => t.running).length;
  $("tunnel-summary").textContent = state.tunnels.length
    ? `共 ${state.tunnels.length} 个 · 运行中 ${running} 个`
    : "";
  if (!state.tunnels.length) {
    list.innerHTML = '<li class="placeholder">MSLX 上还没有任何隧道配置</li>';
    return;
  }
  list.innerHTML = state.tunnels
    .map((t) => {
      const parts = [];
      for (const p of t.proxies || []) {
        if (isP2P(p)) {
          parts.push(`🎮 P2P 房间 ${esc(p.proxyName || "-")}（密钥 ${esc(p.remoteAddressMain || "-")}）`);
        } else if (usableAddress(p.remoteAddressMain)) {
          parts.push(`🌐 <span class="mono">${esc(p.remoteAddressMain)}</span>`);
        }
      }
      const tags = (t.tags || []).map((x) => `<span class="tag">${esc(x)}</span>`).join("");
      const detail = parts.length
        ? parts.join(" · ")
        : `<span class="muted">${esc(t.parseMessage || "暂无连接地址")}</span>`;
      return `
        <li>
          <div class="tunnel-main">
            <span>${t.running ? "🟢" : "⚪"}</span>
            <strong>${esc(t.name || "-")}</strong>
            <span class="t">ID:${esc(t.id)} · ${esc(t.service || "-")}${t.configType ? " · " + esc(t.configType) : ""}</span>
            ${tags}
          </div>
          <div class="sub">${detail}</div>
        </li>`;
    })
    .join("");
}

// ===== 事件渲染 =====
function renderEvents(events) {
  const list = $("event-list");
  if (!events || !events.length) {
    list.innerHTML = '<li class="placeholder">暂无事件（实例启动/停止/崩溃时会记录）</li>';
    return;
  }
  const icons = { server_started: "🟢 开服", server_stopped: "🔴 停服", server_crashed: "💥 崩溃" };
  list.innerHTML = [...events]
    .reverse()
    .map(
      (e) =>
        `<li><span class="t">${esc(e.time)}</span>${icons[e.type] || "📢"} ${esc(e.message)}</li>`
    )
    .join("");
}

// ===== 数据加载 =====
async function loadStatus() {
  try {
    renderStatus(await bridge.apiGet("status"));
  } catch (e) {
    const badge = $("conn-badge");
    badge.textContent = "连接异常";
    badge.className = "badge badge-bad";
  }
}

async function loadServers() {
  try {
    const d = await bridge.apiGet("servers");
    renderServers(d.servers);
  } catch (e) {
    $("server-list").innerHTML = `<div class="card placeholder">${esc(e.message || "加载失败")}</div>`;
  }
}

async function loadTunnels() {
  try {
    const d = await bridge.apiGet("tunnels");
    renderTunnels(d.tunnels);
  } catch {
    $("tunnel-list").innerHTML = '<li class="placeholder">隧道加载失败</li>';
  }
}

async function loadEvents() {
  try {
    const d = await bridge.apiGet("events");
    renderEvents(d.events);
  } catch {
    $("event-list").innerHTML = '<li class="placeholder">事件加载失败</li>';
  }
}

async function refreshAll() {
  await Promise.all([loadStatus(), loadServers(), loadTunnels(), loadEvents()]);
}

// ===== 实例操作 =====
const WAIT_SECONDS = { start: 20, stop: 30, restart: 30, kill: 0 };

async function doAction(act, id) {
  const s = state.servers.find((x) => String(x.id) === String(id));
  const name = s ? s.name : `ID:${id}`;
  const run = async () => {
    if (state.busy) return;
    state.busy = true;
    try {
      const d = await bridge.apiPost(`servers/${id}/${act}`, {
        wait_seconds: WAIT_SECONDS[act] || 0,
      });
      toast(d.message || "操作成功", true);
      await refreshAll();
    } catch (e) {
      apiError(e);
    } finally {
      state.busy = false;
    }
  };

  if (act === "kill") {
    confirmAction("强制终止", `确定要强制终止实例「${name}」吗？未保存的世界数据可能丢失。`, run);
  } else if (act === "stop") {
    confirmAction("停止实例", `确定要停止实例「${name}」吗？在线玩家将被断开。`, run);
  } else if (act === "restart") {
    confirmAction("重启实例", `确定要重启实例「${name}」吗？`, run);
  } else {
    await run();
  }
}

// ===== 日志弹层 =====
async function showLogs(id) {
  const s = state.servers.find((x) => String(x.id) === String(id));
  $("log-title").textContent = `控制台日志 - ${s ? s.name : `ID:${id}`}`;
  $("log-content").textContent = "加载中…";
  $("log-modal").classList.remove("hidden");
  try {
    const d = await bridge.apiGet(`servers/${id}/logs`, { lines: 100 });
    const logs = (d.logs || []).join("\n");
    $("log-content").textContent = logs || "暂无日志";
    $("log-content").scrollTop = $("log-content").scrollHeight;
  } catch (e) {
    $("log-content").textContent = `加载失败：${e.message}`;
  }
}

// ===== 发送指令 =====
async function sendCommand() {
  const id = $("cmd-server").value;
  const command = $("cmd-input").value.trim();
  if (!id) return toast("请先选择服务器", false);
  if (!command) return toast("请输入指令内容", false);
  if (state.busy) return;
  state.busy = true;
  try {
    const d = await bridge.apiPost(`servers/${id}/command`, { command });
    toast(d.message || "指令已发送", true);
    $("cmd-input").value = "";
  } catch (e) {
    apiError(e);
  } finally {
    state.busy = false;
  }
}

// ===== 事件绑定 =====
function bindEvents() {
  $("btn-refresh").addEventListener("click", () => {
    $("btn-refresh").disabled = true;
    refreshAll().finally(() => ($("btn-refresh").disabled = false));
  });

  // 实例卡片操作（事件委托）
  $("server-list").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-act]");
    if (!btn) return;
    const { act, id } = btn.dataset;
    if (act === "logs") showLogs(id);
    else if (act === "cmd") {
      $("cmd-server").value = id;
      $("cmd-input").focus();
      $("cmd-input").scrollIntoView({ behavior: "smooth", block: "center" });
    } else doAction(act, id);
  });

  $("btn-cmd-send").addEventListener("click", sendCommand);
  $("cmd-input").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") sendCommand();
  });

  $("btn-log-close").addEventListener("click", () => $("log-modal").classList.add("hidden"));
  $("log-modal").addEventListener("click", (ev) => {
    if (ev.target === ev.currentTarget) $("log-modal").classList.add("hidden");
  });

  $("btn-confirm-ok").addEventListener("click", async () => {
    const fn = state.confirmFn;
    closeConfirm();
    if (fn) await fn();
  });
  $("btn-confirm-cancel").addEventListener("click", closeConfirm);
  $("confirm-modal").addEventListener("click", (ev) => {
    if (ev.target === ev.currentTarget) closeConfirm();
  });

  // 自动刷新（30s）
  state.timer = setInterval(refreshAll, 30000);
  window.addEventListener("beforeunload", () => {
    if (state.timer) clearInterval(state.timer);
  });
}

// ===== 初始化 =====
async function init() {
  let heading = "MSLX 服务器管理";
  try {
    const context = await bridge.ready();
    heading = bridge.t("views.dashboard.title", "MSLX 服务器管理") || heading;
    document.title = heading;
  } catch {
    // bridge 不可用时静默降级（本地预览场景）
  }
  $("page-heading").textContent = heading;
  bindEvents();
  refreshAll();
}

init();
