const $ = (sel, root = document) => root.querySelector(sel);

const el = {
  plateStart: $("#plate-start"),
  plateToken: $("#plate-token"),
  crumb1: $("#crumb-1"),
  crumb2: $("#crumb-2"),
  lamp1: $("#lamp-1"),
  phase1: $("#phase-1"),
  lamp2: $("#lamp-2"),
  phase2: $("#phase-2"),
  launch: $("#btn-launch"),
  label: $("#ignite-label"),
  hint: $("#ignite-hint"),
  runningActions: $("#running-actions"),
  btnToken: $("#btn-token"),
  btnOpen: $("#btn-open"),
  btnBack: $("#btn-back"),
  btnOpenToken: $("#btn-open-token"),
  notice: $("#notice"),
  errbox: $("#errbox"),
  errLines: $("#err-lines"),
  errMsg: $("#err-msg"),
  errCount: $("#err-count"),
  retry: $("#btn-retry"),
  token: $("#token-text"),
  copy: $("#btn-copy"),
  copyLabel: $("#copy-label"),
  note: $("#token-note"),
  footVer: $("#foot-ver"),
  btnQuit: $("#btn-quit"),
  plateExit: $("#plate-exit"),
  quitMask: $("#quit-mask"),
  quitTitle: $("#quit-title"),
  quitX: $("#quit-x"),
  quitList: $("#quit-list"),
  quitAsk: $("#quit-ask"),
  quitErr: $("#quit-err"),
  quitActions: $("#quit-actions"),
  quitGo: $("#quit-go"),
  quitCancel: $("#quit-cancel"),
  quitDone: $("#quit-done"),
};

const state = {
  phase: "idle",
  view: "start",
  token: "",           // 已揭示的明文，只活在内存里，到时清空
  tokenSet: false,     // 服务端只回「有没有」；要值必须点一下
  tokenTimer: null,
  consoleAuthed: false,
  consoleUrl: "http://127.0.0.1:8770/",
  ours: false,
  tls: {},
  linkMode: "lan",
  stopping: false,
  // 启动请求在途时忽略上一轮轮询返回的待机状态。
  pendingStart: false,
  timer: null,
  wantToken: new URLSearchParams(location.search).get("view") === "token",
};

const PHASE_TEXT = {
  idle: "待机",
  starting: "启动中",
  running: "运行中",
  failed: "启动失败",
  exited: "已退出",
};

const SERVICE_BUTTON_TEXT = {
  idle: "启动", starting: "启动中", running: "停止并退出", failed: "重试", exited: "已退出",
};

const TOKEN_VISIBLE_MS = 10000;
const STATUS_POLL_STARTING_MS = 700;
const STATUS_POLL_IDLE_MS = 4000;
const STATUS_POLL_RETRY_MS = 2000;

const STEP_ORDER = ["spawn", "token"];

async function api(path, method = "GET", payload = null) {
  const res = await fetch(path, {
    method,
    // 自定义头会让跨站请求先走 CORS 预检，而启动器不返回任何 CORS 头，
    // 预检必然失败——这是挡住 DNS rebinding 之外的第二道闸。
    headers: method === "POST"
      ? { "Content-Type": "application/json", "X-Requested-With": "elf3-launcher" }
      : undefined,
    body: method === "POST" ? JSON.stringify(payload || {}) : undefined,
    cache: "no-store",
  });
  return res.json();
}

function replay(panel) {
  if (panel && !panel.hidden) bump(panel, "is-in");
}

function bump(node, className = "bump") {
  if (!node) return;
  node.classList.remove(className);
  void node.offsetWidth;
  node.classList.add(className);
}

function setView(view) {
  state.view = view;
  document.body.dataset.view = view;
  el.plateStart.hidden = view !== "start";
  el.plateToken.hidden = view !== "token";
  el.crumb1.classList.toggle("on", view === "start");
  el.crumb2.classList.toggle("on", view === "token");
  replay(view === "start" ? el.plateStart : el.plateToken);
  if (view === "token") el.token.focus({ preventScroll: true });
  // 离开令牌页立刻收回明文，别让它留在屏幕上等别人路过
  if (view !== "token") hideToken();
}

function renderPhase() {
  const phase = state.phase;
  const busyStop = state.stopping;
  const statusRow = el.lamp1.parentElement;

  document.body.dataset.phase = phase;
  el.phase1.textContent = busyStop ? "停止中" : PHASE_TEXT[phase] || phase;
  el.lamp1.className =
    "lamp " +
    (busyStop || phase === "starting"
      ? "busy"
      : phase === "failed"
        ? "bad"
        : phase === "running"
          ? "on"
          : "");

  // 状态真的变了才弹一下，轮询刷新不动它
  if (statusRow && statusRow.dataset.phase !== phase) {
    statusRow.dataset.phase = phase;
    bump(statusRow);
  }

  el.label.textContent = busyStop ? "停止中" : SERVICE_BUTTON_TEXT[phase] || "启动";
  el.launch.disabled =
    phase === "starting" || phase === "exited" || busyStop || (phase === "running" && !state.ours);

  el.runningActions.hidden = phase !== "running";
  el.btnToken.disabled = !state.tokenSet;
  // 运行中且是本启动器拉起的：圆形按钮已经把「停服务 + 退启动器」一次做完，
  // 右下角再放一个退出入口就成了重复的第二个停止键，藏起来。
  el.plateExit.hidden = phase === "exited" || (phase === "running" && state.ours);

  // 辅助说明只在有信息量的时候出现，待机和失败都由按钮本身体现
  let hint = "";
  if (busyStop) {
    hint = "正在等待服务退出…";
  } else if (phase === "starting") {
    hint = "正在等待服务响应，请稍候…";
  } else if (phase === "running") {
    hint = state.ours
      ? "服务运行中 · 上方按钮会停止服务并退出启动器"
      : "服务运行中（不是由这里启动，需在原窗口关闭）";
  }
  el.hint.textContent = hint;
  el.hint.hidden = !hint;
}

function setSteps(steps, phase) {
  const done = (key) =>
    Boolean(steps && (key === "spawn" ? steps.ready : steps[key]));
  const firstUndone = STEP_ORDER.findIndex((key) => !done(key));
  STEP_ORDER.forEach((key, idx) => {
    const li = $(`[data-step="${key}"]`, $("#steps"));
    if (!li) return;
    li.classList.toggle("done", done(key));
    li.classList.toggle("on", phase === "starting" && idx === firstUndone);
  });
}

function renderErrors(errors, message) {
  const list = Array.isArray(errors) ? errors.filter(Boolean) : [];
  if (!list.length) {
    el.errbox.hidden = true;
    return;
  }
  el.errCount.textContent = String(list.length).padStart(2, "0");
  el.errLines.textContent = list.join("\n");
  el.errMsg.textContent = message || "";
  el.errMsg.hidden = !message;
  el.errbox.hidden = false;
}

const TOKEN_MASK = "••••••••••••••••";

function renderToken() {
  if (state.token) {
    el.token.textContent = state.token;
    el.token.title = "点击可重新计时，10 秒后自动隐藏";
    el.token.classList.add("revealed");
    el.note.textContent = "10 秒后自动隐藏；复制后到登录页粘贴即可";
    el.note.classList.remove("warn");
    return;
  }

  el.token.classList.remove("revealed");
  if (state.tokenSet) {
    el.token.textContent = TOKEN_MASK;
    el.token.title = "点击显示令牌";
    el.note.textContent = "点击令牌可显示，10 秒后自动隐藏";
    el.note.classList.remove("warn");
  } else {
    el.token.textContent = "—";
    el.token.title = "";
    el.note.textContent = "没读到访问令牌，请重启控制台后再试。";
    el.note.classList.add("warn");
  }
}

function hideToken() {
  clearTimeout(state.tokenTimer);
  state.tokenTimer = null;
  if (!state.token && !el.token.classList.contains("revealed")) return;
  state.token = "";
  renderToken();
}

async function revealToken(ttl = TOKEN_VISIBLE_MS) {
  if (!state.tokenSet) return false;
  if (state.token) return true;          // 还在显示期，不重复发请求
  let res;
  try {
    res = await api("/api/token/reveal", "POST", {});
  } catch (err) {
    el.note.textContent = "启动器连不上了，刷新页面重试。";
    el.note.classList.add("warn");
    return false;
  }
  if (!res || !res.ok || !res.token) {
    el.note.textContent = (res && res.error) || "没拿到令牌";
    el.note.classList.add("warn");
    return false;
  }
  state.token = res.token;
  renderToken();
  clearTimeout(state.tokenTimer);
  state.tokenTimer = setTimeout(hideToken, ttl);
  return true;
}

function renderLauncherSnapshot(snapshot) {
  if (!snapshot || state.stopping || state.phase === "exited") return;
  const phase = snapshot.phase || "idle";

  // 启动 POST 尚未返回时，旧的轮询响应可能仍是 idle。
  if (state.pendingStart && phase === "idle") return;

  if (snapshot.console && snapshot.console.url) state.consoleUrl = snapshot.console.url;
  if (snapshot.version) el.footVer.textContent = "v" + snapshot.version;
  state.consoleAuthed = Boolean(snapshot.console_authed);

  state.phase = phase;
  const hadToken = state.tokenSet;
  state.tokenSet = Boolean(snapshot.token_set);
  // 服务不在了就把已揭示的值一起收回；服务在跑时别动它，
  // 否则 4 秒一次的轮询会把 10 秒的显示期提前掐断。
  if (!state.tokenSet && (hadToken || state.token)) hideToken();
  state.ours = Boolean(snapshot.ours);
  state.tls = snapshot.tls || {};
  state.linkMode = String(snapshot.link_mode || "lan");

  renderPhase();
  renderToken();
  setSteps(snapshot.steps, phase);
  const tlsUnavailable = phase === "running" && state.tls.enabled && !state.tls.caddy;
  renderErrors(phase === "failed" || tlsUnavailable ? snapshot.errors : []);

  // 服务已经不在运行，二级菜单没有意义了，回到一级
  if (phase !== "running" && state.view === "token") setView("start");

  // ?view=token：服务在跑就自动进令牌页（只自动跳一次，用户返回后不再抢）
  if (state.wantToken) {
    if (phase === "running") {
      state.wantToken = false;
      setView("token");
    } else if (phase === "failed") {
      state.wantToken = false;
    }
  }
}

function stopPolling() {
  if (state.timer) {
    clearTimeout(state.timer);
    state.timer = null;
  }
}

function scheduleStatusPoll(delay) {
  stopPolling();
  if (!state.stopping && state.phase !== "exited") {
    state.timer = setTimeout(pollLauncherStatus, delay);
  }
}

async function pollLauncherStatus() {
  let snapshot;
  try {
    const res = await api("/api/status");
    snapshot = res.state;
  } catch (err) {
    scheduleStatusPoll(STATUS_POLL_RETRY_MS);
    return;
  }
  renderLauncherSnapshot(snapshot);
  scheduleStatusPoll(state.phase === "starting" ? STATUS_POLL_STARTING_MS : STATUS_POLL_IDLE_MS);
}

async function startConsole() {
  if (state.phase === "starting" || state.stopping || state.phase === "exited") return;
  state.pendingStart = true;
  el.notice.hidden = true;
  el.errbox.hidden = true;
  state.phase = "starting";
  renderPhase();
  setSteps({ spawn: false, ready: false, token: false }, "starting");
  scheduleStatusPoll(600);
  try {
    const res = await api("/api/launch", "POST");
    if (res && res.state) renderLauncherSnapshot(res.state);
  } catch (err) {
    if (state.stopping || state.phase === "exited") return;
    state.phase = "failed";
    renderPhase();
    renderErrors(["无法连接到启动器，请重新双击「打开控制台.bat」打开。"]);
  } finally {
    state.pendingStart = false;
  }
}

function stopService() {
  if (state.stopping || state.phase !== "running" || !state.ours) return;
  quitFromStop = true;
  quitForce = false;
  doQuit();
}

function openConsole() {
  window.location.href = state.consoleUrl || "http://127.0.0.1:8770/";
}

// 未登录的浏览器先停在令牌页，复制后再进入控制台。
function enterConsole() {
  if (state.consoleAuthed) {
    openConsole();
    return;
  }
  setView("token");
}

async function copyToken() {
  if (!state.tokenSet) return false;
  // 还没显示就先要一次：点复制本身就是「用户主动要这个值」的动作
  if (!state.token && !(await revealToken())) return false;
  let ok = false;
  try {
    await navigator.clipboard.writeText(state.token);
    ok = true;
  } catch (err) {
    // http 环境或旧浏览器：退回到选区复制
    const ta = document.createElement("textarea");
    ta.value = state.token;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      ok = document.execCommand("copy");
    } catch (e) {
      ok = false;
    }
    document.body.removeChild(ta);
  }

  el.copy.classList.toggle("copied", ok);
  el.copyLabel.textContent = ok ? "已复制" : "复制失败";
  el.note.textContent = ok
    ? "已复制到剪贴板，打开控制台后粘贴即可。"
    : "自动复制被浏览器拦下了：选中令牌后按 Ctrl+C。";
  el.note.classList.toggle("warn", !ok);

  clearTimeout(copyToken._t);
  copyToken._t = setTimeout(() => {
    el.copy.classList.remove("copied");
    el.copyLabel.textContent = "复制";
  }, 2200);
  return ok;
}

let quitForce = false;
let quitFromStop = false;
let closeTimer = null;

function quitLines() {
  const running = state.phase === "running";
  const busy = state.phase === "starting" || state.stopping;
  if (running && state.ours) {
    const lines = ["会先停止运行中的控制台服务，机器人与控制台的连接会断开"];
    if (state.linkMode === "public") lines.push("当前是公网模式：会先关闭跨网隧道再停止服务");
    return lines;
  }
  if (running) {
    return ["控制台正在运行，但不是由这里启动的，退出后需要在原窗口关闭"];
  }
  if (busy) {
    return ["控制台正在启动，会先停止再退出"];
  }
  return ["当前没有运行中的控制台服务"];
}

function quitDoneLines(stopped, tunnel) {
  const lines = [];
  const tls = state.tls || {};
  if (stopped) lines.push("控制台服务已停止");
  if (tls.enabled && (stopped || tls.caddy)) lines.push("仅关闭由本启动器启动的链路加密服务");
  const t = tunnel || {};
  if (t.attempted && t.ok && t.was_running) lines.push("跨网隧道已同步关闭");
  else if (t.attempted && !t.ok) {
    lines.push(`跨网隧道未能提前关闭${t.error ? `（${t.error}）` : ""}，已随服务停止一并退出`);
  }
  lines.push("启动器已关闭");
  return lines;
}

function showQuitMessage(title, lines) {
  clearTimeout(closeTimer);
  el.quitTitle.textContent = title;
  el.quitList.replaceChildren(...lines.map((line) => {
    const item = document.createElement("li");
    item.textContent = line;
    return item;
  }));
  el.quitMask.hidden = false;
  el.quitMask.classList.remove("is-closing");
  el.quitMask.classList.add("is-open");
  $(".page").inert = true;
}

function openQuit() {
  if (state.stopping || state.phase === "exited") return;
  quitFromStop = false;
  quitForce = false;
  showQuitMessage("退出启动器", quitLines());
  el.quitAsk.hidden = false;
  el.quitErr.hidden = true;
  el.quitActions.hidden = false;
  el.quitDone.hidden = true;
  el.quitX.hidden = false;
  el.quitGo.disabled = false;
  el.quitGo.textContent = "退出";
  el.quitGo.focus();
}

function closeQuit() {
  if (el.quitMask.hidden || state.stopping || state.phase === "exited") return;
  el.quitMask.classList.remove("is-open");
  el.quitMask.classList.add("is-closing");
  clearTimeout(closeTimer);
  closeTimer = setTimeout(() => {
    el.quitMask.hidden = true;
    el.quitMask.classList.remove("is-closing");
    $(".page").inert = false;
    (quitFromStop ? el.launch : el.btnQuit).focus();
  }, 170);
}

function showQuitDone(lines) {
  state.phase = "exited";
  state.stopping = false;
  state.ours = false;
  state.tokenSet = false;
  setView("start");
  renderPhase();
  setSteps({}, "exited");
  showQuitMessage("启动器已退出", lines);
  el.quitDone.hidden = false;
  el.quitTitle.focus();
}

async function doQuit() {
  if (state.stopping || state.phase === "exited") return;
  state.stopping = true;
  stopPolling();
  el.notice.hidden = true;
  el.errbox.hidden = true;
  renderPhase();
  showQuitMessage(quitFromStop ? "正在停止并退出…" : "正在退出…", []);
  el.quitAsk.hidden = true;
  el.quitErr.hidden = true;
  el.quitActions.hidden = true;
  el.quitDone.hidden = true;
  el.quitX.hidden = true;
  el.quitTitle.focus();

  let result;
  try {
    result = quitFromStop
      ? await api("/api/stop", "POST", { quit: true })
      : await api("/api/quit", "POST", { force: quitForce });
  } catch {
    result = { error: "未收到启动器的退出回执，暂时无法确认服务状态。" };
  }
  if (result?.ok && (!quitFromStop || result.quitting)) {
    showQuitDone(quitDoneLines(quitFromStop || Boolean(result.stopped), result.tunnel));
    return;
  }

  state.stopping = false;
  renderLauncherSnapshot(result?.state);
  renderPhase();
  quitForce = Boolean(result?.blocked);
  showQuitMessage(quitForce ? "仅退出启动器？" : "未能确认退出", []);
  el.quitErr.textContent = quitForce
    ? result.error
    : result?.error || "启动器没有确认退出，请重试。";
  el.quitErr.hidden = false;
  el.quitActions.hidden = false;
  el.quitX.hidden = false;
  el.quitGo.disabled = false;
  el.quitGo.textContent = quitForce ? "仍要退出" : "重试";
  el.quitGo.focus();
  scheduleStatusPoll(STATUS_POLL_RETRY_MS);
}

el.launch.addEventListener("click", () => {
  if (state.phase === "starting" || state.stopping) return;
  if (state.phase === "running") {
    stopService();
    return;
  }
  if (state.phase === "failed") {
    el.errbox.hidden = true;
    el.notice.hidden = true;
    state.phase = "idle";
    renderPhase();
  }
  startConsole();
});

el.retry.addEventListener("click", () => {
  el.errbox.hidden = true;
  el.notice.hidden = true;
  state.phase = "idle";
  renderPhase();
  startConsole();
});

el.btnToken.addEventListener("click", () => setView("token"));
el.btnBack.addEventListener("click", () => setView("start"));
// 服务页的「打开控制台」：没登录过会先落令牌页
el.btnOpen.addEventListener("click", enterConsole);
// 令牌页直接进控制台：复制完令牌不必再绕回一级菜单
el.btnOpenToken.addEventListener("click", openConsole);
// 点令牌本身即可揭示；键盘 Enter / 空格同样可用（元素带 tabindex="0"）
el.token.addEventListener("click", () => revealToken());
el.token.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    e.preventDefault();
    revealToken();
  }
});
el.copy.addEventListener("click", copyToken);
el.btnQuit.addEventListener("click", openQuit);
el.quitCancel.addEventListener("click", closeQuit);
el.quitX.addEventListener("click", closeQuit);
el.quitGo.addEventListener("click", doQuit);
el.quitMask.addEventListener("click", (e) => {
  if (e.target === el.quitMask) closeQuit();
});

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!el.quitMask.hidden) {
    closeQuit();
    return;
  }
  if (state.view === "token") setView("start");
});

replay(el.plateStart);
pollLauncherStatus();
