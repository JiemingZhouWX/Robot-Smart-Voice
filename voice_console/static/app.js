/* 实时语音控制台 —— 前端逻辑（无构建、原生脚本） */

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

let BOOT = null;
let CFG = null;
let CATALOG = [];
let activeModel = "doubao";
let STATE = {};
let consoleWS = null;          /* 之前漏了这句声明，第一次 connectConsole 就抛
                                   ReferenceError，WebSocket 从来没连上过——这是
                                   "按钮点了没反应、必须手动刷新" 的根源 */
let sessionStartedAt = 0;
let pendingUser = null;
let pendingAssistant = null;
let authed = false;
let robotUrl = null;

/* ---------------- 通用 ---------------- */
function toast(message, bad = false) {
  const el = $("#toast");
  el.textContent = message;
  el.classList.toggle("bad", bad);
  el.hidden = false;
  clearTimeout(el._timer);
  el._timer = setTimeout(() => (el.hidden = true), 2600);
}

/* ---------------- 登录 ---------------- */
function setTokenVisible(show) {
  const input = $("#login-token");
  const btn = $("#login-reveal");
  input.type = show ? "text" : "password";
  btn.classList.toggle("on", show);
  btn.setAttribute("aria-label", show ? "隐藏令牌" : "显示令牌");
}

function showLogin(message = "") {
  authed = false;
  const mask = $("#login-mask");
  if (!mask.hidden) {
    if (message) $("#login-err").textContent = message;
    return;
  }
  mask.hidden = false;
  $("#login-err").textContent = message || "";
  setTokenVisible(false);
  setTimeout(() => $("#login-token").focus(), 60);
}

function hideLogin() {
  $("#login-mask").hidden = true;
  $("#login-token").value = "";
  $("#login-err").textContent = "";
  setTokenVisible(false);
}

/* 一键粘贴：剪贴板读不到就退回手动 Ctrl+V，别让按钮看起来像坏了 */
async function pasteToken() {
  const input = $("#login-token");
  const err = $("#login-err");
  if (!navigator.clipboard || !navigator.clipboard.readText) {
    err.textContent = "这个浏览器不支持一键粘贴，请按 Ctrl+V";
    input.focus();
    return;
  }
  try {
    const text = (await navigator.clipboard.readText()) || "";
    if (!text.trim()) {
      err.textContent = "剪贴板是空的";
      input.focus();
      return;
    }
    input.value = text.trim();
    err.textContent = "";
    input.focus();
    const btn = $("#login-paste");
    btn.textContent = "已粘贴";
    clearTimeout(btn._t);
    btn._t = setTimeout(() => (btn.textContent = "粘贴"), 1600);
  } catch (e) {
    err.textContent = "浏览器拦下了剪贴板读取，请按 Ctrl+V 手动粘贴";
    input.focus();
  }
}

function clearToken() {
  $("#login-token").value = "";
  $("#login-err").textContent = "";
  $("#login-token").focus();
}

async function submitLogin() {
  const token = $("#login-token").value.trim();
  if (!token) {
    $("#login-err").textContent = "请先填写访问令牌";
    return;
  }
  $("#login-err").textContent = "校验中…";
  const res = await fetch("/api/auth/login", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  }).then((r) => r.json().catch(() => ({})));

  if (res.ok) {
    authed = true;
    hideLogin();
    await boot();
  } else if (res.retry_after) {
    /* 429：后端给了剩余秒数就照实说，别只回"令牌不正确"让人一直猛点 */
    $("#login-err").textContent = `尝试过于频繁，请 ${res.retry_after} 秒后再试`;
  } else {
    $("#login-err").textContent = res.error || "令牌不正确";
  }
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (res.status === 401 && !path.startsWith("/api/auth/")) {
    const message = authed ? "会话已失效，请重新输入访问令牌" : "";
    authed = false;
    showLogin(message);
    return { ok: false, error: "未登录", status: 401 };
  }
  try {
    return await res.json();
  } catch {
    return { ok: false, error: `HTTP ${res.status}` };
  }
}

/* ---------------- 启动 ---------------- */
let loopsStarted = false;

async function boot() {
  const data = await api("/api/bootstrap");
  if (!data || !data.config) return;   // 401 已自动弹出登录框
  authed = true;
  BOOT = data;
  CFG = data.config;
  CATALOG = data.catalog;
  activeModel = CFG.models.active || "doubao";

  renderTabs();
  renderModel();
  renderPersona();
  renderWake();
  renderSession();
  renderRegion();
  bindRegion();
  renderGreetingStatus(data.greeting);
  renderChatHistory(data.chat || []);
  applyState(data.state);
  (data.logs || []).forEach(pushLog);

  loadQa();
  loadMusic();
  loadWeather();
  const cv = $("#console-version");
  if (cv) cv.textContent = "v" + ((data.state && data.state.console_version) || "?");

  connectConsole();
  refreshRobotUrl();
  loadLink();
  /* 深链：#link 直接落到机器人链路分区（刷新后不回弹到语音模型） */
  const hashTab = (location.hash || "").replace("#", "").trim();
  if (hashTab && $(`#config-tabs .subtab[data-tab="${hashTab}"]`)) {
    activateConfigTab(hashTab);
  }

  if (!loopsStarted) {
    loopsStarted = true;
    startWaveLoop();
    setInterval(refreshTimer, 1000);
  }
}

async function refreshRobotUrl() {
  const res = await api("/api/robot/url");
  if (res && res.lan) {
    robotUrl = res;
    /* 后端不再下发明文令牌，只回掩码；完整值在启动器令牌页 */
    $("#url-token").textContent =
      res.token_masked || (res.token_set ? "已配置（见启动器令牌页）" : "—");
  }
}

function renderTabs() {
  const wrap = $("#model-tabs");
  wrap.innerHTML = "";
  CATALOG.forEach((item) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "tab" + (item.id === activeModel ? " active" : "");
    /* 有些模型是"另一条链路也离不开它"的（千问同时负责资料库要点提炼），
       catalog 里标 required 就在标签上挂一枚「必填」，别让人以为换回豆包就能不填。 */
    if (item.required) btn.classList.add("is-required");
    // 模型卡只显示模型名，不再带厂商 / 协议类型等附加信息
    btn.innerHTML =
      `<span class="tab-dot" aria-hidden="true"></span><b>${item.short || item.name}</b>` +
      (item.required ? `<span class="tab-badge">必填</span>` : "");
    btn.title = item.required
      ? `${item.short || item.name} · ${item.required_note || "必填"}`
      : item.short || item.name;
    btn.onclick = () => {
      activeModel = item.id;
      renderTabs();
      renderModel();
    };
    wrap.appendChild(btn);
  });
}

function modelMeta() {
  return CATALOG.find((m) => m.id === activeModel);
}

function modelCfg() {
  CFG.models[activeModel] = CFG.models[activeModel] || {};
  return CFG.models[activeModel];
}

/* 一键粘贴 API Key。
   navigator.clipboard 只在安全上下文（https / localhost）里可用；用 http 打开
   局域网地址时浏览器会直接拒绝，这种情况退回提示用户手按 Ctrl+V。 */
async function readClipboardText() {
  try {
    if (navigator.clipboard && navigator.clipboard.readText) {
      const text = await navigator.clipboard.readText();
      return String(text || "").trim();
    }
  } catch (e) {
    /* 权限被拒 / 非安全上下文：当作没读到，交给调用方提示 */
  }
  return "";
}

function renderModel() {
  const meta = modelMeta();
  const cfg = modelCfg();

  /* 连接字段 */
  const fields = $("#model-fields");
  fields.innerHTML = "";
  meta.fields.forEach((f) => {
    const label = document.createElement("label");
    label.className = "field";
    const value = cfg[f.key] || "";
    label.innerHTML = `<span class="field-label">${f.label}${f.required ? " *" : ""}</span>`;
    const input = document.createElement("input");
    input.type = f.type === "password" ? "password" : "text";
    input.placeholder = f.placeholder || "";
    input.dataset.key = f.key;
    input.value = f.type === "password" && cfg.has_key ? cfg.api_key_masked || "" : value;
    let clearBtn = null;
    let tools = null;
    if (f.key === "api_key") {
      /* Key 输入框下面一组小按钮：[粘贴] [清除] */
      tools = document.createElement("div");
      tools.className = "key-tools";
      const pasteBtn = document.createElement("button");
      pasteBtn.type = "button";
      pasteBtn.className = "key-paste";
      pasteBtn.textContent = "粘贴";
      pasteBtn.title = "从剪贴板粘贴 API Key";
      pasteBtn.onclick = async () => {
        const text = await readClipboardText();
        if (!text) {
          input.focus();
          input.select();
          toast("浏览器没让读剪贴板，请按 Ctrl+V 粘贴", true);
          return;
        }
        input.value = text.trim();
        input.placeholder = "";
        delete input.dataset.clear;
        if (clearBtn) {
          clearBtn.disabled = false;
          clearBtn.textContent = "清除";
        }
        toast("已粘贴，记得点「保存设置」");
      };
      tools.appendChild(pasteBtn);
      if (cfg.has_key) {
        input.title = "已保存，留空或保持原样不会覆盖";
        input.dataset.masked = cfg.api_key_masked || "";
        /* 以前清空 Key 不可能 —— 短 Key 的掩码是 "••••"，
           后端见到空串或含 "••" 就保留原值。这里给一个显式「清除」按钮，
           用 api_key_clear 明确告诉后端"就是要清空"。 */
        clearBtn = document.createElement("button");
        clearBtn.type = "button";
        clearBtn.className = "key-clear";
        clearBtn.textContent = "清除";
        clearBtn.title = "清空已保存的 API Key（保存配置后生效）";
        clearBtn.onclick = () => {
          input.value = "";
          input.dataset.clear = "1";
          input.placeholder = "保存后清空该 Key";
          clearBtn.disabled = true;
          clearBtn.textContent = "待清除";
        };
        tools.appendChild(clearBtn);
      }
    }
    fields.appendChild(label);
    label.appendChild(input);
    /* 字段说明与操作按钮同排 —— 说明在左、按钮在右。
       以前说明单独占一行、按钮单独占一行，中间空一大块，视觉上是断开的。
       只要这枚字段带按钮，就一律包进 .field-foot（说明可有可无）。
       以前"有说明"走 foot、"没说明"把按钮直接挂到 .field 上，两条路径的
       margin 和行高不一样，切模型时这一块高度会跳 2px、按钮也跟着上下移。 */
    if (tools) {
      const foot = document.createElement("div");
      foot.className = "field-foot";
      if (f.hint) {
        const hint = document.createElement("span");
        hint.className = "hint field-hint";
        hint.textContent = f.hint;
        foot.appendChild(hint);
      }
      foot.appendChild(tools);
      label.appendChild(foot);
    } else if (f.hint) {
      const hint = document.createElement("span");
      hint.className = "hint field-hint";
      hint.textContent = f.hint;
      label.appendChild(hint);
    }
  });

  /* 功能参数 */
  const params = $("#model-params");
  params.innerHTML = "";
  meta.params.forEach((p) => {
    params.appendChild(buildParam(p, cfg[p.key]));
  });

  /* 只读信息 */
  const fixed = $("#model-fixed");
  fixed.innerHTML = "";
  (meta.fixed || []).forEach((item) => {
    const div = document.createElement("div");
    div.innerHTML = `<span>${item.label}</span><code>${item.value}</code>`;
    fixed.appendChild(div);
  });

  /* 唱歌能力：catalog.sing 是唯一数据源，切换弹窗的提示也读它 */
  const singable = meta.sing !== false;
  const singRow = document.createElement("div");
  if (!singable) singRow.className = "is-warn";
  singRow.innerHTML = `<span>唱歌能力</span><code>${singable ? "支持" : "不支持"}</code>`;
  fixed.appendChild(singRow);

  $("#doc-link").href = meta.api || meta.doc;
  $("#doc-link").title = meta.api_hint || "打开模型厂商控制台的 API Key 页面";
  $("#test-result").hidden = true;
}

function catalogById(id) {
  return CATALOG.find((m) => m.id === id);
}

/* ---------------- 语速倍率 ----------------
   两种模型共用一根滑杆，只讲「倍率」，不再让用户理解 -50/100 或 speech_rate。
   刻度用对数：0.5× / 1.0× / 2.0× 正好落在左端 / 中点 / 右端，
   拖动时「减半」和「加倍」占的行程一样长，1.0 也就在正中间。
   豆包后端存 -50~100 的整数 speed，catalog 里用 store="percent" 标记，
   由这里换算回 (倍率 - 1) × 100；千问直接存倍率。
   滑杆位置仍然连续，但落到倍率时按 catalog 的 step（0.1）吸附，
   只会出现 0.5 / 0.6 … 2.0，界面上不再出现 1.07× 这种无级值。 */
function rateBounds(p) {
  return { min: Number(p.min ?? 0.5), max: Number(p.max ?? 2) };
}

function rateStep(p) {
  const step = Number(p.step ?? 0.1);
  return Number.isFinite(step) && step > 0 ? step : 0.1;
}

/* 把任意倍率吸附到最近的一档（以 min 为基准，0.5/0.6/…） */
function snapRate(p, rate) {
  const { min, max } = rateBounds(p);
  const step = rateStep(p);
  const r = Math.min(max, Math.max(min, Number(rate) || 1));
  const steps = Math.round((r - min) / step);
  const snapped = Math.min(max, Math.max(min, min + steps * step));
  return Number(snapped.toFixed(4));   // 消掉 0.1 累加的浮点尾巴
}

/* 全部可用档位：0.5 / 0.6 / … / 2.0。滑杆只停在这些点上，跟灵敏度一样一格一格跳 */
function rateStops(p) {
  const { min, max } = rateBounds(p);
  const step = rateStep(p);
  const out = [];
  for (let i = 0; min + i * step <= max + 1e-9; i += 1) {
    out.push(Number((min + i * step).toFixed(4)));
  }
  return out;
}

/* 倍率 → 最近的档位下标（键盘左右键与拖动吸附共用） */
function nearestRateStop(p, rate) {
  const stops = rateStops(p);
  let best = 0;
  for (let i = 1; i < stops.length; i += 1) {
    if (Math.abs(stops[i] - rate) < Math.abs(stops[best] - rate)) best = i;
  }
  return best;
}

function rateFromPos(p, pos) {
  const { min, max } = rateBounds(p);
  return snapRate(p, min * Math.pow(max / min, Number(pos) / 100));
}

function posFromRate(p, rate) {
  const { min, max } = rateBounds(p);
  const r = Math.min(max, Math.max(min, Number(rate) || 1));
  return (100 * Math.log(r / min)) / Math.log(max / min);
}

function rateText(v) {
  const s = Number(v).toFixed(2);
  return `${s.endsWith("0") ? s.slice(0, -1) : s}×`;
}

/* 配置里存的值 → 界面倍率：豆包是 -50~100 的 speed，千问直接就是倍率 */
function rawToRate(p, raw) {
  const { min, max } = rateBounds(p);
  const n = raw === undefined || raw === null || raw === "" ? NaN : Number(raw);
  const rate = Number.isFinite(n)
    ? (p.store === "percent" ? 1 + n / 100 : n)
    : Number(p.default ?? 1);
  return snapRate(p, Math.min(max, Math.max(min, rate)));
}

function buildParam(p, value) {
  /* 音色是一组按钮，里面不能再套 input 的 label，用 div 承载 */
  const wrap = document.createElement(p.type === "voices" ? "div" : "label");
  wrap.className = "field";
  wrap.dataset.key = p.key;

  if (p.type === "voices") {
    wrap.className = "field voice-field";
    wrap.innerHTML = `<span class="field-label">${p.label}</span>`;

    const options = p.options || [];
    const cur = String(value ?? (options[0] ? options[0].value : ""));

    const grid = document.createElement("div");
    grid.className = "voice-grid";
    grid.setAttribute("role", "radiogroup");
    grid.setAttribute("aria-label", p.label);

    /* 值仍放在一个隐藏 input 里：collectModel 的通用取值逻辑不用为音色开分支 */
    const input = document.createElement("input");
    input.type = "hidden";
    input.className = "voice-value";
    input.value = cur;

    const chips = [];
    options.forEach((o) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "voice-chip";
      chip.dataset.value = o.value;
      chip.setAttribute("role", "radio");
      chip.title = o.label;
      chip.innerHTML =
        `<span class="vc-dot" aria-hidden="true"></span>` +
        `<span class="vc-text"><b>${escapeHtml(o.label)}</b><small>${escapeHtml(o.meta || "")}</small></span>` +
        `<span class="vc-badge" hidden>当前</span>`;
      chip.onclick = () => {
        input.value = o.value;
        sync();
      };
      chips.push(chip);
      grid.appendChild(chip);
    });

    /* 不再有"默认音色"：只把当前选中的那个标成「当前」 */
    function sync() {
      let v = input.value.trim();
      /* 旧配置里可能存着已下线的音色（清单从 9 个收到 2 个）：
         回落到清单第一项，让界面状态真实可读；保存时会走一次正常的切换流程 */
      if (chips.length && !chips.some((c) => c.dataset.value === v)) {
        v = chips[0].dataset.value;
        input.value = v;
      }
      chips.forEach((c) => {
        const on = c.dataset.value === v;
        c.classList.toggle("is-on", on);
        c.setAttribute("aria-checked", on ? "true" : "false");
        const badge = c.querySelector(".vc-badge");
        if (badge) badge.hidden = !on;
      });
    }
    sync();

    wrap.appendChild(grid);
    wrap.appendChild(input);
    if (p.hint) wrap.insertAdjacentHTML("beforeend", `<span class="hint">${p.hint}</span>`);
    return wrap;
  }

  if (p.type === "select" && !p.custom) {
    wrap.innerHTML = `<span class="field-label">${p.label}</span>`;
    const select = document.createElement("select");
    (p.options || []).forEach((o) => {
      const opt = document.createElement("option");
      opt.value = o.value;
      opt.textContent = o.label;
      select.appendChild(opt);
    });
    select.value = value ?? (p.options?.[0]?.value ?? "");
    wrap.appendChild(select);
    if (p.hint) wrap.insertAdjacentHTML("beforeend", `<span class="hint">${p.hint}</span>`);
    return wrap;
  }

  if (p.type === "select" && p.custom) {
    wrap.innerHTML = `<span class="field-label">${p.label}</span>`;
    const input = document.createElement("input");
    input.type = "text";
    input.value = value ?? "";
    const listId = `dl-${p.key}`;
    input.setAttribute("list", listId);
    const dl = document.createElement("datalist");
    dl.id = listId;
    (p.options || []).forEach((o) => {
      const opt = document.createElement("option");
      opt.value = o.value;
      opt.label = o.label;
      dl.appendChild(opt);
    });
    wrap.appendChild(input);
    wrap.appendChild(dl);
    if (p.hint) wrap.insertAdjacentHTML("beforeend", `<span class="hint">${p.hint}</span>`);
    return wrap;
  }

  if (p.type === "rate") {
    const { min, max } = rateBounds(p);
    const stops = rateStops(p);
    const current = rawToRate(p, value);
    wrap.innerHTML = `<span class="field-label">${p.label} <b>${rateText(current)}</b></span>`;
    const input = document.createElement("input");
    input.type = "range";
    input.min = "0";
    input.max = "100";
    input.step = "1";
    input.value = String(Math.round(posFromRate(p, current)));
    input.setAttribute("aria-label", p.label);
    const shown = wrap.querySelector("b");
    /* 滑块只在档位上停——拖到两档之间立刻回吸到最近一档，
       手感和灵敏度滑杆（原生 step 吸附）一致，不会停在 1.07× 这种位置 */
    const apply = (idx) => {
      const rate = stops[Math.min(stops.length - 1, Math.max(0, idx))];
      input.value = String(Math.round(posFromRate(p, rate)));
      shown.textContent = rateText(rate);
    };
    input.oninput = () => apply(nearestRateStop(p, rateFromPos(p, input.value)));
    input.onkeydown = (e) => {
      /* 位置步长是 1%，比一档（约 4~7%）还密，方向键必须按档跳，否则按了不动 */
      const idx = nearestRateStop(p, rateFromPos(p, input.value));
      let next = null;
      if (e.key === "ArrowRight" || e.key === "ArrowUp" || e.key === "PageUp") next = idx + 1;
      else if (e.key === "ArrowLeft" || e.key === "ArrowDown" || e.key === "PageDown") next = idx - 1;
      else if (e.key === "Home") next = 0;
      else if (e.key === "End") next = stops.length - 1;
      if (next === null) return;
      e.preventDefault();
      apply(next);
    };
    wrap.appendChild(input);
    const scale = document.createElement("div");
    scale.className = "rate-scale";
    scale.setAttribute("aria-hidden", "true");
    scale.innerHTML =
      `<span>${rateText(min)}</span><span>1.0×</span><span>${rateText(max)}</span>`;
    wrap.appendChild(scale);
    return wrap;
  }

  if (p.type === "range") {
    const current = value ?? p.default ?? p.min;
    wrap.innerHTML = `<span class="field-label">${p.label} <b>${current}</b></span>`;
    const input = document.createElement("input");
    input.type = "range";
    input.min = p.min;
    input.max = p.max;
    input.step = p.step || 1;
    input.value = current;
    input.oninput = () => {
      wrap.querySelector("b").textContent = input.value;
    };
    wrap.appendChild(input);
    if (p.hint) wrap.insertAdjacentHTML("beforeend", `<span class="hint">${p.hint}</span>`);
    return wrap;
  }

  if (p.type === "switch") {
    wrap.className = "switch-line";
    wrap.innerHTML = `<span>${p.label}</span>`;
    const sw = document.createElement("label");
    sw.className = "switch";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = Boolean(value ?? p.default);
    sw.appendChild(input);
    sw.appendChild(document.createElement("span"));
    wrap.appendChild(sw);
    return wrap;
  }

  if (p.type === "textarea") {
    wrap.innerHTML = `<span class="field-label">${p.label}</span>`;
    const area = document.createElement("textarea");
    area.value = value ?? "";
    wrap.appendChild(area);
    return wrap;
  }

  wrap.innerHTML = `<span class="field-label">${p.label}</span>`;
  const input = document.createElement("input");
  input.type = "text";
  input.value = value ?? "";
  wrap.appendChild(input);
  return wrap;
}

function collectModel() {
  const meta = modelMeta();
  const cfg = modelCfg();
  const out = {};

  meta.fields.forEach((f) => {
    const el = $(`#model-fields input[data-key="${f.key}"]`);
    if (!el) return;
    const value = el.value.trim();
    out[f.key] = value;
    if (f.key !== "api_key") return;
    if (el.dataset.clear === "1") {
      /* 显式清除：空串 + 明确标记，后端不再靠掩码猜 */
      out.api_key = "";
      out.api_key_clear = true;
    } else if (cfg.has_key && (!value || value === (el.dataset.masked || ""))) {
      /* 没动过：显式告诉后端保留原值 */
      out.api_key = "";
      out.api_key_unchanged = true;
    }
  });

  meta.params.forEach((p) => {
    const wrap = $(`#model-params .field[data-key="${p.key}"], #model-params .switch-line[data-key="${p.key}"]`);
    if (!wrap) return;
    if (p.type === "switch") {
      out[p.key] = wrap.querySelector('input[type="checkbox"]').checked;
    } else if (p.type === "rate") {
      const rate = rateFromPos(p, wrap.querySelector('input[type="range"]').value);
      out[p.key] = p.store === "percent"
        ? Math.round((rate - 1) * 100)
        : Number(rate.toFixed(2));
    } else if (p.type === "range") {
      out[p.key] = Number(wrap.querySelector('input[type="range"]').value);
    } else {
      const el = wrap.querySelector("input, textarea, select");
      out[p.key] = el ? el.value.trim() : "";
    }
  });

  return out;
}

/* ---------------- 人设（两个模型共用一份） ---------------- */
function renderPersona() {
  const area = $("#persona-text");
  if (!area) return;
  area.value = String((CFG.persona && CFG.persona.text) || "");
  area.oninput = updatePersonaCount;
  updatePersonaCount();
}

function updatePersonaCount() {
  const el = $("#persona-count");
  const area = $("#persona-text");
  if (!el || !area) return;
  el.textContent = `${area.value.trim().length} 字`;
}

/* ---------------- 唤醒词（标签式增删） ----------------
   以前是一个输入框 + 「多个用逗号分隔」，现场得记格式，改一个词要找逗号。
   现在一个词一颗标签：输入后按回车（或逗号）添加，点标签上的 × 删除。
   配置里仍是 wake.words 数组，后端一行没改。 */
const WAKE_MAX_WORDS = 6;
let wakeWords = [];

function wakeWordChips() {
  return $$("#wake-tags .wake-tag");
}

function renderWakeWords() {
  const box = $("#wake-tags");
  if (!box) return;
  wakeWordChips().forEach((el) => el.remove());
  const input = $("#wake-word-input");
  wakeWords.forEach((word) => {
    const chip = document.createElement("span");
    chip.className = "wake-tag";
    chip.dataset.word = word;
    const text = document.createElement("span");
    text.textContent = word;
    const del = document.createElement("button");
    del.type = "button";
    del.textContent = "×";
    del.title = `删除「${word}」`;
    del.setAttribute("aria-label", `删除唤醒词 ${word}`);
    del.onclick = (e) => {
      e.stopPropagation();
      removeWakeWord(word);
    };
    chip.appendChild(text);
    chip.appendChild(del);
    box.insertBefore(chip, input);
  });
  box.classList.toggle("is-empty", wakeWords.length === 0);
}

function setWakeWords(words) {
  const seen = new Set();
  wakeWords = [];
  (words || []).forEach((raw) => {
    const word = String(raw || "").trim();
    if (word && !seen.has(word)) {
      seen.add(word);
      wakeWords.push(word);
    }
  });
  renderWakeWords();
}

function addWakeWord(raw) {
  const word = String(raw || "").replace(/[,，;；\s]+/g, "");
  if (!word) return false;
  if (wakeWords.includes(word)) {
    toast(`「${word}」已经在列表里了`);
    return false;
  }
  if (word.length < 2) {
    toast("唤醒词至少 2 个字，太短容易误唤醒", true);
    return false;
  }
  if (wakeWords.length >= WAKE_MAX_WORDS) {
    toast(`最多 ${WAKE_MAX_WORDS} 个唤醒词`, true);
    return false;
  }
  wakeWords.push(word);
  renderWakeWords();
  return true;
}

function removeWakeWord(word) {
  /* 至少留一个：空词表等于没有唤醒词，只能走免唤醒——不在这里留这个坑 */
  if (wakeWords.length <= 1) {
    toast("至少保留一个唤醒词；不想喊唤醒词请打开「免唤醒」", true);
    return;
  }
  wakeWords = wakeWords.filter((w) => w !== word);
  renderWakeWords();
}

function commitWakeInput() {
  const input = $("#wake-word-input");
  if (!input || !input.value.trim()) return;
  if (addWakeWord(input.value)) input.value = "";
}

function bindWakeWords() {
  const box = $("#wake-tags");
  const input = $("#wake-word-input");
  if (!box || !input || box.dataset.bound) return;
  box.dataset.bound = "1";

  /* 点空白处即聚焦输入框，整块看起来就是个输入区 */
  box.addEventListener("click", (e) => {
    if (e.target === box) input.focus();
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === "," || e.key === "，") {
      e.preventDefault();
      commitWakeInput();
    } else if (e.key === "Backspace" && !input.value && wakeWords.length) {
      /* 空输入时退格删最后一个，和常见标签输入一致（保留最后一个不能删） */
      if (wakeWords.length > 1) removeWakeWord(wakeWords[wakeWords.length - 1]);
    } else if (e.key === "Escape") {
      input.value = "";
    }
  });
  /* 失焦前把没回车的半截词收进来，别让用户以为加上了 */
  input.addEventListener("blur", () => commitWakeInput());
  /* 粘贴多词时按分隔符拆开 */
  input.addEventListener("paste", (e) => {
    const text = (e.clipboardData || window.clipboardData).getData("text") || "";
    const parts = text.split(/[,，;；\s]+/).filter(Boolean);
    if (parts.length <= 1) return;
    e.preventDefault();
    parts.forEach((p) => addWakeWord(p));
  });

  /* 灵敏度滑杆：拖动时标题右侧实时显示，两位小数（0.05 一档） */
  const slider = $("#wake-threshold");
  const shown = $("#wake-threshold-val");
  if (slider && shown) {
    slider.addEventListener("input", () => {
      shown.textContent = clampWakeThreshold(slider.value).toFixed(2);
    });
  }
}

function clampWakeThreshold(value) {
  const n = Number(value);
  const v = Number.isFinite(n) ? n : 0.1;
  const snapped = Math.round(v / 0.05) * 0.05;
  return Number(Math.min(0.5, Math.max(0.05, snapped)).toFixed(2));
}

function renderWakeThreshold(value) {
  const input = $("#wake-threshold");
  const shown = $("#wake-threshold-val");
  if (!input || !shown) return;
  const th = clampWakeThreshold(value);
  input.value = String(th);
  shown.textContent = th.toFixed(2);
}

function renderWake() {
  bindWakeWords();
  const wake = CFG.wake || {};
  setWakeWords(wake.words || []);
  renderWakeThreshold(wake.threshold ?? 0.1);
  const hf = $("#wake-handsfree");
  if (hf) hf.checked = Boolean(wake.hands_free);
}

function renderSession() {
  $("#pc-playback").checked = Boolean(CFG.session.pc_playback);
  $("#auto-face").checked = Boolean(CFG.session.auto_face);
  $("#idle-timeout").value = CFG.session.idle_timeout_s ?? 30;
  $("#greeting-enabled").checked = CFG.session.greeting_enabled !== false;
  $("#greeting-text").value = CFG.session.greeting_text || "";
}

function renderGreetingStatus(g) {
  const el = $("#greeting-status");
  if (!el) return;
  if (g && g.ready) {
    const who = [catalogLabel(g.provider), voiceLabel(g.voice)].filter(Boolean).join(" / ");
    el.textContent = `已就绪 · ${g.duration_s}s（${who}）· 生成于 ${g.created}`;
  } else {
    el.textContent = "未生成：唤醒时会现场合成（约十几秒，之后复用）";
  }
}

/* ---------------- 地区与天气 ---------------- */
function renderRegion() {
  const box = $("#region-city");
  if (!box) return;
  const region = CFG.region || {};
  const weather = CFG.weather || {};
  box.value = region.city || "";
  $("#region-district").value = region.district || "";
  $("#region-province").value = region.province || "";
  renderRegionSummary(region);

  $("#weather-enabled").checked = weather.enabled !== false;
  $("#weather-source").value = weatherSourceValue(weather.source);
  const ttlIdx = weatherTtlIndex(weather.ttl_minutes);
  const ttl = $("#weather-ttl");
  ttl.value = String(ttlIdx);
  $("#weather-ttl-val").textContent = WEATHER_TTL_STOPS[ttlIdx];
  ttl.oninput = () => {
    $("#weather-ttl-val").textContent = weatherTtlValue();
  };
}

/* 缓存有效期收敛成三档，滑杆位置 0 / 1 / 2 与下面三个刻度一一对应。
   旧配置里可能是 3~60 的任意值，读出来时吸附到最近的一档。 */
const WEATHER_TTL_STOPS = [10, 20, 30];

function weatherTtlIndex(minutes) {
  const value = Number(minutes);
  if (!Number.isFinite(value) || value <= 0) return 0;
  let best = 0;
  WEATHER_TTL_STOPS.forEach((stop, i) => {
    if (Math.abs(stop - value) < Math.abs(WEATHER_TTL_STOPS[best] - value)) best = i;
  });
  return best;
}

function weatherTtlValue() {
  const idx = Number($("#weather-ttl").value);
  return WEATHER_TTL_STOPS[idx] ?? WEATHER_TTL_STOPS[0];
}

function weatherSourceValue(value) {
  const raw = value ?? ($("#weather-source") && $("#weather-source").value);
  return raw === "wttr" ? "wttr" : "open-meteo";
}

const SOURCE_LABEL = { "open-meteo": "Open-Meteo", wttr: "wttr.in" };

function renderRegionSummary(region) {
  const chip = $("#region-now");
  const sub = $("#region-sub");
  const updated = $("#region-updated");
  if (!chip || !sub) return;
  if (region && region.city) {
    /* 配置里只有省/市，没有拼好的 label：这里自己拼一份，别只剩一个城市名 */
    const label = region.label
      || [region.province, region.city].filter(Boolean).join(" · ")
      || region.city;
    chip.textContent = label;
    chip.classList.add("ok");
    /* 界面上不再露坐标，副标题只留区县，更新时间单独一行 */
    sub.textContent = region.district || "已保存";
    if (updated) {
      updated.textContent = region.updated ? `更新于 ${region.updated.slice(5, 16)}` : "—";
    }
  } else {
    chip.textContent = "未设置";
    chip.classList.remove("ok");
    sub.textContent = "还没设置，问天气时小纤说不清自己在哪";
    if (updated) updated.textContent = "—";
  }
}

function renderWeather(payload) {
  const box = $("#weather-now");
  const status = $("#weather-status");
  if (!box) return;
  const w = payload && payload.weather;
  if (!w) {
    box.hidden = true;
    if (status) status.textContent = (payload && payload.error) || "还没取到天气";
    return;
  }
  box.hidden = false;
  const flags = [];
  if (w.cached) flags.push("缓存");
  if (w.stale) flags.push("上一份数据");
  const when = w.stale ? `数据时间 ${w.fetched_at}` : `${w.fetched_at} 更新`;
  box.innerHTML = `
    <div class="wc-main">
      <span class="wc-temp">${w.temp == null ? "—" : Math.round(w.temp)}<small>°C</small></span>
      <div class="wc-text">
        <b>${escapeHtml(w.text || "")}</b>
        <span>体感 ${w.feels == null ? "—" : Math.round(w.feels)}°C · 湿度 ${w.humidity == null ? "—" : w.humidity}% · ${escapeHtml(w.wind || "")}${w.wind_level ? " " + w.wind_level + " 级" : ""}</span>
      </div>
    </div>
    <div class="wc-meta">
      <span>今天 ${w.tmin == null ? "—" : Math.round(w.tmin)} ~ ${w.tmax == null ? "—" : Math.round(w.tmax)}°C</span>
      <span>降水概率 ${w.pop == null ? "—" : w.pop}%</span>
      <span class="wc-src">${escapeHtml(w.source || "")} · ${escapeHtml(when)}${flags.length ? " · " + flags.join(" / ") : ""}</span>
    </div>`;
  if (status) {
    /* 来源与刷新时间已经在卡片右下角写了一次，这里不再重复；
       这一行只留给"正在取数 / 取不到"这类临时状态 */
    status.textContent = "";
  }
}

async function loadWeather(refresh = false) {
  const status = $("#weather-status");
  if (!CFG.region || !CFG.region.city) {
    renderWeather({ error: "设置地区后这里会显示当前天气" });
    return;
  }
  /* 立即刷新按界面上当前选中的数据源取数。以前固定读已保存的配置，
     下拉里选了 wttr.in 再点刷新，看到的还是 open-meteo，像是点了没反应 */
  const source = weatherSourceValue();
  const saved = weatherSourceValue(CFG.weather && CFG.weather.source);
  const query = new URLSearchParams({ source });
  if (refresh) query.set("refresh", "1");
  if (status) status.textContent = refresh ? "正在联网取数…" : "读取中…";
  const res = await api(`/api/weather?${query}`);
  renderWeather(res.ok || res.weather ? res : { error: res.error });
  if (refresh && source !== saved) {
    toast(`本次按 ${SOURCE_LABEL[source]} 取数，点「保存天气设置」后长期生效`);
  }
}

async function saveRegion() {
  const city = $("#region-city").value.trim();
  if (!city) {
    toast("先填一个城市，例如「苏州」", true);
    $("#region-city").focus();
    return;
  }
  const btn = $("#btn-region-save");
  const status = $("#region-status");
  btn.disabled = true;
  status.textContent = "正在解析城市并取一次天气…";
  const res = await api("/api/region", {
    method: "POST",
    body: JSON.stringify({
      city,
      district: $("#region-district").value.trim(),
      province: $("#region-province").value.trim(),
    }),
  });
  btn.disabled = false;
  if (!res.ok) {
    status.textContent = res.error || "保存失败";
    toast(res.error || "保存失败", true);
    return;
  }
  CFG.region = res.region || {};
  if (CFG.region.province) $("#region-province").value = CFG.region.province;
  if (CFG.region.district) $("#region-district").value = CFG.region.district;
  renderRegionSummary(CFG.region);
  status.textContent = res.warning || `已保存 · ${CFG.region.label || city}`;
  if (res.weather) renderWeather({ weather: res.weather, text: res.text });
  toast("地区已保存");
}

async function locateRegion() {
  const btn = $("#btn-region-locate");
  const status = $("#region-status");
  btn.disabled = true;
  status.textContent = "正在自动识别位置…";
  const res = await api("/api/region/locate", { method: "POST", body: "{}" });
  btn.disabled = false;
  if (!res.ok) {
    status.textContent = res.error || "识别失败，请手动填写";
    return;
  }
  $("#region-city").value = res.city || "";
  $("#region-province").value = res.province || "";
  $("#region-district").value = res.district || "";
  status.textContent = res.note || "已填好，确认后点「保存地区」";
}

/* 天气开关 / 数据源 / 缓存时长原来跟着右上角「保存设置」落盘，
   那个键现在只在语音模型页出现，这里给天气卡片自己的保存键。
   只提交 weather 这一段，不动地区、也不动别处未保存的输入。 */
async function saveWeatherSettings() {
  const btn = $("#btn-weather-save");
  const status = $("#weather-status");
  if (btn) btn.disabled = true;
  if (status) status.textContent = "正在保存…";
  const weather = {
    enabled: $("#weather-enabled").checked,
    source: weatherSourceValue(),
    ttl_minutes: weatherTtlValue(),
  };
  const ok = await savePatch({ weather }, "天气设置已保存");
  if (btn) btn.disabled = false;
  if (ok) {
    CFG.weather = { ...(CFG.weather || {}), ...weather };
    if (status) status.textContent = "已保存，下次问天气按新设置取数";
  } else if (status) {
    status.textContent = "保存失败";
  }
}

function bindRegion() {
  const save = $("#btn-region-save");
  if (!save || save.dataset.bound) return;
  save.dataset.bound = "1";
  save.onclick = saveRegion;
  $("#btn-region-locate").onclick = locateRegion;
  $("#btn-weather-refresh").onclick = () => loadWeather(true);
  const wsave = $("#btn-weather-save");
  if (wsave) wsave.onclick = saveWeatherSettings;
}

/* ---------------- 保存 / 测试 ---------------- */
/* 顶部「保存设置」只负责语音模型这一页。
   以前它把唤醒词、会话、天气、人设一起打包，别的分页没保存的输入会被顺手写掉。
   现在那些分页各有自己的保存键，顶部按钮不再跨页提交。 */
function collectModelPayload() {
  return { models: { active: activeModel, [activeModel]: collectModel() } };
}

/* 对比服务端配置，判断这次保存是否涉及"模型/音色/人设"切换 */
function detectModelSwitch(payload) {
  const oldActive = (CFG.models && CFG.models.active) || "doubao";
  const newActive = payload.models.active;
  const before = (CFG.models && CFG.models[newActive]) || {};
  const after = payload.models[newActive] || {};
  const oldPersona = String((CFG.persona && CFG.persona.text) || "").trim();
  /* 没带 persona 的 patch（模型页、人设页各走各的）不算改人设 */
  const newPersona = payload.persona
    ? String(payload.persona.text || "").trim()
    : oldPersona;
  return {
    provider: newActive !== oldActive,
    voice: String(after.voice ?? "") !== String(before.voice ?? ""),
    persona: newPersona !== oldPersona,
    from: oldActive,
    to: newActive,
  };
}

async function refreshConfigFromServer() {
  const fresh = await api("/api/bootstrap");
  if (fresh && fresh.config) {
    CFG = fresh.config;
    BOOT = fresh;
    activeModel = CFG.models.active || activeModel;
    renderTabs();
    renderModel();
    renderPersona();
    renderWake();
    renderSession();
    renderRegion();
    renderGreetingStatus(fresh.greeting);
    if (fresh.state) applyState(fresh.state);
    loadQa();
  }
  return fresh;
}

async function saveConfig(payload) {
  const res = await api("/api/config", { method: "POST", body: JSON.stringify(payload) });
  if (res.ok) {
    if (res.state) applyState(res.state);
    await refreshConfigFromServer();
    toast("设置已保存");
  } else {
    toast("保存失败", true);
  }
}

/* 分页保存。
   /api/config 是深合并 patch，只把自己这一段交上去就行 —— 不用再借
   「保存设置」把别处还没保存的输入一起捎走，也不会误触发换模型确认弹窗。 */
async function savePatch(patch, okText = "设置已保存") {
  const res = await api("/api/config", { method: "POST", body: JSON.stringify(patch) });
  if (res.ok) {
    if (res.state) applyState(res.state);
    toast(okText);
    return true;
  }
  toast(res.error || "保存失败", true);
  return false;
}

let pendingSavePayload = null;
/* 这次弹窗只为「人设」而开：文案（标题之外的按钮 / toast）要跟着变，
   别再对着人设说「切换模型」 */
let pendingSwitchPersonaOnly = false;

/* 人设卡里的「保存人设」和右上角「保存设置」走同一条链路——
   同一份 payload、同一套"换模型/换音色/改人设要不要重建会话"的确认弹窗，
   不另开一个只存人设的后门接口。 */
async function saveAllSettings() {
  const payload = collectModelPayload();
  const diff = detectModelSwitch(payload);
  if (diff.provider || diff.voice || diff.persona) {
    // 模型/音色/人设变化 → 弹窗确认，一键自动完成切换全流程
    pendingSavePayload = payload;
    pendingSwitchPersonaOnly = false;
    openSwitchModal(diff);
    return;
  }
  await saveConfig(payload);
}

$("#btn-save").onclick = saveAllSettings;

/* 人设卡只提交人设自己。
   以前这里挂的是 saveAllSettings：点一次「保存人设」，模型 Key、唤醒词、
   会话、天气会跟着一起落盘，别的页面上没保存的输入会被顺手写掉。
   现在单独走 { persona } 这一段；只有真的在对话中、需要重建会话时，
   才复用切换弹窗确认一次。 */
async function savePersona() {
  const area = $("#persona-text");
  const text = area ? area.value.trim() : "";
  const before = String((CFG.persona && CFG.persona.text) || "").trim();
  const payload = { persona: { text } };

  if (text === before) {
    await savePatch(payload, "人设未修改");
    return;
  }
  if (STATE.state !== "live") {
    const ok = await savePatch(payload, "人设已保存");
    if (ok) CFG.persona = { ...(CFG.persona || {}), text };
    return;
  }
  pendingSavePayload = payload;
  pendingSwitchPersonaOnly = true;
  openSwitchModal({ provider: false, voice: false, persona: true, from: activeModel, to: activeModel });
}

const personaSaveBtn = $("#btn-persona-save");
if (personaSaveBtn) personaSaveBtn.onclick = savePersona;

/* 切换耗时预估：先本地秒算一个立刻显示，再用服务端的历史统计覆盖。
   服务端统计存在 data/switch_stats.json，每次真正切换完都会记一条实测。 */
let pendingEstimate = null;
let etaTimer = null;
let etaStart = 0;
let etaBlocking = 0;

function formatSeconds(value) {
  const n = Number(value) || 0;
  if (n < 1) return "不到 1 秒";
  return `${Math.round(n)} 秒`;
}

function localEstimate(diff) {
  const live = STATE.state === "live";
  const changed = diff.provider || diff.voice || diff.persona;
  const parts = [{ label: "保存配置", seconds: 0.4 }];
  if (live && changed) parts.push({ label: "结束当前会话", seconds: 0.6 });
  if ((diff.provider || diff.voice) && CFG.session.greeting_enabled !== false) {
    parts.push({ label: "重新生成欢迎语", seconds: 11 });
  }
  if (live) parts.push({ label: "用新配置重建会话", seconds: 2.4, background: true });
  const total = parts.reduce((sum, p) => sum + p.seconds, 0);
  const blocking = parts.reduce((sum, p) => sum + (p.background ? 0 : p.seconds), 0);
  return { ok: true, seconds: total, blocking, parts, basis: "local" };
}

function setEtaProgress(ratio) {
  const fill = $("#switch-eta-fill");
  if (fill) fill.style.width = `${Math.min(100, Math.max(0, ratio * 100))}%`;
}

function resetEta() {
  clearInterval(etaTimer);
  etaTimer = null;
  etaStart = 0;
  etaBlocking = 0;
  pendingEstimate = null;
  setEtaProgress(0);
  const list = $("#switch-eta-parts");
  if (list) list.innerHTML = "";
  const main = $("#switch-eta-main");
  if (main) main.textContent = "估算中…";
  const sub = $("#switch-eta-sub");
  if (sub) sub.textContent = "正在按历史实测校准…";
  const eta = $("#switch-eta");
  if (eta) eta.classList.remove("done");
}

function applyEstimate(plan) {
  if (!plan || !plan.ok) return;
  pendingEstimate = plan;
  etaBlocking = Number(plan.blocking || plan.seconds || 0);

  const main = $("#switch-eta-main");
  if (main) main.textContent = `约 ${formatSeconds(etaBlocking)}`;

  const extra = [];
  if (plan.basis === "history") extra.push(`按 ${plan.samples} 次实测校准`);
  else if (plan.basis === "default") extra.push("首次切换，用的是经验值");
  if (plan.low && plan.high) {
    extra.push(`区间 ${Math.round(plan.low)}~${Math.round(plan.high)} 秒`);
  }
  /* 总时长里包含"后台重建会话"：那一段不挡弹窗，主数字只报用户要等的部分 */
  const bg = (plan.parts || []).find((p) => p.background);
  if (bg) extra.push(`另加约 ${Math.round(Number(bg.seconds) || 0)} 秒在后台重建会话`);
  const sub = $("#switch-eta-sub");
  if (sub) sub.textContent = extra.join(" · ") || "这段时间别关页面";

  const list = $("#switch-eta-parts");
  if (list) {
    list.innerHTML = (plan.parts || [])
      .map((p) => {
        const secs = Number(p.seconds) || 0;
        return `<li${p.background ? ' class="bg"' : ""}><span>${escapeHtml(p.label)}</span>`
          + `<b>${secs < 1 ? "&lt;1" : Math.round(secs)}s</b></li>`;
      })
      .join("");
  }
  const go = $("#switch-go");
  if (go && !go.disabled) {
    const label = pendingSwitchPersonaOnly ? "保存并生效" : "一键切换";
    go.textContent = `${label}（约 ${formatSeconds(etaBlocking)}）`;
  }
}

function startEtaClock() {
  etaStart = performance.now();
  clearInterval(etaTimer);
  etaTimer = setInterval(() => {
    const elapsed = (performance.now() - etaStart) / 1000;
    setEtaProgress(etaBlocking ? elapsed / etaBlocking : 0.35);
    const main = $("#switch-eta-main");
    if (main) main.textContent = `已用 ${elapsed.toFixed(1)} 秒 · 预计 ${formatSeconds(etaBlocking)}`;
  }, 120);
}

function stopEtaClock(res) {
  clearInterval(etaTimer);
  etaTimer = null;
  const wall = etaStart ? (performance.now() - etaStart) / 1000 : 0;
  /* 服务端给的是"从收到请求到返回"的真实耗时，比前端计时更准（去掉网络抖动） */
  const actual = res && res.elapsed_ms ? res.elapsed_ms / 1000 : wall;
  setEtaProgress(1);
  const main = $("#switch-eta-main");
  if (main) main.textContent = `实际 ${actual.toFixed(1)} 秒 · 预估 ${formatSeconds(etaBlocking)}`;
  const delta = actual - etaBlocking;
  const sub = $("#switch-eta-sub");
  if (sub) {
    if (!etaBlocking) sub.textContent = "已记录这次实测";
    else if (delta > 0.5) sub.textContent = `比预估慢 ${delta.toFixed(1)} 秒，下次会按这次实测校准`;
    else if (delta < -0.5) sub.textContent = `比预估快 ${Math.abs(delta).toFixed(1)} 秒，下次会按这次实测校准`;
    else sub.textContent = "和预估基本一致";
  }
  const eta = $("#switch-eta");
  if (eta) eta.classList.add("done");
}

async function openSwitchModal(diff) {
  pendingSwitchPersonaOnly = Boolean(diff.persona && !diff.provider && !diff.voice);
  const meta = catalogById(diff.to);
  const incoming = ((pendingSavePayload || {}).models || {})[diff.to] || {};
  const voiceName = diff.voice ? voiceLabel(incoming.voice || "") : "";
  $("#switch-title").textContent = diff.provider
    ? `切换到 ${meta ? (meta.short || meta.name) : diff.to}`
    : diff.voice
      ? `切换语音到${voiceName ? " " + voiceName : "新音色"}`
      : "应用新的人设";
  const lines = [];
  if (diff.provider) {
    lines.push(`模型将从「${catalogLabel(diff.from)}」换成「${catalogLabel(diff.to)}」`);
    if (STATE.state === "live") lines.push("正在对话的会话会被结束");
    lines.push("用新模型的音色重新生成欢迎语");
  } else if (diff.voice) {
    lines.push(`音色将从「${voiceLabel((CFG.models[diff.to] || {}).voice || "")}」换成「${voiceName || "新音色"}」`);
    if (STATE.state === "live") lines.push("正在对话的会话会被结束");
    lines.push("用新音色重新生成欢迎语");
  } else {
    lines.push("人设提示词已变更：正在进行的会话会自动重建使其生效");
  }
  if (STATE.enabled) lines.push("语音开着：切换完成后自动用新配置继续对话");
  $("#switch-desc").innerHTML = lines.map((l) => `· ${escapeHtml(l)}`).join("<br>");

  /* 切到不支持唱歌的模型（千问）时，把影响范围说清楚：
     曲库里的歌照放，只有"曲库没有、要让小纤现唱"的才会变成语音说明 */
  const warn = $("#switch-warn");
  if (warn) {
    const blocked = Boolean(diff.provider) && meta && meta.sing === false;
    warn.hidden = !blocked;
    if (blocked) {
      $("#switch-warn-title").textContent = `${meta.short || meta.name} 不支持唱歌`;
      $("#switch-warn-text").textContent =
        "豆包会带旋律直接唱；切过去以后，曲库里有的歌照常播放，只有「曲库没有、要让小纤现唱」的歌会改成语音说明。想保留唱歌能力就留在豆包。";
    }
  }

  const steps = $("#switch-steps");
  steps.hidden = true;
  steps.innerHTML = "";
  const go = $("#switch-go");
  go.disabled = false;
  go.textContent = pendingSwitchPersonaOnly ? "保存并生效" : "一键切换";
  $("#switch-mask").hidden = false;

  /* 先本地立刻给一个数字（不让人对着"估算中"等网络），再拉服务端校准 */
  resetEta();
  applyEstimate(localEstimate(diff));
  const plan = await api("/api/models/estimate", {
    method: "POST",
    body: JSON.stringify(pendingSavePayload),
  });
  if (plan && plan.ok && !$("#switch-mask").hidden) {
    applyEstimate(plan);
  } else if (plan && !plan.ok && !$("#switch-mask").hidden) {
    const sub = $("#switch-eta-sub");
    if (sub) sub.textContent = "服务端估算不可用，按经验值显示";
  }
}

function catalogLabel(id) {
  const m = catalogById(id);
  return m ? (m.short || m.name) : (id || "—");
}

/* 音色 ID → 界面上的名字（Vivi / 云舟 …），查不到就原样返回 */
function voiceLabel(value) {
  if (!value) return "";
  for (const m of CATALOG) {
    const p = (m.params || []).find((x) => x.type === "voices");
    const hit = p && (p.options || []).find((o) => o.value === value);
    if (hit) return hit.label;
  }
  return value;
}

async function runSwitchFlow() {
  if (!pendingSavePayload) return;
  const btn = $("#switch-go");
  const steps = $("#switch-steps");
  btn.disabled = true;
  btn.textContent = "切换中…";
  steps.hidden = false;
  steps.innerHTML = `<div class="step running">${pendingSwitchPersonaOnly ? "正在保存人设…" : "正在执行切换流程，请稍候…"}</div>`;
  startEtaClock();
  const res = await api("/api/models/apply", {
    method: "POST",
    body: JSON.stringify(pendingSavePayload),
  });
  if (res.ok) {
    stopEtaClock(res);
    steps.innerHTML = (res.steps || [])
      .map((s) => `<div class="step done">${escapeHtml(s)}</div>`)
      .join("");
    btn.textContent = "完成";
    await refreshConfigFromServer();
    toast(pendingSwitchPersonaOnly ? "人设已保存并生效" : "切换完成，新模型已生效");
    setTimeout(() => {
      $("#switch-mask").hidden = true;
    }, 2200);
  } else {
    clearInterval(etaTimer);
    etaTimer = null;
    const main = $("#switch-eta-main");
    if (main) main.textContent = "切换失败";
    steps.innerHTML = `<div class="step fail">${escapeHtml(res.error || "切换失败，请重试")}</div>`;
    btn.textContent = "重试切换";
    toast(res.error || "切换失败", true);
  }
  btn.disabled = false;
  pendingSavePayload = null;
}

$("#switch-cancel").onclick = () => {
  $("#switch-mask").hidden = true;
  clearInterval(etaTimer);
  etaTimer = null;
  pendingSavePayload = null;
};
$("#switch-go").onclick = runSwitchFlow;

$("#btn-test").onclick = async () => {
  const box = $("#test-result");
  box.hidden = false;
  box.className = "test-result";
  box.textContent = "正在建立 WebSocket 会话…";
  const res = await api("/api/test", {
    method: "POST",
    body: JSON.stringify({ provider: activeModel, model: collectModel() }),
  });
  if (res.ok) {
    box.className = "test-result ok";
    box.textContent = `连接成功 · 握手 ${res.ms} ms · ${res.detail}`;
  } else {
    box.className = "test-result bad";
    box.textContent = `连接失败（${res.ms || 0} ms）：${res.error}`;
  }
};

$("#btn-wake-test").onclick = async () => {
  const box = $("#wake-status");
  const btn = $("#btn-wake-test");
  commitWakeInput();
  if (!wakeWords.length) {
    toast("请先添加至少一个唤醒词", true);
    return;
  }
  box.textContent = "保存并编译中…";
  btn.disabled = true;
  const res = await api("/api/wake/test", {
    method: "POST",
    body: JSON.stringify({
      enabled: true,
      words: wakeWords.slice(),
      threshold: clampWakeThreshold($("#wake-threshold").value),
      score: CFG.wake.score ?? 1.5,
    }),
  });
  btn.disabled = false;
  if (res.ok) {
    CFG.wake.words = res.words || [];
    CFG.wake.threshold = clampWakeThreshold($("#wake-threshold").value);
    box.textContent = `生效中：${(res.words || []).join(" / ")}`;
    toast("唤醒词已保存并生效，无需刷新页面");
  } else if (res.saved) {
    /* 词表在编译之前就落盘了：引擎没加载成功是"没生效"，不是"没保存" */
    box.textContent = `已保存，但没生效：${res.error || "引擎没加载成功"}`;
    toast("唤醒词已保存，但引擎没加载成功", true);
  } else {
    box.textContent = `失败：${res.error || "未知错误"}`;
    toast(res.error || "唤醒词保存失败", true);
  }
};

$("#btn-greeting-synth").onclick = async () => {
  const btn = $("#btn-greeting-synth");
  const box = $("#greeting-status");
  const text = $("#greeting-text").value.trim();
  if (!text) {
    toast("请先填写欢迎语文本", true);
    return;
  }
  btn.disabled = true;
  box.textContent = "正在合成（约 10~20 秒）…";
  /* 这个键叫「保存并生成」，那就把同一张卡片里的开关一起存了，
     别让「欢迎语开着还是关着」变成必须回语音模型页才能保存的设置。 */
  const enabled = $("#greeting-enabled").checked;
  const res = await api("/api/greeting/synth", {
    method: "POST",
    body: JSON.stringify({ text, enabled }),
  });
  btn.disabled = false;
  if (res.ok) {
    box.textContent = `已就绪 · ${res.meta.duration_s}s（${catalogLabel(res.meta.provider)} / ${voiceLabel(res.meta.voice)}）`;
    CFG.session.greeting_text = text;
    CFG.session.greeting_enabled = enabled;
    toast("欢迎语已保存并生成，下次唤醒即刻播放");
  } else {
    /* 文本（和开关）在合成之前就已经落盘：合成失败不等于没保存，
       这里要把两种结果分开说，别让人以为白改了一次 */
    if (res.saved) {
      CFG.session.greeting_text = text;
      CFG.session.greeting_enabled = enabled;
    }
    const why = /API Key/i.test(res.error || "")
      ? "没配 API Key"
      : "下次唤醒会现场合成";
    box.textContent = res.saved
      ? `文本已保存，语音没生成（${why}）`
      : "没保存：请检查文本或 API Key";
    toast(res.error || (res.saved ? "文本已保存，语音生成失败" : "保存失败"), true);
  }
};

/* 会话行为（本机播放 / 表情联动 / 静默收起）原来也搭右上角「保存设置」，
   现在那个键只在语音模型页出现，这里给这一块自己的保存键。 */
$("#btn-session-save").onclick = async () => {
  const btn = $("#btn-session-save");
  const box = $("#session-status");
  if (btn) btn.disabled = true;
  if (box) box.textContent = "正在保存…";
  const session = {
    pc_playback: $("#pc-playback").checked,
    auto_face: $("#auto-face").checked,
    idle_timeout_s: Number($("#idle-timeout").value),
  };
  const ok = await savePatch({ session }, "会话设置已保存");
  if (btn) btn.disabled = false;
  if (ok) {
    CFG.session = { ...(CFG.session || {}), ...session };
    if (box) box.textContent = "已生效";
  } else if (box) {
    box.textContent = "保存失败";
  }
};

/* ---------------- 业务问答资料（QA） ---------------- */
let qaDocs = [];
let qaPollTimer = null;

async function loadQa() {
  const res = await api("/api/qa/list");
  if (res && res.ok) {
    renderQa(res.docs || [], res.stats || {});
  }
}

function qaStatusBadge(doc) {
  if (doc.status === "ready") {
    if (doc.edited) {
      const when = escapeHtml(doc.edited_at || "");
      return `<span class="qa-badge ok" title="手工修改于 ${when}">要点已编辑</span>`;
    }
    return `<span class="qa-badge ok">要点已生成</span>`;
  }
  if (doc.status === "pending") return `<span class="qa-badge wait">提炼要点中…</span>`;
  if (doc.status === "failed") {
    const msg = escapeHtml(doc.error || "失败");
    return `<span class="qa-badge bad" title="${msg}">提炼失败</span>`;
  }
  return `<span class="qa-badge">未提炼</span>`;
}

function renderQa(docs, stats) {
  qaDocs = docs || [];
  const statsEl = $("#qa-stats");
  if (statsEl) {
    /* 文档用「份」这个通用量词，不再用「篇」——这里不只放文章，
       PDF 手册、docx 流程都算一份资料。 */
    statsEl.textContent =
      `共 ${stats.total || 0} 份文档 · ${stats.enabled || 0} 份参与回答`;
  }
  const list = $("#qa-list");
  if (!list) return;
  if (!qaDocs.length) {
    list.innerHTML = `<div class="qa-empty">还没有上传资料。上传文档后，机器人回答相关提问时会参考其中的要点</div>`;
    return;
  }
  list.innerHTML = "";
  qaDocs.forEach((doc) => {
    const item = document.createElement("div");
    item.className = "qa-item";
    const summary = doc.summary || (doc.status === "failed" ? doc.error || "" : "");
    item.innerHTML = `
      <div class="qa-head">
        <span class="qa-name" title="${escapeHtml(doc.name)}">${escapeHtml(doc.name)}</span>
        ${qaStatusBadge(doc)}
        <label class="switch" title="${doc.enabled ? "参与回答" : "已停用"}">
          <input type="checkbox" ${doc.enabled ? "checked" : ""} />
          <span></span>
        </label>
        <button class="mini-btn" data-act="resummarize" type="button">重新整理</button>
        <button class="mini-btn" data-act="delete" type="button">删除</button>
      </div>
      ${summary ? `<div class="qa-summary">${escapeHtml(summary)}</div>` : ""}
      ${doc.summary ? `
        <div class="qa-summary-foot">
          <button class="mini-btn" data-act="edit-summary" type="button">编辑要点</button>
        </div>
        <div class="qa-editor" hidden>
          <textarea class="qa-editor-input" spellcheck="false" aria-label="编辑文档要点"></textarea>
          <div class="qa-editor-foot">
            <span class="mini">最多 2400 字，保存后立即参与回答</span>
            <button class="btn ghost small" data-act="cancel-summary" type="button">取消</button>
            <button class="btn small" data-act="save-summary" type="button">保存要点</button>
          </div>
        </div>` : ""}
    `;
    item.querySelector(".switch input").onchange = async (e) => {
      const res = await api(`/api/qa/${doc.id}/toggle`, {
        method: "POST",
        body: JSON.stringify({ enabled: e.target.checked }),
      });
      if (res.ok) toast(res.doc.enabled ? "已启用，回答时会参考该文档" : "已停用");
      else toast(res.error || "操作失败", true);
      loadQa();
    };
    item.querySelector('[data-act="resummarize"]').onclick = async () => {
      const res = await api(`/api/qa/${doc.id}/resummarize`, { method: "POST" });
      if (res.ok) {
        toast("正在重新提炼要点…");
        doc.status = "pending";
        renderQa(qaDocs, currentQaStats());
        pollQa();
      } else toast(res.error || "操作失败", true);
    };
    item.querySelector('[data-act="delete"]').onclick = async () => {
      if (!confirm(`删除「${doc.name}」？要点也会一并删除。`)) return;
      const res = await api(`/api/qa/${doc.id}`, { method: "DELETE" });
      if (res.ok) {
        toast("已删除");
        loadQa();
      } else toast(res.error || "删除失败", true);
    };
    const editBtn = item.querySelector('[data-act="edit-summary"]');
    if (editBtn) {
      const editor = item.querySelector(".qa-editor");
      const input = item.querySelector(".qa-editor-input");
      const summaryEl = item.querySelector(".qa-summary");
      editBtn.onclick = () => {
        input.value = doc.summary || "";
        editor.hidden = false;
        if (summaryEl) summaryEl.hidden = true;
        editBtn.hidden = true;
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
      };
      item.querySelector('[data-act="cancel-summary"]').onclick = () => {
        editor.hidden = true;
        if (summaryEl) summaryEl.hidden = false;
        editBtn.hidden = false;
      };
      item.querySelector('[data-act="save-summary"]').onclick = async (e) => {
        const btn = e.currentTarget;
        const text = input.value.trim();
        if (!text) {
          toast("要点不能为空", true);
          input.focus();
          return;
        }
        btn.disabled = true;
        btn.textContent = "保存中…";
        const res = await api(`/api/qa/${doc.id}/summary`, {
          method: "POST",
          body: JSON.stringify({ summary: text }),
        });
        btn.disabled = false;
        btn.textContent = "保存要点";
        if (!res.ok) {
          toast(res.error || "保存失败", true);
          return;
        }
        toast("要点已保存，回答会按新内容组织");
        loadQa();
      };
    }
    list.appendChild(item);
  });
}

function currentQaStats() {
  return {
    total: qaDocs.length,
    enabled: qaDocs.filter((d) => d.enabled).length,
    ready: qaDocs.filter((d) => d.status === "ready").length,
  };
}

/* 要点提炼在后台进行：轮询直到没有 pending 的文档 */
function pollQa() {
  if (qaPollTimer) clearTimeout(qaPollTimer);
  const tick = async () => {
    const res = await api("/api/qa/list");
    if (res && res.ok) {
      renderQa(res.docs || [], res.stats || {});
      if ((res.docs || []).some((d) => d.status === "pending")) {
        qaPollTimer = setTimeout(tick, 2500);
      }
    }
  };
  qaPollTimer = setTimeout(tick, 2000);
}

$("#btn-qa-upload").onclick = () => $("#qa-file").click();

/* 要点提炼固定用千问的 Key，这里直接把人送到「语音模型 → 千问」，
   省得自己找。只切页 + 聚焦，不代替用户保存。
   提示语用书面表述，「本页」指跳转后看到的这一页，不用口语化的指代说法。 */
$("#btn-qa-goto-key").onclick = () => {
  activateConfigTab("model");
  activeModel = "qwen";
  renderTabs();
  renderModel();
  const input = $('#model-fields input[data-key="api_key"]');
  if (input) {
    const field = input.closest(".field");
    input.scrollIntoView({ block: "center", behavior: "smooth" });
    input.focus({ preventScroll: true });
    if (field) {
      field.classList.add("is-target");
      setTimeout(() => field.classList.remove("is-target"), 1600);
    }
  }
  toast("请在本页填写千问 API Key；语音对话与文档要点提炼共用该 Key。");
};

$("#qa-file").onchange = async (e) => {
  const files = Array.from(e.target.files || []);
  e.target.value = "";
  if (!files.length) return;
  for (const f of files) {
    if (f.size > 5 * 1024 * 1024) {
      toast(`${f.name} 超过 5MB 上限`, true);
      continue;
    }
    toast(`正在上传 ${f.name}…`);
    const res = await fetch(`/api/qa/upload?name=${encodeURIComponent(f.name)}`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/octet-stream" },
      body: await f.arrayBuffer(),
    })
      .then((r) => r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` })));
    if (res.ok) {
      toast(`${f.name} 已上传，正在提炼要点`);
    } else {
      toast(`${f.name}：${res.error || "上传失败"}`, true);
    }
  }
  await loadQa();
  pollQa();
};

/* ---------------- 音乐库 ---------------- */
let musicTracks = [];
let musicPayload = null;
let musicQuery = "";
let musicState = { playing: false };
let musicUploadTimer = null;
let editingTrackId = "";

const MUSIC_SOURCE_LABEL = { library: "曲库", "model-sing": "小纤演唱" };

function fmtMusicTime(sec) {
  const total = Math.max(0, Math.round(Number(sec) || 0));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

async function loadMusic() {
  const res = await api("/api/music/list");
  if (res && res.ok) renderMusic(res);
}

function renderMusic(payload) {
  musicPayload = payload;
  musicTracks = payload.tracks || [];
  const stats = payload.stats || {};
  /* 存储位置只在填写框里出现一次，不再用 chip / "当前已保存"重复展示 */
  /* 填写框显示绝对路径（配置里仍然存 data/music 这种相对形式），
     用户能把这段路径直接粘到资源管理器里核对文件在哪。 */
  const dir = stats.dir_abs || stats.dir || "";
  const dirInput = $("#music-dir");
  if (dirInput && document.activeElement !== dirInput) dirInput.value = dir;
  const line = $("#music-stats");
  if (line) {
    line.textContent =
      `${stats.count || 0} 首 · ${stats.total_mb || 0} MB` +
      (stats.missing ? ` · ${stats.missing} 个文件缺失` : "");
  }
  const formats = $("#music-formats");
  if (formats && payload.limits) {
    formats.textContent = `${(payload.limits.formats || "").replace(/ \/ /g, " · ")}　单文件 ≤ ${payload.limits.max_mb} MB`;
  }
  renderDanceSelect();
  renderTrackList();
  if (payload.state) applyMusicState(payload.state);
}

/* 跳舞配乐：下拉里列曲库曲目，选中即保存。
   已保存的曲目被删除时回退到"不配音乐"，服务端配置下次保存时同步。 */
function renderDanceSelect() {
  const sel = $("#music-dance-track");
  if (!sel) return;
  const saved = String((CFG.actions && CFG.actions.dance_music_id) || "");
  sel.innerHTML =
    `<option value="">不配音乐</option>` +
    musicTracks
      .filter((t) => t.exists)
      .map((t) => `<option value="${escapeHtml(t.id)}">${escapeHtml(t.title || t.file || t.id)}</option>`)
      .join("");
  const hit = musicTracks.some((t) => t.id === saved && t.exists);
  sel.value = hit ? saved : "";
  const chip = $("#music-dance-chip");
  if (chip) {
    const cur = musicTracks.find((t) => t.id === sel.value);
    chip.textContent = cur ? `《${cur.title}》` : "未设置";
    chip.className = "music-chip " + (cur ? "ok" : "");
    chip.title = cur ? (cur.artist ? `${cur.title} · ${cur.artist}` : cur.title) : "";
  }
}

$("#music-dance-track").onchange = async (event) => {
  const trackId = event.target.value;
  const res = await api("/api/actions/dance-music", {
    method: "POST",
    body: JSON.stringify({ track_id: trackId }),
  });
  if (!res.ok) {
    toast(res.error || "保存失败", true);
    renderDanceSelect();
    return;
  }
  if (CFG.actions) CFG.actions.dance_music_id = res.track_id || "";
  toast(res.track_id ? `跳舞配乐已保存：${res.title}` : "跳舞配乐已关闭");
  renderDanceSelect();
};

function renderTrackList() {
  const list = $("#music-list");
  if (!list) return;
  const keyword = musicQuery.trim().toLowerCase();
  const tracks = musicTracks.filter((t) => {
    if (!keyword) return true;
    /* 别名已下线，搜索只看歌名 / 歌手 / 文件名 */
    const bag = [t.title, t.artist, t.file]
      .filter(Boolean).join(" ").toLowerCase();
    return bag.includes(keyword);
  });
  if (!tracks.length) {
    list.innerHTML = musicTracks.length
      ? `<div class="m-empty">没有匹配「${escapeHtml(musicQuery)}」的曲目</div>`
      : `<div class="m-empty"><b>还没有曲目</b><br />把音频拖进上面的框，或者把已有歌曲的文件夹设成存储位置，再点「扫描导入」</div>`;
    return;
  }
  list.innerHTML = "";
  tracks.forEach((track) => list.appendChild(trackRow(track)));
  applyMusicState(musicState);
}

function trackRow(track) {
  const el = document.createElement("div");
  el.className = "mtrack" + (track.exists ? "" : " missing");
  el.dataset.id = track.id;
  const initial = (track.title || track.file || "♪").trim().slice(0, 1);
  const meta = [
    track.artist || "",
    track.duration_text || "",
    `${track.size_mb ?? 0} MB`,
    (track.fmt || "").toUpperCase(),
  ].filter(Boolean).join(" · ");
  el.innerHTML = `
    <span class="mcover tone-${track.tone ?? 0}">${escapeHtml(initial)}</span>
    <div class="mmeta">
      <b title="${escapeHtml(track.title || track.file)}">${escapeHtml(track.title || track.file)}</b>
      <span>${escapeHtml(meta)}${track.exists ? "" : " · 文件缺失"}</span>
    </div>
    <div class="mfacts">
      <b>${track.plays ? track.plays + " 次" : "未播放"}</b>
      <span>${escapeHtml((track.last_played || track.added || "").slice(5, 16))}</span>
    </div>
    <div class="mops">
      <button class="mini-btn" data-act="play" type="button">试听</button>
      <button class="mini-btn" data-act="edit" type="button">编辑</button>
      <button class="mini-btn danger" data-act="delete" type="button">删除</button>
    </div>`;
  el.querySelector('[data-act="play"]').onclick = () => toggleTrack(track);
  el.querySelector('[data-act="edit"]').onclick = () => openTrackEdit(track);
  el.querySelector('[data-act="delete"]').onclick = () => deleteTrack(track);
  return el;
}

async function toggleTrack(track) {
  if (musicState.playing && musicState.id === track.id) {
    const res = await api("/api/music/stop", { method: "POST" });
    if (res.ok) toast("已停止播放");
    applyMusicState(res.state || {});
    return;
  }
  toast(`正在播放《${track.title}》…`);
  const res = await api("/api/music/play", {
    method: "POST",
    body: JSON.stringify({ id: track.id }),
  });
  if (!res.ok) {
    toast(res.error || "播放失败", true);
    return;
  }
  applyMusicState(res.state || {});
}

async function deleteTrack(track) {
  if (!confirm(`删除《${track.title}》？原文件也会一并删除，无法恢复。`)) return;
  if (musicState.playing && musicState.id === track.id) {
    await api("/api/music/stop", { method: "POST" });
  }
  const res = await api(`/api/music/track/${track.id}`, { method: "DELETE" });
  if (!res.ok) {
    toast(res.error || "删除失败", true);
    return;
  }
  toast("已删除");
  renderMusic(res);
}

function openTrackEdit(track) {
  editingTrackId = track.id;
  $("#me-title").value = track.title || "";
  $("#me-artist").value = track.artist || "";
  $("#music-edit-mask").hidden = false;
  setTimeout(() => $("#me-title").focus(), 60);
}

function closeTrackEdit() {
  $("#music-edit-mask").hidden = true;
  editingTrackId = "";
}

/* 正在播放：底部条 + 列表里那行的按钮文案 */
function applyMusicState(state) {
  musicState = state && state.playing ? state : { playing: false };
  const bar = $("#musicbar");
  if (!bar) return;
  const on = Boolean(musicState.playing);
  bar.hidden = !on;
  document.body.classList.toggle("music-on", on);
  if (on) {
    $("#mb-title").textContent = state.title || "—";
    $("#mb-sub").textContent = [MUSIC_SOURCE_LABEL[state.source] || "播放", state.artist]
      .filter(Boolean).join(" · ");
    const pct = state.duration ? Math.min(100, (state.position / state.duration) * 100) : 0;
    $("#mb-fill").style.width = pct.toFixed(1) + "%";
    $("#mb-time").textContent = `${fmtMusicTime(state.position)} / ${fmtMusicTime(state.duration)}`;
  }
  $$("#music-list .mtrack").forEach((row) => {
    const live = on && row.dataset.id === state.id;
    row.classList.toggle("is-playing", live);
    const btn = row.querySelector('[data-act="play"]');
    if (btn) btn.textContent = live ? "停止" : "试听";
  });
}

/* ---- 上传 ---- */
function showUploadRow(file) {
  const box = $("#music-uploads");
  box.hidden = false;
  const row = document.createElement("div");
  row.className = "up-row";
  row.innerHTML = `
    <span class="up-name" title="${escapeHtml(file.name)}">${escapeHtml(file.name)}</span>
    <span class="up-bar"><i></i></span>
    <span class="up-state">0%</span>`;
  box.appendChild(row);
  return row;
}

function uploadOne(file) {
  return new Promise((resolve) => {
    const row = showUploadRow(file);
    const fill = row.querySelector(".up-bar i");
    const state = row.querySelector(".up-state");
    const name = row.querySelector(".up-name");
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/music/upload?name=${encodeURIComponent(file.name)}`);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (event) => {
      if (!event.lengthComputable) return;
      const pct = Math.min(100, Math.round((event.loaded / event.total) * 100));
      fill.style.width = pct + "%";
      state.textContent = pct >= 100 ? "校验中…" : pct + "%";
    };
    xhr.onload = () => {
      let res = {};
      try {
        res = JSON.parse(xhr.responseText || "{}");
      } catch {
        res = { ok: false, error: `HTTP ${xhr.status}` };
      }
      if (res.ok) {
        row.classList.add("ok");
        fill.style.width = "100%";
        state.textContent = "已入库";
      } else {
        row.classList.add("bad");
        fill.style.width = "100%";
        state.textContent = "失败";
        name.textContent = `${file.name} · ${res.error || "上传失败"}`;
      }
      resolve(res);
    };
    xhr.onerror = () => {
      row.classList.add("bad");
      state.textContent = "网络错误";
      resolve({ ok: false, error: "网络错误，上传中断" });
    };
    xhr.send(file);
  });
}

async function uploadMusicFiles(files) {
  const list = Array.from(files || []);
  if (!list.length) return;
  const limit = (musicPayload && musicPayload.limits && musicPayload.limits.max_mb) || 40;
  let ok = 0;
  let bad = 0;
  for (const file of list) {
    if (file.size > limit * 1024 * 1024) {
      toast(`${file.name} 超过 ${limit} MB 上限`, true);
      bad += 1;
      continue;
    }
    const res = await uploadOne(file);
    if (res.ok) ok += 1;
    else {
      bad += 1;
      toast(`${file.name}：${res.error || "上传失败"}`, true);
    }
  }
  await loadMusic();
  if (ok) toast(`已入库 ${ok} 首${bad ? `，${bad} 首失败` : ""}`, bad > 0);
  clearTimeout(musicUploadTimer);
  musicUploadTimer = setTimeout(() => {
    const box = $("#music-uploads");
    if (box && !box.querySelector(".up-row.bad")) {
      box.hidden = true;
      box.innerHTML = "";
    }
  }, 4800);
}

$("#btn-music-upload").onclick = (event) => {
  event.stopPropagation();
  $("#music-file").click();
};

$("#music-file").onchange = (event) => {
  // 先拷贝成普通数组再清 input：FileList 是活动引用，直接 event.target.value = ""
  // 会把它一并清空，uploadMusicFiles 收到空列表就静默返回——这就是
  // "上传 mp3 点了没反应"的根源（QA 上传一直是 Array.from 拷贝，所以没踩坑）
  const files = Array.from(event.target.files || []);
  event.target.value = "";
  uploadMusicFiles(files);
};

const musicDrop = $("#music-drop");
if (musicDrop) {
  musicDrop.onclick = () => $("#music-file").click();
  musicDrop.onkeydown = (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      $("#music-file").click();
    }
  };
  ["dragenter", "dragover"].forEach((name) => {
    musicDrop.addEventListener(name, (event) => {
      event.preventDefault();
      musicDrop.classList.add("over");
    });
  });
  ["dragleave", "dragend"].forEach((name) => {
    musicDrop.addEventListener(name, () => musicDrop.classList.remove("over"));
  });
  musicDrop.addEventListener("drop", (event) => {
    event.preventDefault();
    musicDrop.classList.remove("over");
    uploadMusicFiles(event.dataTransfer && event.dataTransfer.files);
  });
}
/* 拖到页面别处时别让浏览器直接打开音频文件 */
["dragover", "drop"].forEach((name) => {
  document.addEventListener(name, (event) => {
    if (musicDrop && musicDrop.contains(event.target)) return;
    event.preventDefault();
  });
});

$("#music-search").oninput = (event) => {
  musicQuery = event.target.value || "";
  renderTrackList();
};

/* 系统文件夹选择器 —— 浏览器拿不到绝对路径，只能由本机进程弹窗。
   选中只回填输入框，真正切换仍由「保存并搬移」执行，选错还能改。 */
$("#btn-music-dir-pick").onclick = async () => {
  const btn = $("#btn-music-dir-pick");
  const label = btn.innerHTML;
  btn.disabled = true;
  btn.textContent = "选择中…";
  const res = await api("/api/music/pick-dir", { method: "POST", body: "{}" });
  btn.disabled = false;
  btn.innerHTML = label;
  if (!res.ok) {
    toast(res.error || "无法打开文件夹选择窗口", true);
    return;
  }
  if (!res.path) return;          /* 取消：保留原值，不弹提示 */
  $("#music-dir").value = res.path;
  $("#music-dir").focus();
};

$("#btn-music-dir").onclick = async () => {
  const dir = $("#music-dir").value.trim();
  const count = musicTracks.length;
  if (count && !confirm(`保存后会把现有 ${count} 首曲目一起搬到新目录，继续？`)) return;
  const btn = $("#btn-music-dir");
  btn.disabled = true;
  btn.textContent = "搬移中…";
  const res = await api("/api/music/dir", {
    method: "POST",
    body: JSON.stringify({ dir, move: true }),
  });
  btn.disabled = false;
  btn.textContent = "保存并搬移";
  if (!res.ok) {
    toast(res.error || "目录切换失败", true);
    return;
  }
  toast(`目录已切换，搬移 ${res.moved ?? 0} 首`);
  renderMusic(res);
};

$("#btn-music-dir-reset").onclick = async () => {
  if (!confirm("恢复到默认目录？已有曲目会被搬回去。")) return;
  const res = await api("/api/music/dir", {
    method: "POST",
    body: JSON.stringify({ dir: "", move: true }),
  });
  if (!res.ok) {
    toast(res.error || "恢复失败", true);
    return;
  }
  toast("已恢复默认目录");
  renderMusic(res);
};

$("#btn-music-scan").onclick = async () => {
  const btn = $("#btn-music-scan");
  btn.disabled = true;
  btn.textContent = "扫描中…";
  const res = await api("/api/music/scan", { method: "POST" });
  btn.disabled = false;
  btn.textContent = "扫描导入";
  if (!res.ok) {
    toast(res.error || "扫描失败", true);
    return;
  }
  const added = (res.added || []).length;
  const skipped = (res.skipped || []).length;
  toast(added ? `导入 ${added} 首${skipped ? `，${skipped} 个跳过` : ""}` : "没有发现新的音频文件", !added && skipped > 0);
  renderMusic(res);
};

$("#mb-stop").onclick = async () => {
  const res = await api("/api/music/stop", { method: "POST" });
  applyMusicState((res && res.state) || {});
  if (res && res.ok) toast("已停止");
};

$("#me-cancel").onclick = closeTrackEdit;
$("#music-edit-mask").onclick = (event) => {
  if (event.target.id === "music-edit-mask") closeTrackEdit();
};
$("#me-save").onclick = async () => {
  if (!editingTrackId) return;
  const res = await api(`/api/music/track/${editingTrackId}`, {
    method: "POST",
    body: JSON.stringify({
      title: $("#me-title").value.trim(),
      artist: $("#me-artist").value.trim(),
    }),
  });
  if (!res.ok) {
    toast(res.error || "保存失败", true);
    return;
  }
  closeTrackEdit();
  toast("曲目信息已更新");
  renderMusic(res);
};

/* ---------------- 启停 ---------------- */
$("#btn-power").onclick = async () => {
  const btn = $("#btn-power");
  btn.disabled = true;
  const path = STATE.enabled ? "/api/voice/stop" : "/api/voice/start";
  const res = await api(path, { method: "POST" });
  btn.disabled = false;
  if (res.ok) {
    // 接口直接带回最新状态，立即刷新界面，不依赖 WebSocket 推送
    if (res.state) applyState(res.state);
    else refreshState();
  } else {
    toast(res.error || "操作失败", true);
    refreshState();
  }
};

/* 免唤醒开关：顶栏和「唤醒与欢迎语」里是同一个开关，点了立即生效 */
async function setHandsFree(on) {
  const top = $("#btn-handsfree");
  const pane = $("#wake-handsfree");
  if (top) top.disabled = true;
  if (pane) pane.disabled = true;
  const res = await api("/api/voice/hands-free", {
    method: "POST",
    body: JSON.stringify({ on: Boolean(on) }),
  });
  if (top) top.disabled = false;
  if (pane) pane.disabled = false;
  if (!res.ok) {
    toast(res.error || "切换失败", true);
    syncHandsFree();
    return;
  }
  if (res.config) CFG = res.config;
  if (res.state) applyState(res.state);
  /* 只同步这个开关本身：别调 renderWake()，否则会拿服务端的词表重建标签，
     把用户还没保存的唤醒词改动一起抹掉 */
  syncHandsFree();
  const step = (res.steps || [])[0];
  toast(on ? `已开启免唤醒${step ? " · " + step : ""}` : `已关闭免唤醒${step ? " · " + step : ""}`);
}

function syncHandsFree() {
  const on = Boolean(STATE && STATE.hands_free);
  const top = $("#btn-handsfree");
  if (top) {
    top.classList.toggle("on", on);
    top.setAttribute("aria-pressed", on ? "true" : "false");
  }
  const pane = $("#wake-handsfree");
  if (pane) pane.checked = on;
}

$("#btn-handsfree").onclick = () => setHandsFree(!(STATE && STATE.hands_free));
$("#wake-handsfree").onchange = (e) => setHandsFree(e.target.checked);
$("#btn-interrupt").onclick = () => api("/api/interrupt", { method: "POST" });
$("#btn-clear").onclick = () => {
  $("#chat").innerHTML = "";
  pendingUser = null;
  pendingAssistant = null;
};

/* ---------------- WebSocket 状态通道 ---------------- */
function connectConsole() {
  if (consoleWS && consoleWS.readyState <= 1) return;   // 已经在连着，别重复开
  const proto = location.protocol === "https:" ? "wss" : "ws";
  // 令牌不进 URL：浏览器会自动带上同源的登录 Cookie
  const ws = new WebSocket(`${proto}://${location.host}/ws/console`);
  consoleWS = ws;

  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.t === "state") applyState(msg.data);
    else if (msg.t === "wave") applyWave(msg.data);
    else if (msg.t === "log") pushLog(msg.data);
    else if (msg.t === "asr") applyAsr(msg.data);
    else if (msg.t === "speaking") setSpeaking(msg.data.on);
    else if (msg.t === "wake") toast(`唤醒命中：${msg.data.word}`);
    else if (msg.t === "vad") {
      if (msg.data.event === "speech_started") finalizeBubbles();
      else if (msg.data.event === "turn_done") {
        // 一轮结束：下一条回复要开新气泡
        pendingUser = null;
        pendingAssistant = null;
      }
    }
    else if (msg.t === "error") toast(msg.data.message, true);
    else if (msg.t === "pcm" && $("#pc-playback").checked) playPcm(msg.data);
  };

  ws.onclose = (event) => {
    consoleWS = null;
    if (event.code === 4003) {
      showLogin("会话已失效，请重新登录");
      return;
    }
    setTimeout(() => {
      if (authed) connectConsole();
    }, 1500);
  };
}

/* ---------------- 当前连接机器人 ---------------- */
/* 状态来源是服务端快照里的 robots 段：list 里既好在线的也有离线的（见过的），
   active 表示它正拿着通道。界面只做三件事：说清现在谁在应答、让用户换人、
   换人前把"会断掉上一台"讲明白。 */
function robotStateText(item) {
  if (item.active) return "当前 · 正在响应";
  if (item.online) return item.ready === false ? "已连接 · 正在识别" : "在线 · 待接入";
  return "离线";
}

function renderRobots() {
  const box = $("#robot-list");
  if (!box) return;
  const data = (STATE && STATE.robots) || {};
  const list = data.list || [];
  const chip = $("#robot-pick-chip");
  if (chip) {
    if (!data.picked) {
      chip.className = "link-chip";
      chip.textContent = "未选择";
    } else if (data.current_online) {
      chip.className = "link-chip on";
      chip.textContent = "已连接";
    } else {
      chip.className = "link-chip bad";
      chip.textContent = "当前机器人离线";
    }
  }
  const hint = $("#robot-pick-hint");
  if (hint && data.hint) hint.textContent = data.hint;

  if (!list.length) {
    box.innerHTML = `<p class="robot-empty">当前没有已连接的机器人。请启动机器人，并确认其语音代理已连接本控制台</p>`;
    return;
  }

  box.innerHTML = list
    .map((item) => {
      const name = escapeHtml(item.name || "机器人");
      const meta = [
        item.ip ? escapeHtml(item.ip) : "",
        item.version ? `v${escapeHtml(item.version)}` : "",
        !item.online && item.last_seen ? `最后在线 ${escapeHtml(item.last_seen)}` : "",
      ]
        .filter(Boolean)
        .join(" · ");
      const cls = ["robot-item"];
      if (item.active) cls.push("is-on");
      if (!item.online) cls.push("is-off");
      if (item.key === data.current) cls.push("is-picked");
      const badgeCls = item.active ? "on" : item.online ? "wait" : "off";
      // 当前这台不需要"切到自己"的按钮，少一个会让人误以为要再点一次的按钮
      const btn = item.active
        ? ""
        : `<button class="btn small" type="button" data-act="pick">切换到这台</button>`;
      return `
        <div class="${cls.join(" ")}" data-key="${escapeHtml(item.key)}">
          <span class="robot-dot ${item.active ? "on" : item.online ? "wait" : "off"}"></span>
          <div class="robot-main">
            <b>${name}</b>
            <small>${meta || "—"}</small>
          </div>
          <span class="robot-badge ${badgeCls}">${robotStateText(item)}</span>
          ${btn}
        </div>`;
    })
    .join("");
}

async function pickRobot(key) {
  const data = (STATE && STATE.robots) || {};
  const item = (data.list || []).find((r) => r.key === key);
  if (!item) return;
  const name = item.name || "机器人";
  if (!item.online) {
    const go = await askConfirm(
      `「${name}」当前离线，选择后语音暂不可用，待其重新上线后自动连接`,
      "选择离线机器人"
    );
    if (!go) return;
  } else if (data.current_online || STATE.enabled) {
    const from = data.current_name ? `「${data.current_name}」` : "当前机器人";
    const go = await askConfirm(
      `切换后将立即断开${from}的语音，当前对话随即结束，需重新开启实时语音`,
      `切换到「${name}」`
    );
    if (!go) return;
  }
  const res = await api("/api/robots/select", {
    method: "POST",
    body: JSON.stringify({ key }),
  });
  if (res.ok) {
    if (res.state) applyState(res.state);
    toast(res.message || `已切换到「${name}」`);
  } else {
    toast(res.error || "切换失败", true);
  }
}

$("#robot-list")?.addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-act='pick']");
  if (!btn) return;
  const row = btn.closest(".robot-item");
  if (!row) return;
  pickRobot(row.dataset.key);
});

function applyState(data) {
  if (!data) return;
  STATE = data;

  const power = $("#btn-power");
  power.classList.toggle("on", Boolean(data.enabled));
  power.querySelector(".power-text").textContent = data.enabled ? "关闭实时语音" : "开启实时语音";
  syncHandsFree();

  /* 顶栏状态胶囊：和底部波形条说的是同一件事，只是不用低头看 */
  const pill = $("#chip-state");
  if (pill) {
    const pillMap = {
      idle: ["待机", ""],
      listening: [data.hands_free ? "免唤醒" : "监听中", data.hands_free ? "on" : "on"],
      connecting: ["欢迎语播报", "warn"],
      live: ["对话中", "on"],
      error: ["异常", "bad"],
    };
    const [pillText, pillCls] = data.enabled ? pillMap[data.state] || ["—", ""] : ["待机", ""];
    pill.className = "state-pill " + pillCls;
    const pillLabel = pill.querySelector("span");
    if (pillLabel) pillLabel.textContent = pillText;
  }

  const robotChip = $("#chip-robot");
  const robots = data.robots || {};
  const curName = robots.current_name || "";
  robotChip.classList.toggle("on", Boolean(data.robot_online));
  robotChip.classList.toggle("bad", !data.robot_online);
  /* 顶栏要能一眼看出"现在是谁在应答"：多台机器人共存时，光写"机器人在线"
     根本分不清是哪一台。没选定时退回原来的说法。 */
  const chipText = data.robot_online
    ? curName || "机器人在线"
    : robots.picked && curName
    ? `${curName} 离线`
    : "机器人离线";
  robotChip.innerHTML = `<i class="dot"></i>${escapeHtml(chipText)}`;
  robotChip.title = curName ? `当前连接机器人：${curName}` : "";
  renderRobots();

  const tunnelUrl = data.tunnel?.url || "";
  const link = data.link || {};
  const netChip = $("#chip-net");
  const netLabel = { lan: "局域网直连", public: "跨网隧道" }[link.mode] || "局域网直连";
  netChip.classList.toggle("on", Boolean(link.mode === "bt" || tunnelUrl));
  netChip.title = link.url ? `机器人连 ${link.url}` : "";
  netChip.innerHTML = `<i class="dot"></i>${netLabel}${link.auto ? " · 自动" : ""}${link.tls?.enabled ? " · 加密" : ""}`;
  renderLinkTls(link.tls);

  /* 模型芯片：只显示模型名称，不带厂商 / 协议 / 音色 ID 等附加信息；
     音色只在鼠标悬停时以"当前音色"提示一次。 */
  const modelChip = $("#chip-model");
  const running = (data.state === "live" || data.state === "connecting") && data.provider;
  const pid = running ? data.provider : data.config_provider;
  modelChip.innerHTML = `<i class="dot"></i>${running ? "运行 " : "模型 "}${catalogLabel(pid)}`;
  modelChip.classList.toggle("on", Boolean(running));
  const voiceName = voiceLabel(running ? data.session_voice : "");
  modelChip.title = voiceName ? `当前音色：${voiceName}` : "";

  /* 底部固定语音波形条 */
  const bar = $("#voicebar");
  if (bar) {
    bar.hidden = !data.enabled;
    document.body.classList.toggle("voice-on", Boolean(data.enabled));
  }
  const stateMap = {
    idle: ["已关闭", ""],
    listening: [data.hands_free ? "免唤醒待机" : "等待唤醒", ""],
    connecting: ["已唤醒 · 正在打招呼", "greet"],
    live: ["对话中", "live"],
    error: ["异常", "err"],
  };
  const [stateText, stateCls] = stateMap[data.state] || ["—", ""];
  const vbState = $("#vb-state");
  if (vbState) {
    vbState.textContent = stateText;
    vbState.className = `vb-state ${data.enabled ? stateCls : "off"}`;
  }
  const words = (data.wake && data.wake.words) || [];
  const vbWord = $("#vb-word");
  if (vbWord) {
    if (!data.enabled) vbWord.textContent = "";
    else if (data.hands_free)
      vbWord.textContent = data.state === "live" ? "免唤醒：直接说话即可" : "免唤醒：正在连接…";
    else if (data.state === "listening")
      vbWord.textContent = words.length ? `说「${words.join(" / ")}」唤醒我` : "";
    else if (data.state === "connecting") vbWord.textContent = "欢迎语播放中，请稍候";
    else if (data.state === "live") vbWord.textContent = "直接说话即可，无需再喊唤醒词";
    else vbWord.textContent = "";
  }

  /* 优先用 link.lan_url —— 开了局域网 TLS 它是 wss://主机名:8443/robot，
     而老字段 lan_url 仍是 ws://<本机IP>:<端口>/robot（保留原义给老脚本用）。 */
  $("#url-lan").textContent = link.lan_url || data.lan_url || "—";
  $("#url-public").textContent = data.tunnel?.ws || "未开启";
  $("#url-console").textContent = data.tunnel?.console || "未开启";

  const detail = $("#robot-detail");
  const info = data.robot_info || {};
  detail.innerHTML = Object.keys(info).length
    ? `<span>麦克风 <b>${info.mic || "?"}</b></span><span>扬声器 <b>${info.speaker || "?"}</b></span><span>版本 <b>${info.version || "?"}</b></span>`
    : `<span>机器人端暂未上报设备信息</span>`;

  if (data.wake) {
    const w = data.wake;
    /* 引擎是「开语音时才编译」的，之前没就绪就只写「待唤醒时加载」，
       看起来像唤醒词丢了。现在先把已保存的词念出来，再说引擎状态。 */
    const words = (w.words || []).join(" / ");
    let text;
    if (w.ready) text = `生效中：${words}`;
    else if (!words) text = "还没设置唤醒词";
    else if (w.error) text = `已保存：${words} · ${w.error}`;
    else if (!w.model_ready) text = `已保存：${words} · 唤醒模型缺失`;
    else text = `已保存：${words} · 开启语音时加载`;
    $("#wake-status").textContent = text;
  }

  if (data.state === "live" && !sessionStartedAt) sessionStartedAt = Date.now();
  if (data.state !== "live") sessionStartedAt = 0;

  /* 音乐播放状态：底部"正在播放"条和列表里的试听/停止按钮都靠它 */
  applyMusicState(data.music);

  if (data.last_error && data.state === "error") toast(data.last_error, true);
}

/* ---------------- 波形（底部语音条） ---------------- */
let waveBuffer = new Array(96).fill(0);
let speaking = false;

function applyWave(data) {
  if (!data) return;
  waveBuffer = data.wave && data.wave.length ? data.wave : waveBuffer;
  speaking = data.spk > 0.02;
}

function setSpeaking(on) {
  speaking = Boolean(on);
}

function startWaveLoop() {
  const canvas = $("#vb-wave");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const dpr = window.devicePixelRatio || 1;
  let t = 0;

  function draw() {
    t += 0.03;
    /* 底栏可能还处于隐藏态（display:none 时尺寸为 0），每帧自适应一次 */
    const rect = canvas.getBoundingClientRect();
    if (rect.width > 0) {
      if (Math.abs(canvas.width - rect.width * dpr) > 1) canvas.width = rect.width * dpr;
      if (Math.abs(canvas.height - rect.height * dpr) > 1) canvas.height = rect.height * dpr;
    }
    const w = canvas.width / dpr;
    const h = canvas.height / dpr;
    if (w <= 0 || h <= 0) {
      requestAnimationFrame(draw);
      return;
    }
    ctx.clearRect(0, 0, w, h);

    const mid = h / 2;
    const live = STATE.state === "live";
    const greet = STATE.state === "connecting";
    /* 浅色底上的波形配色：对话=靛蓝，欢迎语=赭黄，待机=灰紫 */
    const accent = live ? "82,102,235" : greet ? "164,105,15" : "112,115,147";

    /* 静音时画一条呼吸线，说明"语音开着、正在听" */
    const flat = waveBuffer.every((v) => v < 0.02);
    if (flat) {
      ctx.lineWidth = STATE.enabled ? 1.6 : 1;
      ctx.strokeStyle = STATE.enabled ? `rgba(${accent},0.75)` : "rgba(30,30,42,0.14)";
      ctx.beginPath();
      for (let x = 0; x <= w; x += 2) {
        const amp = STATE.enabled ? (2.5 + 2.0 * Math.sin(t * 2)) * Math.sin((x / w) * Math.PI) : 0;
        const y = mid + Math.sin(x * 0.08 + t * 3) * amp;
        x === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
      }
      ctx.stroke();
      requestAnimationFrame(draw);
      return;
    }

    /* 有声音：镜像填充波形带 */
    const n = waveBuffer.length;
    const step = w / n;
    const smooth = [];
    for (let i = 0; i < n; i++) {
      const prev = waveBuffer[Math.max(0, i - 1)] || 0;
      const next = waveBuffer[Math.min(n - 1, i + 1)] || 0;
      const v = (prev + waveBuffer[i] * 2 + next) / 4;
      smooth.push(Math.min(1, v * 1.9) * (mid - 4));
    }

    ctx.beginPath();
    ctx.moveTo(0, mid);
    for (let i = 0; i < n; i++) ctx.lineTo(i * step + step / 2, mid - Math.max(0.8, smooth[i]));
    for (let i = n - 1; i >= 0; i--) ctx.lineTo(i * step + step / 2, mid + Math.max(0.8, smooth[i]));
    ctx.closePath();
    const grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, `rgba(${accent},0.10)`);
    grad.addColorStop(0.5, `rgba(${accent},0.42)`);
    grad.addColorStop(1, `rgba(${accent},0.10)`);
    ctx.fillStyle = grad;
    ctx.fill();

    ctx.beginPath();
    for (let i = 0; i < n; i++) {
      const y = mid - Math.max(0.8, smooth[i]);
      i === 0 ? ctx.moveTo(i * step + step / 2, y) : ctx.lineTo(i * step + step / 2, y);
    }
    ctx.strokeStyle = `rgba(${accent},0.95)`;
    ctx.lineWidth = 1.2;
    ctx.stroke();

    requestAnimationFrame(draw);
  }

  requestAnimationFrame(draw);
}

/* ---------------- 对话记录 ---------------- */
function finalizeBubbles() {
  pendingUser = null;
  pendingAssistant = null;
}

function chatEmptyGone() {
  const empty = $("#chat .chat-empty");
  if (empty) empty.remove();
}

function roleBadge(role, tag) {
  if (tag === "wake") return `<span class="tag wake">唤醒词</span>`;
  if (tag === "greet") return `<span class="tag greet">欢迎语</span>`;
  if (tag === "action") return `<span class="tag action">动作播报</span>`;
  if (tag === "music") return `<span class="tag music">点歌播报</span>`;
  if (tag === "weather") return `<span class="tag weather">天气播报</span>`;
  return role === "user" ? "机器人听到" : "机器人回复";
}

function ensureBubble(role, tag = "") {
  // 带标签的系统播报（唤醒词 / 欢迎语 / 动作播报）永远自成一条，
  // 既不复用上一句模型回复，也不接管后续流式文字——否则"好的""是否确认执行…"
  // 会把模型刚说完的话直接覆盖掉。
  const ref = tag ? null : (role === "user" ? pendingUser : pendingAssistant);
  if (ref) return ref;
  chatEmptyGone();

  const el = document.createElement("div");
  el.className = `bubble ${role}`;
  el.innerHTML =
    `<span class="who">${roleBadge(role, tag)}</span><span class="body"></span><span class="cursor"></span>`;
  $("#chat").appendChild(el);
  scrollChat();
  if (!tag) {
    if (role === "user") pendingUser = el;
    else pendingAssistant = el;
  }
  return el;
}

function pushEventLine(text, timeText = "") {
  chatEmptyGone();
  const line = document.createElement("div");
  line.className = "chat-event";
  line.innerHTML = `<span class="t">${timeText || ""}</span>${escapeHtml(text)}`;
  $("#chat").appendChild(line);
  scrollChat();
}

function scrollChat() {
  const box = $("#chat");
  box.scrollTop = box.scrollHeight;
}

/* 服务端留档的历史：开语音起的所有记录（含唤醒词/欢迎语/事件） */
function renderChatHistory(records) {
  const box = $("#chat");
  box.innerHTML = "";
  pendingUser = null;
  pendingAssistant = null;
  if (!records || !records.length) {
    box.innerHTML = `<div class="chat-empty">暂无对话记录。开启实时语音后，唤醒词、欢迎语与对话内容会实时显示在这里</div>`;
    return;
  }
  records.forEach((item) => {
    if (item.role === "event") {
      pushEventLine(item.text, item.t || "");
    } else {
      const el = ensureBubble(item.role, item.tag || "");
      const body = el.querySelector(".body");
      body.textContent = item.text || "";
      const cursor = el.querySelector(".cursor");
      if (cursor) cursor.remove();
      finalizeBubbles();
    }
  });
}

function applyAsr(data) {
  const role = data.role;

  /* 系统事件行（开启/结束/错误等） */
  if (role === "event") {
    pushEventLine(data.text || "");
    return;
  }

  // 新的用户消息开始时，上一轮助手气泡就该收尾，避免文字串到同一条里
  if (role === "user" && pendingAssistant) pendingAssistant = null;
  const el = ensureBubble(role, data.tag || "");
  const body = el.querySelector(".body");
  const cursor = el.querySelector(".cursor");

  if (data.mode === "append") {
    body.textContent += data.text || "";
  } else if (data.mode === "replace") {
    body.textContent = data.text || "";
    if (data.stash) {
      const stash = document.createElement("span");
      stash.className = "stash";
      stash.textContent = data.stash;
      body.appendChild(stash);
    }
  } else if (data.mode === "final") {
    body.textContent = data.text || "";
    if (role === "user") pendingUser = null;
    if (cursor) cursor.remove();
  }

  scrollChat();
}

/* ---------------- 日志 ---------------- */
function pushLog(item) {
  const box = $("#logs");
  const line = document.createElement("div");
  line.className = item.level === "error" ? "error" : item.level === "warn" ? "warn" : "";
  line.innerHTML = `<span class="t">${item.t}</span>${escapeHtml(item.msg)}`;
  box.appendChild(line);
  while (box.children.length > 200) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

/* ---------------- 隧道 ---------------- */
/* 隧道开关并入「连接方式」——切到公网自动开启、切到局域网自动关闭，
   界面上不再单独放「开启跨网隧道 / 关闭隧道」两颗按钮（/api/tunnel/* 保留给
   启动器与脚本兜底）。 */

$("#btn-rotate").onclick = async () => {
  const ok = await askConfirm("轮换后旧令牌立即作废，机器人会掉线，需要用新令牌重新接入");
  if (!ok) return;
  const btn = $("#btn-rotate");
  if (btn) btn.disabled = true;
  const res = await api("/api/auth/rotate", { method: "POST" });
  if (btn) btn.disabled = false;
  if (res.ok) {
    /* 令牌值仍按掩码显示（完整值在启动器令牌页），这里只提示下一步动作 */
    robotUrl = null;
    await refreshRobotUrl();
    toast("令牌已轮换，请点击「一键接入机器人」把新令牌写入机器人");
  } else {
    toast(res.error || "轮换失败", true);
  }
};

/* 局域网 TLS：只读展示。开关在 data/config.json 的 link.lan.tls，
   界面上不做切换 —— 开了 TLS 却没起 Caddy 会直接把机器人挡在门外，
   这种"一步错就断链"的开关不适合放在顺手能点到的地方。 */
function renderLinkTls(tls) {
  if (!tls) return;
  const on = Boolean(tls.enabled);
  const chip = $("#tls-chip");
  if (chip) {
    chip.textContent = on ? (tls.error ? "已启用 · 证书缺失" : "已启用 · 加密") : "未启用";
    chip.className = "link-chip " + (on ? (tls.error ? "bad" : "on") : "");
  }
  const san = $("#tls-san");
  if (san) san.textContent = (tls.san || []).join("、") || (on ? "证书还没生成" : "—");
  const days = $("#tls-days");
  if (days) {
    /* tls internal 的叶子只有 12 小时，只报整天会一路是 0 天，像个故障 */
    days.textContent = !tls.cert
      ? "—"
      : tls.days < 0
        ? `已过期 ${-tls.days} 天`
        : tls.days >= 1
          ? `${tls.days} 天${tls.not_after ? `（至 ${tls.not_after}）` : ""}`
          : `${Math.max(0, tls.hours)} 小时${tls.not_after ? `（至 ${tls.not_after}）` : ""}`;
  }
  const fp = $("#tls-fp");
  if (fp) {
    /* 指纹与访问令牌同款掩码显示（前4…后4），完整值放进悬停提示备查。
       后端下发完整 64 位 SHA-256；老快照只有 8 位时同样按两端截取。 */
    const full = String(tls.fingerprint || "");
    fp.textContent = full ? `${full.slice(0, 4)}…${full.slice(-4)}` : "—";
    fp.title = full ? `完整指纹 ${full}` : "";
  }
  const hint = $("#tls-hint");
  if (hint) {
    hint.textContent = tls.error
      ? tls.error
      : "更换网络环境无需重新签发证书，证书到期后由系统自动补发";
  }
}

/* ---------------- 机器人连接（SSH 保存 / 清空 / 测试） ---------------- */
let LINK = null;

/* SSH 信息只在本页填一次，所有写机器人的操作都从这一份取用。
   * 保存 = 先真实登录一次验通，再按「记住登录名和密码」决定落本机配置还是
     只留在控制台进程内存（启动器手动关闭即失效）；
   * sshReady 表示"手里有一套确认可用的 SSH 信息"，同步地址、切换接入方式、
     一键接入 / 一键配置都先看它；
   * 改了登录名或密码就回到未保存状态 —— 不拿改了一半的信息去写机器人。 */
let sshReady = false;
let sshDirty = false;

function sshLogin() {
  return ($("#link-login")?.value || "").trim();
}

function sshPassword() {
  return $("#link-password")?.value || "";
}

function sshRemember() {
  return Boolean($("#ssh-remember")?.checked);
}

/* 密码框的小眼睛：圆点 / 明文切换，默认圆点 */
function setSshPassVisible(on) {
  const input = $("#link-password");
  const btn = $("#btn-ssh-eye");
  if (!input || !btn) return;
  input.type = on ? "text" : "password";
  btn.classList.toggle("on", on);
  btn.setAttribute("aria-label", on ? "隐藏密码" : "显示密码");
}

function markSshDirty() {
  sshDirty = true;
  sshReady = false;
}

/* 未保存 / 已改动时的统一拦截话术：不静默失败，也不猜用户想连哪台 */
function requireSsh(action) {
  if (sshReady) return true;
  toast(`请先保存 SSH 信息，再${action}`, true);
  const loginInput = $("#link-login");
  if (loginInput) loginInput.focus();
  return false;
}

/* 一句话二次确认（同步地址 / 轮换令牌 / 一键接入 / 一键配置共用） */
let confirmResolve = null;

function askConfirm(text, title = "确认操作") {
  const mask = $("#confirm-mask");
  if (!mask) return Promise.resolve(false);
  if (confirmResolve) {           // 上一次没关就再来一次：旧的那次按取消处理
    const prev = confirmResolve;
    confirmResolve = null;
    prev(false);
  }
  $("#confirm-title").textContent = title;
  $("#confirm-text").textContent = text;
  mask.hidden = false;
  setTimeout(() => $("#confirm-ok")?.focus({ preventScroll: true }), 30);
  return new Promise((resolve) => { confirmResolve = resolve; });
}

function closeConfirm(result) {
  const mask = $("#confirm-mask");
  if (mask) mask.hidden = true;
  const fn = confirmResolve;
  confirmResolve = null;
  if (fn) fn(result);
}

$("#confirm-ok").onclick = () => closeConfirm(true);
$("#confirm-cancel").onclick = () => closeConfirm(false);
$("#confirm-mask").addEventListener("click", (e) => {
  if (e.target === $("#confirm-mask")) closeConfirm(false);
});
document.addEventListener("keydown", (e) => {
  const mask = $("#confirm-mask");
  if (e.key === "Escape" && mask && !mask.hidden) closeConfirm(false);
});

function linkModeLabel(mode) {
  return { "": "自动", lan: "局域网", public: "公网" }[mode] || mode;
}

function renderModeCards(effective) {
  $$("#link-modes .mode-card").forEach((card) => {
    const on = card.dataset.mode === effective;
    card.classList.toggle("is-on", on);
    card.setAttribute("aria-checked", on ? "true" : "false");
  });
}

function applyLink(data) {
  if (!data) return;
  LINK = data;
  const effective = data.effective || "lan";
  renderModeCards(effective);

  /* 右侧只保留地址胶囊，不再显示当前连接模式。 */
  /* 「机器人当前要连」一行已随界面精简删除，地址统一看「连接地址」分区。 */

  /* 切换说明固定放在「接入方式与连接地址」标题下方，
     与「机器人连接」的说明同款；链路报错另起一行，不覆盖说明。 */
  const hint = $("#link-mode-hint");
  if (hint) hint.textContent = "切换接入模式时，请确保本机与机器人处于同一局域网";
  const hintErr = $("#link-mode-error");
  if (hintErr) {
    hintErr.textContent = data.error || "";
    hintErr.hidden = !data.error;
  }

  const lan = data.lan || {};
  const loginInput = $("#link-login");
  /* 用户正在改的内容不被轮询回来的旧值覆盖 */
  if (loginInput && !sshDirty && document.activeElement !== loginInput) {
    loginInput.value = lan.login || "";
  }
  const passInput = $("#link-password");
  if (passInput && !sshDirty && document.activeElement !== passInput) {
    const saved = String(lan.ssh_password || "");
    if (saved) {
      passInput.value = saved;
      passInput.type = "password";      // 回填后默认圆点，要看再点小眼睛
      setSshPassVisible(false);
    } else {
      passInput.value = "";
    }
  }
  if ($("#ssh-remember") && !sshDirty) {
    $("#ssh-remember").checked = Boolean(lan.ssh_remember);
  }
  if ($("#link-lan-now")) {
    $("#link-lan-now").textContent = `${data.pc_lan_ip || "—"} : ${data.port || "—"}`;
  }

  sshReady = Boolean(lan.login && lan.ssh_password_set) && !sshDirty;
}

async function loadLink() {
  const data = await api("/api/link");
  if (data && data.ok) applyLink(data);
  return data;
}

/* 切换接入模式前先确认网络环境。
   切换这个动作本身要用 SSH 连上机器人改写 VOICE_SERVER 并重启服务，
   而 SSH 只在两端处于同一局域网时通得了 —— 所以不论切到局域网还是公网，
   前提都是「本机与机器人现在处在同一局域网」；公网只是切换完成后机器人
   改用公网地址回连，不代表切换时可以跨网操作。两条卡片共用一句说明。 */
const MODE_CONFIRM_TEXT =
  "切换接入模式需通过 SSH 连接机器人写入配置，请确认本机与机器人处于同一局域网";

$$("#link-modes .mode-card").forEach((card) => {
  card.onclick = async () => {
    /* 切换会写机器人端地址，先确认手里有一套可用的 SSH 信息 */
    if (!requireSsh("切换接入方式")) return;
    const mode = card.dataset.mode;
    if (LINK && (LINK.mode || "") === mode) {
      toast(`已经是${linkModeLabel(mode)}模式`);
      return;
    }
    const goOn = await askConfirm(MODE_CONFIRM_TEXT, "确认切换接入模式");
    if (!goOn) return;
    const cards = $$("#link-modes .mode-card");
    cards.forEach((c) => (c.disabled = true));
    const res = await api("/api/link/mode", {
      method: "POST",
      body: JSON.stringify({ mode }),
    });
    cards.forEach((c) => (c.disabled = false));
    if (res.ok) {
      const synced = res.sync && res.sync.ok;
      const parts = [synced ? `已切到${linkModeLabel(mode)}，机器人地址已同步` : `已切到${linkModeLabel(mode)}`];
      /* 隧道跟着模式走（切公网自动开启、切局域网自动关闭），
         后端把动作与结果回传，这里把结果说清楚；本来就没在跑的隧道不提。 */
      const tunnel = res.tunnel || {};
      if (tunnel.action === "start" && tunnel.ok) parts.push("跨网隧道已开启");
      if (tunnel.action === "stop" && tunnel.ok && tunnel.was_running) parts.push("跨网隧道已关闭");
      if (res.warning) parts.push(res.warning);
      toast(parts.join(" · "), Boolean(res.warning));
      await loadLink();
      await refreshRobotUrl();
      await refreshState();
    } else {
      toast([res.error, res.hint].filter(Boolean).join(" · ") || "切换失败", true);
    }
  };
});

/* SSH 三颗按钮
   保存 —— 先真实登录一次机器人验通，再按「记住登录名和密码」决定落本机配置
            还是只留在进程内存；成功保留两框内容（密码回圆点），失败只清密码；
   清空 —— 清掉两框与已保存的密码；
   测试 —— 只验连通性，不写任何东西。
   三者都是一次性连接，验证完就断开，不留常驻 SSH 会话。 */
async function ensureSshInput() {
  const login = sshLogin();
  if (!login) {
    toast("请先填写 SSH 登录名", true);
    $("#link-login").focus();
    return "";
  }
  if (!sshPassword() && !(LINK && LINK.lan && LINK.lan.ssh_password_set)) {
    toast("请先填写 SSH 密码", true);
    $("#link-password").focus();
    return "";
  }
  if (!login.includes("@")
      && !(await askConfirm("登录名未包含「用户名@机器人地址」中的 @，将按主机名处理并沿用上次的登录用户", "确认 SSH 登录名"))) {
    return "";
  }
  return login;
}

async function submitSsh(action) {
  const saving = action === "save";
  const btn = $(saving ? "#btn-ssh-save" : "#btn-ssh-test");
  const login = await ensureSshInput();
  if (!login) return;
  const label = saving ? "保存" : "测试连接";
  if (btn) { btn.disabled = true; btn.textContent = saving ? "保存中…" : "测试中…"; }
  const res = await api(saving ? "/api/link/ssh/save" : "/api/link/ssh/test", {
    method: "POST",
    body: JSON.stringify({
      login,
      password: sshPassword(),
      remember: sshRemember(),
    }),
  });
  if (btn) { btn.disabled = false; btn.textContent = label; }

  if (res.ok) {
    if (saving) {
      sshDirty = false;
      sshReady = true;
      if ($("#link-login")) $("#link-login").value = res.login || login;
      setSshPassVisible(false);            // 两框保留已填内容，密码默认圆点
      toast("SSH 连接成功，信息已自动保存");
      await loadLink();
      await refreshRobotUrl();
      await refreshState();
    } else {
      /* 测试只验连通性，提示保持简短标准 */
      toast("SSH 连接成功");
    }
    return;
  }

  if (saving) {
    /* 失败只清密码 —— 登录名多半是对的，留着方便改密码重试 */
    if ($("#link-password")) $("#link-password").value = "";
    setSshPassVisible(false);
    sshReady = false;
  }
  toast([res.error, res.hint].filter(Boolean).join(" · ") || (saving ? "SSH 保存失败" : "SSH 连接失败"), true);
}

$("#btn-ssh-save").onclick = () => submitSsh("save");
$("#btn-ssh-test").onclick = () => submitSsh("test");

$("#btn-ssh-clear").onclick = async () => {
  const btn = $("#btn-ssh-clear");
  if (btn) btn.disabled = true;
  const res = await api("/api/link/ssh/clear", { method: "POST" });
  if (btn) btn.disabled = false;
  if (!res.ok) {
    toast(res.error || "清空失败", true);
    return;
  }
  ["#link-login", "#link-password"].forEach((sel) => {
    const el = $(sel);
    if (el) el.value = "";
  });
  if ($("#ssh-remember")) $("#ssh-remember").checked = false;
  setSshPassVisible(false);
  sshDirty = false;
  sshReady = false;
  toast("SSH 信息已清空");
  await loadLink();
};

/* 密码显隐：默认圆点，点小眼睛看明文 */
$("#btn-ssh-eye").onclick = () => setSshPassVisible($("#link-password")?.type === "password");

/* 改了登录名或密码就回到未保存状态，避免拿改了一半的信息去写机器人 */
["#link-login", "#link-password"].forEach((sel) => {
  const el = $(sel);
  if (el) el.addEventListener("input", markSshDirty);
});

/* ---------------- 一键接入 / 一键配置（直接用顶部 SSH 配置） ---------------- */
/* 「同步地址到机器人」并入「一键接入机器人」—— 原来的独立同步只改
   VOICE_SERVER 并重启，接入本身用 install.sh 写入同一份地址，还顺带写令牌，
   两条路合成一条，地址、令牌、SSH 信息一次落定。 */
/* 弹窗只展示执行过程 —— 登录名和密码在上方统一填写并保存，这里不再要求输入。
   两种模式：接入写地址与令牌、重装服务；配置新机器人还会补程序 / 表情资源 / 动作话题 / Linger。 */
let pairMode = "pair";

function openPairProgress(mode) {
  pairMode = mode === "provision" ? "provision" : "pair";
  const provisioning = pairMode === "provision";
  $("#pair-title").textContent = provisioning ? "一键配置机器人" : "一键接入机器人";
  $("#pair-desc").textContent = provisioning
    ? "使用上方 SSH 配置执行：写入连接地址与访问令牌，按登录名中的编号配置动作通道，并补齐机器人端程序、运行依赖（离线安装）、表情资源与开机自启"
    : "使用上方 SSH 配置执行：写入连接地址与访问令牌，补齐机器人端运行依赖，并重装语音服务";
  $("#pair-steps").hidden = false;
  $("#pair-steps").innerHTML = `<div class="step running">正在连接机器人…</div>`;
  $("#pair-note").hidden = true;
  $("#pair-note").textContent = "";
  $("#pair-close").disabled = true;
  $("#pair-mask").hidden = false;
}

async function runPairFlow(mode) {
  pairMode = mode === "provision" ? "provision" : "pair";
  const provisioning = pairMode === "provision";
  const steps = $("#pair-steps");
  const note = $("#pair-note");

  openPairProgress(pairMode);

  const payload = {
    login: sshLogin(),
    port: (CFG.robot && CFG.robot.ssh_port) || 22,
    password: sshPassword(),
    remember: sshRemember(),
  };

  const res = await api(provisioning ? "/api/robot/provision" : "/api/robot/pair", {
    method: "POST",
    body: JSON.stringify(payload),
  });

  const lines = (res.steps || []).map((s) => {
    const cls = s.ok ? "done" : "fail";
    const detail = s.detail ? " · " + escapeHtml(s.detail) : "";
    return `<div class="step ${cls}">${escapeHtml(s.label)}${detail}</div>`;
  });
  if (!lines.length) {
    lines.push(`<div class="step fail">${escapeHtml(res.error || "接入失败")}</div>`);
  }
  steps.innerHTML = lines.join("");

  if (res.ok) {
    /* 成功时不再提示「机器人已连上控制台，顶栏状态会变成在线。」——
       「校验连接」那一步已经写明结果，这句只重复一遍；
       没有补充信息时整块提示不显示，有补充信息才出现。 */
    note.className = "pair-note ok";
    let okText = "";
    if (provisioning) {
      const bits = [];
      if (res.serial) bits.push(`编号 ${res.serial}`);
      if (res.gateway) bits.push("动作通道已配置");
      if (bits.length) okText = bits.join(" · ");
    }
    if (!res.connected) okText += "服务已重启，但日志里还没看到连接记录；几秒后看顶栏状态";
    note.textContent = okText;
    note.hidden = !okText;
    await refreshConfigFromServer();
    /* 接入 / 配置本身就真实登录过机器人，连接信息与上方一致，刷新一次即可 */
    sshDirty = false;
    await loadLink();
    /* 地址与令牌都可能刚被改写，顶栏地址、令牌掩码与状态一起刷新 */
    await refreshRobotUrl();
    await refreshState();
  } else {
    note.hidden = false;
    note.className = "pair-note warn";
    note.textContent = [res.error, res.hint].filter(Boolean).join(" · ")
      || (provisioning ? "配置失败" : "接入失败");
  }
  $("#pair-close").disabled = false;
}

$("#btn-pair").onclick = async () => {
  if (!requireSsh("接入机器人")) return;
  const ok = await askConfirm("将把当前连接地址与访问令牌写入机器人，并重装机器人端语音服务，过程中语音会短暂中断");
  if (!ok) return;
  runPairFlow("pair");
};

$("#btn-provision").onclick = async () => {
  if (!requireSsh("配置机器人")) return;
  const ok = await askConfirm("将使用上方 SSH 信息写入连接地址与访问令牌，并配置机器人端程序、运行依赖、表情资源与开机自启");
  if (!ok) return;
  runPairFlow("provision");
};

$("#pair-close").onclick = () => { $("#pair-mask").hidden = true; };
$("#pair-mask").addEventListener("click", (e) => {
  if (e.target === $("#pair-mask") && !$("#pair-close").disabled) $("#pair-mask").hidden = true;
});

$("#login-btn").onclick = submitLogin;
$("#login-paste").onclick = pasteToken;
$("#login-clear").onclick = clearToken;
$("#login-reveal").onclick = () => setTokenVisible($("#login-token").type === "password");
/* 返回启动器要不要"顶掉当前页"。
   启动器只监听本机回环：在本机打开控制台时，同标签页跳过去正好把控制台收掉，
   桌面不会剩两个网页；从局域网 / 手机访问时，127.0.0.1 指的是对方自己的机器，
   同标签页只会跳到一个打不开的地址，所以那种情况保持原来的新标签页。 */
function launcherSameTab() {
  const host = location.hostname;
  return host === "127.0.0.1" || host === "localhost" || host === "::1" || host === "[::1]";
}

const railLink = $(".rail-link");
if (railLink && !launcherSameTab()) {
  railLink.target = "_blank";
  railLink.rel = "noreferrer";
}

/* 没令牌时的一步出口：启动器带 ?view=token 会直接落在「访问令牌」页 */
$("#login-token-help").onclick = () => {
  /* 走同源 /launcher 再跳转：页面里不出现本机回环地址与端口，
     换机器、换端口都不用改前端。
     本机访问时同标签页跳转 —— 用 _blank 会多留一个控制台页面，
     在启动器里停完服务、退掉启动器，桌面上还剩两个网页要手动关。 */
  if (launcherSameTab()) location.href = "/launcher?view=token";
  else window.open("/launcher?view=token", "_blank", "noopener");
};
$("#login-token").addEventListener("keydown", (e) => {
  if (e.key === "Enter") submitLogin();
});

async function refreshState() {
  const res = await api("/api/bootstrap");
  if (res && res.state) applyState(res.state);
}

/* ---------------- 本机播放 ---------------- */
let audioCtx = null;
let playHead = 0;

function playPcm(data) {
  try {
    if (!audioCtx) audioCtx = new AudioContext({ sampleRate: data.rate || 24000 });
    const bin = atob(data.b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const pcm = new Int16Array(bytes.buffer);
    const buf = audioCtx.createBuffer(1, pcm.length, data.rate || 24000);
    const channel = buf.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) channel[i] = pcm[i] / 32768;
    const src = audioCtx.createBufferSource();
    src.buffer = buf;
    src.connect(audioCtx.destination);
    const now = audioCtx.currentTime;
    if (playHead < now + 0.02) playHead = now + 0.05;
    src.start(playHead);
    playHead += buf.duration;
  } catch (err) {
    console.warn("本机播放失败", err);
  }
}

/* ---------------- 计时（底部语音条） ---------------- */
function refreshTimer() {
  const el = $("#vb-timer");
  if (!el) return;
  if (!sessionStartedAt) {
    el.textContent = "";
    return;
  }
  const sec = Math.floor((Date.now() - sessionStartedAt) / 1000);
  el.textContent = `${String(Math.floor(sec / 60)).padStart(2, "0")}:${String(sec % 60).padStart(2, "0")}`;
}

/* ---------------- 配置二级菜单 ---------------- */
/* 切页时重放一次入场：摘掉 .is-in → 强制重排 → 加回来，子元素按 order 错峰淡入 */
function replayPane(pane) {
  if (!pane || pane.hidden) return;
  pane.classList.remove("is-in");
  void pane.offsetWidth;
  pane.classList.add("is-in");
}

function activateConfigTab(name) {
  $$("#config-tabs .subtab").forEach((btn) => {
    const on = btn.dataset.tab === name;
    btn.classList.toggle("is-active", on);
    btn.setAttribute("aria-selected", on ? "true" : "false");
  });
  $$(".pane[data-pane]").forEach((pane) => {
    const on = pane.dataset.pane === name;
    pane.hidden = !on;
    if (on) replayPane(pane);
  });
  /* 保存设置 / 测试连接 / API 查询 只服务「语音模型」这一页，
     换到别的分页就收起来 —— 每个功能页只留自己的保存键。 */
  const pageActions = $("#page-actions");
  if (pageActions) pageActions.hidden = name !== "model";
  if (name === "link") {
    loadLink();
    refreshRobotUrl();
  }
}

$$("#config-tabs .subtab").forEach((btn) => {
  btn.onclick = () => activateConfigTab(btn.dataset.tab);
});

boot();
replayPane($(".pane[data-pane]:not([hidden])"));
