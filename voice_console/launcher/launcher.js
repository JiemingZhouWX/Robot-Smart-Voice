// 实时语音控制台 · 启动器
// 令牌页那行灰色说明去掉句尾句号，与控制台「灰色描述不带句号」统一。
// 两级菜单：01 服务启停（一级）→ 02 访问令牌（二级，可回服务页）。
// 只做五件事：拉起服务、跟进状态、展示令牌、把令牌复制走、一步进控制台。
// 正常输出一律不显示；只有启动器判定为「错误」的行才会渲染到错误区。
// 入场动效由 .is-in 触发（切页重放），弹窗进出都走 .is-open / .is-closing。
// 状态接口不再带明文令牌，点一下才请求 /api/token/reveal，10 秒后自动隐藏。
// 启动请求在途时忽略轮询回来的 idle，按钮不再闪回「启动」。
// 页脚版本号跟控制台走（后端给）；「打开控制台」先看这台浏览器登录过没。
// 没登录时只停在令牌页，不再自动续跳登录页；令牌页撤掉页脚、返回键下移。
// 退出提示接住隧道与链路加密的结果；确认框在公网模式下先说明会收隧道。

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
  /* 这台浏览器在控制台有没有有效会话（后端转 Cookie 问来的）。
     false 时「打开控制台」先落到令牌页，停在那儿等用户自己复制。 */
  consoleAuthed: false,
  consoleUrl: "http://127.0.0.1:8770/",
  ours: false,
  tls: {},             // 链路加密访问是否开着：退出提示要据此说明收了哪些后台服务
  linkMode: "",        // 连接方式（lan / public / 空=自动），退出提示据此说明隧道
  stopping: false,
  /* 点下「启动」到 /api/launch 回话之间，后端可能还没落 starting。
     这段时间里轮询读到的 idle 不能当真，否则按钮会闪回「启动」再跳回「启动中」。 */
  pendingStart: false,
  timer: null,
  // 控制台登录页的「去启动器查看访问令牌」带 ?view=token 过来，
  // 服务就绪后直接落到令牌页，省掉「先点查看访问令牌」这一步。
  wantToken: new URLSearchParams(location.search).get("view") === "token",
};

const PHASE_TEXT = {
  idle: "待机",
  starting: "启动中",
  running: "运行中",
  failed: "启动失败",
};

const STEP_ORDER = ["spawn", "ready", "token"];

// ---------------------------------------------------------------- 网络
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

// ---------------------------------------------------------------- 动效
// 面板重新显示时重放入场：先摘掉 .is-in，强制一次重排，再加回来。
// 不依赖 innerHTML 重建，元素上的焦点与事件都保留。
function replay(panel) {
  if (!panel || panel.hidden) return;
  panel.classList.remove("is-in");
  void panel.offsetWidth;
  panel.classList.add("is-in");
}

function bump(node, className = "bump") {
  if (!node) return;
  node.classList.remove(className);
  void node.offsetWidth;
  node.classList.add(className);
}

// ---------------------------------------------------------------- 层级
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

// ---------------------------------------------------------------- 渲染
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

  el.label.textContent = busyStop
    ? "停止中"
    : phase === "starting"
      ? "启动中"
      : phase === "running"
        ? "停止并退出"
        : phase === "failed"
          ? "重试"
          : "启动";

  // 只有启动器自己拉起的服务才允许在这里停
  el.launch.disabled =
    phase === "starting" || busyStop || (phase === "running" && !state.ours);

  el.runningActions.hidden = phase !== "running";
  el.btnToken.disabled = !state.tokenSet;
  // 运行中且是本启动器拉起的：圆形按钮已经把「停服务 + 退启动器」一次做完，
  // 右下角再放一个退出入口就成了重复的第二个停止键，藏起来。
  el.plateExit.hidden = phase === "running" && state.ours;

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
  const done = (key) => Boolean(steps && steps[key]);
  const firstUndone = STEP_ORDER.findIndex((key) => !done(key));
  STEP_ORDER.forEach((key, idx) => {
    const li = $(`[data-step="${key}"]`, $("#steps"));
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

async function revealToken(ttl = 10000) {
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

function apply(snapshot) {
  if (!snapshot) return;
  const phase = snapshot.phase || "idle";

  /* 启动请求在途时，轮询回来的 idle 一律不认 —— 后端置位和页面轮询
     是两条线，中间那几百毫秒里读到 idle 会闪一下「待机」。等 POST 自己回话
     （那里带的才是权威状态），或者后端置位后再照常刷新。 */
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
  state.linkMode = String(snapshot.link_mode || "");
  // 停止请求进行中时，轮询仍会返回 running，别把「停止中」状态冲掉
  if (state.stopping && phase !== "running") state.stopping = false;

  renderPhase();
  renderToken();
  setSteps(snapshot.steps, phase);
  renderErrors(phase === "failed" ? snapshot.errors : []);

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

// ---------------------------------------------------------------- 轮询
function stopPolling() {
  if (state.timer) {
    clearTimeout(state.timer);
    state.timer = null;
  }
}

function schedule(delay) {
  stopPolling();
  state.timer = setTimeout(tick, delay);
}

async function tick() {
  let snapshot;
  try {
    const res = await api("/api/status");
    snapshot = res.state;
  } catch (err) {
    schedule(2000);
    return;
  }
  apply(snapshot);
  schedule(state.phase === "starting" ? 700 : 4000);
}

// ---------------------------------------------------------------- 动作
async function start() {
  if (state.phase === "starting") return;
  state.stopping = false;
  state.pendingStart = true;
  el.notice.hidden = true;
  el.errbox.hidden = true;
  state.phase = "starting";
  renderPhase();
  setSteps({ spawn: false, ready: false, token: false }, "starting");
  schedule(600);
  try {
    const res = await api("/api/launch", "POST");
    if (res && res.state) apply(res.state);
  } catch (err) {
    state.phase = "failed";
    renderPhase();
    renderErrors(["无法连接到启动器，请重新双击「打开控制台.bat」打开。"]);
  } finally {
    state.pendingStart = false;
  }
}

async function stopService() {
  if (state.stopping || state.phase !== "running" || !state.ours) return;
  state.stopping = true;
  el.notice.hidden = true;
  renderPhase();
  let quitting = false;
  try {
    // quit=true：停完服务顺手把启动器也关掉，一步全清
    const res = await api("/api/stop", "POST", { quit: true });
    if (res && res.ok) {
      el.errbox.hidden = true;
      if (res.quitting) {
        quitting = true;
        stopPolling();
        showQuitDone(quitDoneLines(true, res.tunnel));
        return;
      }
      if (res.state) {
        apply(res.state);
      } else {
        state.phase = "idle";
        state.tokenSet = false;
        hideToken();
        state.ours = false;
        renderPhase();
        setSteps({ spawn: false, ready: false, token: false }, "idle");
      }
    } else {
      el.notice.textContent = (res && res.error) || "停止失败";
      el.notice.hidden = false;
    }
  } catch (err) {
    el.notice.textContent = "启动器无法连接，服务状态未知";
    el.notice.hidden = false;
  } finally {
    state.stopping = false;
    renderPhase();
    if (!quitting) schedule(1200);
  }
}

function openConsole() {
  window.location.href = state.consoleUrl || "http://127.0.0.1:8770/";
}

/* 进控制台先看这台浏览器登录过没。
   登录过 → 一步进控制台，和以前一样。
   没登录 → 只落到「访问令牌」页停住（令牌默认还是圆点，点一下才显示），
            复制完由用户自己点「打开控制台」，不自动跳走。
   不再做 1.2 秒续跳：页面一闪而过像故障。 */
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

// ---------------------------------------------------------------- 退出启动器
// 一步全清：先停服务，再让 launcher.py 结束自己（os._exit）。
// 服务不是本启动器拉起时后端会回 blocked，这里再确认一次，避免留下收不掉的进程。
let quitForce = false;
let closeTimer = null;

function quitLines() {
  const running = state.phase === "running";
  const busy = state.phase === "starting" || state.stopping;
  if (running && state.ours) {
    const lines = ["会先停止运行中的控制台服务，机器人与控制台的连接会断开"];
    /* 公网模式下退出会顺带收掉跨网隧道，确认框里先说清楚 */
    if (state.linkMode === "public") lines.push("当前是公网模式：会先关闭跨网隧道再停止服务");
    return lines;
  }
  if (running) {
    return ["控制台正在运行，但不是由这里启动的，退出后需要在原窗口关闭"];
  }
  if (busy) {
    return ["控制台正在启动，会先停止再退出"];
  }
  /* 待机时只说一件事 —— 现在没有服务在跑。
     原来还跟着"这个页面会断开""下次双击 .bat 重新打开"两句，
     都是用户点「退出」之后自然会看到的结果，写在确认框里只会让人多读两行。 */
  return ["当前没有运行中的控制台服务"];
}

/* 退出结果只报「关了哪些服务」，不写端口号。
   链路加密访问（Caddy）也归启动器管：stop() 里会一并收掉，
   所以开着 TLS 时补一句，别让人以为后台还有东西在跑。
   公网模式下退出会先收跨网隧道 —— 收了就说一声，
   没收上来给明确原因（隧道进程仍会随服务停止一并退出）。 */
function quitDoneLines(stopped, tunnel) {
  const lines = [];
  const tls = state.tls || {};
  if (stopped) lines.push("控制台服务已停止");
  /* 控制台没起、但加密转发还挂着时，quit_launcher 也会把它收掉 */
  if (tls.enabled && (stopped || tls.caddy)) lines.push("链路加密访问已同步停止");
  const t = tunnel || {};
  if (t.attempted && t.ok && t.was_running) lines.push("跨网隧道已同步关闭");
  else if (t.attempted && !t.ok) {
    lines.push(`跨网隧道未能提前关闭${t.error ? `（${t.error}）` : ""}，已随服务停止一并退出`);
  }
  lines.push("启动器已关闭");
  return lines;
}

function openQuit() {
  clearTimeout(closeTimer);
  quitForce = false;
  $("#quit-title").textContent = "退出启动器";
  el.quitList.innerHTML = quitLines().map((line) => `<li>${line}</li>`).join("");
  el.quitAsk.hidden = false;
  el.quitErr.hidden = true;
  el.quitActions.hidden = false;
  el.quitDone.hidden = true;
  el.quitX.hidden = false;
  el.quitGo.disabled = false;
  el.quitGo.textContent = "退出";

  el.quitMask.hidden = false;
  el.quitMask.classList.remove("is-closing", "is-open");
  void el.quitMask.offsetWidth;
  el.quitMask.classList.add("is-open");
  setTimeout(() => el.quitGo.focus(), 90);
}

function closeQuit() {
  if (el.quitMask.hidden) return;
  // 已经退出去了：这层结果页是唯一还能说明发生什么的地方，不接受关闭
  if (!el.quitDone.hidden) return;
  el.quitMask.classList.remove("is-open");
  el.quitMask.classList.add("is-closing");
  clearTimeout(closeTimer);
  closeTimer = setTimeout(() => {
    el.quitMask.hidden = true;
    el.quitMask.classList.remove("is-closing");
    el.btnQuit.focus();
  }, 170);
}

/* 退出成功后的定格状态：不再有按钮，只留结果和一句「可以关标签页了」 */
function showQuitDone(lines, title = "启动器已退出") {
  clearTimeout(closeTimer);
  $("#quit-title").textContent = title;
  el.quitList.innerHTML = lines.map((line) => `<li>${line}</li>`).join("");
  el.quitAsk.hidden = true;
  el.quitErr.hidden = true;
  el.quitActions.hidden = true;
  el.quitDone.hidden = false;
  el.quitX.hidden = true;

  el.quitMask.hidden = false;
  el.quitMask.classList.remove("is-closing");
  void el.quitMask.offsetWidth;
  el.quitMask.classList.add("is-open");
}

async function doQuit() {
  el.quitGo.disabled = true;
  el.quitGo.textContent = "正在退出…";
  stopPolling();   // 启动器马上就没，别让轮询把界面又刷新回来

  let res;
  try {
    res = await api("/api/quit", "POST", { force: quitForce });
  } catch (err) {
    // 请求没回来说明进程已经退了——这正是目标状态
    res = { ok: true, stopped: false, offline: true };
  }

  if (res && res.ok) {
    showQuitDone(quitDoneLines(Boolean(res.stopped), res.tunnel));
    return;
  }

  if (res && res.blocked) {
    quitForce = true;
    el.quitErr.textContent = `${res.error}。仍要退出吗？`;
    el.quitErr.hidden = false;
    el.quitGo.disabled = false;
    el.quitGo.textContent = "仍要退出";
    return;
  }

  el.quitErr.textContent = (res && res.error) || "退出失败，请重试";
  el.quitErr.hidden = false;
  el.quitGo.disabled = false;
  el.quitGo.textContent = "退出";
}

// ---------------------------------------------------------------- 绑定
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
  start();
});

el.retry.addEventListener("click", () => {
  el.errbox.hidden = true;
  el.notice.hidden = true;
  state.phase = "idle";
  renderPhase();
  start();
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

// 首屏：入场编排先跑，再问一次状态。已在运行就直接把一级菜单显示成「停止 + 查看令牌」。
replay(el.plateStart);
tick();
