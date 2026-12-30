const $ = (id) => document.getElementById(id);
const LIST_PAGE_SIZE = 60;
const state = {
  settings: {},
  groups: [],
  groupsLoading: false,
  selected: new Set(),
  providers: [],
  jobId: "",
  lastJobId: "",
  seenLatestJobId: "",
  jobPollFailures: 0,
  jobPollTimer: null,
  jobStartedAt: 0,
  jobElapsedTimer: null,
  liveVersion: -1,
  liveMessages: [],
  liveVisibleItems: [],
  liveAlertsOnly: false,
  livePendingRender: false,
  statusInFlight: false,
  liveInFlight: false,
  askInFlight: false,
  startingSummary: false,
  initialized: false,
  templatesLoaded: false,
  currentJob: null,
  checkedTodos: {},
  askHistory: [],
  sessionTokens: 0,
  sessionCachedTokens: 0,
  countedTokenKeys: new Set(),
  lastResources: [],
  lastResourcesData: null,
  resourceType: "all",
  resourceSeq: 0,
  lastSearchResults: [],
  lastSearchKeyword: "",
  searchSeq: 0,
  leaderboardPageLimit: LIST_PAGE_SIZE,
  livePageLimit: LIST_PAGE_SIZE,
  searchPageLimit: LIST_PAGE_SIZE,
  resourcePageLimit: LIST_PAGE_SIZE,
  lastStats: null,
  lastStatsBrief: "",
  statsSeq: 0,
  statsDatesGroupId: "",
  statsTrendGroupId: "",
  statsSortKey: "count",
  statsSortDir: "desc",
  status: {},
  connecting: false,
  bookmarks: {},
  templates: [],
  startupNotice: "",
  monitorNotice: "",
  sessionExpired: false,
  timers: [],
};

function stopElapsedTicker() {
  if (state.jobElapsedTimer) {
    clearInterval(state.jobElapsedTimer);
    state.jobElapsedTimer = null;
  }
  state.jobStartedAt = 0;
  if ($("progressElapsed")) $("progressElapsed").textContent = "";
}

function startElapsedTicker(createdAt = "") {
  stopElapsedTicker();
  const parsed = createdAt ? Date.parse(createdAt) : NaN;
  state.jobStartedAt = Number.isFinite(parsed) ? parsed : Date.now();
  const update = () => {
    const el = $("progressElapsed");
    if (!el || !state.jobStartedAt) return;
    const sec = Math.max(0, Math.floor((Date.now() - state.jobStartedAt) / 1000));
    el.textContent = sec >= 60 ? `已用 ${Math.floor(sec / 60)}m ${sec % 60}s` : `已用 ${sec}s`;
  };
  update();
  state.jobElapsedTimer = setInterval(update, 1000);
}

function clearBackgroundTimers() {
  state.timers.forEach((id) => clearInterval(id));
  state.timers = [];
  if (state.jobPollTimer) {
    clearTimeout(state.jobPollTimer);
    state.jobPollTimer = null;
  }
  stopElapsedTicker();
}

function applyTheme(theme) {
  const isLight = theme === "light";
  if (isLight) {
    document.documentElement.dataset.theme = "light";
  } else {
    delete document.documentElement.dataset.theme;
  }
  const btn = $("btnTheme");
  if (btn) btn.setAttribute("aria-pressed", String(!isLight));
  try {
    localStorage.setItem("ds_theme", isLight ? "light" : "dark");
  } catch (_) {}
}

function initTheme() {
  try {
    const saved = localStorage.getItem("ds_theme");
    applyTheme(saved === "dark" ? "dark" : "light");
  } catch (_) {
    applyTheme("light");
  }
}

// Apply saved theme immediately on script parse to eliminate dark-mode white flash (FOUC) while keeping CSP 'self'.
initTheme();

function renderSafeValue(value) {
  const raw = String(value || "").trim();
  if (!raw) return "";
  if (/^https?:\/\/\S+$/i.test(raw)) {
    try {
      const u = new URL(raw);
      if (u.protocol === "http:" || u.protocol === "https:") {
        const safeHref = escapeHtml(u.href);
        return `<a class="summary-link" href="${safeHref}" target="_blank" rel="noopener noreferrer">${escapeHtml(raw)}</a>`;
      }
    } catch (_) {}
  }
  return escapeHtml(raw);
}
const providerDefaults = {
  openai: ["OpenAI", "https://api.openai.com/v1"],
  deepseek: ["DeepSeek", "https://api.deepseek.com"],
  kimi: ["Kimi (Moonshot)", "https://api.moonshot.cn/v1"],
  gemini: ["Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai"],
  qwen: ["通义千问", "https://dashscope.aliyuncs.com/compatible-mode/v1"],
  zhipu: ["智谱", "https://open.bigmodel.cn/api/paas/v4"],
  doubao: ["豆包", "https://ark.cn-beijing.volces.com/api/v3"],
  siliconflow: ["硅基流动", "https://api.siliconflow.cn/v1"],
  minimax: ["MiniMax", "https://api.minimax.cn/v1"],
  openrouter: ["OpenRouter", "https://openrouter.ai/api/v1"],
  custom: ["自定义兼容接口", ""],
};

function isLocalKeylessProvider(profile) {
  if (!profile) return false;
  if (profile.allow_empty_api_key) return true;
  if (profile.kind !== "custom" || !profile.base_url) return false;
  try {
    const host = new URL(profile.base_url).hostname.toLowerCase();
    if (host === "localhost" || host === "127.0.0.1" || host === "::1" || host === "0.0.0.0" || host.endsWith(".local")) {
      return true;
    }
    if (/^10\.\d+\.\d+\.\d+$/.test(host) || /^192\.168\.\d+\.\d+$/.test(host)) return true;
    const m = /^172\.(\d+)\.\d+\.\d+$/.exec(host);
    if (m && Number(m[1]) >= 16 && Number(m[1]) <= 31) return true;
  } catch (_) {}
  return false;
}

async function api(path, options = {}) {
  const { timeoutMs, headers, ...rest } = options;
  const isLongOp =
    path.startsWith("/api/update/") ||
    path === "/api/providers/test" ||
    path === "/api/providers/models" ||
    path === "/api/wechat/connect" ||
    path === "/api/monitor/start" ||
    path === "/api/messages/search" ||
    path === "/api/messages/resources" ||
    path === "/api/chat/ask" ||
    path === "/api/summary/combine" ||
    path === "/api/summary/retry-group" ||
    path === "/api/summary/text" ||
    path === "/api/summary/push-webhook" ||
    path === "/api/summary/save-vault" ||
    path === "/api/webhook/test" ||
    path.startsWith("/api/stats/today") ||
    path.startsWith("/api/stats/range") ||
    path === "/api/report/excel";
  const effectiveTimeout = typeof timeoutMs === "number" ? timeoutMs : isLongOp ? 180000 : 30000;
  const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = controller && effectiveTimeout > 0 ? setTimeout(() => controller.abort(), effectiveTimeout) : null;
  let response;
  try {
    response = await fetch(path, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(headers || {}) },
      ...(controller ? { signal: controller.signal } : {}),
      ...rest,
    });
  } catch (err) {
    if (err && err.name === "AbortError") {
      throw new Error("请求超时，请检查网络或代理设置后重试");
    }
    if (err instanceof TypeError) {
      throw new Error("无法连接本地服务，请确认应用仍在运行后刷新页面");
    }
    throw err;
  } finally {
    if (timer) clearTimeout(timer);
  }
  const type = response.headers.get("content-type") || "";
  let data;
  if (type.includes("json")) {
    try {
      data = await response.json();
    } catch (_) {
      data = { message: `接口返回格式异常 (${response.status})` };
    }
  } else {
    data = await response.text();
  }
  if (!response.ok) {
    const msg = (typeof data === "object" && data?.message) || `请求失败 (${response.status})`;
    if (response.status === 403 && !state.sessionExpired) {
      state.sessionExpired = true;
      clearBackgroundTimers();
      toast("本地会话已失效，请重新从应用打开看板", "error");
    }
    const err = new Error(msg);
    err.status = response.status;
    throw err;
  }
  return data;
}

function toast(message, kind = "") {
  const container = $("toastContainer");
  while (container.children.length >= 4) {
    container.firstElementChild.remove();
  }
  const node = document.createElement("div");
  node.className = `toast ${kind}`;
  node.textContent = message;
  node.title = "点击关闭提示";
  node.onclick = () => node.remove();
  container.appendChild(node);
  setTimeout(() => node.remove(), 4200);
}

function fmt(n) {
  return Number(n || 0).toLocaleString("zh-CN");
}

function inputTime(value) {
  const d = value ? new Date(value) : new Date();
  const z = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${z(d.getMonth() + 1)}-${z(d.getDate())}T${z(d.getHours())}:${z(d.getMinutes())}`;
}

const _HTML_ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
function escapeHtml(value) {
  return value == null ? "" : String(value).replace(/[&<>"']/g, (ch) => _HTML_ESC[ch]);
}

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  const ok = document.execCommand("copy");
  ta.remove();
  if (!ok) throw new Error("浏览器拒绝写入剪贴板，请手动复制");
}

function debounce(fn, waitMs) {
  let timer = null;
  return (...args) => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => fn(...args), waitMs);
  };
}

async function loadAccounts() {
  const btn = $("btnReloadAccounts");
  if (btn) btn.disabled = true;
  try {
    const data = await api("/api/accounts");
    const accounts = Array.isArray(data?.accounts) ? data.accounts : [];
    const select = $("accountSelect");
    select.innerHTML = "";
    if (!accounts.length) select.add(new Option("未发现微信 4.x 数据目录", ""));
    accounts.forEach((a) =>
      select.add(new Option(`${a.wxid} · ${new Date(a.last_activity * 1000).toLocaleString()}`, a.account))
    );
    const saved = state.settings.selected_account;
    if (saved && [...select.options].some((o) => o.value === saved)) {
      select.value = saved;
    }
    syncConnectButtonState();
    syncOnboardingGuide();
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function syncOnboardingGuide() {
  const bar = $("onboardingBar");
  if (!bar) return;
  const connected = !!state.status.connected;
  const hasGroups = state.selected.size > 0 || (state.settings.selected_groups || []).length > 0;
  const activeId = $("summaryProvider")?.value || state.settings.active_provider_id || "";
  const activeProfile =
    state.providers.find((p) => p.id === activeId) ||
    state.providers.find((p) => (p.api_key_saved || isLocalKeylessProvider(p)) && p.model);
  const providerReady = !!(
    activeProfile &&
    (activeProfile.api_key_saved || isLocalKeylessProvider(activeProfile)) &&
    activeProfile.model
  );

  const setChip = (id, done, next, labelDone, labelTodo) => {
    const el = $(id);
    if (!el) return;
    el.classList.toggle("is-done", done);
    el.classList.toggle("is-next", !done && next);
    el.textContent = done ? `✓ ${labelDone}` : labelTodo;
  };
  setChip("guideStepWechat", connected, !connected, "已连接微信", "1. 连接微信账号");
  setChip("guideStepGroups", hasGroups, connected && !hasGroups, "已选群聊", "2. 选择并保存群聊");
  setChip("guideStepProvider", providerReady, connected && hasGroups && !providerReady, "AI 平台就绪", "3. 配置 AI 平台与 Key");

  const testBtn = $("btnGuideTestProvider");
  if (testBtn) testBtn.classList.toggle("hidden", !activeProfile);
  bar.classList.toggle("hidden", connected && hasGroups && providerReady);
}

async function quickTestActiveProvider() {
  const btn = $("btnGuideTestProvider");
  const activeId = $("summaryProvider")?.value || state.settings.active_provider_id || state.providers[0]?.id || "";
  if (!activeId) {
    $("settingsDialog")?.showModal();
    return toast("请先新建并保存一个 AI 平台配置", "error");
  }
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "测试连接中…";
  }
  try {
    const res = await api("/api/providers/test", {
      method: "POST",
      body: JSON.stringify({ id: activeId }),
    });
    toast(res.message || "AI 平台连接测试成功", "success");
  } catch (e) {
    toast(e.message || "连接测试失败，请检查 Key 或代理设置", "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
}

async function loadSettings(opts = {}) {
  state.settings = await api("/api/settings");
  state.providers = state.settings.providers || [];
  if (opts.syncSelected || !state.initialized) {
    state.selected = new Set((state.settings.selected_groups || []).map((g) => g.id));
    updateGroupCount();
  }
  $("scheduleEnabled").checked = !!state.settings.schedule_enabled;
  $("scheduleTime").value = state.settings.daily_summary_time || "23:30";
  if ($("scheduleMode")) $("scheduleMode").value = state.settings.schedule_mode || "daily";
  if ($("scheduleWeekday")) $("scheduleWeekday").value = String(state.settings.schedule_weekday ?? 4);
  if ($("scheduleWeekdayWrap")) {
    $("scheduleWeekdayWrap").classList.toggle("hidden", ($("scheduleMode")?.value || "daily") !== "weekly");
  }
  if ($("togglePrivateChats")) $("togglePrivateChats").checked = !!state.settings.include_private_chats;
  if ($("mcpEnabled")) $("mcpEnabled").checked = !!state.settings.mcp_enabled;
  if ($("mcpRedactPii")) $("mcpRedactPii").checked = state.settings.mcp_redact_pii !== false;
  $("proxyUrl").value = state.settings.proxy_url || "";
  $("proxyUsername").value = state.settings.proxy_username || "";
  $("proxyPassword").placeholder = state.settings.proxy_password_saved
    ? "已安全保存；留空保持不变"
    : "可选；填写后加密保存";
  const savedBackfill = state.settings.first_backfill || {};
  const firstSelected = (state.settings.selected_groups || []).find((g) => savedBackfill[g.id]);
  if (firstSelected && savedBackfill[firstSelected.id]) {
    $("firstBackfill").value = savedBackfill[firstSelected.id].slice(0, 16);
  }
  if ($("summaryTemplate") && state.settings.summary_template) {
    if ([...$("summaryTemplate").options].some((o) => o.value === state.settings.summary_template)) {
      $("summaryTemplate").value = state.settings.summary_template;
    }
  }
  if ($("summaryCustomPrompt") && typeof state.settings.custom_prompt === "string" && (!state.initialized || opts.syncSelected)) {
    $("summaryCustomPrompt").value = state.settings.custom_prompt;
  }
  if ($("summaryRedactPii")) {
    $("summaryRedactPii").checked = !!state.settings.redact_pii;
  }
  if ($("ignoredSendersInput")) {
    const senders = Array.isArray(state.settings.ignored_senders) ? state.settings.ignored_senders : [];
    $("ignoredSendersInput").value = senders.join(", ");
  }
  if ($("ignoredKeywordsInput")) {
    const kws = Array.isArray(state.settings.ignored_keywords) ? state.settings.ignored_keywords : [];
    $("ignoredKeywordsInput").value = kws.join(", ");
  }
  syncCustomTemplateControls();
  const watchList = Array.isArray(state.settings.watch_keywords) ? state.settings.watch_keywords : [];
  if ($("watchKeywordsInput")) $("watchKeywordsInput").value = watchList.join(", ");
  if ($("watchNotifyDesktop")) $("watchNotifyDesktop").checked = state.settings.watch_notify_desktop !== false;
  if ($("watchNotifyWebhook")) $("watchNotifyWebhook").checked = !!state.settings.watch_notify_webhook;
  if ($("watchSummaryLabel")) {
    $("watchSummaryLabel").textContent = watchList.length
      ? `🔔 实时关键词提醒（已监控 ${watchList.length} 个词）`
      : "🔔 实时关键词提醒（未配置）";
  }
  if ($("webhookKind")) $("webhookKind").value = state.settings.webhook_kind || "wecom";
  if ($("webhookUrl")) {
    $("webhookUrl").value = "";
    $("webhookUrl").placeholder = state.settings.webhook_url_saved
      ? `已加密保存（${state.settings.webhook_url_preview || "已配置"}）；留空保持不变`
      : "填写 https://... 机器人 Webhook 地址";
  }
  if ($("webhookSecret")) {
    $("webhookSecret").value = "";
    $("webhookSecret").placeholder = state.settings.webhook_secret_saved
      ? "已加密保存；留空保持不变"
      : "可选；填写后加密保存";
  }
  if ($("webhookAutoSchedule")) $("webhookAutoSchedule").checked = !!state.settings.webhook_auto_schedule;
  if ($("webhookWatchPush")) $("webhookWatchPush").checked = !!state.settings.watch_notify_webhook;
  if ($("vaultDirInput")) $("vaultDirInput").value = state.settings.vault_dir || "";
  if ($("vaultAutoSchedule")) $("vaultAutoSchedule").checked = !!state.settings.vault_auto_schedule;
  if ($("autostartEnabled")) {
    const autoInfo = state.settings.autostart || {};
    $("autostartEnabled").checked = !!autoInfo.enabled;
    $("autostartEnabled").disabled = autoInfo.supported === false;
  }
  if ($("posterThemeSelect") && state.settings.poster_theme) {
    if ([...$("posterThemeSelect").options].some((o) => o.value === state.settings.poster_theme)) {
      $("posterThemeSelect").value = state.settings.poster_theme;
    }
  }
  updateGroupTemplateHint();
  if (state.settings.secrets_warning) {
    toast(state.settings.secrets_warning, "error");
  }
  if (state.settings.settings_warning) {
    toast(state.settings.settings_warning, "error");
  }
  renderProviders();
  refreshGroupSelects();
  syncOnboardingGuide();
}

function templateDisplayName(tplId) {
  const found = (state.templates || []).find((t) => t.id === tplId);
  if (found) return found.name;
  const fallback = {
    general: "通用标准",
    work: "工作协作",
    tech: "技术研发",
    info: "资讯情报",
    study: "学习研讨",
    casual: "轻松日常",
    concise: "极简省流",
  };
  return fallback[tplId] || tplId || "";
}

function updateGroupTemplateHint() {
  const hint = $("groupTemplateHint");
  if (!hint) return;
  const map = state.settings.group_templates || {};
  const chosen = statsGroupOptions();
  const boundPairs = chosen
    .filter((g) => map[g.id])
    .map((g) => `${g.name || g.id}→${templateDisplayName(map[g.id])}`);
  if (boundPairs.length) {
    const shown = boundPairs.slice(0, 3).join("，") + (boundPairs.length > 3 ? ` 等 ${boundPairs.length} 群` : "");
    hint.textContent = `已绑定分群模板：${shown}（总结模板选“按分群配置”或定时总结时自动生效）`;
  } else {
    hint.textContent = "可为不同群聊绑定专属模板，多群或定时总结选“按分群配置”自动生效";
  }
}

async function loadSummaryBookmarks() {
  try {
    const data = await api("/api/summary/bookmarks");
    state.bookmarks = data.bookmarks || {};
    if (Array.isArray(data.templates) && data.templates.length) {
      state.templates = data.templates;
      const sel = $("summaryTemplate");
      if (sel) {
        const prev = state.templatesLoaded
          ? sel.value || state.settings.summary_template || "general"
          : state.settings.summary_template || sel.value || "general";
        sel.innerHTML = "";
        sel.add(new Option("按分群配置（自动）", "auto"));
        data.templates.forEach((t) => sel.add(new Option(t.is_custom ? `★ ${t.name}` : t.name, t.id)));
        if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
        state.templatesLoaded = true;
      }
      updateGroupTemplateHint();
      syncCustomTemplateControls();
    }
    updateBookmarkButtonState();
  } catch (_) {}
}

function latestBookmarkForSelected() {
  const chosen = statsGroupOptions();
  const stamps = chosen
    .map((g) => state.bookmarks[g.id])
    .filter((v) => typeof v === "string" && v.trim());
  if (!stamps.length) return "";
  // Use the earliest bookmark among selected groups so no group misses messages.
  stamps.sort();
  return stamps[0];
}

function updateBookmarkButtonState() {
  const btn = $("btnPresetBookmark");
  if (!btn) return;
  const stamp = latestBookmarkForSelected();
  if (stamp) {
    const clean = stamp.replace("T", " ");
    const shortTs = clean.slice(0, 10) === todayDateStr() ? clean.slice(11, 16) : clean.slice(5, 16);
    btn.textContent = `🔖 接上次 · ${shortTs}`;
    btn.title = `从上次总结截止时间（${clean.slice(0, 16)}）继续增量总结`;
    btn.style.opacity = "";
  } else {
    btn.textContent = "🔖 接上次总结";
    btn.title = "完成任意一次总结后，可一键接续上次截止时间";
    btn.style.opacity = "0.72";
  }
}

function resetConnectedCaches() {
  state.liveVisibleItems = [];
  state.lastSearchResults = [];
  state.lastSearchKeyword = "";
  state.lastResources = [];
  state.lastResourcesData = null;
  state.askHistory = [];
  renderAskThread();
  if ($("msgSearchResults")) {
    $("msgSearchResults").innerHTML = "";
    $("msgSearchResults").classList.add("hidden");
  }
  if ($("resourceResults")) {
    $("resourceResults").innerHTML = "";
    $("resourceResults").classList.add("hidden");
  }
}

async function syncGroupsFromServer() {
  if (state.groupsLoading) return;
  state.groupsLoading = true;
  try {
    const data = await api("/api/groups");
    state.groups = data.groups || [];
    const savedSelected = state.status.selected_groups || state.settings.selected_groups || [];
    if (!state.selected.size && savedSelected.length) {
      state.selected = new Set(savedSelected.map((g) => g.id));
    }
    renderGroups();
    if ($("statsGroup").value) await refreshStats();
    if (state.status.is_monitoring) await loadLive(true);
  } catch (_) {
  } finally {
    state.groupsLoading = false;
  }
}

function syncConnectButtonState() {
  const btn = $("btnConnect");
  if (!btn) return;
  const connected = !!state.status.connected;
  const connectedAccount = state.status.account?.account || "";
  const selectedAccount = $("accountSelect")?.value || "";
  const sameConnectedAccount =
    connected && (!connectedAccount || !selectedAccount || selectedAccount === connectedAccount);
  const autoConnecting =
    !connected && (state.status.startup_state === "connecting" || !!state.status.connecting);

  btn.classList.remove("is-connected");
  if (state.connecting) {
    btn.disabled = true;
    btn.textContent = "正在获取内存密钥并解密索引…";
  } else if (autoConnecting) {
    btn.disabled = true;
    btn.textContent = "正在自动连接微信…";
  } else if (sameConnectedAccount) {
    btn.disabled = true;
    btn.classList.add("is-connected");
    btn.textContent = "已连接本地数据库";
  } else if (connected && selectedAccount && connectedAccount && selectedAccount !== connectedAccount) {
    btn.disabled = false;
    btn.textContent = "切换并连接本地数据库";
  } else {
    btn.disabled = !selectedAccount;
    btn.textContent = "授权并连接本地数据库";
  }
}

async function refreshStatus() {
  if (state.sessionExpired || document.visibilityState === "hidden" || state.statusInFlight) return;
  state.statusInFlight = true;
  try {
    state.status = await api("/api/status");
    const connected = state.status.connected;
    $("wechatBadge").className = `status-pill ${connected ? "status-on" : "status-off"}`;
    const startupConnecting = !connected && (state.status.startup_state === "connecting" || !!state.status.connecting);
    const startupMonitorInit = connected && state.status.startup_state === "starting_monitor" && !state.status.is_monitoring;
    const accountLabel =
      state.status.account?.nickname ||
      state.status.account?.wxid ||
      state.status.account?.account ||
      state.settings.selected_account ||
      "当前账号";
    $("wechatBadge").querySelector("span").textContent = connected
      ? `已连接 ${accountLabel}`
      : startupConnecting
      ? "正在自动连接微信…"
      : state.status.wechat_running
      ? "微信运行中 · 未连接"
      : "未检测到微信";
    $("accountState").className = `badge ${connected ? "badge-green" : "badge-gray"}`;
    $("accountState").textContent = connected ? "已连接" : startupConnecting ? "连接中" : "未连接";
    if ($("btnDisconnect")) $("btnDisconnect").classList.toggle("hidden", !connected);
    syncConnectButtonState();
    const monitorError = state.status.monitor_error || "";
    $("monitorBadge").className = `badge ${
      monitorError
        ? "badge-red"
        : state.status.is_monitoring
        ? "badge-green"
        : startupMonitorInit
        ? "badge-cyan"
        : "badge-gray"
    }`;
    $("monitorBadge").textContent = monitorError
      ? "读取异常"
      : state.status.is_monitoring
      ? "读取中"
      : startupMonitorInit
      ? "初始化中"
      : "已停止";
    $("btnMonitor").textContent = state.status.is_monitoring ? "■ 停止实时读取" : "▶ 启动实时读取";
    if (
      state.status.startup_state === "error" &&
      state.status.startup_message &&
      state.startupNotice !== state.status.startup_message
    ) {
      state.startupNotice = state.status.startup_message;
      toast(state.status.startup_message, "error");
    }
    if (monitorError && state.monitorNotice !== monitorError) {
      state.monitorNotice = monitorError;
      toast(monitorError, "error");
    }
    if (!monitorError) state.monitorNotice = "";
    if (connected && state.initialized && !state.groups.length && !state.groupsLoading) {
      syncGroupsFromServer();
    } else if (!connected && state.groups.length) {
      state.groups = [];
      state.liveMessages = [];
      state.liveVersion = -1;
      resetConnectedCaches();
      $("liveCount").textContent = "0";
      toggleGroupDropdown(false);
      renderGroups();
      renderLiveFeed();
    }
    const activeJob = state.status.active_summary_job_id || "";
    const latestJob = state.status.latest_summary_job_id || "";
    if (activeJob && !state.jobId && !state.startingSummary && activeJob !== state.lastJobId) {
      state.seenLatestJobId = latestJob || activeJob;
      resumeActiveJob(activeJob);
    } else if (
      latestJob &&
      !state.jobId &&
      !state.startingSummary &&
      latestJob !== state.seenLatestJobId &&
      (!state.currentJob || latestJob !== state.lastJobId)
    ) {
      state.seenLatestJobId = latestJob;
      resumeActiveJob(latestJob);
    }
    syncOnboardingGuide();
  } catch (_) {} finally {
    state.statusInFlight = false;
  }
}

async function connectWechat() {
  if (state.connecting) return;
  const account = $("accountSelect").value;
  if (!account) return toast("请选择微信账号", "error");
  if (state.status.connected && state.status.account?.account === account) {
    syncConnectButtonState();
    return;
  }
  state.connecting = true;
  syncConnectButtonState();
  try {
    const prevAccount = state.status.account?.account || "";
    const data = await api("/api/wechat/connect", { method: "POST", body: JSON.stringify({ account }) });
    if (prevAccount && prevAccount !== (data.account?.account || account)) {
      state.liveMessages = [];
      resetConnectedCaches();
      renderLiveFeed();
    }
    state.groups = data.groups || [];
    const validGroupIds = new Set(state.groups.map((g) => g.id));
    state.selected = new Set([...state.selected].filter((id) => validGroupIds.has(id)));
    state.liveVersion = -1;
    state.status = {
      ...state.status,
      connected: true,
      account: data.account || { account },
      startup_state: data.auto_monitor_started ? "starting_monitor" : state.status.startup_state,
    };
    renderGroups();
    await refreshStatus();
    loadSummaryBookmarks();
    const label = data.account.nickname || data.account.wxid || data.account.account || "当前账号";
    toast(
      data.auto_monitor_started ? `已连接 ${label}，正在自动启动实时读取` : `已连接 ${label}`,
      "success"
    );
    if (data.auto_monitor_started) {
      setTimeout(() => refreshStatus(), 1500);
    }
    if ($("statsGroup").value) {
      refreshStats().catch(() => {});
    }
  } catch (e) {
    toast(e.message, "error");
    if (/权限|解密信息/.test(e.message) && confirm("读取权限不足，是否以管理员身份重新启动应用？")) {
      try {
        await api("/api/wechat/relaunch-admin", { method: "POST", body: "{}" });
      } catch (adminError) {
        toast(adminError.message, "error");
      }
    }
  } finally {
    state.connecting = false;
    syncConnectButtonState();
  }
}

async function disconnectWechat() {
  const btn = $("btnDisconnect");
  if (btn) btn.disabled = true;
  try {
    await api("/api/wechat/disconnect", { method: "POST", body: "{}" });
    state.groups = [];
    state.liveMessages = [];
    state.liveVersion = -1;
    resetConnectedCaches();
    state.status = { ...state.status, connected: false, is_monitoring: false, account: {}, monitor_error: "" };
    $("liveCount").textContent = "0";
    toggleGroupDropdown(false);
    renderGroups();
    renderLiveFeed();
    syncConnectButtonState();
    await refreshStatus();
    toast("已断开微信连接并清理临时解密副本", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderGroups(refreshSelects = true, showAll = false) {
  const q = $("groupSearch").value.trim().toLowerCase();
  const box = $("groupPicker");
  box.innerHTML = "";
  const filtered = q ? state.groups.filter((g) => g.name.toLowerCase().includes(q)) : state.groups;
  if (!filtered.length) {
    box.innerHTML = '<div class="empty-state compact">没有匹配的群聊</div>';
  }
  const limit = showAll ? filtered.length : 80;
  const visible = filtered.slice(0, limit);
  const frag = document.createDocumentFragment();
  const groupTplMap = state.settings.group_templates || {};
  visible.forEach((g) => {
    const label = document.createElement("label");
    label.className = "group-option";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = state.selected.has(g.id);
    cb.dataset.gid = g.id;
    const name = document.createElement("span");
    name.textContent = g.is_private ? `[私聊] ${g.name}` : g.name;
    const right = document.createElement("small");
    const boundTpl = groupTplMap[g.id] ? `${templateDisplayName(groupTplMap[g.id])} · ` : "";
    right.textContent = g.is_private ? `${boundTpl}私聊` : `${boundTpl}${g.member_count || 0} 人`;
    label.append(cb, name, right);
    frag.appendChild(label);
  });
  if (filtered.length > visible.length) {
    const moreBtn = document.createElement("button");
    moreBtn.type = "button";
    moreBtn.className = "btn btn-secondary btn-xs";
    moreBtn.style.width = "100%";
    moreBtn.style.marginTop = "6px";
    moreBtn.textContent = `展开全部 ${filtered.length} 个会话（当前显示前 ${visible.length} 个）`;
    moreBtn.onclick = () => renderGroups(false, true);
    frag.appendChild(moreBtn);
  }
  box.appendChild(frag);
  updateGroupCount();
  if (refreshSelects) refreshGroupSelects();
}

function positionGroupDropdown() {
  const select = $("groupSelect");
  const panel = $("groupDropdown");
  const button = $("groupToggle");
  if (panel.classList.contains("hidden")) return;
  select.classList.remove("drop-up");
  panel.style.removeProperty("--group-picker-height");
  const rect = button.getBoundingClientRect();
  const below = Math.max(0, innerHeight - rect.bottom - 12);
  const above = Math.max(0, rect.top - 12);
  const dropUp = below < 260 && above > below;
  const available = dropUp ? above : below;
  select.classList.toggle("drop-up", dropUp);
  panel.style.setProperty("--group-picker-height", `${Math.max(96, Math.min(210, available - 106))}px`);
}

function toggleGroupDropdown(force) {
  if (!state.groups.length && force !== false) return;
  const panel = $("groupDropdown");
  const button = $("groupToggle");
  const card = $("groupPanel");
  const select = $("groupSelect");
  const open = force === undefined ? panel.classList.contains("hidden") : !!force;
  panel.classList.toggle("hidden", !open);
  card.classList.toggle("group-menu-open", open);
  button.setAttribute("aria-expanded", String(open));
  if (open) {
    renderGroups();
    positionGroupDropdown();
    $("groupSearch").focus();
  } else {
    select.classList.remove("drop-up");
    panel.style.removeProperty("--group-picker-height");
  }
}

function updateGroupCount() {
  const chosen = selectedGroups();
  $("groupCount").textContent = `${state.selected.size} 个`;
  const button = $("groupToggle");
  const text = $("groupToggleText");
  button.disabled = !state.groups.length;
  if (!state.groups.length) {
    text.textContent = "请先连接微信";
  } else if (!state.selected.size) {
    text.textContent = "点击选择群聊";
  } else if (chosen.length && chosen.length <= 2) {
    text.textContent = chosen.map((g) => g.name).join("、");
  } else {
    text.textContent = `已选择 ${state.selected.size} 个群聊`;
  }
}

function selectedGroups() {
  return state.groups.filter((g) => state.selected.has(g.id)).map((g) => ({ id: g.id, name: g.name }));
}

function statsGroupOptions() {
  const connected = selectedGroups();
  if (connected.length) return connected;
  return (state.settings.selected_groups || []).filter((g) => g && g.id);
}

function refreshGroupSelects() {
  const select = $("statsGroup");
  const old = select.value;
  select.innerHTML = "";
  statsGroupOptions().forEach((g) => select.add(new Option(g.name || g.id, g.id)));
  if ([...select.options].some((o) => o.value === old)) select.value = old;
}

async function saveGroups() {
  const groups = selectedGroups();
  if (!groups.length) return toast("请至少选择一个群聊", "error");
  const btn = $("btnSaveGroups");
  btn.disabled = true;
  try {
    await api("/api/groups/select", { method: "POST", body: JSON.stringify({ groups }) });
    await loadSettings({ syncSelected: true });
    refreshGroupSelects();
    updateBookmarkButtonState();
    toggleGroupDropdown(false);
    toast(
      state.status.connected && !state.status.is_monitoring
        ? "群聊选择已保存，已自动启动实时读取"
        : "群聊选择已保存",
      "success"
    );
    if (state.status.connected && !state.status.is_monitoring) {
      setTimeout(() => refreshStatus(), 1200);
    }
    if ($("statsGroup").value) refreshStats().catch(() => {});
  } catch (e) {
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
  }
}

async function toggleMonitor() {
  const btn = $("btnMonitor");
  const stopping = !!state.status.is_monitoring;
  if (btn) {
    btn.disabled = true;
    btn.textContent = stopping ? "正在停止…" : "正在初始化实时读取…";
  }
  try {
    await api(stopping ? "/api/monitor/stop" : "/api/monitor/start", {
      method: "POST",
      body: "{}",
    });
    await refreshStatus();
    if (state.status.is_monitoring) await loadLive(true);
  } catch (e) {
    toast(e.message, "error");
    if (btn) btn.textContent = state.status.is_monitoring ? "■ 停止实时读取" : "▶ 启动实时读取";
  } finally {
    if (btn) btn.disabled = false;
  }
}

function hasLiveFeedSelection(box) {
  try {
    const sel = window.getSelection?.();
    return !!(sel && !sel.isCollapsed && sel.rangeCount > 0 && box && box.contains(sel.anchorNode));
  } catch (_) {
    return false;
  }
}

function updateLivePendingBanner(show) {
  const box = $("liveFeed");
  if (!box || !box.parentElement) return;
  let banner = $("livePendingBtn");
  if (!show) {
    if (banner) banner.classList.add("hidden");
    return;
  }
  if (!banner) {
    banner = document.createElement("button");
    banner.id = "livePendingBtn";
    banner.type = "button";
    banner.className = "btn btn-tonal btn-xs live-pending-btn";
    banner.textContent = "↑ 有新实时消息 · 点击查看并回到顶部";
    banner.onclick = () => {
      state.livePendingRender = false;
      renderLiveFeed();
      const feed = $("liveFeed");
      if (feed) feed.scrollTop = 0;
    };
    box.parentElement.insertBefore(banner, box);
  }
  banner.classList.remove("hidden");
}

function renderLiveFeed(opts = {}) {
  const list = state.liveMessages || [];
  const q = ($("liveFilter")?.value || "").trim().toLowerCase();
  const alertTotal = list.filter((m) => Array.isArray(m.matched_keywords) && m.matched_keywords.length > 0).length;
  const alertBtn = $("btnLiveAlertsOnly");
  if (alertBtn) {
    alertBtn.classList.toggle("is-active", !!state.liveAlertsOnly);
    alertBtn.setAttribute("aria-pressed", String(!!state.liveAlertsOnly));
    alertBtn.textContent = alertTotal > 0 ? `🔔 仅看提醒 (${alertTotal})` : "🔔 仅看提醒";
  }
  let filtered = state.liveAlertsOnly
    ? list.filter((m) => Array.isArray(m.matched_keywords) && m.matched_keywords.length > 0)
    : list;
  if (q) {
    filtered = filtered.filter((m) =>
      `${m.sender || ""} ${m.group || ""} ${m.content || ""}`.toLowerCase().includes(q)
    );
  }
  $("liveBadge").textContent = q || state.liveAlertsOnly ? `${filtered.length}/${list.length} 条` : `${list.length} 条`;
  const box = $("liveFeed");
  if (!box) return;
  if (opts.fromPoll && (box.scrollTop > 24 || hasLiveFeedSelection(box))) {
    state.livePendingRender = true;
    updateLivePendingBanner(true);
    return;
  }
  state.livePendingRender = false;
  updateLivePendingBanner(false);
  box.innerHTML = "";
  if (!filtered.length) {
    state.liveVisibleItems = [];
    const emptyMsg = state.liveAlertsOnly
      ? "暂无命中监控关键词的实时消息"
      : q
      ? "没有匹配的实时消息"
      : "暂无新文字消息";
    box.innerHTML = `<div class="empty-state compact">${emptyMsg}</div>`;
    return;
  }
  const frag = document.createDocumentFragment();
  const visible = filtered.slice(0, state.livePageLimit || LIST_PAGE_SIZE);
  state.liveVisibleItems = visible;
  visible.forEach((m, idx) => {
    const matchedKws = Array.isArray(m.matched_keywords) ? m.matched_keywords : [];
    const isAlert = matchedKws.length > 0;
    const el = document.createElement("div");
    el.className = `live-item${m.is_self ? " is-self" : ""}${isAlert ? " is-alert" : ""}`;
    el.dataset.liveIdx = String(idx);
    const kwBadges = isAlert
      ? `<div class="alert-kw-row">${matchedKws
          .map((kw) => `<span class="alert-kw-pill">🔔 ${escapeHtml(kw)}</span>`)
          .join("")}</div>`
      : "";
    el.innerHTML = `<header><strong data-live-action="filter" title="点击按此发送人筛选">${escapeHtml(m.sender)} · ${escapeHtml(m.group)}</strong><span class="live-item-right"><button type="button" class="live-copy-btn" data-live-action="copy" title="复制该条消息">复制</button><time>${escapeHtml(
      m.time
    )}</time></span></header>${kwBadges}<p>${escapeHtml(m.content)}</p>`;
    frag.appendChild(el);
  });
  if (filtered.length > visible.length) {
    const moreBtn = document.createElement("button");
    moreBtn.type = "button";
    moreBtn.className = "btn btn-secondary btn-xs load-more-btn";
    moreBtn.dataset.liveAction = "more";
    moreBtn.textContent = `加载更多实时消息（已显示 ${visible.length} / ${filtered.length} 条）`;
    frag.appendChild(moreBtn);
  }
  box.appendChild(frag);
}

async function loadLive(force = false) {
  if (state.sessionExpired || document.visibilityState === "hidden" || state.liveInFlight) return;
  if (!force && !state.status.is_monitoring) return;
  state.liveInFlight = true;
  try {
    const query = !force && state.liveVersion >= 0 ? `?since_version=${state.liveVersion}` : "";
    const data = await api(`/api/messages/live${query}`);
    if (typeof data.version === "number") state.liveVersion = data.version;
    if (data.unchanged) {
      if (typeof data.count === "number") {
        $("liveCount").textContent = fmt(data.count);
      }
      return;
    }
    const list = data.messages || [];
    state.liveMessages = list;
    const totalCount = typeof data.count === "number" ? data.count : list.length;
    $("liveCount").textContent = fmt(totalCount);
    renderLiveFeed({ fromPoll: !force });
  } catch (_) {} finally {
    state.liveInFlight = false;
  }
}

async function loadAvailableStatsDates(groupId) {
  const datalist = $("statsDateOptions");
  if (!datalist) return;
  datalist.innerHTML = "";
  if (!groupId) return;
  try {
    const data = await api(`/api/stats/dates?group_id=${encodeURIComponent(groupId)}`);
    if ($("statsGroup").value !== groupId) return;
    (data.dates || []).slice(0, 60).forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d;
      datalist.appendChild(opt);
    });
  } catch (_) {}
}

function todayDateStr() {
  return inputTime(new Date()).slice(0, 10);
}

function updateStatsDayButtons() {
  const nextBtn = $("btnStatsNextDay");
  if (!nextBtn) return;
  const cur = $("statsDate")?.value || "";
  nextBtn.disabled = !cur || cur >= todayDateStr();
}

function stepStatsDate(deltaDays) {
  const input = $("statsDate");
  if (!input) return;
  const base = input.value ? new Date(`${input.value}T00:00:00`) : new Date();
  if (Number.isNaN(base.getTime())) return;
  base.setDate(base.getDate() + deltaDays);
  const nextStr = inputTime(base).slice(0, 10);
  const maxStr = todayDateStr();
  input.value = nextStr > maxStr ? maxStr : nextStr;
  updateStatsDayButtons();
  refreshStats();
}

async function refreshStats() {
  const groupId = $("statsGroup").value;
  const scope = $("statsScope")?.value || "day";
  const isPeriod = scope !== "day";
  const day = $("statsDate").value;
  updateStatsDayButtons();
  const stepper = $("statsDateStepper");
  if (stepper) stepper.classList.toggle("hidden", isPeriod);
  if ($("btnExcel")) $("btnExcel").disabled = isPeriod;
  const periodBadge = $("statsPeriodBadge");
  if (!groupId || (!isPeriod && !day)) return;
  const seq = ++state.statsSeq;
  const btn = $("btnRefreshStats");
  btn.disabled = true;
  btn.textContent = "统计中…";
  try {
    const url = isPeriod
      ? `/api/stats/range?group_id=${encodeURIComponent(groupId)}&days=${encodeURIComponent(scope)}`
      : `/api/stats/today?group_id=${encodeURIComponent(groupId)}&date=${encodeURIComponent(day)}`;
    const s = await api(url);
    if (seq !== state.statsSeq) return;
    if (periodBadge) {
      if (isPeriod) {
        const covered = Number(s.days_covered || 0);
        periodBadge.textContent = covered > 0 ? `近 ${scope} 天 · 已汇总 ${covered} 天` : `近 ${scope} 天 · 暂无缓存`;
        periodBadge.classList.remove("hidden");
      } else {
        periodBadge.classList.add("hidden");
      }
    }
    renderStats(s);
    if (state.statsDatesGroupId !== groupId) {
      state.statsDatesGroupId = groupId;
      loadAvailableStatsDates(groupId);
    }
    const activeDay = isPeriod ? "" : day;
    if (state.statsTrendGroupId !== groupId) {
      state.statsTrendGroupId = groupId;
      loadStatsTrend(groupId, activeDay);
    } else if ($("trendChart")) {
      $("trendChart").querySelectorAll(".trend-bar-btn").forEach((bar) => {
        bar.classList.toggle("is-active", !!activeDay && bar.dataset.date === activeDay);
      });
    }
  } catch (e) {
    if (seq === state.statsSeq) toast(e.message, "error");
  } finally {
    if (seq === state.statsSeq) {
      btn.disabled = false;
      btn.textContent = "刷新";
    }
  }
}

function updateSortHeaders() {
  document.querySelectorAll(".th-sort").forEach((th) => {
    const key = th.dataset.sort;
    const active = key === state.statsSortKey;
    th.classList.toggle("sort-active", active);
    th.setAttribute("aria-sort", active ? (state.statsSortDir === "asc" ? "ascending" : "descending") : "none");
    const mark = th.querySelector(".sort-mark");
    if (mark) mark.textContent = active ? (state.statsSortDir === "asc" ? "↑" : "↓") : "↕";
  });
}

function renderLeaderboardRows() {
  const s = state.lastStats;
  const body = $("leaderboardBody");
  body.innerHTML = "";
  const rows = [...(s?.leaderboard || [])];
  const q = ($("statsSearch")?.value || "").trim().toLowerCase();
  const filtered = q ? rows.filter((m) => String(m.nickname || "").toLowerCase().includes(q)) : rows;
  const sortKey = state.statsSortKey || "count";
  const dir = state.statsSortDir === "asc" ? 1 : -1;
  filtered.sort((a, b) => {
    if (sortKey === "first_time") {
      const av = a.first_time || "99:99:99";
      const bv = b.first_time || "99:99:99";
      if (av !== bv) return av < bv ? -dir : dir;
      return (a.rank || 0) - (b.rank || 0);
    }
    const diff = (Number(a[sortKey]) || 0) - (Number(b[sortKey]) || 0);
    if (diff !== 0) return diff * dir;
    return (a.rank || 0) - (b.rank || 0);
  });
  updateSortHeaders();
  const frag = document.createDocumentFragment();
  const limit = state.leaderboardPageLimit || LIST_PAGE_SIZE;
  const visible = filtered.slice(0, limit);
  visible.forEach((m) => {
    const rank = Number(m.rank) || 0;
    const ratio = Math.max(0, Math.min(Number(m.ratio) || 0, 100));
    const tr = document.createElement("tr");
    tr.title = `平均 ${m.avg_words ?? 0} 字/条 · 末条 ${m.last_time || "--"}`;
    const selfTag = m.is_self ? '<span class="self-tag">我</span>' : "";
    const badgeIcons = { 话痨冠军: "🏆", 长文王: "✍️", 早起: "🌅", 夜猫子: "🌙" };
    const badgesHtml = (Array.isArray(m.badges) ? m.badges : [])
      .map((b) => `<span class="member-badge">${badgeIcons[b] || "✨"}${escapeHtml(b)}</span>`)
      .join("");
    const rankClass = rank >= 1 && rank <= 3 ? `rank top rank-${rank}` : "rank";
    tr.innerHTML = `<td><span class="${rankClass}">${rank}</span></td><td><strong>${escapeHtml(
      m.nickname
    )}</strong>${selfTag}${badgesHtml}</td><td>${fmt(m.count)}</td><td><div class="ratio-wrap"><span class="ratio-line"><i style="width:${ratio}%"></i></span>${ratio}%</div></td><td>${fmt(
      m.words
    )}</td><td>${escapeHtml(m.first_time || "--")}</td>`;
    frag.appendChild(tr);
  });
  if (filtered.length > visible.length) {
    const moreTr = document.createElement("tr");
    moreTr.innerHTML = `<td colspan="6" class="empty-cell"><button type="button" class="btn btn-secondary btn-xs load-more-btn">展开更多成员（已显示 ${visible.length} / ${filtered.length} 人）</button></td>`;
    moreTr.querySelector("button").onclick = () => {
      state.leaderboardPageLimit = limit + LIST_PAGE_SIZE;
      renderLeaderboardRows();
    };
    frag.appendChild(moreTr);
  }
  body.appendChild(frag);
  if (!body.children.length) {
    body.innerHTML = `<tr><td colspan="6" class="empty-cell">${
      q && rows.length ? "没有匹配的群员" : "该日期没有文字消息"
    }</td></tr>`;
  }
}

function renderStats(s) {
  state.lastStats = s || null;
  state.leaderboardPageLimit = LIST_PAGE_SIZE;
  state.lastStatsBrief = s.text_brief || "";
  if ($("btnCopyBrief")) $("btnCopyBrief").disabled = !state.lastStatsBrief;
  $("kpiMessages").textContent = fmt(s.total_messages);
  $("kpiMembers").textContent = fmt(s.total_members);
  $("kpiWords").textContent = fmt(s.total_words);
  $("kpiPeak").textContent =
    s.peak_hour == null
      ? "--"
      : `${String(s.peak_hour).padStart(2, "0")}:00–${String(s.peak_hour + 1).padStart(2, "0")}:00`;
  $("kpiPeakCount").textContent = s.peak_hour_count ? `${s.peak_hour_count} 条` : "";

  renderLeaderboardRows();
  renderHotWords(s.hot_words || []);
  renderInteractions(s.interactions || []);

  const chart = $("hourlyChart");
  chart.innerHTML = "";
  const values = s.hourly_distribution || Array(24).fill(0);
  const max = Math.max(...values, 1);
  values.forEach((v, h) => {
    const count = Number(v) || 0;
    const hh = String(h).padStart(2, "0");
    const w = document.createElement("div");
    w.className = `hour-bar-wrap${s.peak_hour === h && count > 0 ? " is-peak" : ""}`;
    w.dataset.hour = hh;
    w.dataset.tip = `${hh}:00 · ${count}条`;
    w.title = `${hh}:00–${String(h + 1).padStart(2, "0")}:00 · ${count} 条`;
    const b = document.createElement("i");
    b.className = "hour-bar";
    b.style.height = `${Math.max((count / max) * 100, count ? 5 : 2)}%`;
    w.appendChild(b);
    chart.appendChild(w);
  });
}

function renderProviders() {
  const summary = $("summaryProvider");
  const profiles = $("providerProfile");
  const prevSummaryValue = summary.value;
  const prevProfileValue = profiles.value;
  summary.innerHTML = '<option value="">请选择平台</option>';
  profiles.innerHTML = '<option value="">新建配置</option>';
  state.providers.forEach((p) => {
    const keyless = isLocalKeylessProvider(p);
    const readiness =
      !p.api_key_saved && !keyless
        ? " · 未保存 API Key"
        : !p.model
        ? " · 未选择模型"
        : keyless && !p.api_key_saved
        ? ` · ${p.model}（本地免 Key）`
        : " · " + p.model;
    const label = `${p.name}${readiness}`;
    summary.add(new Option(label, p.id));
    profiles.add(new Option(label, p.id));
  });
  const providerIds = new Set(state.providers.map((p) => p.id));
  const preferred =
    (prevSummaryValue && providerIds.has(prevSummaryValue) && prevSummaryValue) ||
    (state.settings.active_provider_id && providerIds.has(state.settings.active_provider_id) && state.settings.active_provider_id) ||
    (state.providers.length === 1 ? state.providers[0].id : "");
  summary.value = preferred;
  if (prevProfileValue && providerIds.has(prevProfileValue)) {
    profiles.value = prevProfileValue;
  }
  const kinds = $("providerKind");
  if (!kinds.options.length) {
    Object.entries(providerDefaults).forEach(([id, v]) => kinds.add(new Option(v[0], id)));
  }
  if (!state.providers.length) loadProviderForm("");
}

function renderHotWords(words) {
  const wrap = $("hotWordsWrap");
  const row = $("hotWordsRow");
  if (!wrap || !row) return;
  row.innerHTML = "";
  const list = Array.isArray(words) ? words.filter((w) => w && w.word) : [];
  if (!list.length) {
    wrap.classList.add("hidden");
    return;
  }
  const frag = document.createDocumentFragment();
  list.forEach((item) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "hot-word-chip";
    btn.innerHTML = `<span>${escapeHtml(item.word)}</span><small>${fmt(item.count)}</small>`;
    btn.title = `点击搜索「${item.word}」`;
    btn.onclick = () => {
      switchExploreTab("search");
      if ($("msgSearchInput")) $("msgSearchInput").value = item.word;
      if ($("msgSearchSender")) $("msgSearchSender").value = "";
      const scope = $("statsScope")?.value || "day";
      if (scope !== "day" && $("summaryStart") && $("summaryEnd")) {
        const days = Math.max(2, Number(scope) || 7);
        const now = new Date();
        const startDt = new Date(now.getTime() - days * 24 * 60 * 60 * 1000);
        startDt.setHours(0, 0, 0, 0);
        $("summaryStart").value = inputTime(startDt);
        $("summaryEnd").value = inputTime(now);
        setActivePreset(days === 7 ? "last7d" : "");
      } else {
        const day = $("statsDate")?.value || "";
        if (day && $("summaryStart") && $("summaryEnd")) {
          $("summaryStart").value = `${day}T00:00`;
          $("summaryEnd").value = `${day}T23:59`;
          setActivePreset("");
        }
      }
      $("explorePanel")?.scrollIntoView({ behavior: "smooth", block: "start" });
      searchLocalMessages();
    };
    frag.appendChild(btn);
  });
  row.appendChild(frag);
  wrap.classList.remove("hidden");
}

function renderInteractions(items) {
  const wrap = $("interactionsWrap");
  const row = $("interactionsRow");
  if (!wrap || !row) return;
  row.innerHTML = "";
  const list = Array.isArray(items) ? items.filter((x) => x && x.from && x.to) : [];
  if (!list.length) {
    wrap.classList.add("hidden");
    return;
  }
  const frag = document.createDocumentFragment();
  list.forEach((item) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "hot-word-chip interaction-chip";
    btn.innerHTML = `<span>${escapeHtml(item.from)} → ${escapeHtml(item.to)}</span><small>×${fmt(item.count)}</small>`;
    btn.title = `点击检索「${item.from}」与「${item.to}」的互动消息`;
    btn.onclick = () => {
      switchExploreTab("search");
      if ($("msgSearchInput")) $("msgSearchInput").value = `${item.from} ${item.to}`;
      if ($("msgSearchSender")) $("msgSearchSender").value = "";
      const day = $("statsDate")?.value || "";
      if (day && $("summaryStart") && $("summaryEnd")) {
        $("summaryStart").value = `${day}T00:00`;
        $("summaryEnd").value = `${day}T23:59`;
        setActivePreset("");
      }
      $("explorePanel")?.scrollIntoView({ behavior: "smooth", block: "start" });
      searchLocalMessages();
    };
    frag.appendChild(btn);
  });
  row.appendChild(frag);
  wrap.classList.remove("hidden");
}

async function loadStatsTrend(groupId, activeDay) {
  const wrap = $("trendWrap");
  const chart = $("trendChart");
  const meta = $("trendMeta");
  if (!wrap || !chart) return;
  if (!groupId) {
    wrap.classList.add("hidden");
    return;
  }
  try {
    const data = await api(`/api/stats/trend?group_id=${encodeURIComponent(groupId)}&days=14`);
    if ($("statsGroup").value !== groupId) return;
    const points = Array.isArray(data.trend) ? data.trend : [];
    if (points.length < 2) {
      wrap.classList.add("hidden");
      return;
    }
    const maxCount = Math.max(1, ...points.map((p) => Number(p.total_messages) || 0));
    const totalSum = points.reduce((acc, p) => acc + (Number(p.total_messages) || 0), 0);
    if (meta) meta.textContent = `近 ${points.length} 天累计 ${fmt(totalSum)} 条`;
    chart.innerHTML = "";
    const frag = document.createDocumentFragment();
    points.forEach((p) => {
      const cnt = Number(p.total_messages) || 0;
      const h = Math.max(8, Math.round((cnt / maxCount) * 100));
      const item = document.createElement("button");
      item.type = "button";
      item.className = `trend-bar-btn${p.date === activeDay ? " is-active" : ""}`;
      item.dataset.date = p.date;
      item.dataset.tip = `${p.date} · ${fmt(cnt)} 条 / ${fmt(p.total_members)} 人`;
      item.setAttribute("aria-label", item.dataset.tip);
      item.innerHTML = `<span class="trend-bar-track"><i style="height:${h}%"></i></span><small>${escapeHtml(
        p.date.slice(5)
      )}</small>`;
      item.onclick = () => {
        if ($("statsScope")) $("statsScope").value = "day";
        if ($("statsDate")) $("statsDate").value = p.date;
        refreshStats();
      };
      frag.appendChild(item);
    });
    chart.appendChild(frag);
    wrap.classList.remove("hidden");
  } catch (_) {
    wrap.classList.add("hidden");
  }
}

function updateProviderAddressVisibility() {
  const custom = $("providerKind").value === "custom";
  $("providerBaseUrlFields").classList.toggle("hidden", !custom);
}

function resetProviderModelList() {
  const sel = $("providerModelList");
  if (sel) sel.innerHTML = '<option value="">自动获取后选择</option>';
}

function resetAdvancedProviderFields() {
  if ($("providerTimeout")) $("providerTimeout").value = "";
  if ($("providerChunkLimit")) $("providerChunkLimit").value = "";
  if ($("providerConcurrency")) $("providerConcurrency").value = "";
  if ($("providerTemperature")) $("providerTemperature").value = "";
  if ($("providerJsonMode")) $("providerJsonMode").checked = false;
  if ($("providerAllowEmptyKey")) $("providerAllowEmptyKey").checked = false;
  if ($("providerBypassProxy")) $("providerBypassProxy").checked = false;
}

function loadProviderForm(id) {
  resetProviderModelList();
  const p = state.providers.find((x) => x.id === id);
  if (!p) {
    $("providerKind").value = "openai";
    applyProviderDefault();
    $("providerApiKey").value = "";
    $("providerApiKey").placeholder = "在这里填写 API Key；留空保留已保存密钥";
    $("providerModel").value = "";
    resetAdvancedProviderFields();
    return;
  }
  $("providerKind").value = p.kind;
  $("providerName").value = p.name;
  $("providerBaseUrl").value = p.base_url;
  $("providerApiKey").value = "";
  $("providerApiKey").placeholder = p.api_key_saved
    ? "已安全保存；留空保持不变"
    : isLocalKeylessProvider(p)
    ? "本地服务可留空（免 Key）"
    : "请输入 API Key";
  $("providerModel").value = p.model || "";
  if ($("providerTimeout")) $("providerTimeout").value = p.timeout_seconds && p.timeout_seconds !== 180 ? p.timeout_seconds : "";
  if ($("providerChunkLimit")) $("providerChunkLimit").value = p.chunk_token_limit ?? "";
  if ($("providerConcurrency")) $("providerConcurrency").value = p.max_concurrency ?? "";
  if ($("providerTemperature")) $("providerTemperature").value = p.temperature ?? "";
  if ($("providerJsonMode")) $("providerJsonMode").checked = !!p.json_mode;
  if ($("providerAllowEmptyKey")) $("providerAllowEmptyKey").checked = !!p.allow_empty_api_key;
  if ($("providerBypassProxy")) $("providerBypassProxy").checked = !!p.bypass_system_proxy;
  updateProviderAddressVisibility();
}

function applyProviderDefault() {
  const [name, url] = providerDefaults[$("providerKind").value] || ["", ""];
  $("providerName").value = name;
  $("providerBaseUrl").value = url;
  resetProviderModelList();
  updateProviderAddressVisibility();
}

async function saveProvider(silent = false) {
  const kind = $("providerKind").value;
  const isCustom = kind === "custom";
  const baseUrl = isCustom ? $("providerBaseUrl").value.trim() : providerDefaults[kind]?.[1] || "";
  const apiKey = $("providerApiKey").value.trim();
  if (isCustom && !baseUrl) {
    throw new Error("自定义兼容接口必须填写 API 地址");
  }
  if (isCustom && baseUrl && !/^https?:\/\//i.test(baseUrl)) {
    throw new Error("自定义 API 地址必须以 http:// 或 https:// 开头");
  }
  const timeoutRaw = ($("providerTimeout")?.value || "").trim();
  if (timeoutRaw !== "") {
    const tVal = Number(timeoutRaw);
    if (!Number.isFinite(tVal) || tVal < 10 || tVal > 600) {
      throw new Error("请求超时必须在 10–600 秒之间");
    }
  }
  const chunkRaw = ($("providerChunkLimit")?.value || "").trim();
  if (chunkRaw !== "") {
    const cVal = Number(chunkRaw);
    if (!Number.isFinite(cVal) || cVal < 1000 || cVal > 200000) {
      throw new Error("单段 Token 上限必须在 1000–200000 之间");
    }
  }
  const concRaw = ($("providerConcurrency")?.value || "").trim();
  if (concRaw !== "") {
    const wVal = Number(concRaw);
    if (!Number.isInteger(wVal) || wVal < 1 || wVal > 8) {
      throw new Error("最大并发段数必须为 1–8 之间的整数");
    }
  }
  const tempRaw = ($("providerTemperature")?.value || "").trim();
  if (tempRaw !== "") {
    const tpVal = Number(tempRaw);
    if (!Number.isFinite(tpVal) || tpVal < 0 || tpVal > 2) {
      throw new Error("采样温度必须在 0–2 之间");
    }
  }
  const btn = $("btnSaveProvider");
  btn.disabled = true;
  try {
    const payload = {
      id: $("providerProfile").value || undefined,
      kind,
      name: $("providerName").value,
      base_url: baseUrl,
      api_key: apiKey || undefined,
      model: $("providerModel").value || $("providerModelList").value,
      timeout_seconds: $("providerTimeout")?.value ? Number($("providerTimeout").value) : 180,
      chunk_token_limit: $("providerChunkLimit")?.value ? Number($("providerChunkLimit").value) : "",
      max_concurrency: $("providerConcurrency")?.value ? Number($("providerConcurrency").value) : "",
      temperature: $("providerTemperature")?.value !== "" && $("providerTemperature")?.value != null ? Number($("providerTemperature").value) : "",
      json_mode: !!$("providerJsonMode")?.checked,
      allow_empty_api_key: !!$("providerAllowEmptyKey")?.checked,
      bypass_system_proxy: !!$("providerBypassProxy")?.checked,
    };
    const data = await api("/api/providers/save", { method: "POST", body: JSON.stringify(payload) });
    await loadSettings();
    $("providerProfile").value = data.provider.id;
    loadProviderForm(data.provider.id);
    if (!silent) toast("平台配置已保存", "success");
    return data.provider.id;
  } finally {
    btn.disabled = false;
  }
}

async function fetchModels() {
  const btn = $("btnFetchModels");
  const original = btn.textContent;
  try {
    btn.disabled = true;
    btn.textContent = "正在获取…";
    const id = await saveProvider(true);
    const data = await api("/api/providers/models", { method: "POST", body: JSON.stringify({ id }) });
    const sel = $("providerModelList");
    sel.innerHTML = '<option value="">请选择模型</option>';
    data.models.forEach((m) => sel.add(new Option(m, m)));
    const curModel = ($("providerModel")?.value || "").trim();
    let autoPicked = "";
    if (curModel && data.models.includes(curModel)) {
      sel.value = curModel;
    } else if (!curModel && data.models.length) {
      const preferredOrder = [
        "deepseek-chat", "qwen-plus", "qwen-turbo", "glm-4-flash", "glm-4-plus",
        "gpt-4o-mini", "gpt-4o", "gemini-2.5-flash", "moonshot-v1-32k",
      ];
      const picked = preferredOrder.find((m) => data.models.includes(m)) || data.models[0];
      sel.value = picked;
      if ($("providerModel")) $("providerModel").value = picked;
      autoPicked = picked;
      await saveProvider(true);
    }
    toast(
      autoPicked
        ? `获取到 ${data.models.length} 个模型，已自动选用并保存 ${autoPicked}`
        : `获取到 ${data.models.length} 个模型`,
      "success"
    );
  } catch (e) {
    toast(`${e.message}；仍可手动输入模型名`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
}

async function testProvider() {
  const btn = $("btnTestProvider");
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "测试中…";
  try {
    const id = await saveProvider(true);
    const data = await api("/api/providers/test", { method: "POST", body: JSON.stringify({ id }) });
    toast(data.message || "连接成功", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
}

async function saveProxy() {
  const rawUrl = ($("proxyUrl")?.value || "").trim();
  if (rawUrl && !/^https?:\/\/\S+/i.test(rawUrl) && !/^[a-zA-Z0-9.\-]+:\d{1,5}$/.test(rawUrl)) {
    return toast("代理地址格式无效，请输入例如 http://127.0.0.1:7890", "error");
  }
  const btn = $("btnSaveProxy");
  btn.disabled = true;
  try {
    await api("/api/proxy/save", {
      method: "POST",
      body: JSON.stringify({
        url: $("proxyUrl").value,
        username: $("proxyUsername").value,
        password: $("proxyPassword").value || undefined,
      }),
    });
    $("proxyPassword").value = "";
    await loadSettings();
    toast("代理设置已保存", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
  }
}

function setSummaryStatusBadge(status, text) {
  const el = $("summaryStatus");
  if (!el) return;
  const clsMap = {
    queued: "badge-cyan",
    running: "badge-cyan",
    cancelling: "badge-cyan",
    completed: "badge-green",
    failed: "badge-red",
    cancelled: "badge-gray",
  };
  el.className = `badge ${clsMap[status] || "badge-gray"}`;
  el.textContent = text;
}

function setSummaryRunningUI(running) {
  $("btnRunSummary").disabled = running;
  if ($("summaryPanel")) $("summaryPanel").classList.toggle("is-running", running);
  if ($("jobProgress")) $("jobProgress").classList.toggle("is-active", running);
  const cancelBtn = $("btnCancelSummary");
  if (cancelBtn) {
    cancelBtn.classList.toggle("hidden", !running);
    cancelBtn.disabled = false;
    cancelBtn.textContent = "取消总结";
  }
  if (!running) stopElapsedTicker();
}

function setActivePreset(preset) {
  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.classList.toggle("preset-active", !!preset && btn.dataset.preset === preset);
  });
}

function applySummaryPreset(preset) {
  const now = new Date();
  let start = new Date(now);
  let end = new Date(now);
  if (preset === "last1h") {
    start = new Date(now.getTime() - 60 * 60 * 1000);
  } else if (preset === "today") {
    start.setHours(0, 0, 0, 0);
  } else if (preset === "yesterday") {
    start.setDate(start.getDate() - 1);
    start.setHours(0, 0, 0, 0);
    end = new Date(start);
    end.setHours(23, 59, 0, 0);
  } else if (preset === "last24h") {
    start = new Date(now.getTime() - 24 * 60 * 60 * 1000);
  } else if (preset === "thisweek") {
    const day = now.getDay();
    const diffToMonday = day === 0 ? 6 : day - 1;
    start.setDate(now.getDate() - diffToMonday);
    start.setHours(0, 0, 0, 0);
  } else if (preset === "last7d") {
    start = new Date(now.getTime() - 7 * 24 * 60 * 60 * 1000);
    start.setHours(0, 0, 0, 0);
  } else if (preset === "since_last") {
    const stamp = latestBookmarkForSelected();
    if (!stamp) {
      toast("暂无上次总结书签，完成一次总结后即可一键续读", "error");
      return;
    }
    const parsed = new Date(stamp);
    if (Number.isNaN(parsed.getTime()) || parsed >= now) {
      toast("上次总结时间已是最新，无需续读或请手动调整时间", "error");
      return;
    }
    start = parsed;
  }
  $("summaryStart").value = inputTime(start);
  $("summaryEnd").value = inputTime(end);
  setActivePreset(preset);
}

async function cancelSummary() {
  if (!state.jobId) return;
  const btn = $("btnCancelSummary");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "正在取消…";
  }
  try {
    const res = await api("/api/summary/cancel", {
      method: "POST",
      body: JSON.stringify({ id: state.jobId, job_id: state.jobId }),
    });
    toast(res.message || "已请求取消总结", "success");
  } catch (e) {
    toast(e.message, "error");
    if (btn) {
      btn.disabled = false;
      btn.textContent = "取消总结";
    }
  }
}

function scheduleJobPoll(delayMs) {
  if (state.jobPollTimer) clearTimeout(state.jobPollTimer);
  if (state.sessionExpired) {
    state.jobPollTimer = null;
    return;
  }
  state.jobPollTimer = setTimeout(() => {
    state.jobPollTimer = null;
    pollJob();
  }, delayMs);
}

function resumeActiveJob(jobId) {
  if (state.jobPollTimer) {
    clearTimeout(state.jobPollTimer);
    state.jobPollTimer = null;
  }
  state.jobId = jobId;
  state.jobPollFailures = 0;
  setSummaryRunningUI(true);
  $("btnRunSummary").textContent = "总结进行中";
  $("jobProgress").classList.remove("hidden");
  setSummaryStatusBadge("running", "正在恢复");
  $("progressText").textContent = "正在恢复总结进度";
  pollJob();
}

async function runSummary() {
  const groups = selectedGroups();
  const providerId = $("summaryProvider").value;
  if (!groups.length) return toast("请先选择并保存群聊", "error");
  if (!providerId) return toast("请选择 AI 平台", "error");
  const profile = state.providers.find((p) => p.id === providerId);
  if (!profile?.api_key_saved && !isLocalKeylessProvider(profile)) {
    toast("该平台尚未保存 API Key，请先填写并保存", "error");
    $("settingsDialog").showModal();
    $("providerProfile").value = providerId;
    loadProviderForm(providerId);
    return;
  }
  if (!profile.model) {
    toast("该平台尚未选择模型，请先自动获取或手动填写并保存", "error");
    $("settingsDialog").showModal();
    $("providerProfile").value = providerId;
    loadProviderForm(providerId);
    return;
  }
  const start = $("summaryStart").value;
  const end = $("summaryEnd").value;
  if (!start || !end) return toast("请选择开始和结束时间", "error");
  if (new Date(end) <= new Date(start)) return toast("结束时间必须晚于开始时间", "error");
  const recentCheckRaw = ($("summaryRecentLimit")?.value || "").trim();
  if (recentCheckRaw !== "") {
    const rVal = Number(recentCheckRaw);
    if (!Number.isInteger(rVal) || rVal < 10 || rVal > 50000) {
      return toast("仅总结最近 N 条须为 10–50000 之间的整数", "error");
    }
  }

  const btn = $("btnRunSummary");
  state.startingSummary = true;
  setSummaryRunningUI(true);
  btn.textContent = "正在启动…";
  $("jobProgress").classList.remove("hidden");
  $("progressText").textContent = "正在创建总结任务";
  $("progressPercent").textContent = "0%";
  $("progressBar").style.width = "0%";
  if ($("rateLimitNotice")) $("rateLimitNotice").classList.add("hidden");
  updateProgressStages("reading_db", "queued");
  setSummaryStatusBadge("queued", "准备中");
  $("summaryResults").innerHTML = '<div class="empty-state whale-empty"><p><strong>鲸鱼娘正在潜海提炼</strong> · 正在读取聊天记录并调用 AI 生成结构化总结…</p></div>';
  try {
    const templateId = $("summaryTemplate")?.value || "general";
    const customPrompt = ($("summaryCustomPrompt")?.value || "").trim();
    const keyword = ($("summaryKeyword")?.value || "").trim();
    const recentRaw = ($("summaryRecentLimit")?.value || "").trim();
    const recentLimit = recentRaw ? Number(recentRaw) : undefined;
    const redactPii = !!$("summaryRedactPii")?.checked;
    const forceRefresh = !!$("summaryForceRefresh")?.checked;
    const data = await api("/api/summary/run", {
      method: "POST",
      body: JSON.stringify({
        group_ids: groups.map((g) => g.id),
        start,
        end,
        provider_id: providerId,
        template_id: templateId,
        custom_prompt: customPrompt,
        keyword,
        recent_limit: recentLimit,
        redact_pii: redactPii,
        force_refresh: forceRefresh,
      }),
    });
    state.jobId = data.job_id;
    state.seenLatestJobId = data.job_id;
    state.startingSummary = false;
    state.jobPollFailures = 0;
    startElapsedTicker();
    btn.textContent = "总结进行中";
    pollJob();
  } catch (e) {
    state.startingSummary = false;
    setSummaryStatusBadge("failed", "启动失败");
    $("progressText").textContent = e.message;
    setSummaryRunningUI(false);
    btn.textContent = "立即开始总结";
    if (state.currentJob && Object.keys(state.currentJob.results || {}).length) {
      renderSummaryResults(state.currentJob);
    } else {
      $("summaryResults").innerHTML = `<div class="error-note"><p><strong>总结启动失败：</strong>${escapeHtml(
        e.message || "未知错误"
      )}</p><div class="error-actions"><button type="button" class="btn btn-secondary btn-xs" data-open-settings="1">⚙️ 检查 AI 设置</button></div></div>`;
      const cfgBtn = $("summaryResults").querySelector("[data-open-settings]");
      if (cfgBtn) cfgBtn.onclick = () => $("settingsDialog")?.showModal();
    }
    toast(e.message, "error");
  }
}

async function loadSummaryHistory(selectedId = "") {
  const sel = $("summaryHistorySelect");
  if (!sel) return;
  try {
    const data = await api("/api/summary/jobs");
    const jobs = data.jobs || [];
    if (jobs.length <= 1) {
      sel.classList.add("hidden");
      sel.innerHTML = "";
      return;
    }
    const statusText = {
      queued: "排队中",
      running: "进行中",
      cancelling: "取消中",
      completed: "已完成",
      failed: "失败",
      cancelled: "已取消",
    };
    sel.innerHTML = "";
    jobs.forEach((j) => {
      const names = (j.group_names || []).slice(0, 2).join("、") || "群聊总结";
      const suffix = (j.group_names || []).length > 2 ? ` 等${j.group_names.length}群` : "";
      const timeLabel = String(j.created_at || "").slice(11, 16);
      const tag = j.automatic ? "[定时] " : "";
      sel.add(new Option(`${tag}${timeLabel} · ${names}${suffix}（${statusText[j.status] || j.status}）`, j.id));
    });
    const target = selectedId || state.jobId || state.lastJobId || jobs[0].id;
    if ([...sel.options].some((o) => o.value === target)) sel.value = target;
    sel.classList.remove("hidden");
  } catch (_) {}
}

const SUMMARY_STAGE_ORDER = ["reading_db", "summarizing", "merging", "exporting"];

function updateProgressStages(stage, status) {
  const wrap = $("progressStages");
  if (!wrap) return;
  const st = String(status || "");
  const effectiveStage =
    st === "completed"
      ? "completed"
      : SUMMARY_STAGE_ORDER.includes(stage)
      ? stage
      : st === "queued"
      ? "reading_db"
      : "";
  const activeIdx = effectiveStage === "completed" ? SUMMARY_STAGE_ORDER.length : SUMMARY_STAGE_ORDER.indexOf(effectiveStage);
  wrap.querySelectorAll(".stage-step").forEach((el) => {
    const idx = SUMMARY_STAGE_ORDER.indexOf(el.dataset.stage || "");
    const done = idx >= 0 && idx < activeIdx;
    const active = effectiveStage !== "completed" && idx === activeIdx && !["failed", "cancelled"].includes(st);
    el.classList.toggle("is-done", done);
    el.classList.toggle("is-active", active);
  });
}

async function viewSummaryHistoryJob(jobId) {
  if (!jobId) return;
  if (state.jobId && jobId !== state.jobId) {
    toast("当前有总结任务正在运行，请等待完成后切换历史记录", "error");
    if ($("summaryHistorySelect")) $("summaryHistorySelect").value = state.jobId;
    return;
  }
  try {
    const job = await api(`/api/summary/job?id=${encodeURIComponent(jobId)}`);
    state.lastJobId = jobId;
    $("jobProgress").classList.remove("hidden");
    $("jobProgress").classList.toggle("is-active", ["queued", "running", "cancelling"].includes(job.status));
    $("progressText").textContent = job.message || "";
    $("progressPercent").textContent = `${job.progress || 0}%`;
    $("progressBar").style.width = `${job.progress || 0}%`;
    updateProgressStages(job.stage, job.status);
    syncRateLimitNotice(job);
    const labels = {
      queued: "准备中",
      running: "总结中",
      cancelling: "取消中",
      completed: "已完成",
      failed: "失败",
      cancelled: "已取消",
    };
    setSummaryStatusBadge(job.status, labels[job.status] || "处理中");
    if (job.status === "cancelled" && !Object.keys(job.results || {}).length) {
      $("summaryResults").innerHTML = '<div class="empty-state"><span>⏹</span><p>总结任务已取消</p></div>';
    } else {
      renderSummaryResults(job);
    }
  } catch (e) {
    toast(e.message, "error");
  }
}

function syncRateLimitNotice(job) {
  const pill = $("rateLimitNotice");
  if (!pill) return;
  const active = ["queued", "running"].includes(job?.status || "");
  const hits = Number(job?.rate_limit_hits || 0);
  const limited = !!job?.rate_limited;
  if (active && (limited || hits > 0)) {
    pill.textContent = limited
      ? `⏳ 触发平台限流（429/503，已命中 ${hits} 次），正在自动退避降低并发…`
      : `ℹ️ 本次任务已自动消化 ${hits} 次平台限流退避，正在平稳恢复并发`;
    pill.classList.remove("hidden");
  } else {
    pill.classList.add("hidden");
  }
}

async function pollJob() {
  const jobId = state.jobId;
  if (!jobId) return;
  try {
    const job = await api(`/api/summary/job?id=${encodeURIComponent(jobId)}`);
    if (state.jobId !== jobId) return;
    state.jobPollFailures = 0;
    if (!state.jobStartedAt && ["queued", "running", "cancelling"].includes(job.status)) {
      startElapsedTicker(job.created_at);
    }
    $("progressText").textContent = job.message;
    $("progressPercent").textContent = `${job.progress}%`;
    $("progressBar").style.width = `${job.progress}%`;
    updateProgressStages(job.stage, job.status);
    syncRateLimitNotice(job);
    const labels = {
      queued: "准备中",
      running: "总结中",
      cancelling: "取消中",
      completed: "已完成",
      failed: "失败",
      cancelled: "已取消",
    };
    setSummaryStatusBadge(job.status, labels[job.status] || "处理中");
    if (["completed", "failed", "cancelled"].includes(job.status)) {
      if (job.status === "cancelled" && !Object.keys(job.results || {}).length) {
        $("summaryResults").innerHTML = '<div class="empty-state"><span>⏹</span><p>总结任务已取消</p></div>';
      } else {
        renderSummaryResults(job);
      }
      state.lastJobId = jobId;
      state.seenLatestJobId = jobId;
      state.jobId = "";
      setSummaryRunningUI(false);
      $("btnRunSummary").textContent = "再次开始总结";
      loadSummaryHistory(jobId);
      loadSummaryBookmarks();
      return;
    }
    scheduleJobPoll(900);
  } catch (e) {
    if (state.jobId !== jobId) return;
    state.jobPollFailures += 1;
    if (state.jobPollFailures <= 3 && e.status !== 403) {
      $("progressText").textContent = `进度连接短暂中断，正在重试（${state.jobPollFailures}/3）`;
      scheduleJobPoll(1200 * state.jobPollFailures);
      return;
    }
    state.jobId = "";
    setSummaryStatusBadge("failed", "查询失败");
    toast(e.message, "error");
    setSummaryRunningUI(false);
    $("btnRunSummary").textContent = "重新开始总结";
  }
}

function evidenceHtml(items) {
  if (!Array.isArray(items)) return items ? `<span class="evidence">依据：${escapeHtml(items)}</span>` : "";
  return items
    .map((e) => {
      if (e && typeof e === "object") {
        return `<span class="evidence">依据：${escapeHtml(e.sender || "未知")} · ${escapeHtml(e.time || "")}：“${escapeHtml(
          e.quote || ""
        )}”</span>`;
      }
      return e ? `<span class="evidence">依据：${escapeHtml(e)}</span>` : "";
    })
    .join("");
}

function listHtml(items, format) {
  if (!Array.isArray(items) || !items.length) return "<p>暂无</p>";
  return `<ul>${items
    .map((x) => {
      if (x && typeof x === "object") {
        return `<li>${format(x)}${evidenceHtml(x.evidence)}</li>`;
      }
      return `<li>${escapeHtml(x)}</li>`;
    })
    .join("")}</ul>`;
}

function todoStorageKey(jobId, gid) {
  return `wx_todos:${jobId}:${gid}`;
}

function loadCheckedTodoSet(jobId, gid) {
  const key = todoStorageKey(jobId, gid);
  if (state.checkedTodos[key]) return state.checkedTodos[key];
  let arr = [];
  try {
    const raw = sessionStorage.getItem(key);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) arr = parsed.filter((n) => Number.isInteger(n));
    }
  } catch (_) {}
  const set = new Set(arr);
  state.checkedTodos[key] = set;
  return set;
}

function saveCheckedTodoSet(jobId, gid, set) {
  const key = todoStorageKey(jobId, gid);
  state.checkedTodos[key] = set;
  try {
    sessionStorage.setItem(key, JSON.stringify([...set]));
  } catch (_) {}
}

function recordSessionTokens(key, totalTokens, cachedTokens = 0) {
  const n = Number(totalTokens || 0);
  const c = Math.max(0, Number(cachedTokens || 0));
  if (!n || n <= 0) return;
  if (key) {
    if (state.countedTokenKeys.has(key)) return;
    state.countedTokenKeys.add(key);
  }
  state.sessionTokens += n;
  state.sessionCachedTokens += c;
  const badge = $("sessionTokenBadge");
  if (badge) {
    const cacheHint = state.sessionCachedTokens > 0 ? `（缓存命中 ${fmt(state.sessionCachedTokens)}）` : "";
    badge.textContent = `会话 ${fmt(state.sessionTokens)} Tokens${cacheHint}`;
    badge.classList.remove("hidden");
  }
}

function renderSummaryResults(job) {
  state.currentJob = job;
  const box = $("summaryResults");
  box.innerHTML = "";
  const rawEntries = Object.entries(job.results || {});
  const entries = [
    ...rawEntries.filter(([gid]) => gid === "__combined__"),
    ...rawEntries.filter(([gid]) => gid !== "__combined__"),
  ];
  const groupEntries = rawEntries.filter(([gid]) => gid !== "__combined__");
  const hasCombined = rawEntries.some(([gid]) => gid === "__combined__");
  const totalTodos = groupEntries.reduce(
    (acc, [, item]) => acc + (Array.isArray(item?.summary?.action_items) ? item.summary.action_items.length : 0),
    0
  );
  if (groupEntries.length > 1) {
    const bar = document.createElement("div");
    bar.className = "summary-batch-bar";
    const todoBtnHtml =
      totalTodos > 0
        ? `<button type="button" class="btn btn-tonal btn-xs copy-all-todos">📋 汇总全部待办 (${totalTodos})</button>`
        : "";
    bar.innerHTML = `<span>本次共生成 <strong>${groupEntries.length}</strong> 个群聊总结</span><div class="summary-tools"><button type="button" class="btn btn-deepseek btn-xs combine-summary-btn">${
      hasCombined ? "🐳 重新生成跨群联合总览" : "🐳 生成跨群联合总览"
    }</button>${todoBtnHtml}<button type="button" class="btn btn-tonal btn-xs copy-all-wechat">复制全部微信纯文本</button><button type="button" class="btn btn-secondary btn-xs copy-all-summary">复制全部 Markdown</button><a class="btn btn-secondary btn-xs" href="/api/summary/download-all?id=${encodeURIComponent(
      job.id
    )}&format=md" title="一键合并打包下载本次全部群聊总结">📦 打包 MD</a><a class="btn btn-secondary btn-xs" href="/api/summary/download-all?id=${encodeURIComponent(
      job.id
    )}&format=obsidian" title="导出带 YAML 属性与待办复选框的 Obsidian 合并笔记">🗒 打包 Obsidian</a><a class="btn btn-secondary btn-xs" href="/api/summary/download-all?id=${encodeURIComponent(
      job.id
    )}&format=html" title="导出带目录导航与打印 PDF 排版的汇总 HTML 报告">📄 打包 HTML</a><button type="button" class="btn btn-secondary btn-xs toggle-all-cards" data-collapsed="false">全部收起</button></div>`;
    bar.querySelector(".combine-summary-btn").onclick = (ev) => combineSummaryJob(job.id, ev.currentTarget, hasCombined);
    const toggleAllBtn = bar.querySelector(".toggle-all-cards");
    if (toggleAllBtn) {
      toggleAllBtn.onclick = () => {
        const nextCollapsed = toggleAllBtn.dataset.collapsed !== "true";
        toggleAllBtn.dataset.collapsed = String(nextCollapsed);
        toggleAllBtn.textContent = nextCollapsed ? "全部展开" : "全部收起";
        box.querySelectorAll(".summary-card").forEach((cardEl) => {
          const content = cardEl.querySelector(".summary-content");
          const btn = cardEl.querySelector(".toggle-summary-card");
          if (content) content.classList.toggle("hidden", nextCollapsed);
          if (btn) {
            btn.textContent = nextCollapsed ? "展开" : "收起";
            btn.setAttribute("aria-expanded", String(!nextCollapsed));
          }
        });
      };
    }
    const allTodosBtn = bar.querySelector(".copy-all-todos");
    if (allTodosBtn) {
      allTodosBtn.onclick = async () => {
        const blocks = [];
        let pendingCount = 0;
        box.querySelectorAll(".summary-card:not(.is-combined)").forEach((cardEl) => {
          const gName = cardEl.dataset.groupName || "群聊";
          const items = [];
          cardEl.querySelectorAll(".todo-item").forEach((li) => {
            const cb = li.querySelector(".todo-check");
            if (cb && cb.checked) return;
            const txt = li.dataset.todoPlain || "";
            if (txt) items.push(`- [ ] ${txt}`);
          });
          if (items.length) {
            pendingCount += items.length;
            blocks.push(`【${gName}】\n${items.join("\n")}`);
          }
        });
        if (!blocks.length) return toast("所有待办事项均已勾选完成", "success");
        try {
          await copyText(`📋 跨群待办事项汇总（剩余 ${pendingCount} 项）\n\n${blocks.join("\n\n")}`);
          toast(`已复制 ${pendingCount} 条未完成跨群待办`, "success");
        } catch (err) {
          toast(err.message || "复制失败", "error");
        }
      };
    }
    bar.querySelector(".copy-all-wechat").onclick = async () => {
      try {
        const combined = entries
          .map(([, item]) => String(item.wechat_text || item.markdown || "").trim())
          .filter(Boolean)
          .join("\n\n────────────\n\n");
        await copyText(combined);
        toast(`已复制全部 ${entries.length} 份微信纯文本总结`, "success");
      } catch (err) {
        toast(err.message || "复制失败", "error");
      }
    };
    bar.querySelector(".copy-all-summary").onclick = async () => {
      try {
        const combined = entries
          .map(([, item]) => String(item.markdown || "").trim())
          .filter(Boolean)
          .join("\n\n---\n\n");
        await copyText(combined);
        toast(`已复制全部 ${entries.length} 份 Markdown 总结`, "success");
      } catch (err) {
        toast(err.message || "复制失败", "error");
      }
    };
    box.appendChild(bar);
    const jumpBar = document.createElement("div");
    jumpBar.className = "summary-jump-bar";
    if (entries.length >= 4) {
      const filterInput = document.createElement("input");
      filterInput.type = "search";
      filterInput.className = "form-control summary-jump-filter";
      filterInput.placeholder = "筛选群名或关键词…";
      filterInput.setAttribute("aria-label", "筛选多群总结卡片");
      const todoToggle = document.createElement("button");
      todoToggle.type = "button";
      todoToggle.className = "preset-chip";
      todoToggle.dataset.onlyTodo = "false";
      todoToggle.textContent = "📌 仅看有待办";
      const applyCardFilter = () => {
        const kw = filterInput.value.trim().toLowerCase();
        const onlyTodo = todoToggle.dataset.onlyTodo === "true";
        box.querySelectorAll(".summary-card").forEach((cardEl) => {
          const hasTodo = !!cardEl.querySelector(".todo-item");
          const matchText = !kw || (cardEl.textContent || "").toLowerCase().includes(kw);
          const show = matchText && (!onlyTodo || hasTodo);
          cardEl.classList.toggle("hidden", !show);
        });
      };
      filterInput.oninput = debounce(applyCardFilter, 100);
      todoToggle.onclick = () => {
        const next = todoToggle.dataset.onlyTodo !== "true";
        todoToggle.dataset.onlyTodo = String(next);
        todoToggle.classList.toggle("preset-active", next);
        applyCardFilter();
      };
      jumpBar.appendChild(filterInput);
      jumpBar.appendChild(todoToggle);
    }
    entries.forEach(([gid, item], idx) => {
      const s = item.summary || {};
      const pill = document.createElement("button");
      pill.type = "button";
      pill.className = `preset-chip${gid === "__combined__" ? " preset-active" : ""}`;
      const label = gid === "__combined__" ? "🐳 跨群联合总览" : `${s.group_name || gid} (${fmt(s.message_count)})`;
      pill.textContent = label;
      pill.onclick = () => {
        const target = box.querySelector(`[data-card-index="${idx}"]`);
        if (!target) return;
        target.classList.remove("hidden");
        const content = target.querySelector(".summary-content");
        const btn = target.querySelector(".toggle-summary-card");
        if (content && content.classList.contains("hidden")) {
          content.classList.remove("hidden");
          if (btn) {
            btn.textContent = "收起";
            btn.setAttribute("aria-expanded", "true");
          }
        }
        target.scrollIntoView({ behavior: "smooth", block: "start" });
      };
      jumpBar.appendChild(pill);
    });
    box.appendChild(jumpBar);
  }
  entries.forEach(([gid, item], cardIndex) => {
    const s = item.summary || {};
    const isCombined = gid === "__combined__" || !!s.is_combined;
    const usageTotal = s.usage && Number(s.usage.total_tokens) > 0 ? Number(s.usage.total_tokens) : 0;
    const usageCached = s.usage && Number(s.usage.cached_tokens) > 0 ? Number(s.usage.cached_tokens) : 0;
    if (usageTotal > 0) recordSessionTokens(`sum:${job.id}:${gid}`, usageTotal, usageCached);
    const cacheHitNote = usageCached > 0 ? `（缓存命中 ${fmt(usageCached)}）` : "";
    const usageText = usageTotal > 0 ? ` · 消耗 ${fmt(usageTotal)} Tokens${cacheHitNote}` : "";
    const chunkText = Number(s.chunk_count) > 1 ? ` · 分 ${fmt(s.chunk_count)} 段` : "";
    const elapsedText =
      typeof s.elapsed_seconds === "number" && s.elapsed_seconds > 0 ? ` · 耗时 ${s.elapsed_seconds}s` : "";
    const modelBadge = s.model ? `<span class="meta-pill">${escapeHtml(s.model)}</span>` : "";
    const dedupBadge = s.deduplicated
      ? `<span class="meta-pill dedup-pill" title="命中本次会话去重缓存，未重复消耗 AI Token">♻️ 去重复用</span>`
      : Number(s.reused_chunks) > 0
      ? `<span class="meta-pill dedup-pill" title="已复用先前已完成的分段缓存">⚡ 断点复用 ${fmt(s.reused_chunks)} 段</span>`
      : "";
    const savingsPct = s.token_savings && Number(s.token_savings.saved_pct) >= 5 ? Number(s.token_savings.saved_pct) : 0;
    const savingsBadge = savingsPct
      ? `<span class="meta-pill dedup-pill" title="本地降噪、连发合并、接龙折叠与时间压缩估算节省约 ${fmt(
          s.token_savings.saved_tokens || 0
        )} 输入 Token">🌿 省 ${savingsPct}% 输入</span>`
      : "";
    const partialFailList = Array.isArray(s.partial_failures) ? s.partial_failures : [];
    const canResumePartial =
      partialFailList.length > 0 && job.id && gid !== "__combined__" && gid !== "__paste__";
    const partialBadge = partialFailList.length
      ? `<span class="meta-pill" title="部分分段接口异常已降级跳过，其余已完成分段已缓存">⚠️ 降级跳过 ${partialFailList.length} 段</span>${
          canResumePartial
            ? `<button type="button" class="btn btn-tonal btn-xs resume-partial-group" title="复用已完成分段缓存，仅补跑失败分段">⚡ 一键断点补全</button>`
            : ""
        }`
      : "";
    const tplBadge = s.template_name ? `<span class="meta-pill">${escapeHtml(s.template_name)}</span>` : "";
    const kwBadge = s.keyword ? `<span class="meta-pill">关键词：${escapeHtml(s.keyword)}</span>` : "";
    const atmo = s.atmosphere && typeof s.atmosphere === "object" ? s.atmosphere : null;
    const moodBadge =
      atmo && atmo.mood
        ? `<span class="meta-pill mood-pill" title="${escapeHtml(atmo.note || "")}">🌊 ${escapeHtml(atmo.mood)}${
            atmo.score ? ` · ${atmo.score}/10` : ""
          }</span>`
        : "";
    const moodNoteHtml =
      atmo && atmo.note ? `<p class="mood-note">🌊 氛围速评：${escapeHtml(atmo.note)}</p>` : "";
    const aboutMeItems = Array.isArray(s.about_me) ? s.about_me : [];
    const aboutMeBlock = aboutMeItems.length
      ? `<div class="about-me-box"><h4>🎯 与我相关（${aboutMeItems.length} 项）</h4>${listHtml(
          aboutMeItems,
          (x) => `<span class="meta-pill">${escapeHtml(x.type || "相关")}</span> ${escapeHtml(x.summary || "")}`
        )}</div>`
      : "";
    const actionItems = Array.isArray(s.action_items) ? s.action_items : [];
    const highlights = Array.isArray(s.highlights) ? s.highlights : [];
    const copyTodosBtn = actionItems.length
      ? `<button type="button" class="btn btn-tonal btn-xs copy-todos-btn">复制待办 (${actionItems.length})</button>`
      : "";
    const optionalSection = (title, items, format, extraHeader = "") => {
      if (!Array.isArray(items) || !items.length) return "";
      const head = extraHeader
        ? `<h4 class="section-row"><span>${title}</span>${extraHeader}</h4>`
        : `<h4>${title}</h4>`;
      return `${head}${listHtml(items, format)}`;
    };
    const actionItemsBlock = actionItems.length
      ? `<h4 class="section-row"><span>待办事项</span>${copyTodosBtn}</h4><ul class="todo-list">${actionItems
          .map((x, idx) => {
            if (x && typeof x === "object") {
              const plain = `${x.task || ""}（负责人：${x.owner || "未明确"}；截止：${x.deadline || "未明确"}）`;
              return `<li class="todo-item" data-todo-plain="${escapeHtml(
                plain
              )}"><label class="todo-label"><input type="checkbox" class="todo-check" data-idx="${idx}"><span class="todo-text">${escapeHtml(
                x.task || ""
              )}<span class="meta-pill">负责人：${escapeHtml(x.owner || "未明确")}</span><span class="meta-pill">截止：${escapeHtml(
                x.deadline || "未明确"
              )}</span></span></label>${evidenceHtml(x.evidence)}</li>`;
            }
            const plain = String(x || "");
            return `<li class="todo-item" data-todo-plain="${escapeHtml(
              plain
            )}"><label class="todo-label"><input type="checkbox" class="todo-check" data-idx="${idx}"><span class="todo-text">${escapeHtml(
              plain
            )}</span></label></li>`;
          })
          .join("")}</ul>`
      : "";
    const highlightsBlock = highlights.length
      ? `<h4>群聊金句</h4><div class="highlights-list">${highlights
          .map((h) => {
            if (h && typeof h === "object") {
              const ctx = h.context ? `<span class="hl-ctx">${escapeHtml(h.context)}</span>` : "";
              return `<blockquote class="hl-quote"><p>“${escapeHtml(h.quote || "")}”</p><footer>— <strong>${escapeHtml(
                h.sender || "群友"
              )}</strong> ${escapeHtml(h.time || "")} ${ctx}</footer></blockquote>`;
            }
            return `<blockquote class="hl-quote"><p>“${escapeHtml(h)}”</p></blockquote>`;
          })
          .join("")}</div>`
      : "";
    const card = document.createElement("article");
    card.className = `summary-card${isCombined ? " is-combined" : ""}`;
    card.dataset.groupName = s.group_name || "群聊";
    card.dataset.cardIndex = String(cardIndex);
    card.innerHTML = `<header><div><h3>${isCombined ? "🐳 " : ""}${escapeHtml(s.group_name)}${modelBadge}${dedupBadge}${savingsBadge}${partialBadge}${tplBadge}${moodBadge}${kwBadge}</h3><p>${escapeHtml(s.start)} 至 ${escapeHtml(
      s.end
    )} · ${fmt(s.message_count)} 条${escapeHtml(chunkText)}${escapeHtml(usageText)}${escapeHtml(elapsedText)}</p></div><div class="summary-tools"><button type="button" class="btn btn-tonal btn-xs copy-wechat" title="无星号纯文本排版，适合直接粘贴发到微信群">复制微信纯文本</button><button type="button" class="btn btn-tonal btn-xs copy-poster" title="渲染高清长图海报并复制到剪贴板，可直接 Ctrl+V 发群">复制长图</button><button type="button" class="btn btn-tonal btn-xs ask-about-summary" title="带上此总结作为上下文继续向群聊追问细节">🔍 追问</button><button type="button" class="btn btn-secondary btn-xs push-webhook" title="推送此总结到已配置的企业微信 / 钉钉 / 飞书 Webhook">推送 Webhook</button><details class="export-dropdown"><summary class="btn btn-secondary btn-xs">导出 / 脱敏 ▾</summary><div class="export-menu"><button type="button" class="btn btn-tonal btn-xs copy-anon-wechat" title="将真实昵称替换为成员A/B并遮蔽手机号/密钥后复制到剪贴板，适合对外安全分享">🛡 复制脱敏版</button><button type="button" class="btn btn-secondary btn-xs copy-summary">复制 MD</button><button type="button" class="btn btn-secondary btn-xs save-poster" title="保存高清 PNG 长图海报">保存长图 PNG</button><button type="button" class="btn btn-secondary btn-xs save-vault" title="归档为带 YAML 属性的 Obsidian Markdown 笔记">归档笔记库</button><a class="btn btn-secondary btn-xs" href="/api/summary/download?id=${encodeURIComponent(
      job.id
    )}&group_id=${encodeURIComponent(gid)}&format=md">下载 MD</a><a class="btn btn-secondary btn-xs" href="/api/summary/download?id=${encodeURIComponent(
      job.id
    )}&group_id=${encodeURIComponent(gid)}&format=html">下载 HTML</a><a class="btn btn-secondary btn-xs" href="/api/summary/download?id=${encodeURIComponent(
      job.id
    )}&group_id=${encodeURIComponent(gid)}&format=md&anonymize=1" title="将真实群员昵称替换为成员A/B并遮蔽手机号/邮箱/密钥后下载 Markdown">🛡 脱敏 MD</a><a class="btn btn-secondary btn-xs" href="/api/summary/download?id=${encodeURIComponent(
      job.id
    )}&group_id=${encodeURIComponent(gid)}&format=html&anonymize=1" title="将真实群员昵称替换为成员A/B并遮蔽手机号/邮箱/密钥后下载 HTML">🛡 脱敏 HTML</a><a class="btn btn-secondary btn-xs" href="/api/summary/download?id=${encodeURIComponent(
      job.id
    )}&group_id=${encodeURIComponent(gid)}&format=obsidian" title="下载带 YAML Frontmatter 和任务复选框的 Obsidian Markdown">Obsidian</a><a class="btn btn-secondary btn-xs" href="/api/summary/download?id=${encodeURIComponent(
      job.id
    )}&group_id=${encodeURIComponent(gid)}&format=wechat">纯文本</a><a class="btn btn-secondary btn-xs" href="/api/summary/download?id=${encodeURIComponent(
      job.id
    )}&group_id=${encodeURIComponent(gid)}&format=json">JSON</a></div></details><button type="button" class="btn btn-secondary btn-xs toggle-summary-card" aria-expanded="true">收起</button></div></header><div class="summary-content"><h4>核心摘要</h4><p class="summary-hero">${escapeHtml(
      s.core_summary || "暂无"
    )}</p>${moodNoteHtml}${aboutMeBlock}<h4>主要话题</h4>${listHtml(
      s.topics,
      (x) => `<strong>${escapeHtml(x.title || "话题")}</strong>：${escapeHtml(x.summary || "")}`
    )}${optionalSection("关键结论", s.decisions, (x) => escapeHtml(x.text || ""))}${actionItemsBlock}${highlightsBlock}${optionalSection(
      "重要链接/文件",
      s.links_files,
      (x) =>
        `${escapeHtml(x.type || "内容")}：${renderSafeValue(x.value || "")}（${escapeHtml(x.sender || "")} ${escapeHtml(
          x.time || ""
        )}）`
    )}${optionalSection("未解决问题", s.open_questions, (x) => escapeHtml(x.question || ""))}${optionalSection(
      "活跃成员",
      s.active_members,
      (x) => `<strong>${escapeHtml(x.name || "")}</strong>：${escapeHtml(x.contribution || "")}`
    )}</div>`;
    const askAboutBtn = card.querySelector(".ask-about-summary");
    if (askAboutBtn) {
      if (gid === "__paste__") {
        askAboutBtn.classList.add("hidden");
      } else {
        askAboutBtn.onclick = () => seedFollowupAskFromSummary(s);
      }
    }
    const resumePartialBtn = card.querySelector(".resume-partial-group");
    if (resumePartialBtn) {
      resumePartialBtn.onclick = () => retrySummaryGroup(job.id, gid, resumePartialBtn);
    }
    card.querySelector(".copy-wechat").onclick = async () => {
      try {
        await copyText(item.wechat_text || item.markdown || "");
        toast("已复制微信纯文本总结，可直接粘贴发群", "success");
      } catch (err) {
        toast(err.message || "复制失败", "error");
      }
    };
    const copyAnonBtn = card.querySelector(".copy-anon-wechat");
    if (copyAnonBtn) {
      copyAnonBtn.onclick = async () => {
        try {
          const text = await api(
            `/api/summary/download?id=${encodeURIComponent(job.id)}&group_id=${encodeURIComponent(
              gid
            )}&format=wechat&anonymize=1`
          );
          await copyText(String(text || ""));
          toast("已复制脱敏分享版总结（昵称已匿名化，敏感信息已遮蔽）", "success");
        } catch (err) {
          toast(err.message || "复制脱敏版失败", "error");
        }
      };
    }
    card.querySelector(".copy-poster").onclick = () => copySummaryPosterPng(s);
    card.querySelector(".save-poster").onclick = () => downloadSummaryPosterPng(s);
    card.querySelector(".push-webhook").onclick = (ev) => pushSummaryToWebhook(job.id, gid, ev.currentTarget);
    card.querySelector(".save-vault").onclick = (ev) => saveSummaryToVault(job.id, gid, ev.currentTarget);
    card.querySelector(".copy-summary").onclick = async () => {
      try {
        await copyText(item.markdown || "");
        toast("Markdown 总结已复制", "success");
      } catch (err) {
        toast(err.message || "复制失败", "error");
      }
    };
    const toggleBtn = card.querySelector(".toggle-summary-card");
    const contentEl = card.querySelector(".summary-content");
    if (toggleBtn && contentEl) {
      toggleBtn.onclick = () => {
        const collapsed = contentEl.classList.toggle("hidden");
        toggleBtn.textContent = collapsed ? "展开" : "收起";
        toggleBtn.setAttribute("aria-expanded", String(!collapsed));
      };
    }
    const todosBtn = card.querySelector(".copy-todos-btn");
    const checkedSet = loadCheckedTodoSet(job.id, gid);
    const updateTodoBtnLabel = () => {
      if (!todosBtn) return;
      const allItems = [...card.querySelectorAll(".todo-item")];
      const remaining = allItems.filter((li) => !li.querySelector(".todo-check")?.checked).length;
      todosBtn.textContent =
        remaining === allItems.length
          ? `复制待办 (${remaining})`
          : `复制未完成待办 (${remaining}/${allItems.length})`;
    };
    card.querySelectorAll(".todo-check").forEach((cb) => {
      const idx = Number(cb.dataset.idx);
      if (checkedSet.has(idx)) {
        cb.checked = true;
        cb.closest(".todo-item")?.classList.add("is-done");
      }
      cb.onchange = () => {
        if (cb.checked) {
          checkedSet.add(idx);
        } else {
          checkedSet.delete(idx);
        }
        saveCheckedTodoSet(job.id, gid, checkedSet);
        cb.closest(".todo-item")?.classList.toggle("is-done", cb.checked);
        updateTodoBtnLabel();
      };
    });
    updateTodoBtnLabel();
    if (todosBtn) {
      todosBtn.onclick = async () => {
        const unchecked = [...card.querySelectorAll(".todo-item")]
          .filter((li) => !li.querySelector(".todo-check")?.checked)
          .map((li) => `- [ ] ${li.dataset.todoPlain || ""}`);
        if (!unchecked.length) return toast("当前群的待办事项已全部勾选完成", "success");
        try {
          await copyText(`【${s.group_name || "群聊"}】待办事项\n${unchecked.join("\n")}`);
          toast(`已复制 ${unchecked.length} 条未完成待办`, "success");
        } catch (err) {
          toast(err.message || "复制失败", "error");
        }
      };
    }
    box.appendChild(card);
  });
  Object.entries(job.errors || {}).forEach(([gid, msg]) => {
    const e = document.createElement("div");
    e.className = "error-note error-note-row";
    const groupName =
      gid === "_global"
        ? "任务异常"
        : state.groups.find((g) => g.id === gid)?.name ||
          (state.settings.selected_groups || []).find((g) => g.id === gid)?.name ||
          gid;
    const textSpan = document.createElement("span");
    textSpan.textContent = `${groupName}：${msg}`;
    e.appendChild(textSpan);
    const errActions = document.createElement("div");
    errActions.className = "inline-controls compact";
    if (gid !== "_global" && job.id && job.start && job.end) {
      const retryBtn = document.createElement("button");
      retryBtn.type = "button";
      retryBtn.className = "btn btn-secondary btn-xs retry-failed-group";
      retryBtn.textContent = "🔄 仅重试此群";
      retryBtn.onclick = () => retrySummaryGroup(job.id, gid, retryBtn);
      errActions.appendChild(retryBtn);
    }
    const cfgBtn = document.createElement("button");
    cfgBtn.type = "button";
    cfgBtn.className = "btn btn-tonal btn-xs";
    cfgBtn.textContent = "⚙️ 检查 AI 设置";
    cfgBtn.onclick = () => {
      $("settingsDialog")?.showModal();
      loadDiagnosticsSummary();
    };
    errActions.appendChild(cfgBtn);
    e.appendChild(errActions);
    box.appendChild(e);
  });
  if (!box.children.length) box.innerHTML = '<div class="empty-state">没有生成可用结果</div>';
}

function _wrapCanvasText(ctx, text, maxWidth) {
  const lines = [];
  for (const para of String(text || "").split(/\r?\n/)) {
    if (!para) {
      lines.push("");
      continue;
    }
    let cur = "";
    for (const ch of para) {
      const next = cur + ch;
      if (cur && ctx.measureText(next).width > maxWidth) {
        lines.push(cur);
        cur = ch;
      } else {
        cur = next;
      }
    }
    if (cur) lines.push(cur);
  }
  return lines.length ? lines : [""];
}

function _roundRectPath(ctx, x, y, w, h, r) {
  const radius = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + radius, y);
  ctx.arcTo(x + w, y, x + w, y + h, radius);
  ctx.arcTo(x + w, y + h, x, y + h, radius);
  ctx.arcTo(x, y + h, x, y, radius);
  ctx.arcTo(x, y, x + w, y, radius);
  ctx.closePath();
}

function renderSummaryPosterCanvas(summary) {
  const posterTheme = $("posterThemeSelect")?.value || state.settings.poster_theme || "deepseek";
  const isLight = document.documentElement.dataset.theme === "light";
  const themes = {
    deepseek: isLight
      ? {
          bg: "#eef5fc",
          card: "#ffffff",
          line: "#d4e3f5",
          ink: "#152238",
          soft: "#334b6e",
          muted: "#647a99",
          blue: "#0b6fb8",
          headerA: "#0b6fb8",
          headerB: "#2596e0",
          headerInk: "#ffffff",
          headerSub: "rgba(255,255,255,0.90)",
          font: '"Microsoft YaHei UI","PingFang SC","Segoe UI",sans-serif',
          radius: 18,
          footer: "🐳 鲸鱼娘 AI 群聊总结助手 · 本地只读微信 4.x · 隐私零落盘",
        }
      : {
          bg: "#0a1428",
          card: "#0f1d38",
          line: "#233d6b",
          ink: "#e8f1ff",
          soft: "#c5d8f4",
          muted: "#9fb4d4",
          blue: "#5fc8ff",
          headerA: "#1462ba",
          headerB: "#2896e4",
          headerInk: "#ffffff",
          headerSub: "rgba(255,255,255,0.90)",
          font: '"Microsoft YaHei UI","PingFang SC","Segoe UI",sans-serif',
          radius: 18,
          footer: "🐳 鲸鱼娘 AI 群聊总结助手 · 本地只读微信 4.x · 隐私零落盘",
        },
    newspaper: {
      bg: "#f6f1e7",
      card: "#fffdf8",
      line: "#d8ccb8",
      ink: "#1d1914",
      soft: "#3e372e",
      muted: "#7c7060",
      blue: "#8b2635",
      headerA: "#2a231c",
      headerB: "#42362a",
      headerInk: "#fbf6ec",
      headerSub: "rgba(251,246,236,0.84)",
      font: '"Georgia","Songti SC","SimSun","Microsoft YaHei UI",serif',
      radius: 6,
      footer: "📰 群聊早报 · 微信群聊 AI 总结助手 · 忠于原文事实",
    },
    minimal: {
      bg: "#f8fafc",
      card: "#ffffff",
      line: "#e2e8f0",
      ink: "#0f172a",
      soft: "#334155",
      muted: "#64748b",
      blue: "#0f172a",
      headerA: "#ffffff",
      headerB: "#f1f5f9",
      headerInk: "#0f172a",
      headerSub: "#475569",
      font: '"Microsoft YaHei UI","PingFang SC","Segoe UI",sans-serif',
      radius: 14,
      footer: "微信群聊 AI 总结助手 · 极简纯白卡片",
    },
    terminal: {
      bg: "#070b10",
      card: "#0d141d",
      line: "#1e3a2f",
      ink: "#e2fdf0",
      soft: "#a7f3d0",
      muted: "#5eead4",
      blue: "#22c55e",
      headerA: "#0c1f17",
      headerB: "#0a1622",
      headerInk: "#4ade80",
      headerSub: "#7dd3fc",
      font: '"Cascadia Mono","Consolas","Microsoft YaHei UI",monospace',
      radius: 10,
      footer: "$ wechat-ai-summary --local-readonly --privacy-zero-disk",
    },
  };
  const palette = themes[posterTheme] || themes.deepseek;
  const W = 860;
  const PAD = 34;
  const INNER = W - PAD * 2;
  const FONT = palette.font;
  const measureCanvas = document.createElement("canvas");
  const mctx = measureCanvas.getContext("2d");

  const blocks = [];
  const pushSection = (title, items) => {
    if (!items.length) return;
    blocks.push({ kind: "section", title, items });
  };
  const aboutMe = (summary.about_me || []).map((a) =>
    typeof a === "object" ? `[${a.type || "相关"}] ${a.summary || ""}` : String(a)
  );
  const topics = (summary.topics || []).map((t) =>
    typeof t === "object" ? `${t.title || "话题"}：${t.summary || ""}` : String(t)
  );
  const decisions = (summary.decisions || []).map((d) => (typeof d === "object" ? d.text || "" : String(d)));
  const todos = (summary.action_items || []).map((a) =>
    typeof a === "object"
      ? `${a.task || ""}（负责人：${a.owner || "未明确"} · 截止：${a.deadline || "未明确"}）`
      : String(a)
  );
  const highlights = (summary.highlights || []).map((h) =>
    typeof h === "object"
      ? `“${h.quote || ""}” —— ${h.sender || "群友"}${h.context ? `（${h.context}）` : ""}`
      : `“${h}”`
  );
  const links = (summary.links_files || []).map((l) =>
    typeof l === "object" ? `[${l.type || "资源"}] ${l.value || ""}` : String(l)
  );
  const questions = (summary.open_questions || []).map((q) => (typeof q === "object" ? q.question || "" : String(q)));
  const active = (summary.active_members || []).map((m) =>
    typeof m === "object" ? `${m.name || ""}：${m.contribution || ""}` : String(m)
  );

  pushSection("🎯 与我相关", aboutMe);
  pushSection("🔥 主要话题", topics);
  pushSection("✅ 关键结论", decisions);
  pushSection("📌 待办事项", todos);
  pushSection("💬 群聊金句", highlights);
  pushSection("🔗 重要链接 / 文件", links);
  pushSection("❓ 未解决问题", questions);
  pushSection("🌟 活跃成员", active);

  // First pass: measure total height cleanly.
  mctx.font = `16px ${FONT}`;
  const heroLines = _wrapCanvasText(mctx, summary.core_summary || "暂无核心摘要", INNER - 64);
  mctx.font = `13.5px ${FONT}`;
  const moodNoteText = summary.atmosphere?.note ? `🌊 氛围速评：${summary.atmosphere.note}` : "";
  const moodNoteLines = moodNoteText ? _wrapCanvasText(mctx, moodNoteText, INNER - 64) : [];
  const heroH = 54 + heroLines.length * 26 + (moodNoteLines.length ? 10 + moodNoteLines.length * 21 : 0) + 22;

  let bodyH = 0;
  blocks.forEach((b) => {
    mctx.font = `15px ${FONT}`;
    b.wrapped = b.items.map((txt, idx) => _wrapCanvasText(mctx, `${idx + 1}. ${txt}`, INNER - 56));
    const linesCount = b.wrapped.reduce((acc, arr) => acc + arr.length, 0);
    b.height = 46 + linesCount * 24 + b.wrapped.length * 10 + 18;
    bodyH += b.height + 16;
  });

  const headerH = 148;
  const footerH = 52;
  const rawTotalH = PAD + headerH + 18 + heroH + 18 + bodyH + footerH + PAD;
  // Stay well below Chromium/Edge 16,384px 2D canvas height limit by stepping scale down on very tall digests.
  const scale = rawTotalH > 10500 ? 1 : rawTotalH > 7800 ? 1.5 : 2;
  const maxLogicalH = Math.floor(15600 / scale);
  const totalH = Math.min(maxLogicalH, rawTotalH);

  const canvas = document.createElement("canvas");
  canvas.width = Math.round(W * scale);
  canvas.height = Math.round(totalH * scale);
  const ctx = canvas.getContext("2d");
  ctx.scale(scale, scale);

  // Canvas background
  ctx.fillStyle = palette.bg;
  ctx.fillRect(0, 0, W, totalH);

  let y = PAD;
  // Header banner
  const grad = ctx.createLinearGradient(PAD, y, PAD + INNER, y + headerH);
  grad.addColorStop(0, palette.headerA);
  grad.addColorStop(1, palette.headerB);
  _roundRectPath(ctx, PAD, y, INNER, headerH, palette.radius + 4);
  ctx.fillStyle = grad;
  ctx.fill();
  if (posterTheme === "minimal" || posterTheme === "terminal") {
    ctx.strokeStyle = palette.line;
    ctx.lineWidth = 1.5;
    ctx.stroke();
  }

  ctx.fillStyle = posterTheme === "minimal" ? "rgba(15,23,42,0.04)" : "rgba(255,255,255,0.12)";
  ctx.beginPath();
  ctx.arc(PAD + INNER - 54, y + 48, 62, 0, Math.PI * 2);
  ctx.fill();

  ctx.fillStyle = palette.headerInk;
  ctx.font = `700 26px ${FONT}`;
  const titleText =
    posterTheme === "terminal"
      ? `> ${summary.group_name || "群聊"} :: SUMMARY`
      : `${summary.group_name || "群聊"} · AI 群聊总结`;
  const titleLines = _wrapCanvasText(ctx, titleText, INNER - 60);
  const displayTitle =
    titleLines.length > 1 && titleLines[0].length > 1
      ? `${titleLines[0].slice(0, -1)}…`
      : titleLines[0];
  ctx.fillText(displayTitle, PAD + 26, y + 52);

  ctx.fillStyle = palette.headerSub;
  ctx.font = `14px ${FONT}`;
  ctx.fillText(`🕒 ${summary.start || ""} 至 ${summary.end || ""}`, PAD + 26, y + 88);
  const subBits = [`📊 共 ${fmt(summary.message_count)} 条文字消息`];
  if (summary.template_name) subBits.push(`模板：${summary.template_name}`);
  if (summary.atmosphere?.mood) {
    subBits.push(`氛围：${summary.atmosphere.mood}${summary.atmosphere.score ? ` ${summary.atmosphere.score}/10` : ""}`);
  }
  if (summary.keyword) subBits.push(`关键词：${summary.keyword}`);
  ctx.fillText(subBits.join("  ·  "), PAD + 26, y + 116);

  y += headerH + 18;

  // Core summary card
  _roundRectPath(ctx, PAD, y, INNER, heroH, palette.radius);
  ctx.fillStyle = palette.card;
  ctx.fill();
  ctx.strokeStyle = palette.line;
  ctx.lineWidth = 1.5;
  ctx.stroke();

  _roundRectPath(ctx, PAD + 18, y + 46, 4, heroH - 64, 2);
  ctx.fillStyle = palette.blue;
  ctx.fill();

  ctx.fillStyle = palette.blue;
  ctx.font = `700 16px ${FONT}`;
  ctx.fillText("💡 核心摘要", PAD + 22, y + 32);

  ctx.fillStyle = palette.ink;
  ctx.font = `16px ${FONT}`;
  let ty = y + 62;
  heroLines.forEach((line) => {
    ctx.fillText(line, PAD + 34, ty);
    ty += 26;
  });
  if (moodNoteLines.length) {
    ty += 6;
    ctx.fillStyle = palette.muted;
    ctx.font = `13.5px ${FONT}`;
    moodNoteLines.forEach((line) => {
      ctx.fillText(line, PAD + 34, ty);
      ty += 21;
    });
  }
  y += heroH + 18;

  // Section cards (stop cleanly before footer region so long digests never collide with footer text)
  const contentLimitY = totalH - footerH - PAD;
  let truncatedPoster = false;
  for (const b of blocks) {
    if (y + b.height > contentLimitY) {
      truncatedPoster = true;
      break;
    }
    _roundRectPath(ctx, PAD, y, INNER, b.height, palette.radius);
    ctx.fillStyle = palette.card;
    ctx.fill();
    ctx.strokeStyle = palette.line;
    ctx.lineWidth = 1.2;
    ctx.stroke();

    ctx.fillStyle = palette.blue;
    ctx.font = `700 16px ${FONT}`;
    ctx.fillText(b.title, PAD + 22, y + 32);

    ctx.fillStyle = palette.soft;
    ctx.font = `15px ${FONT}`;
    let sy = y + 60;
    b.wrapped.forEach((lines) => {
      lines.forEach((line) => {
        ctx.fillText(line, PAD + 26, sy);
        sy += 24;
      });
      sy += 10;
    });
    y += b.height + 16;
  }
  if (truncatedPoster && y + 26 <= contentLimitY + 12) {
    ctx.fillStyle = palette.muted;
    ctx.font = `13px ${FONT}`;
    ctx.fillText("… 内容较长已截断，请导出 HTML / Markdown 查看完整版", PAD + 16, y + 18);
  }

  // Footer
  ctx.fillStyle = palette.muted;
  ctx.font = `12.5px ${FONT}`;
  ctx.fillText(palette.footer, PAD + 8, totalH - PAD - 12);
  return canvas;
}

function _downloadBlobFile(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.download = filename;
  link.href = url;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

function _posterFilename(summary) {
  const safeGroup = String(summary.group_name || "群聊").replace(/[\\/:*?"<>|]+/g, "_").slice(0, 32);
  const dayPart = String(summary.end || summary.start || "").slice(0, 10) || todayDateStr();
  return `${safeGroup}_${dayPart}_总结海报.png`;
}

async function downloadSummaryPosterPng(summary) {
  let canvas = null;
  try {
    canvas = renderSummaryPosterCanvas(summary);
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
    if (!blob) throw new Error("无法生成 PNG 图片");
    _downloadBlobFile(blob, _posterFilename(summary));
    toast("已保存高清总结海报长图", "success");
  } catch (err) {
    toast(err.message || "生成海报失败", "error");
  } finally {
    if (canvas) {
      canvas.width = 0;
      canvas.height = 0;
    }
  }
}

async function copySummaryPosterPng(summary) {
  let canvas = null;
  let blob = null;
  try {
    canvas = renderSummaryPosterCanvas(summary);
    blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
    if (!blob) throw new Error("无法生成 PNG 图片");
    if (!navigator.clipboard || typeof ClipboardItem === "undefined") {
      _downloadBlobFile(blob, _posterFilename(summary));
      toast("当前浏览器不支持直接复制图片，已改为下载 PNG 长图", "success");
      return;
    }
    await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
    toast("已复制高清总结长图，可在微信中直接 Ctrl+V 发送", "success");
  } catch (_) {
    if (blob) {
      _downloadBlobFile(blob, _posterFilename(summary));
      toast("剪贴板写入图片受限，已改为自动下载 PNG 长图", "success");
    } else {
      toast("生成海报失败", "error");
    }
  } finally {
    if (canvas) {
      canvas.width = 0;
      canvas.height = 0;
    }
  }
}

function switchExploreTab(tab) {
  const active =
    tab === "ask" ? "ask" : tab === "resources" ? "resources" : tab === "paste" ? "paste" : "search";
  const mapping = [
    ["search", "tabBtnSearch", "tabPaneSearch"],
    ["ask", "tabBtnAsk", "tabPaneAsk"],
    ["resources", "tabBtnResources", "tabPaneResources"],
    ["paste", "tabBtnPaste", "tabPanePaste"],
  ];
  mapping.forEach(([key, btnId, paneId]) => {
    const isOn = key === active;
    if ($(btnId)) {
      $(btnId).classList.toggle("active", isOn);
      $(btnId).setAttribute("aria-selected", String(isOn));
    }
    if ($(paneId)) $(paneId).classList.toggle("hidden", !isOn);
  });
}

function renderResourceResults(data) {
  const box = $("resourceResults");
  const badge = $("resourceCountBadge");
  const copyBtn = $("btnCopyResourcesMd");
  if (!box) return;
  const list = Array.isArray(data?.resources) ? data.resources : [];
  state.lastResources = list;
  state.lastResourcesData = data && typeof data === "object" ? data : { resources: list, counts: {} };
  const counts = data?.counts || {};
  document.querySelectorAll(".resource-type-chip").forEach((chip) => {
    const rt = chip.dataset.rtype;
    const baseLabels = {
      all: "全部资源",
      link: "🔗 网页链接",
      file: "📎 群文件",
      miniprogram: "🧩 小程序",
      notice: "📢 群公告",
      forward: "🗂 转发记录",
    };
    const totalAll = Object.values(counts).reduce((a, b) => a + Number(b || 0), 0);
    const n = rt === "all" ? totalAll : Number(counts[rt] || 0);
    chip.textContent = n > 0 ? `${baseLabels[rt] || rt} (${n})` : baseLabels[rt] || rt;
    chip.classList.toggle("preset-active", rt === state.resourceType);
  });
  if (badge) {
    badge.className = `badge ${list.length ? "badge-green" : "badge-gray"}`;
    badge.textContent = data?.truncated
      ? `共 ${data.total} 项（展示前 ${list.length}）`
      : `提取 ${list.length} 项（扫描 ${fmt(data?.scanned_messages || 0)} 条）`;
  }
  if (copyBtn) copyBtn.classList.toggle("hidden", !list.length);
  const csvBtn = $("btnExportResourcesCsv");
  if (csvBtn) csvBtn.classList.toggle("hidden", !list.length);
  box.classList.remove("hidden");
  box.innerHTML = "";
  if (!list.length) {
    box.innerHTML = '<div class="empty-state compact">当前时间范围内未发现匹配类型的链接、文件或公告</div>';
    return;
  }
  const frag = document.createDocumentFragment();
  const limit = state.resourcePageLimit || LIST_PAGE_SIZE;
  const visible = list.slice(0, limit);
  visible.forEach((item, idx) => {
    const el = document.createElement("div");
    el.className = "live-item resource-item";
    el.dataset.resIdx = String(idx);
    const domainTag = item.domain ? `<span class="resource-domain">${escapeHtml(item.domain)}</span>` : "";
    const valHtml =
      item.type === "link"
        ? renderSafeValue(item.value)
        : `<span>${escapeHtml(item.value)}</span>`;
    const titleLine =
      item.title && item.title !== item.value
        ? `<div class="resource-title">${escapeHtml(item.title)}</div>`
        : "";
    el.innerHTML = `<header><strong><span class="resource-type-pill">${escapeHtml(
      item.label || item.type
    )}</span> ${escapeHtml(item.sender)} · ${escapeHtml(item.group)}</strong><span class="live-item-right">${domainTag}<button type="button" class="live-copy-btn" data-res-action="copy">复制</button><time>${escapeHtml(
      item.time
    )}</time></span></header>${titleLine}<p>${valHtml}</p>`;
    frag.appendChild(el);
  });
  if (list.length > visible.length) {
    const moreBtn = document.createElement("button");
    moreBtn.type = "button";
    moreBtn.className = "btn btn-secondary btn-xs load-more-btn";
    moreBtn.dataset.resAction = "more";
    moreBtn.textContent = `加载更多资源（已显示 ${visible.length} / ${list.length} 项）`;
    frag.appendChild(moreBtn);
  }
  box.appendChild(frag);
}

async function extractSharedResources() {
  const groups = selectedGroups();
  if (!groups.length) return toast("请先连接微信并选择群聊", "error");
  const start = $("summaryStart").value;
  const end = $("summaryEnd").value;
  if (!start || !end) return toast("请先选择时间范围", "error");
  if (new Date(end) <= new Date(start)) return toast("结束时间必须晚于开始时间", "error");
  const seq = ++state.resourceSeq;
  const btn = $("btnExtractResources");
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "提取中…";
  }
  try {
    const data = await api("/api/messages/resources", {
      method: "POST",
      body: JSON.stringify({
        group_ids: groups.map((g) => g.id),
        start,
        end,
        resource_type: state.resourceType || "all",
        limit: 200,
      }),
    });
    if (seq !== state.resourceSeq) return;
    state.resourcePageLimit = LIST_PAGE_SIZE;
    renderResourceResults(data);
  } catch (e) {
    if (seq === state.resourceSeq) toast(e.message, "error");
  } finally {
    if (seq === state.resourceSeq && btn) {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
}

async function copyResourcesMarkdown() {
  const list = state.lastResources || [];
  if (!list.length) return toast("暂无可复制的资源条目", "error");
  const lines = [
    `# 群内共享资源清单（${list.length} 项）`,
    "",
    ...list.map((r) => {
      const target =
        r.type === "link" && r.title && r.title !== r.value ? `[${r.title}](${r.value})` : r.value;
      return `- [${r.label || r.type}] ${target}（${r.sender} · ${r.group} · ${r.time}）`;
    }),
  ];
  try {
    await copyText(lines.join("\n"));
    toast(`已复制 ${list.length} 条 Markdown 资源清单`, "success");
  } catch (err) {
    toast(err.message || "复制失败", "error");
  }
}

function exportResourcesCsv() {
  const list = state.lastResources || [];
  if (!list.length) return toast("暂无可导出的资源条目", "error");
  const csvCell = (val) => {
    let s = String(val ?? "").replace(/[\x00-\x08\x0b\x0c\x0e-\x1f]/g, "");
    if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
    return `"${s.replace(/"/g, '""')}"`;
  };
  const header = ["序号", "类型", "标题", "内容/链接", "域名", "发送人", "群聊", "时间"].map(csvCell).join(",");
  const body = list.map((r, idx) =>
    [idx + 1, r.label || r.type, r.title || "", r.value || "", r.domain || "", r.sender || "", r.group || "", r.time || ""]
      .map(csvCell)
      .join(",")
  );
  const blob = new Blob(["\ufeff" + header + "\r\n" + body.join("\r\n") + "\r\n"], {
    type: "text/csv;charset=utf-8",
  });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `群内共享资源_${new Date().toISOString().slice(0, 10)}.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  toast(`已导出 ${list.length} 条资源为 Excel 兼容 CSV`, "success");
}

async function retrySummaryGroup(jobId, groupId, btn) {
  const original = btn ? btn.textContent : "";
  const isPartialResume = !!(btn && btn.classList.contains("resume-partial-group"));
  if (btn) {
    btn.disabled = true;
    btn.textContent = isPartialResume ? "断点补全中…" : "正在重试…";
  }
  try {
    const res = await api("/api/summary/retry-group", {
      method: "POST",
      body: JSON.stringify({ id: jobId, group_id: groupId }),
    });
    if (res.job) {
      renderSummaryResults(res.job);
      loadSummaryHistory(jobId);
      loadSummaryBookmarks();
    }
    toast(isPartialResume ? "断点补全成功（已复用已完成分段）" : "该群总结重试成功", "success");
  } catch (e) {
    toast(e.message, "error");
    if (btn) {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
}

async function summarizePastedText() {
  const rawText = ($("pasteTextInput")?.value || "").trim();
  if (!rawText) return toast("请先粘贴聊天记录或文本内容", "error");
  const providerId = $("summaryProvider")?.value || "";
  if (!providerId) return toast("请先在设置中配置并选择 AI 平台", "error");
  const title = ($("pasteTitleInput")?.value || "").trim() || "粘贴文本";
  const tpl = $("summaryTemplate")?.value || "general";
  const effectiveTpl = tpl === "auto" ? state.settings.summary_template || "general" : tpl;
  const customPrompt = ($("summaryCustomPrompt")?.value || "").trim();
  const redactPii = !!$("summaryRedactPii")?.checked;

  const btn = $("btnSummarizePaste");
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "正在调用 AI 总结文本…";
  }
  try {
    const res = await api("/api/summary/text", {
      method: "POST",
      body: JSON.stringify({
        text: rawText,
        title,
        provider_id: providerId,
        template_id: effectiveTpl,
        custom_prompt: customPrompt,
        redact_pii: redactPii,
      }),
    });
    state.lastJobId = res.job_id;
    state.seenLatestJobId = res.job_id;
    setSummaryStatusBadge("completed", "文本总结完成");
    renderSummaryResults(res.job);
    loadSummaryHistory(res.job_id);
    $("summaryPanel")?.scrollIntoView({ behavior: "smooth", block: "start" });
    toast("粘贴文本总结已完成", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
}

async function saveSummaryToVault(jobId, groupId, btn) {
  if (!state.settings.vault_dir) {
    toast("请先在设置中填写并保存 Obsidian / 笔记库归档目录", "error");
    $("settingsDialog")?.showModal();
    $("vaultDirInput")?.focus();
    return;
  }
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "归档中…";
  }
  try {
    const res = await api("/api/summary/save-vault", {
      method: "POST",
      body: JSON.stringify({ id: jobId, group_id: groupId }),
    });
    toast(res.message || "已归档到笔记库", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
}

async function saveVaultSettings() {
  const btn = $("btnSaveVault");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/settings/vault", {
      method: "POST",
      body: JSON.stringify({
        vault_dir: ($("vaultDirInput")?.value || "").trim(),
        vault_auto_schedule: !!$("vaultAutoSchedule")?.checked,
      }),
    });
    await loadSettings();
    toast(res.vault_dir ? "笔记库归档目录已保存" : "已关闭笔记库归档目录", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function toggleAutostart(enabled) {
  try {
    const res = await api("/api/settings/autostart", {
      method: "POST",
      body: JSON.stringify({ enabled: !!enabled }),
    });
    toast(res.message || (enabled ? "已开启开机自启动" : "已关闭开机自启动"), "success");
  } catch (e) {
    if ($("autostartEnabled")) $("autostartEnabled").checked = !enabled;
    toast(e.message, "error");
  }
}

async function importSettingsFile(file) {
  if (!file) return;
  try {
    const text = await file.text();
    const parsed = JSON.parse(text);
    const res = await api("/api/settings/import", {
      method: "POST",
      body: JSON.stringify(parsed),
    });
    await loadSettings({ syncSelected: true });
    toast(res.message || "配置已导入", "success");
  } catch (e) {
    toast(e.message || "配置文件解析失败", "error");
  } finally {
    if ($("importSettingsFile")) $("importSettingsFile").value = "";
  }
}

async function downloadApiFile(url, fallbackName = "download.bin", timeoutMs = 180000) {
  const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = controller && timeoutMs > 0 ? setTimeout(() => controller.abort(), timeoutMs) : null;
  try {
    const resp = await fetch(url, {
      credentials: "same-origin",
      ...(controller ? { signal: controller.signal } : {}),
    });
    if (!resp.ok) {
      let errMsg = `导出失败（HTTP ${resp.status}）`;
      try {
        const j = await resp.json();
        if (j?.message) errMsg = j.message;
      } catch (_) {}
      if (resp.status === 403) {
        state.sessionExpired = true;
        clearBackgroundTimers();
        errMsg = "本地会话已失效，请重新打开看板后再导出";
      }
      toast(errMsg, "error");
      return false;
    }
    const cd = resp.headers.get("Content-Disposition") || "";
    const utf8Match = cd.match(/filename\*=UTF-8''([^;\s]+)/i);
    const plainMatch = cd.match(/filename="([^"]+)"/i);
    let fname = fallbackName;
    if (utf8Match) {
      try { fname = decodeURIComponent(utf8Match[1]); } catch (_) {}
    } else if (plainMatch) {
      fname = plainMatch[1];
    }
    const blob = await resp.blob();
    _downloadBlobFile(blob, fname);
    toast(`已导出 ${fname}`, "success");
    return true;
  } catch (e) {
    if (e && e.name === "AbortError") {
      toast("导出超时，请缩小时间范围后重试", "error");
    } else {
      toast(e?.message || "导出请求失败，请检查本地服务状态", "error");
    }
    return false;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

async function exportFilteredMessages(fmt, btnOverride = null) {
  const btn = btnOverride || $({ md: "btnExportMsgsMd", txt: "btnExportMsgsTxt", csv: "btnExportMsgsCsv" }[fmt]);
  if (btn?.disabled) return;
  const groups = selectedGroups();
  if (!groups.length) return toast("请先连接微信并选择群聊", "error");
  const start = $("summaryStart").value;
  const end = $("summaryEnd").value;
  if (!start || !end) return toast("请先选择时间范围", "error");
  if (new Date(end) <= new Date(start)) return toast("结束时间必须晚于开始时间", "error");
  const keyword = ($("msgSearchInput")?.value || "").trim();
  const sender = ($("msgSearchSender")?.value || "").trim();
  const params = new URLSearchParams({
    group_id: groups.map((g) => g.id).join(","),
    start,
    end,
    format: fmt,
  });
  if (keyword) params.set("keyword", keyword);
  if (sender) params.set("sender", sender);
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "导出中…";
  }
  try {
    await downloadApiFile(`/api/messages/export?${params.toString()}`, `chatlog.${fmt}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
}

function renderAskThread(loadingQuestion = "") {
  const box = $("askResult");
  const resetBtn = $("btnResetAskHistory");
  const turnBadge = $("askTurnBadge");
  if (!box) return;
  const turns = state.askHistory || [];
  if (resetBtn) resetBtn.classList.toggle("hidden", !turns.length);
  if (turnBadge) {
    turnBadge.classList.toggle("hidden", !turns.length);
    turnBadge.textContent = `${turns.length} 轮`;
  }
  if (!turns.length && !loadingQuestion) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = "";
  const thread = document.createElement("div");
  thread.className = "ask-thread";
  turns.forEach((turn) => {
    const item = document.createElement("div");
    item.className = "ask-turn";
    const evList = Array.isArray(turn.evidence) ? turn.evidence : [];
    const evHtml = evList.length
      ? `<div class="ask-evidence"><h5>原文依据（${evList.length} 条）</h5>${evList
          .map(
            (e) =>
              `<div class="ask-ev-item"><strong>${escapeHtml(e.sender || "未知")}</strong> · <span>${escapeHtml(
                e.group || ""
              )} ${escapeHtml(e.time || "")}</span><p>“${escapeHtml(e.quote || "")}”</p></div>`
          )
          .join("")}</div>`
      : "";
    const metaText = turn.meta ? `<span class="ask-meta">${escapeHtml(turn.meta)}</span>` : "";
    const titleLabel = turn.seeded
      ? "📌 总结上下文（可继续追问）"
      : turn.found
      ? "💡 AI 回答"
      : "ℹ️ 未找到直接记录";
    item.innerHTML = `<div class="ask-q-bubble"><strong>Q：</strong>${escapeHtml(
      turn.question || ""
    )}</div><div class="ask-card"><header><strong>${titleLabel}</strong><div class="summary-tools">${metaText}<button type="button" class="btn btn-tonal btn-xs copy-ask-btn">复制问答</button></div></header><p class="ask-answer">${escapeHtml(
      turn.answer || ""
    )}</p>${evHtml}</div>`;
    item.querySelector(".copy-ask-btn").onclick = async () => {
      const evLines = evList.map((e) => `- ${e.sender} (${e.time}): “${e.quote}”`).join("\n");
      const plain = `Q: ${turn.question || ""}\nA: ${turn.answer || ""}` + (evLines ? `\n\n依据：\n${evLines}` : "");
      try {
        await copyText(plain);
        toast("已复制问答与依据", "success");
      } catch (err) {
        toast(err.message || "复制失败", "error");
      }
    };
    thread.appendChild(item);
  });
  if (loadingQuestion) {
    const pending = document.createElement("div");
    pending.className = "ask-turn";
    pending.innerHTML = `<div class="ask-q-bubble"><strong>Q：</strong>${escapeHtml(
      loadingQuestion
    )}</div><div class="empty-state compact">鲸鱼娘正在结合上下文检索相关聊天记录并整理回答…</div>`;
    thread.appendChild(pending);
  }
  box.appendChild(thread);
}

function resetAskHistory() {
  state.askHistory = [];
  renderAskThread();
  if ($("askInput")) $("askInput").focus();
}

function seedFollowupAskFromSummary(summary) {
  switchExploreTab("ask");
  if (summary.start && $("summaryStart")) {
    $("summaryStart").value = String(summary.start).replace(" ", "T").slice(0, 16);
  }
  if (summary.end && $("summaryEnd")) {
    $("summaryEnd").value = String(summary.end).replace(" ", "T").slice(0, 16);
  }
  setActivePreset("");
  const topics = (summary.topics || [])
    .slice(0, 4)
    .map((t) => (typeof t === "object" ? `${t.title || "话题"}：${t.summary || ""}` : String(t)))
    .join("；");
  const seedAnswer = [summary.core_summary || "", topics ? `主要话题：${topics}` : ""].filter(Boolean).join("\n");
  state.askHistory = [
    {
      question: `请回顾「${summary.group_name || "群聊"}」在 ${summary.start || ""} 至 ${summary.end || ""} 的核心总结`,
      answer: seedAnswer || "已加载该总结上下文",
      found: true,
      seeded: true,
      evidence: [],
      meta: `${fmt(summary.message_count)} 条消息`,
    },
  ];
  renderAskThread();
  $("explorePanel")?.scrollIntoView({ behavior: "smooth", block: "start" });
  if ($("askInput")) {
    $("askInput").value = "";
    $("askInput").focus();
  }
  toast("已载入该总结上下文，可直接输入追问细节", "success");
}

async function askGroupChat() {
  if (state.askInFlight) return;
  const question = ($("askInput")?.value || "").trim();
  if (!question) return toast("请输入想问的问题", "error");
  const groups = selectedGroups();
  if (!groups.length) return toast("请先连接微信并选择群聊", "error");
  const providerId = $("summaryProvider").value;
  if (!providerId) return toast("请先在设置中配置 AI 平台", "error");
  const start = $("summaryStart").value;
  const end = $("summaryEnd").value;
  if (!start || !end) return toast("请先选择时间范围", "error");
  if (new Date(end) <= new Date(start)) return toast("结束时间必须晚于开始时间", "error");

  state.askInFlight = true;
  const btn = $("btnAskChat");
  btn.disabled = true;
  btn.textContent = "思考中…";
  document.querySelectorAll(".ask-chip").forEach((c) => { c.disabled = true; });
  renderAskThread(question);
  const historyPayload = (state.askHistory || []).slice(-6).map((t) => ({
    question: t.question,
    answer: t.answer,
  }));
  try {
    const data = await api("/api/chat/ask", {
      method: "POST",
      body: JSON.stringify({
        group_ids: groups.map((g) => g.id),
        start,
        end,
        provider_id: providerId,
        question,
        redact_pii: !!$("summaryRedactPii")?.checked,
        history: historyPayload,
      }),
    });
    const evList = Array.isArray(data.evidence) ? data.evidence : [];
    const metaParts = [`检索 ${fmt(data.scanned_messages)} 条（精选 ${fmt(data.matched_context)} 条上下文）`];
    if (data.elapsed_seconds) metaParts.push(`耗时 ${data.elapsed_seconds}s`);
    if (data.usage?.total_tokens) {
      const qaCached = Number(data.usage.cached_tokens || 0);
      recordSessionTokens("", data.usage.total_tokens, qaCached);
      const qaCacheNote = qaCached > 0 ? `（缓存命中 ${fmt(qaCached)}）` : "";
      metaParts.push(`${fmt(data.usage.total_tokens)} Tokens${qaCacheNote}`);
    }
    state.askHistory = [
      ...(state.askHistory || []).slice(-11),
      {
        question,
        answer: data.answer || "",
        found: !!data.found,
        evidence: evList,
        meta: metaParts.join(" · "),
      },
    ];
    if ($("askInput")) $("askInput").value = "";
    renderAskThread();
  } catch (e) {
    renderAskThread();
    toast(e.message, "error");
  } finally {
    state.askInFlight = false;
    btn.disabled = false;
    btn.textContent = "向群聊提问";
    document.querySelectorAll(".ask-chip").forEach((c) => { c.disabled = false; });
  }
}

function highlightKeywordHtml(text, keyword) {
  const raw = String(text || "");
  const terms = String(keyword || "")
    .split(/[\s|]+/)
    .map((t) => t.trim())
    .filter((t) => t.length >= 1)
    .sort((a, b) => b.length - a.length)
    .slice(0, 8);
  if (!terms.length) return escapeHtml(raw);
  const pattern = terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|");
  try {
    const re = new RegExp(`(${pattern})`, "gi");
    const parts = raw.split(re);
    return parts
      .map((seg, idx) => (idx % 2 === 1 ? `<mark>${escapeHtml(seg)}</mark>` : escapeHtml(seg)))
      .join("");
  } catch (_) {
    return escapeHtml(raw);
  }
}

function renderSearchResultsPage() {
  const box = $("msgSearchResults");
  if (!box) return;
  const list = state.lastSearchResults || [];
  const keyword = state.lastSearchKeyword || "";
  box.classList.remove("hidden");
  box.innerHTML = "";
  if (!list.length) {
    box.innerHTML = '<div class="empty-state compact">当前时间范围内未找到匹配消息</div>';
    return;
  }
  const frag = document.createDocumentFragment();
  const limit = state.searchPageLimit || LIST_PAGE_SIZE;
  const visible = list.slice(0, limit);
  visible.forEach((m, idx) => {
    const el = document.createElement("div");
    el.className = `live-item${m.is_self ? " is-self" : ""}`;
    el.dataset.searchIdx = String(idx);
    el.innerHTML = `<header><strong data-search-action="filter" title="点击按此发言人筛选">${escapeHtml(m.sender)} · ${escapeHtml(
      m.group
    )}</strong><span class="live-item-right"><button type="button" class="live-copy-btn" data-search-action="copy">复制</button><time>${escapeHtml(
      m.time
    )}</time></span></header><p>${highlightKeywordHtml(m.content, keyword)}</p>`;
    frag.appendChild(el);
  });
  if (list.length > visible.length) {
    const moreBtn = document.createElement("button");
    moreBtn.type = "button";
    moreBtn.className = "btn btn-secondary btn-xs load-more-btn";
    moreBtn.dataset.searchAction = "more";
    moreBtn.textContent = `加载更多命中消息（已显示 ${visible.length} / ${list.length} 条）`;
    frag.appendChild(moreBtn);
  }
  box.appendChild(frag);
}

async function searchLocalMessages() {
  const keyword = ($("msgSearchInput")?.value || "").trim();
  const sender = ($("msgSearchSender")?.value || "").trim();
  if (!keyword && !sender) return toast("请输入搜索关键词或发言人昵称", "error");
  const groups = selectedGroups();
  if (!groups.length) return toast("请先连接微信并选择群聊", "error");
  const start = $("summaryStart").value;
  const end = $("summaryEnd").value;
  if (!start || !end) return toast("请先选择时间范围", "error");
  if (new Date(end) <= new Date(start)) return toast("结束时间必须晚于开始时间", "error");
  const seq = ++state.searchSeq;
  const btn = $("btnMsgSearch");
  const badge = $("msgSearchBadge");
  const aiBtn = $("btnMsgSearchSummarize");
  btn.disabled = true;
  btn.textContent = "检索中…";
  if (badge) {
    badge.className = "badge badge-cyan";
    badge.textContent = "检索中";
  }
  try {
    const data = await api("/api/messages/search", {
      method: "POST",
      body: JSON.stringify({
        group_ids: groups.map((g) => g.id),
        start,
        end,
        keyword,
        sender,
        limit: 200,
      }),
    });
    if (seq !== state.searchSeq) return;
    const list = data.results || [];
    state.lastSearchResults = list;
    state.lastSearchKeyword = keyword;
    state.searchPageLimit = LIST_PAGE_SIZE;
    if (badge) {
      badge.className = `badge ${list.length ? "badge-green" : "badge-gray"}`;
      badge.textContent = data.truncated ? `${data.total_matched} 条（显示前 ${list.length}）` : `${list.length} 条命中`;
    }
    if (aiBtn) aiBtn.classList.toggle("hidden", !list.length || !keyword);
    renderSearchResultsPage();
  } catch (e) {
    if (seq !== state.searchSeq) return;
    if (badge) {
      badge.className = "badge badge-red";
      badge.textContent = "检索失败";
    }
    toast(e.message, "error");
  } finally {
    if (seq === state.searchSeq) {
      btn.disabled = false;
      btn.textContent = "搜索消息";
    }
  }
}

async function searchOfflineTopicHistory() {
  const q = ($("topicHistoryInput")?.value || "").trim();
  const box = $("topicHistoryResults");
  if (!box) return;
  try {
    const data = await api(`/api/stats/topics?q=${encodeURIComponent(q)}&limit=24`);
    const items = Array.isArray(data.topics) ? data.topics : [];
    box.classList.remove("hidden");
    box.innerHTML = "";
    if (!items.length) {
      box.innerHTML = '<span class="form-help">暂无匹配的离线历史话题索引（刷新群统计后会自动建立热词索引）</span>';
      return;
    }
    const frag = document.createDocumentFragment();
    items.forEach((item) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "hot-word-chip";
      btn.innerHTML = `<span>${escapeHtml(item.date)} · ${escapeHtml(item.group_name)} · #${escapeHtml(
        item.term
      )}</span><small>${fmt(item.hit_count)}</small>`;
      btn.title = "点击定位到该日期的统计与总结时间窗";
      btn.onclick = () => {
        if ($("summaryStart")) $("summaryStart").value = `${item.date}T00:00`;
        if ($("summaryEnd")) $("summaryEnd").value = `${item.date}T23:59`;
        if ($("msgSearchInput")) $("msgSearchInput").value = item.term;
        if ($("msgSearchSender")) $("msgSearchSender").value = "";
        setActivePreset("");
        if ($("statsScope")) $("statsScope").value = "day";
        if ($("statsGroup") && [...$("statsGroup").options].some((o) => o.value === item.group_id)) {
          $("statsGroup").value = item.group_id;
        }
        if ($("statsDate")) $("statsDate").value = item.date;
        refreshStats();
        if (state.status.connected && selectedGroups().length) searchLocalMessages();
      };
      frag.appendChild(btn);
    });
    box.appendChild(frag);
  } catch (e) {
    toast(e.message, "error");
  }
}

async function combineSummaryJob(jobId, btn, forceRefresh = false) {
  if (!jobId) return;
  const providerId = $("summaryProvider")?.value || "";
  const customPrompt = ($("summaryCustomPrompt")?.value || "").trim();
  const force = !!forceRefresh || !!$("summaryForceRefresh")?.checked;
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "正在综合提炼跨群总览…";
  }
  try {
    const res = await api("/api/summary/combine", {
      method: "POST",
      body: JSON.stringify({ id: jobId, provider_id: providerId, custom_prompt: customPrompt, force_refresh: force }),
    });
    if (state.currentJob && state.currentJob.id === jobId) {
      state.currentJob.results = { ...(state.currentJob.results || {}), __combined__: res.result };
      renderSummaryResults(state.currentJob);
    }
    toast(res.deduplicated ? "已复用本次跨群联合总览（0 Token）" : "跨群联合总览已生成并置顶", "success");
  } catch (e) {
    toast(e.message, "error");
    if (btn) {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
}

async function pushSummaryToWebhook(jobId, groupId, btn) {
  if (!state.settings.webhook_url_saved) {
    toast("请先在设置中配置并保存 Webhook 地址", "error");
    $("settingsDialog")?.showModal();
    $("webhookUrl")?.focus();
    return;
  }
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "推送中…";
  }
  try {
    const res = await api("/api/summary/push-webhook", {
      method: "POST",
      body: JSON.stringify({ id: jobId, group_id: groupId }),
    });
    toast(res.message || "已推送到 Webhook", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
}

async function saveWebhook() {
  const rawWhUrl = ($("webhookUrl")?.value || "").trim();
  if (rawWhUrl) {
    if (!/^https?:\/\/\S+/i.test(rawWhUrl)) {
      return toast("Webhook 地址必须以 https:// 开头", "error");
    }
    if (/^http:\/\//i.test(rawWhUrl) && !/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?(\/|$)/i.test(rawWhUrl)) {
      return toast("远程 Webhook 必须使用 https://（仅本机允许 http://）", "error");
    }
  }
  const btn = $("btnSaveWebhook");
  if (btn) btn.disabled = true;
  try {
    await api("/api/webhook/save", {
      method: "POST",
      body: JSON.stringify({
        kind: $("webhookKind")?.value || "wecom",
        url: ($("webhookUrl")?.value || "").trim() || undefined,
        secret: ($("webhookSecret")?.value || "").trim() || undefined,
        auto_schedule: !!$("webhookAutoSchedule")?.checked,
        notify_watch: !!$("webhookWatchPush")?.checked,
      }),
    });
    await loadSettings();
    toast("Webhook 设置已加密保存", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function testWebhook() {
  const btn = $("btnTestWebhook");
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "发送中…";
  }
  try {
    const res = await api("/api/webhook/test", {
      method: "POST",
      body: JSON.stringify({
        kind: $("webhookKind")?.value || "wecom",
        url: ($("webhookUrl")?.value || "").trim() || undefined,
        secret: ($("webhookSecret")?.value || "").trim() || undefined,
        auto_schedule: !!$("webhookAutoSchedule")?.checked,
        notify_watch: !!$("webhookWatchPush")?.checked,
      }),
    });
    await loadSettings();
    toast(res.message || "测试推送成功", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
}

async function clearWebhook() {
  if (!confirm("确定清空已保存的 Webhook 地址与密钥吗？")) return;
  try {
    await api("/api/webhook/save", {
      method: "POST",
      body: JSON.stringify({
        kind: $("webhookKind")?.value || "wecom",
        clear_url: true,
        clear_secret: true,
        auto_schedule: false,
        notify_watch: false,
      }),
    });
    await loadSettings();
    toast("已清空 Webhook 配置", "success");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function saveWatchKeywords() {
  const btn = $("btnSaveWatchKeywords");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/settings/watch-keywords", {
      method: "POST",
      body: JSON.stringify({
        keywords: $("watchKeywordsInput")?.value || "",
        notify_desktop: !!$("watchNotifyDesktop")?.checked,
        notify_webhook: !!$("watchNotifyWebhook")?.checked,
      }),
    });
    await loadSettings();
    const count = (res.watch_keywords || []).length;
    toast(count ? `已开启 ${count} 个关键词实时提醒` : "已清空关键词监控", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function syncCustomTemplateControls() {
  const tplId = $("summaryTemplate")?.value || "general";
  const delBtn = $("btnDeleteCustomTemplate");
  const isCustom = tplId.startsWith("custom_");
  if (delBtn) delBtn.classList.toggle("hidden", !isCustom);
  if (isCustom) {
    const customList = Array.isArray(state.settings.custom_templates) ? state.settings.custom_templates : [];
    const found = customList.find((t) => t && t.id === tplId);
    if (found && $("customTemplateName")) $("customTemplateName").value = found.name || "";
  }
}

async function saveNoiseFilters() {
  const btn = $("btnSaveNoiseFilters");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/settings/filters", {
      method: "POST",
      body: JSON.stringify({
        ignored_senders: $("ignoredSendersInput")?.value || "",
        ignored_keywords: $("ignoredKeywordsInput")?.value || "",
      }),
    });
    await loadSettings();
    const total = (res.ignored_senders || []).length + (res.ignored_keywords || []).length;
    toast(total ? `已保存 ${total} 条降噪规则（统计、搜索与 AI 总结均自动生效）` : "已清空降噪规则", "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function saveCustomTemplate() {
  const name = ($("customTemplateName")?.value || "").trim();
  const instruction = ($("summaryCustomPrompt")?.value || "").trim();
  if (!name) return toast("请填写自定义模板名称", "error");
  if (!instruction) return toast("请先在上方“自定义补充指令”中填写模板提示词内容", "error");
  const curId = $("summaryTemplate")?.value || "";
  const existing = (state.settings.custom_templates || []).find(
    (t) => t && (t.id === curId || t.name === name)
  );
  const btn = $("btnSaveCustomTemplate");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/templates/save", {
      method: "POST",
      body: JSON.stringify({
        id: existing ? existing.id : undefined,
        name,
        instruction,
      }),
    });
    await loadSettings();
    await loadSummaryBookmarks();
    if ($("summaryTemplate") && res.template?.id) {
      $("summaryTemplate").value = res.template.id;
    }
    syncCustomTemplateControls();
    toast(`已保存自定义模板「${name}」`, "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function deleteCustomTemplate() {
  const tid = $("summaryTemplate")?.value || "";
  if (!tid.startsWith("custom_")) return toast("内置模板不可删除", "error");
  if (!confirm(`确定删除自定义模板「${templateDisplayName(tid)}」吗？`)) return;
  try {
    await api("/api/templates/delete", {
      method: "POST",
      body: JSON.stringify({ id: tid }),
    });
    if ($("customTemplateName")) $("customTemplateName").value = "";
    await loadSettings();
    await loadSummaryBookmarks();
    if ($("summaryTemplate")) $("summaryTemplate").value = "general";
    syncCustomTemplateControls();
    toast("已删除自定义模板", "success");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function bindGroupTemplate() {
  const tpl = $("summaryTemplate")?.value || "general";
  if (tpl === "auto") return toast("请先在左侧选择一个具体模板（如工作协作、技术研发），再绑定到群聊", "error");
  const groups = statsGroupOptions();
  if (!groups.length) return toast("请先选择至少一个群聊", "error");
  const mapping = {};
  groups.forEach((g) => (mapping[g.id] = tpl));
  try {
    await api("/api/settings/group-templates", {
      method: "POST",
      body: JSON.stringify({ group_templates: mapping }),
    });
    await loadSettings();
    renderGroups();
    toast(`已为 ${groups.length} 个群绑定默认模板「${templateDisplayName(tpl)}」`, "success");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function saveSchedule() {
  const btn = $("btnSaveSchedule");
  if (btn) btn.disabled = true;
  const groups = statsGroupOptions();
  const first = {};
  if ($("firstBackfill").value) groups.forEach((g) => (first[g.id] = $("firstBackfill").value));
  try {
    await api("/api/settings/schedule", {
      method: "POST",
      body: JSON.stringify({
        enabled: $("scheduleEnabled").checked,
        time: $("scheduleTime").value,
        schedule_mode: $("scheduleMode")?.value || "daily",
        schedule_weekday: Number($("scheduleWeekday")?.value ?? 4),
        provider_id: $("summaryProvider").value,
        first_backfill: first,
      }),
    });
    toast("定时设置已保存", "success");
    await loadSettings();
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function togglePrivateChats(enabled) {
  try {
    const res = await api("/api/settings/chat-scope", {
      method: "POST",
      body: JSON.stringify({ include_private_chats: !!enabled }),
    });
    state.settings.include_private_chats = !!enabled;
    if (Array.isArray(res.groups) && res.groups.length) {
      state.groups = res.groups;
      const validIds = new Set(state.groups.map((g) => g.id));
      state.selected = new Set([...state.selected].filter((id) => validIds.has(id)));
      renderGroups();
    }
    toast(enabled ? "已加载最近 1 对 1 私聊会话" : "已切换为仅显示群聊", "success");
  } catch (e) {
    if ($("togglePrivateChats")) $("togglePrivateChats").checked = !enabled;
    toast(e.message, "error");
  }
}

async function discoverLocalLLMs() {
  const btn = $("btnDiscoverLocalLLM");
  const original = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "正在探测本机 Ollama / LM Studio…";
  }
  try {
    const res = await api("/api/providers/discover-local", { method: "POST", body: "{}" });
    const list = Array.isArray(res.discovered) ? res.discovered : [];
    if (!list.length) {
      toast("未检测到运行中的本机 Ollama (11434) / LM Studio (1234) / vLLM (8000)", "error");
      return;
    }
    const first = list[0];
    $("providerProfile").value = "";
    $("providerKind").value = "custom";
    updateProviderAddressVisibility();
    $("providerName").value = first.name || "本机大模型";
    $("providerBaseUrl").value = first.base_url || "";
    $("providerApiKey").value = "";
    if ($("providerAllowEmptyKey")) $("providerAllowEmptyKey").checked = true;
    if ($("providerBypassProxy")) $("providerBypassProxy").checked = true;
    const sel = $("providerModelList");
    if (sel) {
      sel.innerHTML = '<option value="">请选择本机模型</option>';
      (first.models || []).forEach((m) => sel.add(new Option(m, m)));
    }
    if (first.models && first.models.length) {
      $("providerModel").value = first.models[0];
      if (sel) sel.value = first.models[0];
    }
    toast(`已发现 ${first.name}（${(first.models || []).length} 个模型），点击“保存平台”即可零费用本地离线总结`, "success");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
}

async function saveMcpSettings(rotateToken = false) {
  try {
    await api("/api/mcp/save", {
      method: "POST",
      body: JSON.stringify({
        enabled: !!$("mcpEnabled")?.checked,
        redact_pii: !!$("mcpRedactPii")?.checked,
        rotate_token: !!rotateToken,
      }),
    });
    await loadSettings();
    toast(
      rotateToken
        ? "MCP 令牌已重置，请重新复制配置到客户端"
        : $("mcpEnabled")?.checked
        ? "本地只读 MCP 服务已启用"
        : "本地 MCP 服务已关闭",
      "success"
    );
  } catch (e) {
    toast(e.message, "error");
  }
}

async function copyMcpConfig() {
  try {
    const res = await api("/api/mcp/config", { method: "POST", body: "{}" });
    await copyText(res.config_json || "");
    toast(
      res.enabled
        ? "已复制 MCP 配置 JSON，可直接粘贴至 Cursor / Claude / Antigravity"
        : "已复制 MCP 配置 JSON（请先勾选启用本地 MCP 服务并保存）",
      "success"
    );
  } catch (e) {
    toast(e.message, "error");
  }
}

async function loadDiagnosticsSummary() {
  const bar = $("diagnosticsSummaryBar");
  if (!bar) return;
  bar.textContent = "正在读取本地数据库与缓存健康状态…";
  try {
    const d = await api("/api/diagnostics");
    const st = d.storage || {};
    const dbKb = Math.round(((Number(st.db_size_bytes) || 0) + (Number(st.wal_size_bytes) || 0)) / 1024);
    const dbOk = st.integrity_ok === false ? "⚠️ 需修复" : "✅ 正常";
    const zstdTag = d.zstandard_available === false ? "Zstd ⚠️ 缺失" : "Zstd ✅";
    const parts = [
      `v${d.app_version || ""}`,
      `SQLite ${dbOk} (${dbKb} KB · ${fmt(st.cached_days_count || 0)} 天缓存 · ${fmt(st.cached_topic_terms_count || 0)} 热词)`,
      zstdTag,
      `内存断点 ${fmt(d.chunk_checkpoint_entries || 0)} 段 · 去重 ${fmt(d.dedup_cache_entries || 0)} 份`,
    ];
    if (d.schedule_last_error) parts.push(`⚠️ 定时异常：${d.schedule_last_error}`);
    bar.textContent = parts.join(" · ");
  } catch (e) {
    bar.textContent = `诊断状态读取失败：${e.message || "未知错误"}`;
  }
}

function bind() {
  $("btnReloadAccounts").onclick = loadAccounts;
  $("accountSelect").onchange = syncConnectButtonState;
  $("btnConnect").onclick = connectWechat;
  if ($("btnDisconnect")) $("btnDisconnect").onclick = disconnectWechat;
  if ($("liveFilter")) $("liveFilter").oninput = debounce(() => {
    state.livePageLimit = LIST_PAGE_SIZE;
    renderLiveFeed();
  }, 120);
  if ($("liveFeed")) {
    $("liveFeed").addEventListener("click", async (ev) => {
      const actionEl = ev.target.closest("[data-live-action]");
      if (!actionEl) return;
      const action = actionEl.dataset.liveAction;
      if (action === "more") {
        state.livePageLimit = (state.livePageLimit || LIST_PAGE_SIZE) + LIST_PAGE_SIZE;
        renderLiveFeed();
        return;
      }
      const itemEl = actionEl.closest(".live-item");
      const idx = itemEl ? Number(itemEl.dataset.liveIdx) : -1;
      const m = Number.isInteger(idx) && idx >= 0 ? state.liveVisibleItems[idx] : null;
      if (!m) return;
      if (action === "filter") {
        const input = $("liveFilter");
        if (!input) return;
        const target = String(m.sender || "").trim();
        input.value = input.value.trim() === target ? "" : target;
        state.livePageLimit = LIST_PAGE_SIZE;
        renderLiveFeed();
      } else if (action === "copy") {
        ev.stopPropagation();
        try {
          await copyText(`[${m.time}] ${m.sender} (${m.group}): ${m.content}`);
          toast("已复制该条消息", "success");
        } catch (err) {
          toast(err.message || "复制失败", "error");
        }
      }
    });
    $("liveFeed").addEventListener("scroll", () => {
      if (state.livePendingRender && $("liveFeed").scrollTop <= 8 && !hasLiveFeedSelection($("liveFeed"))) {
        renderLiveFeed();
      }
    }, { passive: true });
  }
  if ($("summaryResults")) {
    $("summaryResults").addEventListener("click", (ev) => {
      const link = ev.target.closest('a[href^="/api/summary/download"]');
      if (!link || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      ev.preventDefault();
      const url = link.getAttribute("href") || "";
      const fmt = new URLSearchParams(url.split("?")[1] || "").get("format") || "md";
      const extMap = { obsidian: "md", wechat: "txt", html: "html", json: "json", txt: "txt", md: "md" };
      const ext = extMap[fmt] || "md";
      downloadApiFile(url, `chat-summary.${ext}`);
    });
  }
  $("groupToggle").onclick = () => toggleGroupDropdown();
  $("groupSearch").oninput = debounce(() => renderGroups(false), 120);
  if ($("btnSelectAllGroups")) $("btnSelectAllGroups").onclick = () => {
    const q = $("groupSearch").value.trim().toLowerCase();
    state.groups.filter((g) => g.name.toLowerCase().includes(q)).forEach((g) => state.selected.add(g.id));
    renderGroups();
  };
  if ($("btnClearGroups")) $("btnClearGroups").onclick = () => {
    state.selected.clear();
    renderGroups();
  };
  if ($("togglePrivateChats")) $("togglePrivateChats").onchange = (e) => togglePrivateChats(e.target.checked);
  if ($("scheduleMode")) {
    $("scheduleMode").onchange = (e) => {
      if ($("scheduleWeekdayWrap")) {
        $("scheduleWeekdayWrap").classList.toggle("hidden", e.target.value !== "weekly");
      }
    };
  }
  if ($("btnDiscoverLocalLLM")) $("btnDiscoverLocalLLM").onclick = discoverLocalLLMs;
  if ($("btnSaveMcp")) $("btnSaveMcp").onclick = () => saveMcpSettings(false);
  if ($("btnRotateMcpToken")) $("btnRotateMcpToken").onclick = () => saveMcpSettings(true);
  if ($("btnCopyMcpConfig")) $("btnCopyMcpConfig").onclick = copyMcpConfig;
  $("btnSaveGroups").onclick = saveGroups;
  $("btnMonitor").onclick = toggleMonitor;
  $("btnRefreshStats").onclick = refreshStats;
  $("statsGroup").onchange = refreshStats;
  if ($("statsScope")) $("statsScope").onchange = refreshStats;
  $("statsDate").onchange = refreshStats;
  if ($("btnStatsPrevDay")) $("btnStatsPrevDay").onclick = () => stepStatsDate(-1);
  if ($("btnStatsNextDay")) $("btnStatsNextDay").onclick = () => stepStatsDate(1);
  if ($("liveFilter")) {
    $("liveFilter").addEventListener("keydown", (e) => {
      if (e.key === "Escape" && $("liveFilter").value) {
        $("liveFilter").value = "";
        renderLiveFeed();
      }
    });
  }
  if ($("statsSearch")) {
    $("statsSearch").oninput = debounce(() => {
      state.leaderboardPageLimit = LIST_PAGE_SIZE;
      renderLeaderboardRows();
    }, 100);
    $("statsSearch").addEventListener("keydown", (e) => {
      if (e.key === "Escape" && $("statsSearch").value) {
        $("statsSearch").value = "";
        state.leaderboardPageLimit = LIST_PAGE_SIZE;
        renderLeaderboardRows();
      }
    });
  }
  document.querySelectorAll(".th-sort").forEach((th) => {
    const toggleSort = () => {
      const key = th.dataset.sort;
      if (state.statsSortKey === key) {
        state.statsSortDir = state.statsSortDir === "desc" ? "asc" : "desc";
      } else {
        state.statsSortKey = key;
        state.statsSortDir = key === "first_time" ? "asc" : "desc";
      }
      renderLeaderboardRows();
    };
    th.onclick = toggleSort;
    th.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        toggleSort();
      }
    });
  });
  $("summaryProvider").onchange = (e) => {
    const providerId = e.target.value;
    state.settings.active_provider_id = providerId;
    api("/api/settings/active-provider", {
      method: "POST",
      body: JSON.stringify({ provider_id: providerId }),
    }).catch(() => {});
  };
  if ($("btnTheme")) $("btnTheme").onclick = () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    applyTheme(next);
  };
  document.querySelectorAll("[data-preset]").forEach((btn) => {
    btn.onclick = () => applySummaryPreset(btn.dataset.preset);
  });
  ["summaryStart", "summaryEnd"].forEach((id) => {
    if ($(id)) $(id).addEventListener("input", () => setActivePreset(""));
  });
  $("btnRunSummary").onclick = runSummary;
  if ($("btnCancelSummary")) $("btnCancelSummary").onclick = cancelSummary;
  if ($("summaryHistorySelect")) $("summaryHistorySelect").onchange = (e) => viewSummaryHistoryJob(e.target.value);
  if ($("btnMsgSearch")) $("btnMsgSearch").onclick = searchLocalMessages;
  if ($("btnSearchTopicHistory")) $("btnSearchTopicHistory").onclick = searchOfflineTopicHistory;
  if ($("groupPicker")) {
    $("groupPicker").addEventListener("change", (ev) => {
      const cb = ev.target;
      if (cb && cb.type === "checkbox" && cb.dataset.gid) {
        cb.checked ? state.selected.add(cb.dataset.gid) : state.selected.delete(cb.dataset.gid);
        updateGroupCount();
        updateGroupTemplateHint();
        updateBookmarkButtonState();
      }
    });
  }
  if ($("msgSearchResults")) {
    $("msgSearchResults").addEventListener("click", async (ev) => {
      const act = ev.target.closest("[data-search-action]");
      if (!act) return;
      const action = act.dataset.searchAction;
      if (action === "more") {
        state.searchPageLimit = (state.searchPageLimit || LIST_PAGE_SIZE) + LIST_PAGE_SIZE;
        renderSearchResultsPage();
        return;
      }
      const itemEl = act.closest(".live-item");
      const idx = itemEl ? Number(itemEl.dataset.searchIdx) : -1;
      const m = Number.isInteger(idx) && idx >= 0 ? (state.lastSearchResults || [])[idx] : null;
      if (!m) return;
      if (action === "filter" && $("msgSearchSender")) {
        $("msgSearchSender").value = m.sender || "";
        searchLocalMessages();
      } else if (action === "copy") {
        try {
          await copyText(`[${m.time}] ${m.sender} (${m.group}): ${m.content}`);
          toast("已复制命中消息", "success");
        } catch (err) {
          toast(err.message || "复制失败", "error");
        }
      }
    });
  }
  if ($("resourceResults")) {
    $("resourceResults").addEventListener("click", async (ev) => {
      const act = ev.target.closest("[data-res-action]");
      if (!act) return;
      const action = act.dataset.resAction;
      if (action === "more") {
        state.resourcePageLimit = (state.resourcePageLimit || LIST_PAGE_SIZE) + LIST_PAGE_SIZE;
        renderResourceResults(state.lastResourcesData || { resources: state.lastResources || [], counts: {} });
        return;
      }
      const itemEl = act.closest(".resource-item");
      const idx = itemEl ? Number(itemEl.dataset.resIdx) : -1;
      const item = Number.isInteger(idx) && idx >= 0 ? (state.lastResources || [])[idx] : null;
      if (!item) return;
      if (action === "copy") {
        try {
          const txt = item.title && item.title !== item.value ? `${item.title} ${item.value}` : item.value;
          await copyText(txt);
          toast("已复制该资源条目", "success");
        } catch (err) {
          toast(err.message || "复制失败", "error");
        }
      }
    });
  }
  ["msgSearchInput", "msgSearchSender"].forEach((id) => {
    if ($(id)) {
      $(id).addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) {
          e.preventDefault();
          searchLocalMessages();
        }
      });
    }
  });
  if ($("topicHistoryInput")) {
    $("topicHistoryInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) {
        e.preventDefault();
        searchOfflineTopicHistory();
      }
    });
  }
  if ($("btnMsgSearchSummarize")) {
    $("btnMsgSearchSummarize").onclick = () => {
      const kw = ($("msgSearchInput")?.value || "").trim();
      if (!kw) return;
      if ($("summaryKeyword")) $("summaryKeyword").value = kw;
      if ($("summaryExtraDetails")) $("summaryExtraDetails").open = true;
      $("summaryPanel")?.scrollIntoView({ behavior: "smooth", block: "start" });
      runSummary();
    };
  }
  if ($("tabBtnSearch")) $("tabBtnSearch").onclick = () => switchExploreTab("search");
  if ($("tabBtnAsk")) $("tabBtnAsk").onclick = () => switchExploreTab("ask");
  if ($("tabBtnResources")) $("tabBtnResources").onclick = () => switchExploreTab("resources");
  if ($("tabBtnPaste")) $("tabBtnPaste").onclick = () => switchExploreTab("paste");
  if ($("btnExtractResources")) $("btnExtractResources").onclick = extractSharedResources;
  if ($("btnCopyResourcesMd")) $("btnCopyResourcesMd").onclick = copyResourcesMarkdown;
  if ($("btnExportResourcesCsv")) $("btnExportResourcesCsv").onclick = exportResourcesCsv;
  document.querySelectorAll(".resource-type-chip").forEach((chip) => {
    chip.onclick = () => {
      state.resourceType = chip.dataset.rtype || "all";
      document.querySelectorAll(".resource-type-chip").forEach((c) => {
        c.classList.toggle("preset-active", c === chip);
      });
      if (state.status.connected && selectedGroups().length) extractSharedResources();
    };
  });
  if ($("btnSummarizePaste")) $("btnSummarizePaste").onclick = summarizePastedText;
  if ($("btnSaveVault")) $("btnSaveVault").onclick = saveVaultSettings;
  if ($("autostartEnabled")) $("autostartEnabled").onchange = (e) => toggleAutostart(e.target.checked);
  if ($("btnExportSettings")) {
    $("btnExportSettings").onclick = () => {
      downloadApiFile("/api/settings/export", "wechat-ai-summary-settings.json");
    };
  }
  if ($("btnImportSettings") && $("importSettingsFile")) {
    $("btnImportSettings").onclick = () => $("importSettingsFile").click();
    $("importSettingsFile").onchange = (e) => importSettingsFile(e.target.files?.[0]);
  }
  if ($("posterThemeSelect")) {
    $("posterThemeSelect").onchange = (e) => {
      const theme = e.target.value;
      state.settings.poster_theme = theme;
      api("/api/settings/poster-theme", {
        method: "POST",
        body: JSON.stringify({ poster_theme: theme }),
      }).catch(() => {});
    };
  }
  if ($("btnExportMsgsMd")) $("btnExportMsgsMd").onclick = () => exportFilteredMessages("md");
  if ($("btnExportMsgsTxt")) $("btnExportMsgsTxt").onclick = () => exportFilteredMessages("txt");
  if ($("btnExportMsgsCsv")) $("btnExportMsgsCsv").onclick = () => exportFilteredMessages("csv");
  if ($("btnAskChat")) $("btnAskChat").onclick = askGroupChat;
  if ($("btnResetAskHistory")) $("btnResetAskHistory").onclick = resetAskHistory;
  if ($("askInput")) {
    $("askInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) {
        e.preventDefault();
        askGroupChat();
      }
    });
  }
  document.querySelectorAll(".ask-chip").forEach((chip) => {
    chip.onclick = () => {
      if ($("askInput")) $("askInput").value = chip.dataset.ask || chip.textContent;
      askGroupChat();
    };
  });
  $("btnSaveSchedule").onclick = saveSchedule;
  if ($("btnLiveAlertsOnly")) {
    $("btnLiveAlertsOnly").onclick = () => {
      state.liveAlertsOnly = !state.liveAlertsOnly;
      state.livePageLimit = LIST_PAGE_SIZE;
      renderLiveFeed();
    };
  }
  if ($("btnClearLive")) {
    $("btnClearLive").onclick = async () => {
      try {
        await api("/api/messages/live/clear", { method: "POST", body: "{}" });
      } catch (_) {}
      state.liveMessages = [];
      state.liveVersion = -1;
      state.livePendingRender = false;
      state.livePageLimit = LIST_PAGE_SIZE;
      $("liveCount").textContent = "0";
      renderLiveFeed();
      toast("已清空实时消息列表", "success");
    };
  }
  if ($("btnSaveWatchKeywords")) $("btnSaveWatchKeywords").onclick = saveWatchKeywords;
  if ($("watchKeywordsInput")) {
    $("watchKeywordsInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) {
        e.preventDefault();
        saveWatchKeywords();
      }
    });
  }
  if ($("btnBindGroupTemplate")) $("btnBindGroupTemplate").onclick = bindGroupTemplate;
  if ($("btnSaveNoiseFilters")) $("btnSaveNoiseFilters").onclick = saveNoiseFilters;
  if ($("btnSaveCustomTemplate")) $("btnSaveCustomTemplate").onclick = saveCustomTemplate;
  if ($("btnDeleteCustomTemplate")) $("btnDeleteCustomTemplate").onclick = deleteCustomTemplate;
  if ($("summaryTemplate")) $("summaryTemplate").onchange = syncCustomTemplateControls;
  if ($("btnSaveWebhook")) $("btnSaveWebhook").onclick = saveWebhook;
  if ($("btnTestWebhook")) $("btnTestWebhook").onclick = testWebhook;
  if ($("btnClearWebhook")) $("btnClearWebhook").onclick = clearWebhook;
  document.addEventListener("click", (event) => {
    if (!$("groupSelect").contains(event.target)) toggleGroupDropdown(false);
    document.querySelectorAll("details.export-dropdown[open]").forEach((menu) => {
      if (!menu.contains(event.target) || event.target.closest(".export-menu button, .export-menu a")) {
        menu.removeAttribute("open");
      }
    });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key==="Escape" && !$("groupDropdown").classList.contains("hidden")) {
      toggleGroupDropdown(false);
      $("groupToggle").focus();
      return;
    }
    if (event.key === "Escape") {
      const openMenus = document.querySelectorAll("details.export-dropdown[open]");
      if (openMenus.length) {
        const firstSummary = openMenus[0].querySelector("summary");
        openMenus.forEach((m) => m.removeAttribute("open"));
        firstSummary?.focus();
        return;
      }
    }
    if (
      event.key === "/" &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey &&
      !document.activeElement?.isContentEditable &&
      !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName || "") &&
      !$("settingsDialog")?.open
    ) {
      event.preventDefault();
      if ($("liveFilter")) $("liveFilter").focus();
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && !state.sessionExpired) {
      refreshStatus();
      loadLive();
    }
  });
  window.addEventListener("resize", positionGroupDropdown);
  window.addEventListener("scroll", positionGroupDropdown, { passive: true });
  window.addEventListener("storage", (event) => {
    if (event.key === "ds_theme") {
      const isLight = event.newValue === "light";
      if (isLight) {
        document.documentElement.dataset.theme = "light";
      } else {
        delete document.documentElement.dataset.theme;
      }
      const btn = $("btnTheme");
      if (btn) btn.setAttribute("aria-pressed", String(!isLight));
    }
  });
  $("btnSettings").onclick = () => {
    $("settingsDialog").showModal();
    loadDiagnosticsSummary();
    if ($("providerProfile") && !$("providerProfile").value) {
      const activeId = $("summaryProvider")?.value || state.settings.active_provider_id || "";
      if (activeId && [...$("providerProfile").options].some((o) => o.value === activeId)) {
        $("providerProfile").value = activeId;
        loadProviderForm(activeId);
      }
    }
  };
  if ($("btnGuideOpenSettings")) {
    $("btnGuideOpenSettings").onclick = () => {
      $("settingsDialog")?.showModal();
      loadDiagnosticsSummary();
      const activeId = $("summaryProvider")?.value || state.settings.active_provider_id || "";
      if (activeId && $("providerProfile")) {
        $("providerProfile").value = activeId;
        loadProviderForm(activeId);
      }
      setTimeout(() => $("providerApiKey")?.focus(), 80);
    };
  }
  if ($("btnGuideTestProvider")) $("btnGuideTestProvider").onclick = quickTestActiveProvider;
  if ($("btnCloseSettings")) $("btnCloseSettings").onclick = () => $("settingsDialog").close();
  if ($("settingsDialog")) {
    $("settingsDialog").addEventListener("click", (e) => {
      if (e.target === $("settingsDialog")) $("settingsDialog").close();
    });
  }
  if ($("settingsForm")) $("settingsForm").addEventListener("submit", (e) => e.preventDefault());
  if ($("summaryPanel")) {
    $("summaryPanel").addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && !$("btnRunSummary").disabled) {
        if (e.target && e.target.id === "pasteTextInput") return;
        runSummary();
      }
    });
  }
  if ($("pasteTextInput")) {
    $("pasteTextInput").addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && !$("btnSummarizePaste")?.disabled) {
        summarizePastedText();
      }
    });
  }
  $("providerProfile").onchange = (e) => loadProviderForm(e.target.value);
  $("providerKind").onchange = applyProviderDefault;
  $("providerModelList").onchange = (e) => {
    if (e.target.value) $("providerModel").value = e.target.value;
  };
  $("btnSaveProvider").onclick = () => saveProvider().catch((e) => toast(e.message, "error"));
  if ($("btnDeleteProvider")) $("btnDeleteProvider").onclick = async () => {
    const id = $("providerProfile").value;
    if (!id) return toast("请先选择要删除的平台配置", "error");
    if (!confirm("确定删除该平台配置及其已保存的 API Key 吗？")) return;
    try { await api("/api/providers/delete", { method: "POST", body: JSON.stringify({ id }) }); await loadSettings(); loadProviderForm(""); toast("平台配置已删除", "success"); } catch (e) { toast(e.message, "error"); }
  };
  $("btnFetchModels").onclick = fetchModels;
  $("btnTestProvider").onclick = testProvider;
  $("btnSaveProxy").onclick = saveProxy;
  if ($("btnClearProxyPassword")) $("btnClearProxyPassword").onclick = async () => {
    try { await api("/api/proxy/save", { method: "POST", body: JSON.stringify({ url: $("proxyUrl").value, username: $("proxyUsername").value, clear_password: true }) }); $("proxyPassword").value = ""; await loadSettings(); toast("已清空保存的代理密码", "success"); } catch (e) { toast(e.message, "error"); }
  };
  $("btnUpdate").onclick = async () => {
    const btn = $("btnUpdate");
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = "正在检查…";
    try {
      const check = await api("/api/update/check", { method: "POST", body: "{}" });
      if (!check.available) return toast(check.message, "success");
      if (check.signed === false && check.release_url) {
        if (confirm(`发现新版本 ${check.latest_version}，是否前往 GitHub Release 页面下载最新 EXE / ZIP？`)) {
          window.open(check.release_url, "_blank", "noopener,noreferrer");
        }
        return;
      }
      if (confirm(`发现 ${check.latest_version}，是否下载已签名更新包？`)) {
        btn.textContent = "正在下载验证…";
        const staged = await api("/api/update/stage", { method: "POST", body: "{}" });
        toast(staged.message, "success");
      }
    } catch (e) {
      toast(e.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = original;
    }
  };
  if ($("btnCopyBrief")) $("btnCopyBrief").onclick = async () => {
    if (!state.lastStatsBrief) return toast("暂无可复制的排行榜简报，请先刷新统计", "error");
    try {
      await copyText(state.lastStatsBrief);
      toast("排行榜文字简报已复制，可直接粘贴到微信群", "success");
    } catch (e) {
      toast(e.message || "复制失败", "error");
    }
  };
  async function exportStatsExcel(btn, includeMessages) {
    const groupId = $("statsGroup").value;
    const scope = $("statsScope")?.value || "day";
    const isPeriod = scope !== "day";
    const day = $("statsDate").value;
    if (!groupId || (!isPeriod && !day)) return toast("请先选择群聊和日期", "error");
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = "正在导出…";
    try {
      const payload = isPeriod
        ? { group_id: groupId, days: Number(scope) || 7, include_messages: false }
        : { group_id: groupId, date: day, include_messages: includeMessages };
      await api("/api/report/excel", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      toast(
        isPeriod
          ? `近 ${scope} 天周期排行 Excel 已秒速生成并打开`
          : includeMessages
          ? "Excel 已生成并打开"
          : "极速排行 Excel 已生成并打开",
        "success"
      );
    } catch (e) {
      toast(e.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = original;
    }
  }
  $("btnExcel").onclick = () => exportStatsExcel($("btnExcel"), true);
  if ($("btnExcelFast")) $("btnExcelFast").onclick = () => exportStatsExcel($("btnExcelFast"), false);
  $("btnReports").onclick = () =>
    api("/api/report/open-folder", { method: "POST", body: "{}" }).catch((e) => toast(e.message, "error"));
  if ($("btnCopyDiagnostics")) $("btnCopyDiagnostics").onclick = async () => {
    const btn = $("btnCopyDiagnostics");
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = "读取中…";
    try {
      const diag = await api("/api/diagnostics");
      await copyText(JSON.stringify(diag, null, 2));
      toast("已复制隐私安全诊断摘要（不含密钥与聊天正文）", "success");
    } catch (e) {
      toast(e.message || "复制诊断摘要失败", "error");
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  };
  if ($("btnPruneStorage")) $("btnPruneStorage").onclick = async () => {
    if (!confirm("确定清理 365 天前的旧聚合统计缓存并压缩数据库 WAL 吗？")) return;
    const btn = $("btnPruneStorage");
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = "清理中…";
    try {
      const res = await api("/api/storage/prune", {
        method: "POST",
        body: JSON.stringify({ keep_days: 365 }),
      });
      toast(res.message || "已清理过期缓存", "success");
      loadDiagnosticsSummary();
    } catch (e) {
      toast(e.message || "清理失败", "error");
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  };
  if ($("btnOpenLogs")) $("btnOpenLogs").onclick = () =>
    api("/api/logs/open-folder", { method: "POST", body: "{}" }).catch((e) => toast(e.message, "error"));
  $("btnExit").onclick = async () => {
    if (state.jobId && !confirm("当前有 AI 总结任务正在运行，确定要退出应用吗？")) return;
    try {
      await api("/api/shutdown", { method: "POST", body: "{}" });
    } catch (_) {}
    state.sessionExpired = true;
    clearBackgroundTimers();
    window.close();
    document.body.innerHTML =
      '<main style="max-width:480px;margin:20vh auto;padding:24px;text-align:center;font-family:system-ui,sans-serif"><h2>应用已安全退出</h2><p style="color:#666">本地服务已停止，现在可以直接关闭此浏览器标签页。</p></main>';
  };
}

async function init() {
  initTheme();
  bind();
  const now = new Date();
  const start = new Date(now);
  start.setHours(0, 0, 0, 0);
  $("summaryStart").value = inputTime(start);
  $("summaryEnd").value = inputTime(now);
  $("firstBackfill").value = inputTime(start);
  $("statsDate").value = inputTime(now).slice(0, 10);
  updateStatsDayButtons();
  if ($("btnCopyBrief")) $("btnCopyBrief").disabled = true;
  await Promise.all([
    loadSettings({ syncSelected: true }).then(() => loadSummaryBookmarks()),
    loadAccounts(),
    refreshStatus(),
    loadSummaryHistory(),
  ]);
  state.initialized = true;
  if (state.settings.selected_account && $("accountSelect")) {
    const sel = $("accountSelect");
    const saved = state.settings.selected_account;
    if (Array.from(sel.options).some((opt) => opt.value === saved)) {
      sel.value = saved;
    }
    syncConnectButtonState();
  }
  if (state.status.connected) {
    await syncGroupsFromServer();
  } else if ($("statsGroup").value) {
    await refreshStats();
  }
  state.timers.push(setInterval(refreshStatus, 5000));
  state.timers.push(setInterval(loadLive, 2000));
}

document.addEventListener("DOMContentLoaded", () => init().catch((e) => toast(e.message, "error")));
