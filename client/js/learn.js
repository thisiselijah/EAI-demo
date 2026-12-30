// Learn mode：擷取畫面、送出 learn、顯示進度，並記錄每次的時間和峰值記憶體（比較 remat 開和關）

import { BACKGROUND_NAME, backgroundLabel, customName, isBackground, labelName, objectCode } from "./core50.js";
import { fmt, fmtSeconds } from "./format.js";
import { drawTile } from "./charts.js";

const DEFAULT_STEPS = 12;
const ACTIVE = new Set(["capturing", "sending", "identifying", "confirming", "running"]);
const hasLabel = (r) => r.label !== null && r.label !== undefined;
const runName = (r) => (hasLabel(r) ? labelName(r.label, r.name) : r.name ?? "—");

export const newRunId = () => `r${Date.now().toString(36)}`;

export class Learner {
  /**
   * @param {object} o
   * @param {import('./connection.js').PiConnection} o.conn
   * @param {Record<string, HTMLElement>} o.els
   * @param {() => any[]} o.getSamples
   * @param {() => number} o.getLimit  記憶體上限（MiB）
   * @param {(text: string, level?: string) => void} o.log
   * @param {() => void} o.onChange
   */
  constructor({ conn, els, getSamples, getLimit, log, onChange }) {
    this.conn = conn;
    this.els = els;
    this.getSamples = getSamples;
    this.getLimit = getLimit;
    this.log = log;
    this.onChange = onChange;
    this.runs = [];
    this.active = null;
    this.draft = null; // 自動標記中、還沒決定要不要學的那一次；真的開始學才列進 runs
    this.shown = null; // 進度區顯示的那一次（學完後保留到下一次開始）
    this._tileGeom = null;
  }

  get busy() {
    return Boolean(this.active && ACTIVE.has(this.active.status));
  }

  get capturing() {
    return this.busy && this.active.status !== "running";
  }

  /** 擷取 n 張並送出 learn；background 是拍背景（learn_background，label 由樹莓派決定） */
  async start({ source, label = null, n, remat, size, background = false }) {
    if (this.busy) return;
    const run = this._newRun({ id: newRunId(), label: background ? backgroundLabel() : label, remat, own: true });
    if (background) {
      run.background = true;
      run.source = source;
      run.name = BACKGROUND_NAME;
    }
    const frames = await this.capture(run, source, n, size);
    if (!frames) return;
    const payload = {
      type: background ? "learn_background" : "learn",
      run: run.id,
      ...(background ? {} : { label }),
      format: frames[0].format,
      frames: frames.map((f) => f.image),
    };
    run.sentBytes = payload.frames.reduce((a, s) => a + s.length, 0);
    run.start = Date.now();
    run.sentAt = performance.now();
    run.status = "sending";
    if (!this.conn.send(payload)) {
      this._fail(run, "failed", "連線中斷，沒有送出");
      return;
    }
    this.log(`送出 ${frames.length} 張要學的畫面（${(run.sentBytes / 1048576).toFixed(1)} MB），${background ? "" : "物件 "}${runName(run)}，remat ${remat ? "開" : "關"}`);
    this.render();
  }

  /** 從輸入擷取 n 張，邊擷取邊更新進度和縮圖；失敗時標記這次失敗、回傳 null */
  async capture(run, source, n, size) {
    run.n = n;
    run.status = "capturing";
    this.active = run;
    this.shown = run;
    this._setupMosaic(n);
    this.render();
    let frames;
    try {
      frames = await source.sample(n, size, { format: "jpeg", quality: 0.92, preferOriginal: true }, (i, total, d, w, h) => {
        run.captured = i + 1;
        this._tile(i, d, w, h);
        if (i % 4 === 0 || i === total - 1) this.renderProgress();
      });
    } catch (err) {
      this._fail(run, "failed", `擷取畫面失敗：${err?.message ?? err}`);
      return null;
    }
    if (!frames.length) {
      this._fail(run, "failed", "沒有擷取到畫面");
      return null;
    }
    run.n = frames.length;
    return frames;
  }

  // ---------------------------------------------------------------- 自動標記用（identify.js）

  /** 開一次還不知道是什麼物件的紀錄，先不列進紀錄表 */
  beginDraft(remat) {
    this.draft = this._makeRun({ id: newRunId(), label: null, remat, own: true });
    return this.draft;
  }

  /** 確定要學了：編號、列進紀錄表 */
  commitDraft(run) {
    if (run.seq === null) {
      run.seq = this.runs.length + 1;
      run.start = Date.now();
      run.end = null;
      this.runs.push(run);
    }
    run.status = "running";
    this.active = run;
    this.shown = run;
    this.render();
  }

  /** 不學了：收起進度。draft 留著，萬一樹莓派還是開始學，才對得上 run */
  dropDraft(run) {
    run.status = "dropped";
    if (this.active === run) this.active = null;
    if (this.shown === run) this.shown = null;
    this.render();
  }

  /** 樹莓派的自訂名稱變了 */
  onNames() {
    for (const r of this.runs) this._settleName(r);
    this.render();
  }

  /** 學完、而且樹莓派的 names 已經有這個名稱，之後就跟著 names（改名後舊紀錄也會更新） */
  _settleName(r) {
    if (r.name && r.status === "done" && (customName(r.label) || isBackground(r.label))) r.name = null;
  }

  // ---------------------------------------------------------------- 樹莓派的訊息

  onStatus(m) {
    const r = this.active;
    if (r && r.status === "sending" && m.state === "learning") {
      r.status = "running";
      this.render();
    }
  }

  onProgress(m) {
    let r = this._find(m.run);
    if (!r) {
      r = this._newRun({ id: m.run ?? `ext-${Date.now()}`, label: m.label ?? null, remat: m.remat ?? null, own: false });
      r.start = Date.now() - (Number.isFinite(m.elapsed_s) ? m.elapsed_s * 1000 : 0);
      this.active = r;
      this.shown = r;
      this.log(`樹莓派開始學習${r.label !== null ? ` ${runName(r)}` : ""}（由另一個 client 發起）`);
    }
    if (r.status === "done" || r.status === "oom") return; // 已經結束，晚到的進度不算
    this.active = r; // 斷線時以為沒學成、其實還在學的，也接回來
    if (r.status !== "running") {
      r.status = "running";
      r.message = "";
      r.end = null;
      this.shown = r;
    }
    if (typeof m.remat === "boolean") r.remat = m.remat;
    if (Number.isInteger(m.label)) r.label = m.label;
    const phase = m.phase === "encode" ? "encode" : "train";
    if (phase === "train" && r.phase !== "train") r.trainStartAt = performance.now();
    r.phase = phase;
    if (phase === "encode") {
      if (Number.isFinite(m.step)) r.encodeDone = m.step;
      if (Number.isFinite(m.steps)) r.encodeTotal = m.steps;
    } else {
      if (Number.isFinite(m.steps)) r.steps = m.steps;
      if (Number.isFinite(m.step)) {
        if (m.step > r.step) r.stepAt = performance.now();
        r.step = m.step;
      }
    }
    if (Number.isFinite(m.elapsed_s)) {
      r.elapsed = m.elapsed_s;
      r.elapsedAt = performance.now();
    }
    if (Number.isFinite(m.loss)) r.loss = m.loss;
    this.render();
  }

  onDone(m) {
    const r = this._find(m.run) ?? this._adopt(m);
    r.status = "done";
    r.end = Date.now();
    if (Number.isInteger(m.label)) r.label = m.label;
    if (typeof m.remat === "boolean") r.remat = m.remat;
    r.trainS = Number.isFinite(m.train_s) ? m.train_s : Number.isFinite(m.elapsed_s) ? m.elapsed_s : (r.end - r.start) / 1000;
    if (Number.isFinite(m.encode_s)) r.encodeS = m.encode_s;
    if (Number.isFinite(m.steps)) r.steps = m.steps;
    r.step = r.steps;
    r.peak = Number.isFinite(m.peak_mib) ? m.peak_mib : this._peakFromSamples(r);
    if (this.active === r) this.active = null;
    this._settleName(r);
    const over = this._over(r);
    this.log(`學會了 ${runName(r)}：${fmtSeconds(r.trainS)}，峰值 ${fmt(r.peak)} MiB（remat ${r.remat ? "開" : "關"}）${over ? `，超過上限 ${fmt(this.getLimit())} MiB` : ""}`,
      over ? "warn" : "info");
    this.render();
    return r;
  }

  /** 學完了，但峰值超過記憶體上限（沒有 cgroup 時會發生） */
  _over(r) {
    return r.status === "done" && Number.isFinite(r.peak) && r.peak > this.getLimit();
  }

  onFailed(m) {
    const r = this._find(m.run) ?? this._adopt(m);
    const reason = m.reason ?? "error";
    const fallback = {
      oom: "記憶體超過上限，訓練程序被系統終止（OOM）",
      busy: "樹莓派正在學別的物件",
      bad_request: "樹莓派不接受這次的 learn",
    }[reason] ?? "訓練失敗";
    if (Number.isFinite(m.elapsed_s)) r.elapsed = m.elapsed_s;
    r.peak = Number.isFinite(m.peak_mib) ? m.peak_mib : this._peakFromSamples(r, Date.now());
    this._fail(r, reason === "oom" ? "oom" : "failed", m.message || fallback);
    return r;
  }

  /** learn 被樹莓派用 error 回絕（例如格式不對） */
  onError(m) {
    const r = this.active;
    if (r && r.status === "sending") this._fail(r, "failed", m.message || "樹莓派拒絕這次的 learn");
  }

  /** 重新連上：以為還在學、但樹莓派已經不在 learning，就是在斷線時結束了，結果不明 */
  onHello(m) {
    const r = this.active;
    if (r && (r.status === "sending" || r.status === "running") && m.state !== "learning") {
      this._fail(r, "lost", "連線中斷期間結束，結果不明");
    }
  }

  // ---------------------------------------------------------------- 內部

  _newRun(o) {
    const r = this._makeRun(o);
    r.seq = this.runs.length + 1;
    this.runs.push(r);
    return r;
  }

  _makeRun({ id, label, remat, own }) {
    return {
      id, seq: null, label, name: null, background: false, remat, own,
      n: null, captured: 0, status: "running", phase: null,
      step: 0, steps: DEFAULT_STEPS, encodeDone: 0, encodeTotal: null,
      elapsed: null, elapsedAt: null, trainStartAt: null, stepAt: null,
      loss: null, start: null, end: null, trainS: null, encodeS: null, peak: null, message: "",
    };
  }

  _adopt(m) {
    const r = this._newRun({ id: m.run ?? `ext-${Date.now()}`, label: m.label ?? null, remat: m.remat ?? null, own: false });
    r.start = Date.now() - (Number.isFinite(m.elapsed_s) ? m.elapsed_s * 1000 : Number.isFinite(m.train_s) ? m.train_s * 1000 : 0);
    return r;
  }

  _find(id) {
    if (id === undefined || id === null) return this.active;
    const d = this.draft;
    if (d && d.id === id && d.seq === null) this.commitDraft(d); // 樹莓派已經在學了
    return this.runs.find((r) => r.id === id) ?? null;
  }

  _fail(r, status, message) {
    r.status = status;
    r.message = message;
    r.end = Date.now();
    if (r.start === null) r.start = r.end;
    if (this.active === r) this.active = null;
    this.log(`${hasLabel(r) || r.name ? `${runName(r)}：` : ""}${message}`, status === "oom" ? "error" : "warn");
    this.render();
  }

  _peakFromSamples(r, end = r.end) {
    let peak = null;
    for (const s of this.getSamples()) {
      if (s.t >= r.start && s.t <= (end ?? Date.now()) && (peak === null || s.mem > peak)) peak = s.mem;
    }
    return peak;
  }

  /** 學習中的經過時間（樹莓派回報的加上之後經過的） */
  elapsedOf(r) {
    if (r.elapsed !== null) {
      const live = ACTIVE.has(r.status) && r.elapsedAt !== null ? (performance.now() - r.elapsedAt) / 1000 : 0;
      return r.elapsed + live;
    }
    if (r.start !== null) return ((r.end ?? Date.now()) - r.start) / 1000;
    return null;
  }

  _eta(r) {
    if (r.phase !== "train" || !r.step || r.trainStartAt === null || r.stepAt === null) return null;
    const per = (r.stepAt - r.trainStartAt) / 1000 / r.step;
    return per * (r.steps - r.step);
  }

  _setupMosaic(n) {
    const c = this.els.mosaic;
    const W = 150;
    const H = 90;
    const cols = Math.max(1, Math.ceil(Math.sqrt((n * W) / H)));
    const rows = Math.ceil(n / cols);
    const tile = Math.max(4, Math.floor(Math.min(W / cols, H / rows)));
    const dpr = window.devicePixelRatio || 1;
    c.style.width = `${cols * tile}px`;
    c.style.height = `${rows * tile}px`;
    c.width = Math.round(cols * tile * dpr);
    c.height = Math.round(rows * tile * dpr);
    const ctx = c.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cols * tile, rows * tile);
    this._tileGeom = { cols, tile, ctx };
    this.els.mosaicBox.hidden = false;
  }

  _tile(i, drawable, w, h) {
    const g = this._tileGeom;
    if (!g || !drawable || !w) return;
    const x = (i % g.cols) * g.tile;
    const y = Math.floor(i / g.cols) * g.tile;
    drawTile(g.ctx, drawable, w, h, x, y, g.tile);
  }

  // ---------------------------------------------------------------- 畫面

  render() {
    this.renderProgress();
    this.renderTable();
    this.onChange?.();
  }

  renderProgress() {
    const r = this.shown;
    const el = this.els;
    el.progress.hidden = !r;
    if (!r) {
      el.mosaicBox.hidden = true;
      return;
    }
    el.panel.dataset.remat = String(r.remat !== false);
    el.mosaicBox.hidden = !r.own;
    if (r.own && r.n) {
      el.mosaicCap.textContent = r.status === "capturing" ? `擷取中 ${r.captured} / ${r.n}`
        : r.seq === null ? `擷取的 ${r.n} 張` : `這次學的 ${r.n} 張`;
    }

    // 進度格：擷取、編碼、各訓練步
    const segs = [];
    const capState = r.own ? (r.status === "capturing" ? "now" : r.captured ? "done" : "") : "done";
    segs.push(["capture", capState]);
    const encState = r.phase === "train" || r.status === "done" ? "done"
      : r.phase === "encode" ? "now" : "";
    segs.push(["encode", encState]);
    for (let i = 0; i < r.steps; i++) {
      let s = "";
      if (i < r.step || r.status === "done") s = "done";
      else if (i === r.step && r.phase === "train" && r.status === "running") s = "now";
      segs.push(["", s]);
    }
    if (r.status === "oom" || r.status === "failed" || r.status === "lost") {
      const idx = segs.findIndex(([, s]) => s === "now");
      const at = idx >= 0 ? idx : segs.findIndex(([, s]) => s === "");
      if (at >= 0) segs[at][1] = "fail";
      segs.forEach((seg) => {
        if (seg[1] === "now") seg[1] = "";
      });
    }
    const ol = el.steps;
    if (ol.children.length !== segs.length) {
      ol.replaceChildren(...segs.map(([cls]) => {
        const li = document.createElement("li");
        if (cls) li.className = cls;
        return li;
      }));
    }
    segs.forEach(([, s], i) => {
      ol.children[i].dataset.s = s;
    });

    const name = hasLabel(r) || r.name ? runName(r) : "物件";
    let phase = "";
    switch (r.status) {
      case "capturing":
        phase = `擷取畫面 ${r.captured} / ${r.n}`;
        break;
      case "sending":
        phase = performance.now() - (r.sentAt ?? 0) > 20000 ? "樹莓派一直沒有回應，請看樹莓派端的 log" : `送出 ${r.n} 張，等待樹莓派開始`;
        break;
      case "identifying":
        phase = "正在看這是什麼";
        break;
      case "asking":
        phase = "等你回答這是什麼";
        break;
      case "confirming":
        phase = "等待樹莓派開始";
        break;
      case "running":
        phase = r.phase === "encode"
          ? `凍結段編碼${r.encodeTotal ? ` ${r.encodeDone} / ${r.encodeTotal}` : ""}`
          : r.phase === "train" ? `訓練第 ${Math.min(r.step + 1, r.steps)} / ${r.steps} 步` : "學習中";
        break;
      case "done":
        phase = this._over(r) ? `學會了 ${name}，但記憶體超過上限` : `學會了 ${name}`;
        break;
      case "oom":
        phase = "OOM：超過記憶體上限，訓練被終止";
        break;
      default:
        phase = r.message || "沒有完成";
    }
    el.phase.textContent = phase;
    el.phase.style.color = r.status === "oom" || r.status === "failed" || r.status === "lost" || this._over(r) ? "var(--red)" : "";

    const elapsed = r.status === "done" ? r.trainS : this.elapsedOf(r);
    el.time.textContent = elapsed === null || r.status === "capturing" ? "" : fmtSeconds(elapsed);
    el.loss.textContent = Number.isFinite(r.loss) ? `loss ${r.loss.toFixed(3)}` : r.status === "done" && r.peak ? `峰值 ${fmt(r.peak)} MiB` : "";
    const eta = this._eta(r);
    el.eta.textContent = r.status === "running" && eta !== null ? `預計還要 ${fmtSeconds(eta)}` : "";
  }

  renderTable() {
    const body = this.els.tbody;
    this.els.empty.hidden = this.runs.length > 0;
    body.replaceChildren(...this.runs.slice().reverse().map((r) => this._row(r)));
  }

  _row(r) {
    const tr = document.createElement("tr");
    tr.dataset.status = r.status;
    const td = (content, cls) => {
      const c = document.createElement("td");
      if (cls) c.className = cls;
      if (content instanceof Node) c.append(content);
      else c.textContent = content;
      return c;
    };
    const obj = document.createElement("span");
    obj.className = "run-obj";
    obj.textContent = runName(r);
    if (hasLabel(r)) {
      const s = document.createElement("small");
      s.textContent = objectCode(r.label);
      obj.append(s);
    }
    const tag = document.createElement("span");
    tag.className = `tag ${r.remat === false ? "off" : "on"}`;
    tag.textContent = r.remat === false ? "關" : r.remat === true ? "開" : "?";

    const time = r.status === "done" ? r.trainS : this.elapsedOf(r);
    const res = document.createElement("span");
    const labels = {
      done: ["完成", "result-ok"],
      oom: ["OOM", "result-bad"],
      failed: ["失敗", "result-bad"],
      lost: ["結果不明", "result-bad"],
      capturing: ["擷取中", "result-run"],
      sending: ["送出中", "result-run"],
      running: [r.phase === "train" ? `訓練 ${r.step}/${r.steps}` : "編碼中", "result-run"],
    };
    let [text, cls] = labels[r.status] ?? [r.status, ""];
    const over = this._over(r);
    if (over) [text, cls] = ["超過上限", "result-bad"];
    res.textContent = text;
    res.className = cls;
    if (over) res.title = `學完了，但峰值 ${fmt(r.peak)} MiB 超過上限 ${fmt(this.getLimit())} MiB`;
    else if (r.message && r.status !== "done") res.title = r.message;

    const peak = td(Number.isFinite(r.peak) ? `${fmt(r.peak)} MiB` : "—", "num");
    if (over || r.status === "oom") peak.classList.add("result-bad");

    const neverRan = r.status !== "done" && r.phase === null && r.elapsed === null; // 樹莓派還沒開始就失敗
    tr.append(
      td(String(r.seq)),
      td(obj),
      td(tag),
      td(r.status === "capturing" || time === null || (neverRan && !ACTIVE.has(r.status)) ? "—" : fmtSeconds(time), "num"),
      peak,
      td(res),
    );
    return tr;
  }

  /** 匯出用：去掉內部欄位 */
  exportRuns() {
    return this.runs.map((r) => ({
      seq: r.seq, run: r.id, label: r.label, object: r.label !== null ? objectCode(r.label) : null,
      name: hasLabel(r) || r.name ? runName(r) : null, background: Boolean(r.background || isBackground(r.label)), remat: r.remat, frames: r.n, status: r.status,
      started_at: r.start ? new Date(r.start).toISOString() : null,
      ended_at: r.end ? new Date(r.end).toISOString() : null,
      train_s: r.trainS, encode_s: r.encodeS, steps: r.steps, peak_mib: r.peak, message: r.message || null,
      from_this_client: r.own,
    }));
  }
}
