/* RocketBot Console — клиент (без внешних зависимостей).
   Живые события — через WebSocket /ws; при недоступности WS —
   автоматический переход на периодический опрос API. */
"use strict";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const state = {
  botStatus: null,
  system: null,
  db: null,
  health: null,
  logs: [],
  logsLimit: 500,
  metrics: null,
  settings: null,
  auth: { authenticated: false, username: null, role: null, mode: null },
  ws: null,
  wsAlive: false,
  wsRetries: 0,
  liveTimer: null,
};

const LOG_MAX_RENDER = 800;

/* ------------------------------------------------------------- helpers */
function fmtUptime(sec) {
  if (!sec && sec !== 0) return "—";
  sec = Math.max(0, Math.floor(sec));
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600),
        m = Math.floor((sec % 3600) / 60), s = sec % 60;
  if (d) return `${d}д ${h}ч ${m}м`;
  if (h) return `${h}ч ${m}м ${s}с`;
  if (m) return `${m}м ${s}с`;
  return `${s}с`;
}

function fmtTime(ts) {
  if (!ts) return "—";
  const d = new Date(ts);
  if (isNaN(d)) return String(ts);
  return d.toLocaleTimeString("ru-RU") + " " + d.toLocaleDateString("ru-RU");
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function toast(msg, isError) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.toggle("error", Boolean(isError));
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, 5000);
}

async function api(path, opts) {
  const resp = await fetch(path, opts);
  let data = null;
  try { data = await resp.json(); } catch { /* пустой ответ */ }
  if (!resp.ok) {
    if (resp.status === 401 && !path.startsWith("/api/auth")) {
      // сессия истекла/отсутствует: показать окно входа
      state.auth = Object.assign({}, state.auth, { authenticated: false });
      applyAuthState();
      openLogin("Сессия истекла — войдите снова");
    }
    const detail = (data && (data.detail || data.error)) || `HTTP ${resp.status}`;
    throw new Error(detail);
  }
  return data;
}

function post(path, body) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
}

/* ------------------------------------------------------------- auth */
/* Панель «Обзор» открыта всем; остальные панели и управляющие API —
   после входа. Вход: через MySQL (см. auth_service.py) либо, если БД
   недоступна, по общему паролю WEB_UI_PASSWORD из .env. */
const PROTECTED_TABS = ["logs", "metrics", "errors", "settings"];

function isAuthed() {
  return Boolean(state.auth && state.auth.authenticated);
}

function applyAuthState() {
  const authed = isAuthed();
  $("#btn-login-open").hidden = authed;
  $("#btn-logout").hidden = !authed;
  $("#auth-user").hidden = !authed;
  if (authed) {
    const who = state.auth.username || "";
    const role = state.auth.role ? " · " + state.auth.role : "";
    $("#auth-user").textContent = who + role;
    $("#auth-user").title =
      "Режим авторизации: " + (state.auth.mode === "env"
        ? "пароль из .env (БД недоступна)" : "MySQL");
  }
  $$(".panel-lock").forEach((el) => { el.hidden = authed; });
  if (!authed && state.ws) {
    try { state.ws.close(); } catch { /* ignore */ }
    state.ws = null;
  }
}

async function refreshAuth() {
  try { state.auth = await api("/api/auth/me"); }
  catch { state.auth = { authenticated: false, mode: null }; }
  applyAuthState();
  return state.auth;
}

function requireAuth(hint) {
  if (isAuthed()) return true;
  openLogin(hint || "Для этого действия требуется вход");
  return false;
}

function openLogin(hint) {
  const mode = state.auth && state.auth.mode;
  $("#login-error").hidden = true;
  $("#login-hint").textContent = hint || (mode === "env"
    ? "БД недоступна — вход по общему паролю WEB_UI_PASSWORD из .env"
    : "Вход по учётным данным из БД: доступ у роли «Администратор» " +
      "и у ролей с правом Rocket_Chat_Bot (Status=1)");
  $("#login-hint").hidden = false;
  // в режиме без БД логин не запрашивается — только пароль из .env
  $("#login-user-row").hidden = mode === "env";
  $("#login-modal").hidden = false;
  setTimeout(() => {
    (mode === "env" ? $("#login-pass") : $("#login-user")).focus();
  }, 0);
}

function closeLogin() {
  $("#login-modal").hidden = true;
  $("#login-pass").value = "";
}

$("#btn-login-open").onclick = () => openLogin();
$("#btn-login-cancel").onclick = closeLogin;
$("#login-modal").addEventListener("click", (e) => {
  if (e.target === $("#login-modal")) closeLogin();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#login-modal").hidden) closeLogin();
});
document.addEventListener("click", (e) => {
  if (e.target.closest("[data-requires-login]")) openLogin();
});

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#btn-login-submit");
  btn.disabled = true;
  $("#login-error").hidden = true;
  try {
    await post("/api/auth/login", {
      username: $("#login-user").value.trim(),
      password: $("#login-pass").value,
    });
    closeLogin();
    await refreshAuth();
    if (isAuthed()) {
      wsConnect();
      try {
        const logs = await api("/api/logs?limit=300");
        state.logs = logs.items;
        renderLogs();
      } catch { /* ignore */ }
      if ($("#panel-metrics").classList.contains("active")) loadMetrics();
      if ($("#panel-errors").classList.contains("active")) loadErrors(true);
      if ($("#panel-settings").classList.contains("active")) loadSettings();
      toast("Вход выполнен: " + (state.auth.username || ""));
    }
  } catch (err) {
    $("#login-error").textContent = err.message;
    $("#login-error").hidden = false;
  } finally {
    btn.disabled = false;
  }
});

$("#btn-logout").onclick = async () => {
  try { await post("/api/auth/logout"); } catch { /* ignore */ }
  state.logs = [];
  state.settings = null;
  renderLogs();
  await refreshAuth();
  startPolling(); // обзор продолжает обновляться по публичным API
  toast("Вы вышли из системы");
};

/* ------------------------------------------------------------- tabs */
$("#tabs").addEventListener("click", (e) => {
  const btn = e.target.closest(".tab");
  if (!btn) return;
  if (PROTECTED_TABS.includes(btn.dataset.tab) && !isAuthed()) {
    openLogin("Для доступа к панели «" + btn.textContent.trim() +
      "» войдите в систему");
    return;
  }
  $$(".tab").forEach((t) => t.classList.toggle("active", t === btn));
  $$(".panel").forEach((p) =>
    p.classList.toggle("active", p.id === "panel-" + btn.dataset.tab));
  if (btn.dataset.tab === "metrics") loadMetrics();
  if (btn.dataset.tab === "errors") loadErrors();
  if (btn.dataset.tab === "settings") loadSettings();
});

/* ------------------------------------------------------------- websocket */
function wsConnect() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  try { state.ws && state.ws.close(); } catch { /* ignore */ }
  const ws = new WebSocket(`${proto}//${location.host}/ws`);
  state.ws = ws;
  ws.onopen = () => {
    state.wsAlive = true;
    state.wsRetries = 0;
    $("#log-ws-state").textContent = "WS: подключено";
    $("#log-ws-state").style.color = "var(--accent-2)";
    stopPolling();
  };
  ws.onmessage = (ev) => {
    let msg = null;
    try { msg = JSON.parse(ev.data); } catch { return; }
    handleEvent(msg.type, msg.payload);
  };
  ws.onclose = () => {
    state.wsAlive = false;
    $("#log-ws-state").textContent = "WS: отключено";
    $("#log-ws-state").style.color = "var(--muted)";
    startPolling();
    // переподключаемся только при активной сессии (иначе сервер отклонит)
    if (isAuthed() && state.wsRetries < 15) {
      state.wsRetries += 1;
      setTimeout(wsConnect, Math.min(10000, 1000 * state.wsRetries));
    }
  };
  ws.onerror = () => { try { ws.close(); } catch { /* ignore */ } };
}

function startPolling() {
  // резервный канал обновлений; для неавторизованных — основной способ
  // обновления «Обзора» (публичные API: status/health/metrics)
  if (state.liveTimer) return;
  state.liveTimer = setInterval(async () => {
    try {
      if (isAuthed()) {
        const logs = await api("/api/logs?limit=100");
        state.logs = logs.items;
        renderLogs();
      }
      const st = await api("/api/bot/status");
      setBotStatus(st);
      const h = await api("/api/health");
      state.db = h.db; renderDb(); renderStatusbar(h);
      try {
        const m = await api("/api/metrics");
        state.system = m.system;
        renderSystem();
      } catch { /* ignore */ }
    } catch { /* сервер недоступен */ }
  }, 5000);
}

function stopPolling() {
  if (state.liveTimer) { clearInterval(state.liveTimer); state.liveTimer = null; }
}

function handleEvent(type, payload) {
  switch (type) {
    case "init":
      state.logs = payload.logs || [];
      state.system = payload.system;
      setBotStatus(payload.status);
      renderLogs(); renderSystem();
      refreshHealth();
      break;
    case "log:entry":
      state.logs.push(payload);
      if (state.logs.length > state.logsLimit) state.logs.splice(0, state.logs.length - state.logsLimit);
      renderLogs(true);
      break;
    case "logs:cleared":
      state.logs = [];
      renderLogs();
      break;
    case "bot:status":
      setBotStatus(payload);
      break;
    case "telemetry:tick":
      if (payload.sample) {
        state.system = state.system || { history: [], host: {} };
        state.system.current = payload.sample;
        state.system.history.push(payload.sample);
        if (state.system.history.length > 60) state.system.history.shift();
        renderSystem();
      }
      if (payload.status) setBotStatus(payload.status);
      break;
    case "error:new":
      if (window.location.hash === "#errors" || $("#panel-errors").classList.contains("active")) loadErrors();
      break;
  }
}

async function refreshHealth() {
  try {
    const h = await api("/api/health");
    state.health = h;
    state.db = h.db;
    renderDb();
    renderStatusbar(h);
  } catch { /* ignore */ }
}

/* ------------------------------------------------------------- overview */
const STATE_LABELS = {
  stopped: "Остановлен", starting: "Запускается…", running: "Работает",
  stopping: "Останавливается…", error: "Ошибка",
};

function setBotStatus(st) {
  state.botStatus = st;
  const pill = $("#bot-state-pill");
  pill.className = "pill " + (st.state || "");
  $("#bot-state-text").textContent = STATE_LABELS[st.state] || st.state;
  $("#bot-uptime").textContent = st.uptimeSec ? fmtUptime(st.uptimeSec) : "";

  $("#ov-bot-state").textContent = STATE_LABELS[st.state] || st.state;
  $("#ov-bot-uptime").textContent = st.uptimeSec ? fmtUptime(st.uptimeSec) : "—";
  $("#ov-bot-restarts").textContent = String(st.restartCount ?? 0);
  $("#ov-bot-error").textContent = st.lastError || "—";
  $("#ov-rc-url").textContent = st.rcUrl || "—";
  $("#ov-rc-user").textContent = st.rcUser || "—";
  $("#ov-rc-poll").textContent = st.pollInterval ? st.pollInterval + " c" : "—";
  const alert = st.alertServer || {};
  $("#ov-alert-state").textContent =
    (alert.state || "stopped") + (alert.port ? ` (порт ${alert.port})` : "");
  $("#btn-alert-toggle").textContent =
    alert.state === "running" ? "Остановить alert-сервер" : "Запустить alert-сервер";
}

function renderDb() {
  const db = state.db;
  if (!db) return;
  $("#ov-db-driver").textContent = db.driver || "—";
  $("#ov-db-target").textContent = db.target || "—";
  $("#ov-db-latency").textContent =
    db.connected ? `${db.latencyMs} мс` : "нет подключения";
  $("#ov-db-counts").textContent =
    `${db.errorLogsCount ?? 0} / ${db.engagementCount ?? 0}`;
}

function renderSystem() {
  const sys = state.system;
  if (!sys) return;
  const cur = sys.current || {};
  $("#ov-sys-cpu").textContent =
    cur.cpuPercent != null ? `${Number(cur.cpuPercent).toFixed(1)} %` : "—";
  $("#ov-sys-mem").textContent =
    cur.memoryUsedMb != null
      ? `${cur.memoryUsedMb} МБ (${Number(cur.memoryPercent).toFixed(0)} %)` : "—";
  $("#ov-sys-rss").textContent =
    cur.processRssMb ? `${cur.processRssMb} МБ` : "—";
  const host = sys.host || {};
  $("#ov-sys-uptime").textContent = fmtUptime(host.serverUptimeSec);
  $("#ov-hostname").textContent = host.hostname ? `· ${host.hostname}` : "";
  drawSpark();
}

function drawSpark() {
  const cv = $("#spark");
  const ctx = cv.getContext("2d");
  const hist = (state.system && state.system.history) || [];
  ctx.clearRect(0, 0, cv.width, cv.height);
  const w = cv.width, h = cv.height;
  ctx.strokeStyle = "rgba(127,147,181,.25)";
  ctx.beginPath(); ctx.moveTo(0, h - 1); ctx.lineTo(w, h - 1); ctx.stroke();
  if (!hist.length) return;
  const drawSeries = (key, color) => {
    ctx.strokeStyle = color; ctx.lineWidth = 1.6; ctx.beginPath();
    hist.forEach((s, i) => {
      const x = (i / Math.max(1, hist.length - 1)) * (w - 2) + 1;
      const v = Math.min(100, Math.max(0, Number(s[key]) || 0)) / 100;
      const y = h - 2 - v * (h - 6);
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    });
    ctx.stroke();
  };
  drawSeries("cpuPercent", "#4f8ef7");
  drawSeries("memoryPercent", "#22c55e");
}

/* ------------------------------------------------------------- actions */
$("#btn-bot-start").onclick = async () => {
  if (!requireAuth()) return;
  try { setBotStatus(await post("/api/bot/start")); toast("Бот запускается…"); }
  catch (e) { toast("Не удалось запустить: " + e.message, true); }
};
$("#btn-bot-stop").onclick = async () => {
  if (!requireAuth()) return;
  try { setBotStatus(await post("/api/bot/stop")); toast("Бот остановлен"); }
  catch (e) { toast("Не удалось остановить: " + e.message, true); }
};
$("#btn-bot-restart").onclick = async () => {
  if (!requireAuth()) return;
  try { setBotStatus(await post("/api/bot/restart")); toast("Перезапуск…"); }
  catch (e) { toast("Ошибка перезапуска: " + e.message, true); }
};
$("#btn-bot-check").onclick = async () => {
  if (!requireAuth()) return;
  const btn = $("#btn-bot-check");
  btn.disabled = true;
  try {
    const res = await post("/api/bot/check");
    $("#check-result").hidden = false;
    $("#check-output").textContent = (res.output || []).join("\n");
  } catch (e) { toast("Ошибка диагностики: " + e.message, true); }
  finally { btn.disabled = false; }
};
$("#btn-alert-toggle").onclick = async () => {
  if (!requireAuth()) return;
  try {
    const st = state.botStatus || {};
    const running = st.alertServer && st.alertServer.state === "running";
    setBotStatus(await post(running ? "/api/alert-server/stop" : "/api/alert-server/start"));
    toast(running ? "Alert-сервер остановлен" : "Alert-сервер запущен");
  } catch (e) { toast("Ошибка: " + e.message, true); }
};
$("#btn-parse-test").onclick = async () => {
  if (!requireAuth()) return;
  const text = $("#parse-input").value.trim();
  if (!text) { toast("Введите текст команды", true); return; }
  $("#parse-result").hidden = false;
  $("#parse-result").textContent = "Проверка…";
  try {
    const res = await post("/api/bot/parse-test", { text });
    $("#parse-result").textContent = JSON.stringify(res, null, 2);
  } catch (e) {
    $("#parse-result").textContent = "Ошибка: " + e.message;
  }
};

/* ------------------------------------------------------------- logs */
function renderLogs(appendOnly) {
  const list = $("#log-list");
  const level = $("#log-level").value;
  const search = $("#log-search").value.trim().toLowerCase();
  const items = state.logs
    .filter((l) => !level || l.level === level)
    .filter((l) => !search ||
      (l.message || "").toLowerCase().includes(search) ||
      (l.source || "").toLowerCase().includes(search))
    .slice(-LOG_MAX_RENDER);
  const nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
  list.innerHTML = items.map((l) =>
    `<div class="log-line"><span class="ts">${esc(l.ts)}</span>` +
    `<span class="lvl ${esc(l.level)}">${esc(l.level)}</span>` +
    `<span class="src">${esc(l.source)}</span>` +
    `<span class="msg">${esc(l.message)}</span></div>`).join("") ||
    `<div class="muted">— нет записей —</div>`;
  if (nearBottom || !appendOnly) list.scrollTop = list.scrollHeight;
}
$("#log-level").onchange = () => renderLogs();
$("#log-search").oninput = () => renderLogs();
$("#btn-logs-clear").onclick = async () => {
  try { await api("/api/logs", { method: "DELETE" }); } catch (e) { toast(e.message, true); }
};

/* ------------------------------------------------------------- metrics */
async function loadMetrics() {
  try { state.metrics = await api("/api/metrics"); renderMetrics(); }
  catch (e) { toast("Метрики: " + e.message, true); }
}

function renderMetrics() {
  const m = state.metrics;
  if (!m) return;
  const en = m.engagement || {};
  $("#mt-total").textContent = en.totalRequests ?? 0;
  $("#mt-users").textContent = en.uniqueUsers ?? 0;
  $("#mt-success").textContent = en.successRate != null ? `${en.successRate} %` : "—";
  $("#mt-avg").textContent = en.avgResponseMs != null ? `${en.avgResponseMs} мс` : "—";
  $("#mt-llm").textContent = en.llmSharePercent != null ? `${en.llmSharePercent} %` : "—";

  const intents = $("#tbl-intents tbody");
  intents.innerHTML = (en.intentBreakdown || []).map((r) =>
    `<tr><td>${esc(r.intent)}</td><td>${r.count}</td>` +
    `<td>${r.avgMs} мс</td><td>${r.failures}</td></tr>`).join("") ||
    `<tr><td colspan="4" class="muted">нет данных</td></tr>`;

  const users = $("#tbl-users tbody");
  users.innerHTML = (en.topUsers || []).map((r) =>
    `<tr><td>${esc(r.username)}</td><td>${r.count}</td>` +
    `<td>${r.avgMs} мс</td><td>${r.successRate}</td>` +
    `<td>${esc(r.lastSeen || "—")}</td></tr>`).join("") ||
    `<tr><td colspan="5" class="muted">нет данных</td></tr>`;

  const tl = $("#mt-timeline");
  const hours = en.hourlyTimeline || [];
  if (!hours.length) {
    tl.innerHTML = `<div class="timeline-empty">нет событий за 24 часа</div>`;
  } else {
    const max = Math.max(...hours.map((r) => r.requests), 1);
    tl.innerHTML = hours.map((r) => {
      const hp = Math.round((r.requests / max) * 100);
      return `<div class="bar${r.failures ? " fail" : ""}" style="height:${Math.max(4, hp)}%">` +
        `<span class="tip">${esc(r.hour)} — ${r.requests} запр., ${r.failures} сбоев, ${r.avgMs} мс</span></div>`;
    }).join("");
  }

  const recent = $("#tbl-recent tbody");
  recent.innerHTML = (en.recentEvents || []).map((r) =>
    `<tr><td>${esc(fmtTime(r.created_at))}</td><td>${esc(r.username)}</td>` +
    `<td>${esc(r.intent)}</td><td>${esc((r.command_text || "").slice(0, 60))}</td>` +
    `<td>${r.response_ms}</td><td>${r.success ? "✔" : "✘"}</td>` +
    `<td>${r.used_llm ? "LLM" : "—"}</td></tr>`).join("") ||
    `<tr><td colspan="7" class="muted">нет данных</td></tr>`;
}

/* ------------------------------------------------------------- errors */
const ERR_OFFSET = { value: 0 };
async function loadErrors(reset) {
  if (reset) ERR_OFFSET.value = 0;
  const params = new URLSearchParams({
    limit: "50", offset: String(ERR_OFFSET.value),
  });
  if (errLevel().value) params.set("level", errLevel().value);
  if (errResolved().value) params.set("resolved", errResolved().value);
  if (errSearch().value.trim()) params.set("search", errSearch().value.trim());
  try {
    const res = await api("/api/errors?" + params);
    renderErrors(res);
  } catch (e) { toast("Ошибки: " + e.message, true); }
}

function errLevel() { return $("#err-level"); }
function errResolved() { return $("#err-resolved"); }
function errSearch() { return $("#err-search"); }

function renderErrors(res) {
  const s = res.summary || {};
  $("#badge-unresolved").textContent = `нерешённых: ${s.unresolved ?? 0}`;
  $("#badge-critical").textContent = `critical: ${s.critical ?? 0}`;
  $("#badge-error").textContent = `error: ${s.error ?? 0}`;
  $("#badge-warning").textContent = `warning: ${s.warning ?? 0}`;

  const tb = $("#tbl-errors tbody");
  tb.innerHTML = (res.items || []).map((r) => `
    <tr>
      <td>${r.id}</td>
      <td>${esc(fmtTime(r.created_at))}</td>
      <td><span class="lvl-cell ${esc(r.level)}">${esc(r.level)}</span></td>
      <td>${esc(r.source)}</td>
      <td>${esc(r.error_type)}</td>
      <td title="${esc(r.stack_trace || "")}">${esc((r.message || "").slice(0, 140))}</td>
      <td>${esc(r.username || "—")}</td>
      <td>${r.resolved
        ? `<span class="status-res">решена</span>`
        : `<span class="status-unres">открыта</span>`}</td>
      <td>
        ${r.resolved ? "" : `<button class="btn" data-resolve="${r.id}">Решена</button>`}
        <button class="btn danger" data-del="${r.id}">✕</button>
      </td>
    </tr>`).join("") ||
    `<tr><td colspan="9" class="muted">— записей нет —</td></tr>`;

  $("#err-more").textContent =
    res.total > (res.items || []).length + ERR_OFFSET.value
      ? `показано ${res.items.length} из ${res.total} (остальное — по фильтрам)` : "";
}

$("#tbl-errors").addEventListener("click", async (e) => {
  const resolveBtn = e.target.closest("[data-resolve]");
  const delBtn = e.target.closest("[data-del]");
  if (resolveBtn) {
    const id = Number(resolveBtn.dataset.resolve);
    const note = prompt("Комментарий к решению (необязательно):") || undefined;
    try { await api(`/api/errors/${id}/resolve`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ resolved: true, note }),
    }); loadErrors(); }
    catch (err) { toast(err.message, true); }
  }
  if (delBtn) {
    if (!confirm("Удалить запись #" + delBtn.dataset.del + "?")) return;
    try { await api(`/api/errors/${delBtn.dataset.del}`, { method: "DELETE" }); loadErrors(); }
    catch (err) { toast(err.message, true); }
  }
});
$("#btn-err-refresh").onclick = () => loadErrors(true);
$("#err-level").onchange = () => loadErrors(true);
$("#err-resolved").onchange = () => loadErrors(true);
$("#err-search").oninput = (() => {
  let t; return () => { clearTimeout(t); t = setTimeout(() => loadErrors(true), 400); };
})();
$("#btn-err-clear").onclick = async () => {
  if (!confirm("Удалить все решённые записи?")) return;
  try { const r = await api("/api/errors", { method: "DELETE" }); toast(`Удалено: ${r.deleted}`); loadErrors(); }
  catch (e) { toast(e.message, true); }
};
$("#btn-err-add").onclick = async () => {
  const message = prompt("Текст записи об ошибке:");
  if (!message) return;
  try { await post("/api/errors", { message, source: "web.manual" }); toast("Запись добавлена"); loadErrors(); }
  catch (e) { toast(e.message, true); }
};

/* ------------------------------------------------------------- settings */
const SETTINGS_SCHEMA = [
  { legend: "Rocket.Chat", fields: [
    ["RC_URL", "Адрес сервера (RC_URL)"],
    ["RC_BOT_USER", "Логин бота (RC_BOT_USER)"],
    ["RC_BOT_PASSWORD", "Пароль бота (RC_BOT_PASSWORD)", "secret"],
    ["RC_POLL_INTERVAL", "Интервал опроса, сек (RC_POLL_INTERVAL)"],
    ["RC_STARTUP_CHANNEL", "Канал статусов (RC_STARTUP_CHANNEL)"],
    ["RC_VERIFY_SSL", "Проверка SSL true/false (RC_VERIFY_SSL)"],
    ["RC_CA_BUNDLE", "CA-бандл (RC_CA_BUNDLE)"],
  ]},
  { legend: "База данных (MySQL)", fields: [
    ["DB_URL", "Полная строка SQLAlchemy (DB_URL)", "secret"],
    ["DB_HOST", "Хост (DB_HOST)"],
    ["DB_PORT", "Порт (DB_PORT)"],
    ["DB_NAME", "База (DB_NAME)"],
    ["DB_USER", "Пользователь (DB_USER)"],
    ["DB_PASSWORD", "Пароль (DB_PASSWORD)", "secret"],
    ["DB_SPEC_TABLE", "Таблица спецификаций (DB_SPEC_TABLE)"],
    ["DB_PSIDATA_TABLE", "Таблица psidata (DB_PSIDATA_TABLE)"],
    ["DB_PSIDATA_TEMP_TABLE", "Таблица температур (DB_PSIDATA_TEMP_TABLE)"],
    ["DB_SPC_MAP_TABLE", "Таблица spc_map (DB_SPC_MAP_TABLE)"],
    ["DB_PSIDATA_MAP_TABLE", "Таблица psidata_map (DB_PSIDATA_MAP_TABLE)"],
    ["DB_PROTOCOL_HEADER_TABLE", "Таблица заголовков протоколов (DB_PROTOCOL_HEADER_TABLE)"],
  ]},
  { legend: "LLM (AI-разбор команд)", fields: [
    ["LLM_ENABLED", "Включён true/false (LLM_ENABLED)"],
    ["LLM_BASE_URL", "OpenAI-совместимый API (LLM_BASE_URL)"],
    ["LLM_MODEL", "Модель (LLM_MODEL)"],
    ["LLM_API_KEY", "API-ключ (LLM_API_KEY)", "secret"],
    ["LLM_TIMEOUT", "Таймаут запроса, сек (LLM_TIMEOUT)"],
    ["LLM_TEMPERATURE", "Температура 0..1 (LLM_TEMPERATURE)"],
    ["LLM_MAX_TOKENS", "Макс. токенов ответа (LLM_MAX_TOKENS)"],
  ]},
  { legend: "SQL-режим: сервер Sql-web-client", fields: [
    ["SQLWEB_ENABLED", "Режим включён true/false (SQLWEB_ENABLED)"],
    ["SQLWEB_BASE_URL", "Адрес сервера, по умолчанию http://D-0215:8000 (SQLWEB_BASE_URL)"],
    ["SQLWEB_LOGIN", "Сервисный логин, по умолчанию admin (SQLWEB_LOGIN)"],
    ["SQLWEB_PASSWORD", "Сервисный пароль, по умолчанию admin (SQLWEB_PASSWORD)", "secret"],
    ["SQLWEB_ADMIN_PASSWORD", "Запасной пароль входа в режим без БД (SQLWEB_ADMIN_PASSWORD)", "secret"],
    ["SQLWEB_SESSION_HOURS", "Жизнь сессии SQL-режима, ч (SQLWEB_SESSION_HOURS)"],
    ["SQLWEB_DEFAULT_CONNECTION_ID", "Подключение по умолчанию, 0 = спросить (SQLWEB_DEFAULT_CONNECTION_ID)"],
    ["SQLWEB_TIMEOUT", "Таймаут HTTP-запросов, сек (SQLWEB_TIMEOUT)"],
    ["SQLWEB_VERIFY_SSL", "Проверка SSL true/false (SQLWEB_VERIFY_SSL)"],
    ["SQLWEB_CA_BUNDLE", "CA-бандл (SQLWEB_CA_BUNDLE)"],
  ]},
  { legend: "SQL-режим: вывод в чате", fields: [
    ["SQLWEB_PAGE_SIZE", "Строк на страницу просмотра (SQLWEB_PAGE_SIZE)"],
    ["SQLWEB_MAX_ROWS_IN_CHAT", "Макс. строк превью в чате (SQLWEB_MAX_ROWS_IN_CHAT)"],
    ["SQLWEB_CELL_LIMIT", "Ширина ячейки таблицы, симв. (SQLWEB_CELL_LIMIT)"],
  ]},
  { legend: "SQL-режим: LLM-помощники и PDF", fields: [
    ["SQLWEB_LLM_ENABLED", "LLM-разбор фраз (отключаемо) (SQLWEB_LLM_ENABLED)"],
    ["SQLWEB_LLM_SQL", "LLM пишет SQL по `sql ai` (отключаемо) (SQLWEB_LLM_SQL)"],
    ["SQLWEB_LLM_MAX_TABLES", "Имён таблиц в контексте LLM (SQLWEB_LLM_MAX_TABLES)"],
    ["SQLWEB_LLM_SCHEMA_LIMIT", "Структур таблиц в контексте LLM (SQLWEB_LLM_SCHEMA_LIMIT)"],
    ["SQLWEB_QUERY_PDF", "Большие выборки PDF-файлом (SQLWEB_QUERY_PDF)"],
    ["SQLWEB_PDF_ROWS_MIN", "Порог строк для PDF (SQLWEB_PDF_ROWS_MIN)"],
  ]},
  { legend: "SQL-режим: сценарии, графики, статистика", fields: [
    ["SQLWEB_SCENARIOS_ENABLED", "Сценарии/графики/статистика включены (SQLWEB_SCENARIOS_ENABLED)"],
    ["SQLWEB_SCENARIOS_FILE", "Файл хранилища сценариев, пусто = data/sqlweb_scenarios.json (SQLWEB_SCENARIOS_FILE)"],
  ]},
  { legend: "Режим документации: сервер Documentation_Editor", fields: [
    ["DOCSWEB_ENABLED", "Режим включён true/false (DOCSWEB_ENABLED)"],
    ["DOCSWEB_BASE_URL", "Адрес сервера, по умолчанию http://127.0.0.1:8097 (DOCSWEB_BASE_URL)"],
    ["DOCSWEB_LOGIN", "Сервисный логин, по умолчанию admin (DOCSWEB_LOGIN)"],
    ["DOCSWEB_PASSWORD", "Сервисный пароль, по умолчанию admin (DOCSWEB_PASSWORD)", "secret"],
    ["DOCSWEB_ADMIN_PASSWORD", "Запасной пароль входа в режим без БД (DOCSWEB_ADMIN_PASSWORD)", "secret"],
    ["DOCSWEB_SESSION_HOURS", "Жизнь сессии режима документации, ч (DOCSWEB_SESSION_HOURS)"],
    ["DOCSWEB_TIMEOUT", "Таймаут HTTP-запросов, сек (DOCSWEB_TIMEOUT)"],
    ["DOCSWEB_VERIFY_SSL", "Проверка SSL true/false (DOCSWEB_VERIFY_SSL)"],
    ["DOCSWEB_CA_BUNDLE", "CA-бандл (DOCSWEB_CA_BUNDLE)"],
    ["DOCSWEB_LIST_LIMIT", "Статей/записей в списках в чате (DOCSWEB_LIST_LIMIT)"],
    ["DOCSWEB_REV_LIMIT", "Ревизий в списке в чате (DOCSWEB_REV_LIMIT)"],
    ["DOCSWEB_PDF_CHARS_MIN", "Порог символов текста для PDF (DOCSWEB_PDF_CHARS_MIN)"],
    ["DOCSWEB_COMMANDS_ENABLED", "Сохранённые команды включены (DOCSWEB_COMMANDS_ENABLED)"],
    ["DOCSWEB_COMMANDS_FILE", "Файл хранилища команд, пусто = data/docsweb_commands.json (DOCSWEB_COMMANDS_FILE)"],
  ]},
  { legend: "Установки W2200: состояние и скриншоты", fields: [
    ["MAIN_SERVERLIST_TABLE", "Таблица адресов серверов приложений из БД (MAIN_SERVERLIST_TABLE)"],
    ["MAIN_SERVER_SCHEME", "Схема URL серверов: http/https (MAIN_SERVER_SCHEME)"],
    ["MAIN_SERVERS_TIMEOUT", "Таймаут ОДНОГО сервера при переборе, сек (MAIN_SERVERS_TIMEOUT)"],
    ["MAIN_BASE_URL", "Запасной адрес портала без serverlist, пусто = только метаданные (MAIN_BASE_URL)"],
    ["MAIN_LOGIN", "ID пользователя для входа, пусто = автовход из БД (MAIN_LOGIN)"],
    ["MAIN_PASSWORD", "Пароль пользователя портала (MAIN_PASSWORD)", "secret"],
    ["MAIN_AUTOLOGIN", "Автовход учёткой из БД true/false (MAIN_AUTOLOGIN)"],
    ["MAIN_TIMEOUT", "Таймаут HTTP-запросов, сек (MAIN_TIMEOUT)"],
    ["MAIN_VERIFY_SSL", "Проверка SSL true/false (MAIN_VERIFY_SSL)"],
    ["MAIN_CA_BUNDLE", "CA-бандл (MAIN_CA_BUNDLE)"],
    ["DB_W2200_STATUS_TABLE", "Таблица состояния камер (DB_W2200_STATUS_TABLE)"],
    ["DB_W2200_SCREENS_TABLE", "Таблица метаданных скринов (DB_W2200_SCREENS_TABLE)"],
    ["DB_PROGRAM_OPTIONS_TABLE", "Справочник установок (DB_PROGRAM_OPTIONS_TABLE)"],
    ["DB_MACHINES_TABLE", "Справочник машин (DB_MACHINES_TABLE)"],
    ["W2200_FRESH_MINUTES", "Свежесть записи камеры, мин (W2200_FRESH_MINUTES)"],
    ["W2200_STATUS_LIMIT", "Строк w2200_status за запрос (W2200_STATUS_LIMIT)"],
    ["W2200_SCREENS_LIMIT", "Строк w2200_screens за запрос (W2200_SCREENS_LIMIT)"],
  ]},
  { legend: "Прочее", fields: [
    ["BOT_REPORTS_DIR", "Папка PDF-отчётов (BOT_REPORTS_DIR)"],
    ["BOT_LOG_LEVEL", "Уровень логов (BOT_LOG_LEVEL)"],
    ["BOT_MAX_ROWS_IN_CHAT", "Макс. строк в чате (BOT_MAX_ROWS_IN_CHAT)"],
    ["BOT_FONTS_DIR", "Папка шрифтов (BOT_FONTS_DIR)"],
    ["ALERT_CHANNEL", "Канал alert-сервера (ALERT_CHANNEL)"],
    ["PSI_CHANNEL", "Канал событий ПСИ Start/Stop, по умолчанию PKRF_Notification (PSI_CHANNEL)"],
    ["ALERT_HTTP_HOST", "Alert: хост (ALERT_HTTP_HOST)"],
    ["ALERT_HTTP_PORT", "Alert: порт (ALERT_HTTP_PORT)"],
    ["ALERT_HTTP_TOKEN", "Alert: токен (ALERT_HTTP_TOKEN)", "secret"],
  ]},
  { legend: "Авторизация веб-консоли", fields: [
    ["WEB_UI_PASSWORD", "Пароль без БД (WEB_UI_PASSWORD)", "secret"],
    ["WEB_UI_SESSION_HOURS", "Жизнь сессии, ч (WEB_UI_SESSION_HOURS)"],
    ["DB_AUTH_USERS_TABLE", "Таблица пользователей (DB_AUTH_USERS_TABLE)"],
    ["DB_AUTH_ROLES_TABLE", "Таблица ролей (DB_AUTH_ROLES_TABLE)"],
    ["DB_AUTH_ROLES_DATA_TABLE", "Таблица прав ролей (DB_AUTH_ROLES_DATA_TABLE)"],
    ["DB_AUTH_ADMIN_ROLE", "Роль с доступом (DB_AUTH_ADMIN_ROLE)"],
    ["DB_AUTH_BOT_FEATURE", "Право в users_roles_data (DB_AUTH_BOT_FEATURE)"],
  ]},
];

async function loadSettings() {
  try {
    state.settings = await api("/api/settings");
    renderSettings();
  } catch (e) { toast("Настройки: " + e.message, true); }
}

function renderSettings() {
  const s = state.settings;
  $("#set-env-path").textContent = s.envFilePath || ".env";
  const form = $("#settings-form");
  form.innerHTML = SETTINGS_SCHEMA.map((sec) => `
    <fieldset><legend>${esc(sec.legend)}</legend>
      ${sec.fields.map(([key, label, kind]) => {
        const isSecret = kind === "secret";
        const val = isSecret ? "" : (s.values[key] ?? "");
        const badge = isSecret
          ? (s.secretSet && s.secretSet[key]
              ? `<span class="secret-ok">● установлен</span>`
              : `<span class="muted">○ не задан</span>`)
          : "";
        const clearChk = isSecret
          ? `<label class="clear-sekret"><input type="checkbox" data-clear="${key}"> очистить</label>`
          : "";
        return `<div class="field">
          <label for="set-${key}">${esc(label)} ${badge}</label>
          <input id="set-${key}" data-key="${key}" type="${isSecret ? "password" : "text"}"
                 value="${esc(val)}" placeholder="${isSecret ? "введите новое значение" : ""}"
                 autocomplete="off">
          ${clearChk}
        </div>`;
      }).join("")}
    </fieldset>`).join("");
}

function collectSettings() {
  const values = {}, clearSecrets = {};
  $$("#settings-form [data-key]").forEach((inp) => {
    values[inp.dataset.key] = inp.value;
  });
  $$("#settings-form [data-clear]").forEach((chk) => {
    if (chk.checked) clearSecrets[chk.dataset.clear] = true;
  });
  return { values, clearSecrets };
}

$("#btn-settings-save").onclick = async () => {
  try {
    const body = collectSettings();
    const res = await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    toast("Настройки сохранены в .env. Требуется перезапуск приложения.");
    state.settings = res;
    renderSettings();
  } catch (e) { toast("Сохранение: " + e.message, true); }
};

async function showSettingsResult(fn) {
  const el = $("#settings-result");
  el.hidden = false;
  el.textContent = "Проверка…";
  try {
    const res = await fn();
    el.textContent = JSON.stringify(res, null, 2);
    if (res && res.ok === false) toast(res.error || "Проверка не прошла", true);
  } catch (e) { el.textContent = "Ошибка: " + e.message; }
}

$("#btn-test-db").onclick = () => showSettingsResult(() => post("/api/settings/test-db", { values: collectSettings().values }));
$("#btn-test-rc").onclick = () => showSettingsResult(() => post("/api/settings/test-rc", { values: collectSettings().values }));
$("#btn-test-llm").onclick = () => showSettingsResult(() => post("/api/settings/test-llm", { values: collectSettings().values }));
$("#btn-test-sqlweb").onclick = () => showSettingsResult(() => post("/api/settings/test-sqlweb", { values: collectSettings().values }));
$("#btn-test-docsweb").onclick = () => showSettingsResult(() => post("/api/settings/test-docsweb", { values: collectSettings().values }));

/* ------------------------------------------------------------- statusbar */
function renderStatusbar(h) {
  if (h && h.ok) {
    $("#sb-health").textContent =
      `API: ok · версия ${h.version} · БД: ${h.db && h.db.connected ? h.db.driver : "недоступна"}`;
  }
}

/* ------------------------------------------------------------- boot */
window.addEventListener("DOMContentLoaded", async () => {
  await refreshAuth(); // состояние сессии определяет, какие панели открыты
  try {
    const h = await api("/api/health");
    state.health = h;
    $("#app-version").textContent = "v" + h.version;
    setBotStatus(h.bot);
    state.db = h.db; renderDb(); renderStatusbar(h);
  } catch (e) {
    $("#sb-health").textContent = "API недоступен: " + e.message;
  }
  if (isAuthed()) {
    try {
      const logs = await api("/api/logs?limit=300");
      state.logs = logs.items;
      renderLogs();
    } catch { /* ignore */ }
    wsConnect();
  } else {
    // обзор без входа: живое обновление по публичным API
    startPolling();
    try {
      const m = await api("/api/metrics");
      state.system = m.system;
      renderSystem();
    } catch { /* ignore */ }
  }
  setInterval(refreshHealth, 15000);
});
