// EAI Demo client：把各部分接起來。訊息格式見 ../../PROTOCOL.md

import { PiConnection } from "./connection.js";
import {
  CameraSource, SequenceSource, VideoSource,
  centerSquare, filesFromDrop, filesFromInput, groupImageFiles,
} from "./sources.js";
import { MemoryChart, Sparkline } from "./charts.js";
import {
  backgroundLabel, customName, defaultName, fillLabelSelect, isBackground, labelName, objectCode, setBackground, setCustomNames,
} from "./core50.js";
import { decodeThrottled, download, fmt, stamp, store } from "./format.js";
import { FramePump } from "./framepump.js";
import { AutoLearn } from "./autolearn.js";
import { IDENTIFY_FRAMES, Identifier } from "./identify.js";
import { Learner } from "./learn.js";
import { EventLog } from "./log.js";
import { Renamer } from "./rename.js";
import { Steady, judge, score } from "./verdict.js";

const $ = (id) => document.getElementById(id);
const PROTOCOL = 1;
const DEFAULT_PORT = 8765;
const MAX_SAMPLES = 60000; // 每秒 4 筆約 4 小時
const STALE_MS = 3000;
const RESULT_GAP_MS = 1500; // 辨識停了這麼久，下一張結果就直接顯示
const SPARK_MS = 5 * 60e3;
const ENCODE = { format: "jpeg", quality: 0.92, preferOriginal: true };

const app = {
  conn: new PiConnection(),
  hello: null,
  everOpen: false,
  failStreak: 0,
  piState: null,
  piDetail: "",
  remat: null, // 樹莓派確認過的值
  rematPending: null, // 已送出、等樹莓派確認的值
  rematTimer: 0,
  limit: 1024,
  inputSize: 128,
  learned: new Set(),
  taught: new Map(), // CORe50 檔名的物件編號 → 自動標記後實際學在哪個 label
  teacher: null, // {online, model}；null 是樹莓派沒有自動標記
  hasBackground: false, // 樹莓派能不能拍背景（hello 有 background）
  bgRun: null, // 這個頁面最近一次拍背景
  samples: [], // {t, mem, memPeak, temp, mhz, cpu, throttled}
  lastTelemetryAt: -Infinity,
  source: null,
  library: [],
  loadToken: 0,
  lastResultAt: -Infinity,
  recent: [], // 最近 30 張有正確答案的結果
  timeoutLoggedAt: -Infinity,
};

const num = (v) => (typeof v === "number" ? v : v === null || v === undefined || v === "" ? NaN : Number(v));
/** 學過的物件，不含背景 */
const learnedObjects = () => new Set([...app.learned].filter((l) => !isBackground(l)));
const piBusy = () => ["learning", "loading", "identifying"].includes(app.piState);

// ------------------------------------------------------------------ 元件

const log = new EventLog({ toggle: $("log-toggle"), count: $("log-count"), last: $("log-last"), list: $("log-list") });

const learner = new Learner({
  conn: app.conn,
  els: {
    panel: document.querySelector(".learn"),
    progress: $("learn-progress"), steps: $("lp-steps"), phase: $("lp-phase"), time: $("lp-time"),
    loss: $("lp-loss"), eta: $("lp-eta"), mosaic: $("mosaic"), mosaicBox: $("mosaic-box"), mosaicCap: $("mosaic-cap"),
    tbody: $("runs-body"), empty: $("runs-empty"),
  },
  getSamples: () => app.samples,
  getLimit: () => app.limit,
  log: (text, level) => log.add(text, level),
  onChange: () => {
    refreshControls();
    chart.schedule();
  },
});

const identifier = new Identifier({
  conn: app.conn,
  learner,
  els: {
    button: $("id-btn"), panel: $("ask"), title: $("ask-title"), note: $("ask-note"),
    knownRow: $("ask-known"), relearn: $("ask-relearn"), notThis: $("ask-not"),
    oldBox: $("ask-old"), cands: $("ask-cands"), otherRow: $("ask-other-row"), other: $("ask-other"), otherGo: $("ask-other-go"),
    form: $("ask-new"), name: $("ask-name"), nameLabel: $("ask-name-label"), nameErr: $("ask-name-err"), chips: $("ask-chips"),
    expire: $("ask-expire"), expireLive: $("ask-expire-live"), cancel: $("ask-cancel"),
  },
  getLearned: learnedObjects,
  getRemat: () => app.remat,
  piBusy,
  log: (text, level) => log.add(text, level),
  onKnown: (source, label) => setSourceLabel(source, label),
});

const renamer = new Renamer({
  conn: app.conn,
  els: {
    dialog: $("rename-dialog"), form: $("rename-form"), select: $("rename-label"), name: $("rename-name"),
    message: $("rename-msg"), save: $("rename-save"), reset: $("rename-reset"), cancel: $("rename-cancel"),
  },
  getLearned: learnedObjects,
  log: (text, level) => log.add(text, level),
});

const chart = new MemoryChart($("mem-chart"), $("mem-tip"), () => ({
  samples: app.samples, runs: learner.runs, limit: app.limit, live: isLive(),
}));
const tempSpark = new Sparkline($("temp-spark"), { min: 40, max: 65, threshold: 80 });
const clockSpark = new Sparkline($("clock-spark"), { min: 500, max: 1900 });

const pump = new FramePump({
  conn: app.conn,
  encode: async () => {
    const src = app.source;
    if (!src) return null;
    const frame = await src.encode(app.inputSize, ENCODE);
    if (!frame) return null;
    const gt = currentGt();
    if (gt !== null) frame.gt = gt;
    return frame;
  },
  allowed: () => Boolean(pump.maxFps > 0 && app.source?.playing && app.hello && !piBusy() && !learner.capturing),
  onResult: (msg, info) => showPrediction(msg, info),
  onTimeout: () => {
    if (performance.now() - app.timeoutLoggedAt > 30000) {
      app.timeoutLoggedAt = performance.now();
      log.add("樹莓派 3 秒內沒有回覆辨識結果，繼續送下一張", "warn");
    }
  },
});

function isLive() {
  return app.conn.isOpen && performance.now() - app.lastTelemetryAt < STALE_MS;
}

// ------------------------------------------------------------------ 連線

function defaultUrl() {
  const q = new URLSearchParams(location.search).get("ws");
  if (q) return normalizeUrl(q);
  const saved = store.get("eai.ws");
  if (saved) return saved;
  return `ws://${location.hostname || "localhost"}:${DEFAULT_PORT}/`;
}

/** 「192.168.0.42」→「ws://192.168.0.42:8765/」；http:// 改成 ws:// */
function normalizeUrl(input) {
  let s = String(input || "").trim();
  if (!s) return null;
  s = s.replace(/^http(s?):\/\//i, "ws$1://");
  if (!/^wss?:\/\//i.test(s)) s = `ws://${s}`;
  const hasPort = /^wss?:\/\/(\[[^\]]+\]|[^/:]+):\d+/i.test(s);
  try {
    const u = new URL(s);
    if (!hasPort) u.port = String(DEFAULT_PORT);
    return u.toString();
  } catch {
    return null;
  }
}

function connectTo(url) {
  store.set("eai.ws", url);
  app.everOpen = false;
  app.failStreak = 0;
  app.conn.connect(url);
  renderConn();
}

app.conn.on("state", (state) => {
  if (state === "open") {
    app.everOpen = true;
    app.failStreak = 0;
    const conn = app.conn;
    setTimeout(() => {
      if (conn.isOpen && !app.hello) log.add("連上了，但 3 秒內沒有收到 hello，樹莓派端請先送 hello（見 PROTOCOL.md）", "warn");
    }, 3000);
  }
  renderConn();
  renderRemat();
  renderPiState();
  refreshControls();
});

app.conn.on("closed", ({ code, wasOpen }) => {
  pump.reset();
  steady.reset();
  app.hello = null;
  app.rematPending = null;
  clearTimeout(app.rematTimer);
  identifier.onClosed(code);
  renamer.onClosed();
  if (code === 1009) {
    log.add("訊息太大被樹莓派拒收：learn 的畫面超過 websockets 的 max_size，樹莓派端請設 max_size=16 * 2**20", "error");
    if (learner.active?.status === "sending") learner.onError({ message: "learn 訊息太大，樹莓派拒收" });
  } else if (wasOpen) {
    log.add(`和樹莓派的連線中斷（代碼 ${code}），自動重連中`, "warn");
    app.failStreak = 1; // 接下來重試失敗就不再重複提示
  } else {
    if (app.failStreak === 0) {
      log.add(`連不上 ${app.conn.url}。請確認樹莓派上的 server 有在跑、IP 和埠號正確，會自動重試。`, "warn");
    }
    app.failStreak += 1;
  }
  renderConn();
  renderRemat();
  renderPiState();
  refreshControls();
});

app.conn.on("problem", ({ message }) => log.add(message, "warn"));
app.conn.on("rtt", () => renderConn());

app.conn.on("hello", (m) => {
  app.hello = m;
  if (m.protocol !== PROTOCOL) {
    log.add(`協定版本不同（樹莓派 ${m.protocol ?? "沒寫"}，client ${PROTOCOL}），部分功能可能不正常`, "warn");
  }
  $("dev-name").textContent = m.device || "—";
  $("dev-model").textContent = m.model || "—";
  $("dev-cut").textContent = Number.isFinite(m.cut) ? `ℓ = ${m.cut}` : "—";
  if (Number.isFinite(m.input_size)) {
    app.inputSize = m.input_size;
    $("sent-size").textContent = `${m.input_size}×${m.input_size}`;
  }
  if (Number.isFinite(m.mem_limit_mib)) setLimit(m.mem_limit_mib);
  app.remat = typeof m.remat === "boolean" ? m.remat : null;
  app.rematPending = null;
  app.teacher = m.teacher && typeof m.teacher === "object" ? m.teacher : null;
  if (Array.isArray(m.learned)) setLearned(m.learned);
  app.hasBackground = "background" in m;
  applyBackground(m.background ?? null);
  applyNames(m.names ?? {});
  setPiState(m.state ?? "idle", m.detail ?? "");
  learner.onHello(m);
  identifier.onHello(m);
  renderTeacher();
  log.add(`已連上 ${m.device || "樹莓派"}${m.model ? `，模型 ${m.model}` : ""}${Number.isFinite(m.cut) ? `，ℓ = ${m.cut}` : ""}，remat ${app.remat === null ? "未知" : app.remat ? "開" : "關"}`);
  renderRemat();
  refreshControls();
});

app.conn.on("telemetry", (m) => {
  const mem = num(m.mem_mib);
  if (!Number.isFinite(mem)) return;
  const s = {
    t: Date.now(), mem, memPeak: num(m.mem_peak_mib), temp: num(m.temp_c), mhz: num(m.arm_mhz),
    cpu: num(m.cpu_pct), throttled: m.throttled ?? null,
  };
  if (Number.isFinite(num(m.mem_limit_mib)) && num(m.mem_limit_mib) !== app.limit) setLimit(num(m.mem_limit_mib));
  app.samples.push(s);
  if (app.samples.length > MAX_SAMPLES) app.samples.splice(0, app.samples.length - MAX_SAMPLES);
  app.lastTelemetryAt = performance.now();
  renderTelemetry(s);
  chart.schedule();
});

app.conn.on("status", (m) => {
  if (typeof m.state === "string") setPiState(m.state, m.detail ?? "");
  else if (typeof m.detail === "string") setPiState(app.piState, m.detail);
  if (typeof m.remat === "boolean") confirmRemat(m.remat);
  if (Array.isArray(m.learned)) setLearned(m.learned);
  if ("background" in m) applyBackground(m.background);
  if (m.names && typeof m.names === "object") applyNames(m.names);
  if (app.teacher && m.teacher && typeof m.teacher === "object") {
    const was = app.teacher.online;
    app.teacher = { ...app.teacher, ...m.teacher };
    if (app.teacher.online !== was) log.add(app.teacher.online ? "Jetson 連上了" : "Jetson 連不上", app.teacher.online ? "info" : "warn");
    renderTeacher();
  }
  learner.onStatus(m);
  identifier.onStatus(m);
  refreshControls();
});

app.conn.on("prediction", (m) => pump.handle(m));
app.conn.on("proposal", (m) => identifier.onProposal(m));

app.conn.on("learn_progress", (m) => {
  identifier.onLearnMessage(m);
  learner.onProgress(m);
});

app.conn.on("learn_done", (m) => {
  identifier.onLearnMessage(m);
  const r = learner.onDone(m);
  if (r.background && backgroundLabel() === null) applyBackground(r.label); // status 可能晚一點才到
  if (r.source && !isBackground(r.label)) setSourceLabel(r.source, r.label);
  else if (r.source && r.source === app.source && r.source.kind !== "camera") setGt(null); // 當成背景了，檔名的答案不算
  if (Array.isArray(m.learned)) setLearned(m.learned);
  else if (Number.isInteger(r.label)) setLearned([...app.learned, r.label]);
  autoLearn.rearm();
});

app.conn.on("learn_failed", (m) => {
  if (identifier.onLearnFailed(m)) return;
  learner.onFailed(m);
  if (m.reason === "oom") {
    const rec = document.querySelector(".recorder");
    rec.dataset.oom = "true";
    setTimeout(() => delete rec.dataset.oom, 1300);
  }
});

app.conn.on("error", (m) => {
  if (!identifier.onError(m)) return;
  log.add(`樹莓派回報：${m.message || "錯誤"}`, "error");
  if (m.ref === "set_remat") {
    app.rematPending = null;
    clearTimeout(app.rematTimer);
    renderRemat();
  }
  if (m.ref === "learn" || m.ref === "learn_background") learner.onError(m);
  if (m.ref === "rename") renamer.onError(m);
});

function renderConn() {
  const c = app.conn;
  const btn = $("conn-btn");
  const host = c.url ? c.url.replace(/^wss?:\/\//, "").replace(/\/$/, "") : "";
  let state = c.state;
  let text = "未連線";
  let sub = "按這裡設定位址";
  if (c.state === "open") {
    const quiet = performance.now() - app.lastTelemetryAt > STALE_MS;
    state = quiet ? "stale" : "open";
    text = quiet ? "已連線，沒有資料" : "已連線";
    sub = `${host}${c.rtt !== null ? `　${Math.round(c.rtt)} ms` : ""}`;
  } else if (c.state === "connecting") {
    text = "連線中…";
    sub = host;
  } else if (c.state === "closed") {
    const left = Math.ceil((c.nextRetryAt - Date.now()) / 1000);
    text = app.everOpen ? "連線中斷" : "連不上";
    sub = left > 0 ? `${host}，${left} 秒後重試` : `${host}，重試中`;
  }
  btn.dataset.state = state;
  $("conn-text").textContent = text;
  $("conn-sub").textContent = sub;
  btn.title = "設定樹莓派的位址";
}

// 連線對話框
const dlg = $("conn-dialog");
$("conn-btn").addEventListener("click", () => {
  $("conn-url").value = app.conn.url ?? defaultUrl();
  $("conn-url").setCustomValidity("");
  dlg.showModal();
  $("conn-url").select();
});
$("conn-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const input = $("conn-url");
  const url = normalizeUrl(input.value);
  if (!url) {
    input.setCustomValidity("請輸入像 ws://192.168.0.42:8765 的位址");
    input.reportValidity();
    return;
  }
  dlg.close();
  connectTo(url);
  log.add(`連線到 ${url}`);
});
$("conn-url").addEventListener("input", (e) => e.target.setCustomValidity(""));
$("conn-cancel").addEventListener("click", () => dlg.close());
$("conn-disconnect").addEventListener("click", () => {
  dlg.close();
  app.conn.disconnect();
  identifier.onClosed();
  renamer.onClosed();
  app.hello = null;
  log.add("已中斷連線");
  renderConn();
  renderRemat();
  refreshControls();
});

// ------------------------------------------------------------------ remat

function renderRemat() {
  const box = $("remat");
  const sw = $("remat-switch");
  const known = app.conn.isOpen && app.hello && app.remat !== null;
  const pending = app.rematPending !== null;
  const state = !known ? "unknown" : pending ? "pending" : app.remat ? "on" : "off";
  box.dataset.state = state;
  sw.setAttribute("aria-checked", String(Boolean(pending ? app.rematPending : app.remat)));
  $("remat-state").textContent = !known ? "—"
    : pending ? "等樹莓派確認" : app.remat ? "開" : "關";
  const busy = piBusy() || learner.busy;
  sw.disabled = !known || pending || busy;
  sw.title = !known ? "連上樹莓派後才能切換" : busy ? "學習或載入中不能切換" : sw.dataset.hint;
}

function confirmRemat(value) {
  const changed = app.remat !== value;
  app.remat = value;
  if (app.rematPending !== null) {
    if (app.rematPending !== value) log.add(`樹莓派沒有照要求切換，remat 維持${value ? "開" : "關"}`, "warn");
    app.rematPending = null;
    clearTimeout(app.rematTimer);
  }
  if (changed) log.add(`remat 已${value ? "開啟" : "關閉"}`);
  renderRemat();
  refreshControls();
}

$("remat-switch").addEventListener("click", () => {
  if ($("remat-switch").disabled) return;
  const want = !app.remat;
  if (!app.conn.send({ type: "set_remat", enabled: want })) return;
  app.rematPending = want;
  clearTimeout(app.rematTimer);
  app.rematTimer = setTimeout(() => {
    if (app.rematPending === null) return;
    app.rematPending = null;
    log.add("樹莓派 5 秒內沒有確認 remat 切換，維持原本的設定", "warn");
    renderRemat();
  }, 5000);
  renderRemat();
});

// ------------------------------------------------------------------ 樹莓派狀態、溫度、時脈

function setPiState(state, detail) {
  const prev = app.piState;
  app.piState = state;
  app.piDetail = detail || "";
  if (prev !== state && state === "error") log.add(`樹莓派回報錯誤${detail ? `：${detail}` : ""}`, "error");
  if (prev !== state && state === "loading" && detail) log.add(`樹莓派：${detail}`);
  renderPiState();
  renderRemat();
}

function renderPiState() {
  const names = { idle: "待命", identifying: "辨認物件中", learning: "學習中", loading: "載入中", error: "錯誤" };
  let text = names[app.piState] ?? app.piState ?? "—";
  if (app.piState === "idle" && performance.now() - app.lastResultAt < 2000) text = "辨識中";
  if (!app.conn.isOpen) text = "未連線";
  $("pi-state").textContent = text;
  $("meter-state").dataset.state = app.conn.isOpen ? app.piState ?? "" : "";
  const last = app.samples[app.samples.length - 1];
  const cpu = last && Number.isFinite(last.cpu) && isLive() ? `CPU ${fmt(last.cpu)}%` : "";
  $("pi-detail").textContent = app.conn.isOpen ? [app.piDetail, cpu].filter(Boolean).join("　") : "";
}

function setLimit(v) {
  app.limit = v;
  $("mem-limit").textContent = fmt(v);
  $("brand-limit").textContent = v % 1024 === 0 ? `${v / 1024} GiB` : `${fmt(v)} MiB`;
  chart.schedule();
}

function setLearned(list) {
  app.learned = new Set(list.filter(Number.isInteger));
  fillLabelSelect($("learn-label"), { emptyText: "選擇物件…", learned: app.learned });
}

/** 自訂名稱變了：所有顯示名稱的地方一起更新 */
function applyNames(names) {
  if (setCustomNames(names)) refreshNames();
  renamer.onNames();
}

/** 背景是哪個 label 變了：它不是物件，要從選單裡拿掉 */
function applyBackground(label) {
  if (!setBackground(label)) return;
  if (backgroundLabel() === null && app.bgRun?.status === "done") app.bgRun = null;
  refreshNames();
}

function refreshNames() {
  fillLabelSelect($("gt-select"), { emptyText: "不知道" });
  fillLabelSelect($("learn-label"), { emptyText: "選擇物件…", learned: app.learned });
  renderClips();
  learner.onNames();
}

/** 有沒有 Jetson 老師決定要不要顯示自動標記；有的話，自己選類別收進次要的位置 */
function renderTeacher() {
  const on = Boolean(app.teacher);
  const box = $("manual");
  if (box.dataset.teacher !== String(on)) {
    box.dataset.teacher = String(on);
    box.open = !on;
  }
  $("identify").hidden = !on;
  $("rename-btn").hidden = !on;
  $("learn-aside").textContent = on ? "按「這是什麼？」，或自己選類別，送到樹莓派跑 Learn mode" : "從目前的輸入平均擷取畫面，送到樹莓派跑 Learn mode";
  refreshControls();
}

function renderTelemetry(s) {
  const now = Date.now();
  $("mem-now").textContent = fmt(s.mem);
  $("mem-now").classList.toggle("over", s.mem > app.limit);
  let peak = s.mem;
  const from = chart.windowMs ? now - chart.windowMs : 0;
  for (let i = app.samples.length - 1; i >= 0 && app.samples[i].t >= from; i--) {
    if (app.samples[i].mem > peak) peak = app.samples[i].mem;
  }
  $("mem-peak").textContent = fmt(peak);
  $("mem-peak").classList.toggle("over", peak > app.limit);

  $("temp-val").textContent = fmt(s.temp, 1);
  $("meter-temp").dataset.level = s.temp >= 80 ? "bad" : s.temp >= 75 ? "warn" : "";
  $("clock-val").textContent = fmt(s.mhz);
  const sparkFrom = Math.min(now - 30e3, Math.max(now - SPARK_MS, app.samples[0].t));
  tempSpark.draw(app.samples, "temp", sparkFrom, now);
  clockSpark.draw(app.samples, "mhz", sparkFrom, now);

  const thr = decodeThrottled(s.throttled);
  const flags = $("throttle-flags");
  const items = [];
  if (thr) {
    if (thr.ok) items.push(["", "沒有降頻或電壓不足"]);
    thr.now.forEach((t) => items.push(["now", t]));
    thr.past.forEach((t) => items.push(["past", t]));
  }
  const sig = items.map((i) => i.join(":")).join("|");
  if (flags.dataset.sig !== sig) {
    flags.dataset.sig = sig;
    flags.replaceChildren(...items.map(([level, text]) => {
      const li = document.createElement("li");
      if (level) li.dataset.level = level;
      li.textContent = text;
      return li;
    }));
  }
  const throttledNow = thr && thr.now.length > 0;
  $("meter-clock").dataset.level = throttledNow ? "bad" : "";
  $("clock-hint").textContent = throttledNow ? `正在降頻：${thr.now.join("、")}` : "閒置時降到 600 MHz 是正常的";
  renderPiState();
}

// ------------------------------------------------------------------ 輸入來源

const view = $("view");
const viewCtx = view.getContext("2d");
let viewBox = { w: 0, h: 0, dpr: 1 };
new ResizeObserver(() => {
  const r = view.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  view.width = Math.max(1, Math.round(r.width * dpr));
  view.height = Math.max(1, Math.round(r.height * dpr));
  viewBox = { w: r.width, h: r.height, dpr };
}).observe(view);
const fontFamily = getComputedStyle(document.documentElement).getPropertyValue("--font").trim();

function drawViewfinder() {
  const { w: cw, h: ch, dpr } = viewBox;
  if (!cw) return;
  const ctx = viewCtx;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cw, ch);
  const src = app.source;
  const d = src?.drawable;
  if (!d) return;
  const { w, h } = src.frameSize;
  if (!w || !h) return;
  const scale = Math.min(cw / w, ch / h);
  const dw = w * scale;
  const dh = h * scale;
  const dx = (cw - dw) / 2;
  const dy = (ch - dh) / 2;
  ctx.imageSmoothingEnabled = Math.max(w, h) > 256;
  ctx.drawImage(d, dx, dy, dw, dh);

  // 送給樹莓派的範圍：中央正方形，外面調暗
  const { sx, sy, s } = centerSquare(w, h);
  const cx = dx + sx * scale;
  const cy = dy + sy * scale;
  const cs = s * scale;
  ctx.fillStyle = "rgba(21, 26, 58, 0.62)";
  if (cx - dx > 0.5) {
    ctx.fillRect(dx, dy, cx - dx, dh);
    ctx.fillRect(cx + cs, dy, dx + dw - cx - cs, dh);
  }
  if (cy - dy > 0.5) {
    ctx.fillRect(dx, dy, dw, cy - dy);
    ctx.fillRect(dx, cy + cs, dw, dy + dh - cy - cs);
  }
  const k = Math.min(22, cs * 0.12);
  const ins = 6;
  ctx.strokeStyle = "rgba(255, 255, 255, 0.92)";
  ctx.lineWidth = 2;
  ctx.beginPath();
  for (const [x, y, fx, fy] of [
    [cx + ins, cy + ins, 1, 1], [cx + cs - ins, cy + ins, -1, 1],
    [cx + ins, cy + cs - ins, 1, -1], [cx + cs - ins, cy + cs - ins, -1, -1],
  ]) {
    ctx.moveTo(x, y + fy * k);
    ctx.lineTo(x, y);
    ctx.lineTo(x + fx * k, y);
  }
  ctx.stroke();

  ctx.font = `12px ${fontFamily}`;
  ctx.textBaseline = "middle";
  const chip = (text, x, y, alignRight) => {
    const tw = ctx.measureText(text).width;
    const bx = alignRight ? x - tw - 12 : x;
    ctx.fillStyle = "rgba(21, 26, 58, 0.78)";
    ctx.fillRect(bx, y, tw + 12, 20);
    ctx.fillStyle = "#fff";
    ctx.fillText(text, bx + 6, y + 10.5);
  };
  chip(`送往樹莓派 ${app.inputSize}×${app.inputSize}`, cx + ins + 4, cy + cs - ins - 26, false);
  const pos = src.position;
  if (pos.length) chip(`${pos.index + 1} / ${pos.length}`, cx + cs - ins - 4, cy + ins + 4, true);

  let frac = null;
  if (pos.length) frac = (pos.index + 1) / pos.length;
  else if (pos.duration) frac = pos.time / pos.duration;
  if (frac !== null) {
    ctx.fillStyle = "rgba(255, 255, 255, 0.22)";
    ctx.fillRect(0, ch - 3, cw, 3);
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, ch - 3, cw * frac, 3);
  }
}

function showBusy(text, banner = false) {
  const el = $("vf-busy");
  el.textContent = text;
  el.dataset.mode = banner ? "banner" : "";
  el.hidden = false;
}

function hideBusy() {
  $("vf-busy").hidden = true;
}

async function useSource(src) {
  const token = ++app.loadToken;
  app.source?.destroy();
  app.source = null;
  pump.reset();
  steady.reset();
  refreshControls();
  $("vf-empty").hidden = true;
  showBusy("載入中…");
  try {
    await src.load((done, total) => {
      if (token === app.loadToken) showBusy(`載入 ${done} / ${total} 張`);
    });
  } catch (err) {
    src.destroy();
    if (token === app.loadToken) {
      hideBusy();
      $("vf-empty").hidden = false;
      log.add(err?.message ?? String(err), "error");
    }
    return;
  }
  if (token !== app.loadToken) {
    src.destroy();
    return;
  }
  hideBusy();
  app.source = src;
  $("src-desc").textContent = `${src.name}，${src.describe()}`;
  $("clip-select").title = `${src.name}，${src.describe()}`;
  identifier.clearResult();
  autoLearn.rearm();
  if (app.bgRun && app.bgRun !== learner.active) app.bgRun = null;
  // 檔名裡的編號是 CORe50 的；那個位置已經改成別的物件時就不能當正確答案
  const taught = taughtLabel(src.group);
  const gt = Number.isInteger(taught) ? taught : src.gt !== null && customName(src.gt) === null && !isBackground(src.gt) ? src.gt : null;
  setGt(gt);
  src.play();
  refreshControls();
  log.add(`載入 ${src.name}（${src.describe()}）${gt !== null ? `，正確答案 ${labelName(gt)}` : ""}`);
}

const taughtLabel = (group) => group?.taught ?? app.taught.get(group?.label);

/** 自動標記之後才知道這個輸入是哪個物件。攝影機前的東西會換，不能記 */
function setSourceLabel(src, label) {
  if (src.kind === "camera" || !Number.isInteger(label)) return;
  if (src.group) {
    src.group.taught = label;
    if (src.group.label !== null) app.taught.set(src.group.label, label); // 同一個物件的其他片段也適用
  }
  renderClips();
  if (app.source === src) setGt(label);
}

function setLibrary(groups) {
  app.library = groups;
  const sel = $("clip-select");
  const many = groups.length > 1;
  sel.hidden = !many;
  $("src-desc").hidden = many;
  sel.replaceChildren(...groups.map((g, i) => {
    const o = document.createElement("option");
    o.value = String(i);
    return o;
  }));
  renderClips();
}

function renderClips() {
  app.library.forEach((g, i) => {
    const taught = taughtLabel(g);
    const name = Number.isInteger(taught) ? labelName(taught) : g.label !== null ? defaultName(g.label) : "";
    const o = $("clip-select").options[i];
    if (o) o.textContent = `${g.name}${name ? `　${name}` : ""}（${g.items.length} 張）`;
  });
}

async function handleEntries(entries) {
  const videos = entries.filter(({ file }) => file.type.startsWith("video/") || /\.(mp4|webm|mov|m4v|ogv|mkv)$/i.test(file.name));
  if (videos.length) {
    setLibrary([]);
    await useSource(new VideoSource(videos[0].file));
    return;
  }
  const groups = groupImageFiles(entries);
  if (!groups.length) {
    log.add("沒有找到影片或圖片檔", "warn");
    return;
  }
  setLibrary(groups);
  await useSource(new SequenceSource(groups[0]));
}

$("btn-folder").addEventListener("click", () => $("file-folder").click());
$("btn-video").addEventListener("click", () => $("file-video").click());
for (const id of ["file-folder", "file-video"]) {
  $(id).addEventListener("change", (e) => {
    const entries = filesFromInput(e.target);
    e.target.value = "";
    if (entries.length) handleEntries(entries);
  });
}
$("btn-camera").addEventListener("click", () => {
  setLibrary([]);
  useSource(new CameraSource());
});
$("clip-select").addEventListener("change", (e) => {
  const g = app.library[Number(e.target.value)];
  if (g) useSource(new SequenceSource(g));
});

function togglePlay() {
  const src = app.source;
  if (!src) return;
  if (src.playing) src.pause();
  else src.play();
  refreshControls();
}
$("btn-play").addEventListener("click", togglePlay);

document.addEventListener("keydown", (e) => {
  if (e.code !== "Space" || e.repeat || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.target instanceof Element && e.target.closest("input, select, textarea, button, dialog, [contenteditable]")) return;
  e.preventDefault();
  togglePlay();
});

// 拖放
const zone = $("drop-zone");
let dragDepth = 0;
const hasFiles = (e) => [...(e.dataTransfer?.types ?? [])].includes("Files");
zone.addEventListener("dragenter", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth += 1;
  zone.classList.add("dragging");
});
zone.addEventListener("dragover", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = "copy";
});
zone.addEventListener("dragleave", () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) zone.classList.remove("dragging");
});
zone.addEventListener("drop", async (e) => {
  e.preventDefault();
  dragDepth = 0;
  zone.classList.remove("dragging");
  try {
    const entries = await filesFromDrop(e.dataTransfer);
    if (entries.length) await handleEntries(entries);
  } catch (err) {
    log.add(`讀不到拖進來的檔案：${err?.message ?? err}`, "error");
  }
});
// 拖到別的地方放開時，不要讓瀏覽器直接開啟檔案
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => e.preventDefault());

// ------------------------------------------------------------------ 正確答案和辨識結果

function currentGt() {
  const v = $("gt-select").value;
  return v === "" ? null : Number(v);
}

function setGt(label) {
  const known = label !== null && label !== undefined;
  $("gt-select").value = known ? String(label) : "";
  // 不知道答案的新來源（例如攝影機）要自己選物件，免得沿用上一個標籤學錯
  $("learn-label").value = known ? String(label) : "";
  app.recent = [];
  refreshControls();
}

$("gt-select").addEventListener("change", () => {
  const gt = currentGt();
  if (gt !== null && !learner.busy) $("learn-label").value = String(gt);
  app.recent = [];
  refreshControls();
});
$("learn-label").addEventListener("change", refreshControls);
$("learn-n").addEventListener("input", refreshControls);
$("fps-select").addEventListener("change", (e) => {
  pump.maxFps = Number(e.target.value);
  store.set("eai.fps", e.target.value);
  log.add(pump.maxFps ? `辨識頻率改成每秒 ${pump.maxFps} 張` : "暫停辨識");
});

function pct(p) {
  return Number.isFinite(p) ? `${Math.round(p * 100)}%` : "—";
}

const steady = new Steady(renderResult);

/** 大字下面那行：接下來可以做什麼，或另一個可能 */
function resultHint(v) {
  if (v.kind === "background") return "把東西放到畫面裡";
  if (v.other) return isBackground(v.other.label) ? "也可能沒有物件" : `也可能是 ${labelName(v.other.label, v.other.name)}`;
  if (v.kind === "object") return v.unsure && autoLearn.left !== null ? `${autoLearn.left} 秒後再仔細看一次` : "";
  if (!app.teacher) return "可以用「自己選類別」教它";
  return autoLearn.left === null ? "按「這是什麼？」教它" : `${autoLearn.left} 秒後自己學`;
}

function showPrediction(msg, { rtt, frame }) {
  const img = $("sent-img");
  img.src = `data:image/${frame.format};base64,${frame.image}`;
  img.hidden = false;
  $("sent-empty").hidden = true;
  const now = performance.now();
  if (now - app.lastResultAt > RESULT_GAP_MS) steady.reset();
  app.lastResultAt = now;

  const topk = (Array.isArray(msg.topk) ? msg.topk : []).filter((k) => Number.isInteger(k?.label)).slice(0, 5);
  if (!topk.length) return;
  const gt = Number.isInteger(frame.gt) && !isBackground(frame.gt) ? frame.gt : null;
  const v = judge(topk, msg.gate, backgroundLabel());
  const ok = score(v, gt, app.learned);
  if (ok !== null) { // 正確率算每一張，不管大字有沒有跟著換
    app.recent.push(ok);
    if (app.recent.length > 30) app.recent.shift();
  }
  steady.push({ v, topk, gt, ok });

  $("st-rtt").textContent = `${Math.round(rtt)} ms`;
  $("st-infer").textContent = Number.isFinite(num(msg.infer_ms)) ? `${Math.round(num(msg.infer_ms))} ms` : "—";
  const n = app.recent.length;
  const right = app.recent.filter(Boolean).length;
  $("st-acc").textContent = n ? `${Math.round((right / n) * 100)}%（${right}/${n}）` : "—";
}

/** 大字、標記和 top-5。每種情況的行數都一樣，切換時版面才不會跳 */
function renderResult({ v, topk, gt, ok }) {
  const isObject = v.kind === "object";
  $("pred-empty").hidden = true;
  $("pred-top").hidden = false;
  $("pred-top").dataset.kind = v.unsure ? "unsure" : v.kind;
  $("top1-name").textContent = v.kind === "new" ? "沒看過的東西" : v.kind === "background" ? "沒有物件" : labelName(v.top.label, v.top.name);
  $("top1-prob").textContent = isObject && Number.isFinite(v.top.prob) ? pct(v.top.prob) : "";
  $("top1-code").textContent = isObject && !v.other ? objectCode(v.top.label) : "";
  $("top1-unsure").hidden = !v.unsure;

  const verdict = $("verdict");
  if (ok === null) delete verdict.dataset.ok;
  else verdict.dataset.ok = String(ok);
  verdict.textContent = gt === null ? "" : ok === null ? (app.learned.size ? "還沒學過" : "")
    : ok ? "正確" : v.other ? "答錯" : `答錯，應為 ${labelName(gt)}`;
  // 大字下面先放最重要的：物件是機率和對錯，其他是接下來可以做什麼
  const place = (el, row) => el.parentElement !== row && row.append(el);
  place(verdict, isObject && (ok !== false || v.other) ? $("top1-meta") : $("top1-note"));
  place($("top1-hint"), isObject ? $("top1-note") : $("top1-meta"));

  $("top1-hint").textContent = resultHint(v);
  $("top1-hint").title = $("top1-hint").textContent;
  $("topk-title").textContent = isObject ? "最像的類別" : "學過的裡面最接近的";
  $("topk").dataset.secondary = String(!isObject);

  $("topk").replaceChildren(...topk.map((k) => {
    const li = document.createElement("li");
    if (k.label === gt) li.dataset.gt = "true";
    const name = document.createElement("span");
    name.className = "k-name";
    name.textContent = labelName(k.label, k.name);
    const code = document.createElement("small");
    code.textContent = isBackground(k.label) ? "" : objectCode(k.label);
    name.append(code);
    const prob = document.createElement("span");
    prob.className = "k-prob";
    prob.textContent = pct(k.prob);
    const bar = document.createElement("span");
    bar.className = "k-bar";
    const fill = document.createElement("i");
    fill.style.width = `${Math.max(0, Math.min(1, num(k.prob) || 0)) * 100}%`;
    bar.append(fill);
    li.append(name, prob, bar);
    return li;
  }));
}

/** 螢幕報讀：答案穩定了才念，而且隔一段時間才念下一個。每 0.25 秒呼叫一次 */
const spoken = { now: "", since: 0, said: "", at: -Infinity };
function announceResult() {
  const now = performance.now();
  if (!steady.current || now - app.lastResultAt > STALE_MS) return;
  const text = `${$("top1-name").textContent}${$("top1-unsure").hidden ? "" : "，不確定"}`;
  if (text !== spoken.now) {
    spoken.now = text;
    spoken.since = now;
  }
  if (text === spoken.said || now - spoken.since < 1500 || now - spoken.at < 5000) return;
  spoken.said = text;
  spoken.at = now;
  $("pred-live").textContent = text;
}

// ------------------------------------------------------------------ 學習

/** 自動標記和手動學習共用的條件 */
function captureBlocker() {
  if (!app.conn.isOpen) return "先連上樹莓派。";
  if (!app.hello) return "等待樹莓派回應。";
  if (!app.source) return "先載入輸入：圖片資料夾、影片檔或攝影機。";
  if (learner.busy) return "正在學習，完成後才能再學。";
  if (app.piState === "learning") return "樹莓派正在學習。";
  if (app.piState === "identifying") return "樹莓派正在辨認物件，請稍等。";
  if (app.piState === "loading") return "樹莓派正在載入，請稍等。";
  if (app.piState === "error") return "樹莓派回報錯誤，請看樹莓派端的 log。";
  return null;
}

const askBlocker = () => (identifier.asking ? "先回答「這是什麼？」的問題。" : null);

function learnBlocker() {
  return captureBlocker() ?? askBlocker()
    ?? ($("learn-label").value === "" ? "選擇要學的物件。" : null);
}

function renderIdentify() {
  if (!app.teacher) return;
  identifier.tick();
  const src = app.source;
  const blocker = captureBlocker();
  const offline = app.teacher.online === false;
  const hint = src?.kind === "camera"
    ? `把物件放到鏡頭前，按下後慢慢轉動約 ${IDENTIFY_FRAMES / 10} 秒。`
    : "不用選類別，按一下就會自己辨認、自己學。";
  const m = identifier.message() ?? { text: blocker ?? hint };
  for (const [id, text] of [["id-msg", m.text], ["id-step", m.step ?? ""]]) {
    if ($(id).textContent !== text) $(id).textContent = text;
  }
  $("id-line").dataset.level = m.level ?? "";
  $("id-rename").hidden = !Number.isInteger(m.renameLabel) || !learnedObjects().has(m.renameLabel);
  $("id-btn").setAttribute("aria-disabled", String(Boolean(blocker)));
  $("id-offline").hidden = !offline || !app.conn.isOpen || identifier.asking; // 詢問的面板自己會說
}

/** 「拍背景」旁邊那行 → {text, step, level} */
function backgroundMessage() {
  const r = app.bgRun;
  if (r) {
    if (r.status === "capturing") return { text: "拍背景中…", step: `${r.captured} / ${r.n}` };
    if (r.status === "sending") return { text: "等待樹莓派開始…" };
    if (r.status === "running") return { text: "正在記背景…", step: r.phase === "train" ? `${r.step} / ${r.steps}` : "" };
    if (r.status === "done") return { text: "背景記住了", level: "ok" };
    return { text: `沒有記住背景：${r.message}`, level: "error" };
  }
  if (backgroundLabel() !== null) return { text: "換了地方或光線再拍。" };
  return { text: "建議先拍：把東西都拿開，再按。" };
}

function renderBackground() {
  $("bg-row").hidden = !app.hasBackground;
  if (!app.hasBackground) return;
  const m = backgroundMessage();
  const again = backgroundLabel() !== null;
  for (const [id, text] of [["bg-btn", again ? "補拍背景" : "拍背景"], ["bg-msg", m.text], ["bg-step", m.step ?? ""]]) {
    if ($(id).textContent !== text) $(id).textContent = text;
  }
  $("bg-line").dataset.level = m.level ?? "";
  const blocker = captureBlocker() ?? askBlocker();
  $("bg-btn").setAttribute("aria-disabled", String(Boolean(blocker)));
  $("bg-btn").title = blocker ?? "";
}

function learnCount() {
  const n = parseInt($("learn-n").value, 10);
  return Number.isFinite(n) ? Math.min(300, Math.max(4, n)) : 60;
}

function refreshControls() {
  const src = app.source;
  const play = $("btn-play");
  play.disabled = !src;
  play.dataset.playing = String(Boolean(src?.playing));
  play.setAttribute("aria-label", src?.playing ? "暫停" : "播放");

  const blocker = learnBlocker();
  $("learn-btn").disabled = Boolean(blocker);
  const why = $("learn-why");
  why.style.color = "";
  if (blocker) {
    why.textContent = blocker;
  } else if (src.kind === "camera") {
    why.textContent = `按下後連續擷取約 ${Math.round(learnCount() / 10)} 秒，請在鏡頭前慢慢轉動物體。`;
  } else {
    why.textContent = `會從「${src.name}」平均擷取 ${learnCount()} 張，remat ${app.remat ? "開著" : "關著"}。`;
    if (app.remat === false) {
      why.textContent += `記憶體可能超過 ${$("brand-limit").textContent} 而被終止。`;
      why.style.color = "var(--amber-text)";
    }
  }
  $("learn-label").disabled = learner.busy;
  $("learn-n").disabled = learner.busy;
  $("rename-btn").disabled = !app.hello || !learnedObjects().size;
  renderIdentify();
  renderBackground();
  renderRemat();
}

$("learn-btn").addEventListener("click", async () => {
  if (learnBlocker()) return;
  const src = app.source;
  const label = Number($("learn-label").value);
  const n = learnCount();
  $("learn-n").value = String(n);
  if (src.kind === "camera") showBusy("擷取中，請慢慢轉動物體", true);
  try {
    await learner.start({ source: src, label, n, remat: app.remat, size: app.inputSize });
  } finally {
    hideBusy();
    refreshControls();
  }
});

async function identify(auto) {
  if (!app.teacher || captureBlocker()) return;
  const src = app.source;
  if (src.kind === "camera") showBusy("擷取中，請慢慢轉動物體", true);
  try {
    await identifier.start({ source: src, size: app.inputSize, auto });
  } finally {
    hideBusy();
    refreshControls();
  }
}

// 用 aria-disabled 而不是 disabled，按下之後焦點才不會不見
$("id-btn").addEventListener("click", () => identify(false));

// 沒看過的東西自己學。只用在攝影機：圖片和影片是拿來量測的，不要自己多學
const autoLearn = new AutoLearn();
$("auto-learn").checked = store.get("eai.auto") !== "0";
$("auto-learn").addEventListener("change", (e) => {
  store.set("eai.auto", e.target.checked ? "1" : "0");
  autoLearn.rearm();
  tickAutoLearn();
});

function tickAutoLearn() {
  if (!app.teacher) return;
  const on = $("auto-learn").checked;
  const why = !on ? "" : backgroundLabel() === null ? "（先拍背景才會開始）"
    : app.source && app.source.kind !== "camera" ? "（只用在攝影機）" : "";
  if ($("auto-note").textContent !== why) $("auto-note").textContent = why;
  const now = performance.now();
  const v = now - app.lastResultAt > RESULT_GAP_MS ? null : steady.current?.v;
  const seen = !v ? null : v.kind === "new" ? "new" : v.unsure ? "unsure" : "clear";
  const ready = on && !why && app.teacher.online !== false && !document.hidden && app.learned.size < 50
    && !captureBlocker() && !askBlocker() && !document.querySelector("dialog[open]");
  const go = autoLearn.tick(seen, ready, now);
  if (v) {
    const text = resultHint(v);
    if ($("top1-hint").textContent !== text) $("top1-hint").textContent = $("top1-hint").title = text;
  }
  if (go) {
    log.add(seen === "new" ? "沒看過的東西，自己開始學" : "一直不確定，再仔細看一次");
    identify(true);
  }
}
$("bg-btn").addEventListener("click", async () => {
  if (!app.hasBackground || captureBlocker() || askBlocker()) return;
  const src = app.source;
  if (src.kind === "camera") showBusy("拍背景中，畫面裡先不要放東西", true);
  try {
    const learning = learner.start({ source: src, n: IDENTIFY_FRAMES, remat: app.remat, size: app.inputSize, background: true });
    app.bgRun = learner.active;
    await learning;
  } finally {
    hideBusy();
    refreshControls();
  }
});
$("id-rename").addEventListener("click", () => renamer.open(identifier.message()?.renameLabel ?? null));
$("rename-btn").addEventListener("click", () => renamer.open());

// ------------------------------------------------------------------ 圖表範圍、匯出

for (const b of document.querySelectorAll(".seg button")) {
  b.addEventListener("click", () => {
    for (const o of document.querySelectorAll(".seg button")) o.setAttribute("aria-pressed", String(o === b));
    chart.setWindow(Number(b.dataset.win));
    store.set("eai.window", b.dataset.win);
    const last = app.samples[app.samples.length - 1];
    if (last) renderTelemetry(last);
  });
}

function csvCell(v) {
  if (v === null || v === undefined) return "";
  if (typeof v === "number" && !Number.isFinite(v)) return "";
  const s = String(v);
  return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

$("export-csv").addEventListener("click", () => {
  if (!app.samples.length) {
    log.add("還沒有記憶體資料可以下載", "warn");
    return;
  }
  const runs = learner.runs.filter((r) => r.start);
  const lines = ["time,unix_ms,mem_mib,mem_peak_mib,temp_c,arm_mhz,cpu_pct,throttled,learn_seq,learn_remat,learn_object,learn_name"];
  for (const s of app.samples) {
    const r = runs.find((x) => s.t >= x.start && s.t <= (x.end ?? Infinity));
    lines.push([
      new Date(s.t).toISOString(), s.t, s.mem, s.memPeak, s.temp, s.mhz, s.cpu, s.throttled,
      r?.seq, r ? r.remat : null, r && r.label !== null ? objectCode(r.label) : null,
      r && r.label !== null ? labelName(r.label, r.name) : r?.name,
    ].map(csvCell).join(","));
  }
  download(`eai-memory-${stamp()}.csv`, `${lines.join("\n")}\n`, "text/csv");
  log.add(`下載了 ${app.samples.length} 筆記憶體資料`);
});

$("export-json").addEventListener("click", () => {
  const data = {
    exported_at: new Date().toISOString(),
    pi: app.hello,
    mem_limit_mib: app.limit,
    runs: learner.exportRuns(),
  };
  download(`eai-runs-${stamp()}.json`, JSON.stringify(data, null, 2), "application/json");
  log.add(`下載了 ${learner.runs.length} 筆學習紀錄`);
});

// ------------------------------------------------------------------ 迴圈

function loop(now) {
  app.source?.tick(now);
  drawViewfinder();
  pump.tick(now);
  requestAnimationFrame(loop);
}

let tickN = 0;
setInterval(() => {
  tickN += 1;
  renderConn();
  renderPiState();
  if (learner.busy) learner.render();
  else {
    renderIdentify();
    renderBackground();
  }
  tickAutoLearn();
  announceResult();
  const age = performance.now() - app.lastResultAt;
  $("predict-panel").dataset.stale = String(Number.isFinite(age) && age > STALE_MS);
  $("pred-age").textContent = Number.isFinite(age) ? (age < 1000 ? "剛剛更新" : `${Math.round(age / 1000)} 秒前`) : "";
  const rate = pump.rate;
  $("st-fps").textContent = rate === null ? "—" : `${rate.toFixed(1)} 張/秒`;
  const note = $("chart-note");
  const last = app.samples[app.samples.length - 1];
  if (!app.conn.isOpen && last) {
    note.hidden = false;
    note.textContent = "沒有連線，曲線停在最後收到的資料";
  } else if (app.conn.isOpen && last && !isLive()) {
    note.hidden = false;
    note.textContent = `${Math.round((performance.now() - app.lastTelemetryAt) / 1000)} 秒沒有收到記憶體資料`;
  } else {
    note.hidden = true;
  }
  chart.schedule();
}, 250);

// ------------------------------------------------------------------ 開始

fillLabelSelect($("gt-select"), { emptyText: "不知道" });
fillLabelSelect($("learn-label"), { emptyText: "選擇物件…" });
$("gt-select").value = "";
$("learn-label").value = "";

const savedFps = store.get("eai.fps");
if (savedFps && [...$("fps-select").options].some((o) => o.value === savedFps)) $("fps-select").value = savedFps;
pump.maxFps = Number($("fps-select").value);

const savedWin = store.get("eai.window");
const winBtn = [...document.querySelectorAll(".seg button")].find((b) => b.dataset.win === savedWin);
if (winBtn) winBtn.click();

document.fonts?.ready.then(() => chart.schedule());
connectTo(defaultUrl());
refreshControls();
renderConn();
requestAnimationFrame(loop);
