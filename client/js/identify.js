// 自動標記：按一下「這是什麼？」，擷取畫面送 identify，依樹莓派回的 proposal 決定直接學、確認或詢問。
// 流程見 ../../PROTOCOL.md「自動標記」。名稱是使用者輸入的，一律用 textContent，不要用 innerHTML。

import { isBackground, labelName, objectCode } from "./core50.js";

export const IDENTIFY_FRAMES = 60;
export const NAME_MAX = 24;
const PROPOSAL_TIMEOUT_MS = 60000; // 等 proposal
const CONFIRM_TIMEOUT_MS = 20000; // confirm 之後等樹莓派開始學
const IDLE_GRACE_MS = 3000; // 樹莓派回到 idle 但沒有 proposal，再等一下就放棄
const EXPIRE_DEFAULT_S = 120;

/** 去掉頭尾空白；太長時回傳錯誤訊息（字數和 Python 的 len 一樣算） */
export function checkName(raw) {
  const name = raw.trim();
  const n = [...name].length;
  return { name, error: n > NAME_MAX ? `名稱最多 ${NAME_MAX} 個字，現在 ${n} 個` : null };
}

function setText(el, text) {
  if (el.textContent !== text) el.textContent = text; // 沒變就不動，螢幕報讀才不會重念
}

export class Identifier {
  /**
   * @param {object} o
   * @param {import('./connection.js').PiConnection} o.conn
   * @param {import('./learn.js').Learner} o.learner
   * @param {Record<string, HTMLElement>} o.els
   * @param {() => Set<number>} o.getLearned
   * @param {() => boolean|null} o.getRemat
   * @param {() => boolean} o.piBusy
   * @param {(text: string, level?: string) => void} o.log
   * @param {(source: object, label: number) => void} o.onKnown  知道 source 裡的物件是哪一個 label 了
   * @param {() => void} o.onChange
   */
  constructor(o) {
    Object.assign(this, o);
    this.run = null; // 進行中的那一次：capturing → identifying → asking → confirming，開始學之後交給 learner
    this.proposal = null;
    this.result = null; // {run} 或 {text, level}：按鈕下面那行
    this.orphan = null; // 斷線時還沒回答的 run，重新連上後取消，不讓樹莓派一直等
    this.expiresAt = 0;
    this._timer = 0;
    this._idleTimer = 0;
    this._bind();
  }

  get asking() {
    return this.run?.status === "asking";
  }

  // ---------------------------------------------------------------- 使用者的動作

  /** auto：不是使用者按的（autolearn.js），結果是學過的或背景時不跳出來問 */
  async start({ source, size, auto = false }) {
    if (this.learner.busy) return;
    if (this.asking) this._cancelOpen();
    const run = this.learner.beginDraft(this.getRemat());
    run.source = source;
    run.auto = auto;
    this.run = run;
    this.result = null;
    const frames = await this.learner.capture(run, source, IDENTIFY_FRAMES, size);
    if (this.run !== run) return; // 擷取到一半斷線
    if (!frames) {
      this._end(run.message, "error");
      return;
    }
    run.status = "identifying";
    if (!this.conn.send({ type: "identify", run: run.id, format: frames[0].format, frames: frames.map((f) => f.image) })) {
      this._end("連線中斷，沒有送出。", "error");
      return;
    }
    this.log(`送出 ${frames.length} 張畫面，詢問這是什麼`);
    this._setTimer(PROPOSAL_TIMEOUT_MS, () => this._giveUp());
    this.learner.render();
  }

  /** label 是 null 表示新物件 */
  _learn(label, name) {
    const { run, proposal } = this;
    if (!this.asking || this.piBusy()) return;
    const msg = { type: "confirm", run: run.id, action: "learn", label };
    if (name) msg.name = name;
    if (!this.conn.send(msg)) return;
    run.label = label ?? proposal.label;
    run.name = label === null ? name || proposal.name : null;
    run.remat = this.getRemat();
    run.status = "confirming";
    this.learner.active = run;
    this.log(label === null ? `新物件，取名為 ${run.name}` : isBackground(label) ? "補拍背景" : `再學一次 ${labelName(label)}`);
    this._closePanel();
    this._setTimer(CONFIRM_TIMEOUT_MS, () => this._end("樹莓派沒有開始學習，請再試一次。", "error"));
    this.learner.render();
  }

  _cancel(text = "已取消，沒有學習。") {
    if (!this.asking) return;
    this._cancelOpen();
    this._end(text);
  }

  _cancelOpen() {
    this.conn.send({ type: "confirm", run: this.run.id, action: "cancel" });
  }

  // ---------------------------------------------------------------- 樹莓派的訊息

  onProposal(m) {
    const run = this.run;
    if (!run || m.run !== run.id) {
      // 不是現在等的那一次（例如已經放棄了）：不要讓它佔著
      const late = this.learner.draft?.id === m.run ? this.learner.draft : null;
      if (m.auto !== true) this.conn.send({ type: "confirm", run: m.run, action: "cancel" });
      else if (late) this._auto(late, m);
      return;
    }
    if (m.auto === true) {
      this._auto(run, m);
      return;
    }
    if (run.status !== "identifying") return; // 重複的 proposal
    const list = (v) => (Array.isArray(v) ? v : []);
    const p = {
      label: Number.isInteger(m.label) ? m.label : null,
      name: typeof m.name === "string" ? m.name.trim() : "",
      teacher: m.teacher !== false,
      candidates: list(m.candidates).filter((c) => Number.isInteger(c?.label)).slice(0, 3),
      names: list(m.names).map((n) => n?.zh || n?.en).filter((s) => typeof s === "string" && s.trim()).slice(0, 5),
    };
    p.decision = m.decision === "known" && !p.candidates.length ? "unsure" : m.decision;
    if (!p.name) p.name = "新物件";
    if (run.auto && p.decision === "known") {
      const { label } = p.candidates[0];
      this.conn.send({ type: "confirm", run: run.id, action: "cancel" });
      this._end(isBackground(label) ? "看起來只有背景，沒有學習。" : `這是 ${this._candName(p.candidates[0])}，已經學過了。`);
      return;
    }
    this.proposal = p;
    this.expiresAt = Date.now() + (Number.isFinite(m.expires_s) ? m.expires_s : EXPIRE_DEFAULT_S) * 1000;
    run.status = "asking";
    if (this.learner.active === run) this.learner.active = null;
    this._clearTimers();
    const onlyBackground = p.decision === "known" && isBackground(p.candidates[0].label);
    this._openPanel(onlyBackground ? "background" : p.decision === "known" ? "known" : "ask");
    this.log(onlyBackground ? "看起來只有背景，等你回答" : p.decision === "known" ? `這是 ${this._candName(p.candidates[0])}` : p.teacher ? "不確定這是什麼，等你回答" : "Jetson 連不上，等你取名");
    this.learner.render();
  }

  _auto(run, m) {
    if (Number.isInteger(m.label)) run.label = m.label;
    if (run.status !== "done" && typeof m.name === "string" && m.name.trim()) run.name = m.name.trim();
    this.log(`新物件，取名為 ${labelName(run.label, run.name)}，開始學習`);
    this._handOver(run, true);
  }

  /** 開始學了：進度和紀錄交給 learner */
  _handOver(run, isNew) {
    this._clearTimers();
    this.run = null;
    this.proposal = null;
    run.isNew = isNew;
    this.result = { run };
    if (run.seq === null) this.learner.commitDraft(run);
    else this.learner.render();
  }

  onStatus(m) {
    const run = this.run;
    if (!run) return;
    if (run.status === "confirming" && m.state === "learning") {
      this._handOver(run, run.name !== null);
    } else if (run.status === "identifying") {
      clearTimeout(this._idleTimer);
      if (m.state === "idle") this._idleTimer = setTimeout(() => this._giveUp(), IDLE_GRACE_MS);
    }
  }

  /** learn_progress、learn_done 可能比 status 或 proposal 先到，要在 learner 處理之前呼叫 */
  onLearnMessage(m) {
    const run = this.run;
    if (!run || m.run !== run.id) return;
    if (this.asking) this._closePanel();
    this._handOver(run, run.name !== null || run.status === "identifying");
  }

  /** 還沒開始學就被拒絕：不列進紀錄表。回傳 true 表示已經處理 */
  onLearnFailed(m) {
    const run = this.run;
    if (!run || m.run !== run.id) return false;
    if (this.asking) this._closePanel();
    if (run.status === "confirming" && m.reason === "oom") {
      this._handOver(run, run.name !== null);
      return false;
    }
    this._end(m.message || (m.reason === "busy" ? "樹莓派正在忙，等一下再試。" : "沒有完成，請再試一次。"), "error");
    return true;
  }

  /** confirm 或 identify 被拒絕。取消已經過期的 proposal 也會收到，不用理會；回傳要不要顯示 */
  onError(m) {
    const run = this.run;
    if (m.ref === "confirm") {
      if (run?.status !== "confirming") return false;
      this._end(`${m.message || "已經過期"}。請再按一次「這是什麼？」`, "error");
    } else if (m.ref === "identify" && run?.status === "identifying") {
      this._end(m.message || "樹莓派不接受這次的畫面。", "error");
    }
    return true;
  }

  onClosed(code) {
    const run = this.run;
    if (!run || run.status === "confirming") return; // confirming 等重新連上再看狀態
    if (run.status !== "capturing") this.orphan = run.id;
    this._end(code === 1009 ? "畫面太大，樹莓派拒收。" : "連線中斷，連上後請再按一次。", "error");
  }

  onHello(m) {
    if (this.orphan) {
      this.conn.send({ type: "confirm", run: this.orphan, action: "cancel" });
      this.orphan = null;
    }
    if (this.run?.status === "confirming" && m.state !== "learning") this._end("連線中斷，不確定有沒有開始學。", "error");
  }

  _giveUp() {
    if (this.run?.status !== "identifying") return;
    this._end("樹莓派沒有回答，請再試一次。", "error");
  }

  /** 這一次結束了，沒有學習 */
  _end(text, level = "info") {
    const run = this.run;
    this._clearTimers();
    this._closePanel();
    this.run = null;
    this.proposal = null;
    this.result = { text, level };
    if (level === "error") this.log(text, "warn");
    if (run) this.learner.dropDraft(run);
  }

  _setTimer(ms, fn) {
    this._clearTimers();
    this._timer = setTimeout(fn, ms);
  }

  _clearTimers() {
    clearTimeout(this._timer);
    clearTimeout(this._idleTimer);
  }

  /** 換輸入來源時，上一個結果就不相關了 */
  clearResult() {
    if (this.run || this.result?.run?.status === "running") return;
    this.result = null;
  }

  // ---------------------------------------------------------------- 詢問的面板

  _bind() {
    const el = this.els;
    el.form.addEventListener("submit", (e) => {
      e.preventDefault();
      const { name, error } = checkName(el.name.value);
      this._nameError(error);
      if (error) el.name.focus();
      else this._learn(null, name);
    });
    el.name.addEventListener("input", () => {
      this._nameError(null);
      this._markChip();
    });
    el.cancel.addEventListener("click", () => {
      if (this.proposal?.decision === "known" && this.view === "known") {
        const { label } = this.proposal.candidates[0];
        const { source } = this.run;
        this._cancel(`這是 ${labelName(label)}。`);
        this.onKnown(source, label);
      } else {
        this._cancel();
      }
    });
    el.relearn.addEventListener("click", () => this._learn(this.proposal.candidates[0].label));
    el.notThis.addEventListener("click", () => this._openPanel("ask"));
    el.other.addEventListener("change", () => this.tick());
    el.otherGo.addEventListener("click", () => {
      if (el.other.value !== "") this._learn(Number(el.other.value));
    });
    el.panel.addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || e.isComposing) return;
      e.preventDefault();
      this._cancel();
    });
  }

  _candName(c) {
    return labelName(c.label, c.name);
  }

  /** view：known（就是它，要不要再學）、ask（哪一個舊的，或新的）、background（只看到背景：其實有新物件，或補進背景） */
  _openPanel(view) {
    const el = this.els;
    const p = this.proposal;
    this.view = view;
    const known = view === "known";
    const bg = view === "background";
    const denied = p.decision === "known" && !known; // 使用者說不是第一個，或第一個是背景
    const cands = denied ? p.candidates.slice(1) : p.candidates;
    const canNew = p.label !== null;
    const learned = [...this.getLearned()].filter((l) => !p.candidates.some((c) => c.label === l)).sort((a, b) => a - b);

    setText(el.title, known ? `這是 ${this._candName(p.candidates[0])}`
      : bg ? "看起來只有背景"
      : denied ? "那是什麼？"
        : p.decision === "new" ? "沒看過的物件，要叫什麼？"
          : p.teacher ? "不太確定，這是哪一個？" : "Jetson 連不上，請告訴我這是什麼");
    const note = known ? ""
      : !canNew ? "50 個位置都用完了，只能選學過的物件再學一次。"
        : bg ? "如果有東西，幫它取個名字就能學。"
        : p.teacher ? "" : "一樣可以學，只是要自己取名。";
    setText(el.note, note);
    el.note.hidden = !note;

    el.panel.dataset.view = view;
    el.knownRow.hidden = !known && !bg;
    el.notThis.hidden = bg;
    setText(el.relearn, bg ? "沒有東西，補進背景" : "再學一次");
    setText(el.nameLabel, bg ? "有東西，是新物件，名稱" : "新物件的名稱");
    setText(el.cancel, known ? "對，不用再學" : "取消");

    el.oldBox.hidden = known || (bg && canNew) || (!cands.length && !learned.length);
    el.cands.hidden = !cands.length;
    el.cands.replaceChildren(...cands.map((c) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "btn cand";
      const name = document.createElement("span");
      name.textContent = this._candName(c);
      b.append(name);
      if (Number.isFinite(c.sim)) {
        const sim = document.createElement("small");
        sim.textContent = `相似度 ${c.sim.toFixed(2)}`;
        b.append(sim);
      }
      b.addEventListener("click", () => this._learn(c.label));
      return b;
    }));
    // 沒有候選可以按，或只能選舊的時候，讓使用者從全部學過的裡面挑
    el.otherRow.hidden = !learned.length || (cands.length > 0 && canNew);
    const first = document.createElement("option");
    first.value = "";
    first.textContent = cands.length ? "其他學過的物件…" : "選擇學過的物件…";
    el.other.replaceChildren(first, ...learned.map((l) => {
      const o = document.createElement("option");
      o.value = String(l);
      o.textContent = `${labelName(l)}　${objectCode(l)}`;
      return o;
    }));

    el.form.hidden = known || !canNew;
    el.name.value = p.name;
    el.name.placeholder = p.name;
    this._nameError(null);
    el.chips.hidden = !p.names.length;
    el.chips.replaceChildren(...p.names.map((zh) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "chip";
      b.textContent = zh;
      b.dataset.name = this._numbered(zh);
      b.addEventListener("click", () => {
        el.name.value = b.dataset.name;
        this._nameError(null);
        this._markChip();
      });
      return b;
    }));
    this._markChip();

    // 不搶使用者正在用的焦點：只有還停在按鈕上、或面板換內容時才移過來
    const at = document.activeElement;
    const move = !at || at === document.body || at === el.button || el.panel.contains(at);
    el.panel.hidden = false;
    if (move) el.title.focus({ preventScroll: true });
    el.panel.scrollIntoView({ block: "nearest" });
    this._warned = false;
    this.tick();
  }

  /** 「碗」→「碗 #1」，號碼接著目前有的名稱 */
  _numbered(zh) {
    const p = this.proposal;
    if (p.name.startsWith(`${zh} #`)) return p.name;
    const used = new Set([...this.getLearned()].map((l) => labelName(l)));
    let k = 1;
    while (used.has(`${zh} #${k}`)) k += 1;
    return `${zh} #${k}`;
  }

  _markChip() {
    for (const b of this.els.chips.children) b.setAttribute("aria-pressed", String(b.dataset.name === this.els.name.value.trim()));
  }

  _nameError(text) {
    const el = this.els;
    el.nameErr.hidden = !text;
    setText(el.nameErr, text ?? "");
    if (text) el.name.setAttribute("aria-invalid", "true");
    else el.name.removeAttribute("aria-invalid");
  }

  _closePanel() {
    const { panel, button } = this.els;
    if (panel.hidden) return;
    const inside = panel.contains(document.activeElement);
    panel.hidden = true;
    if (inside) button.focus({ preventScroll: true });
  }

  /** 倒數、忙碌時鎖住按鈕。main 每 0.25 秒呼叫一次 */
  tick() {
    if (!this.asking) return;
    const el = this.els;
    const left = Math.ceil((this.expiresAt - Date.now()) / 1000);
    if (left <= 0) {
      this._cancel("太久沒有回答，已取消。");
      return;
    }
    const busy = this.piBusy();
    setText(el.expire, busy ? "樹莓派正在忙，等一下" : `${left} 秒後自動取消`);
    el.expire.dataset.soon = String(left <= 15);
    if (left <= 15 && !this._warned) {
      this._warned = true;
      setText(el.expireLive, `再 ${left} 秒就會自動取消`); // 只報讀一次，不念倒數
    } else if (!this._warned) {
      setText(el.expireLive, "");
    }
    for (const b of el.panel.querySelectorAll(".cand, [data-learn]")) b.disabled = busy;
    if (el.other.value === "") el.otherGo.disabled = true;
  }

  /** 按鈕下面那行 → {text, level, step, renameLabel}；沒有要說的回傳 null */
  message() {
    const run = this.run;
    if (run) {
      if (run.status === "capturing") return { text: "擷取畫面中…", step: `${run.captured} / ${run.n}` };
      if (run.status === "identifying") return { text: "正在看這是什麼…" };
      if (run.status === "confirming") return { text: "等待樹莓派開始學習…" };
      return { text: "" };
    }
    if (!this.result) return null;
    const r = this.result.run;
    if (!r) return this.result;
    const name = labelName(r.label, r.name);
    if (r.status === "running") {
      return {
        text: r.isNew ? `新物件，取名為 ${name}，學習中` : isBackground(r.label) ? "補拍背景，學習中" : `再學一次 ${name}，學習中`,
        step: r.phase === "train" ? `${r.step} / ${r.steps}` : "",
      };
    }
    if (r.status === "done" && isBackground(r.label)) return { text: "背景記住了", level: "ok" };
    if (r.status === "done") return { text: `學會了 ${name}`, level: "ok", renameLabel: r.label };
    return { text: `沒有學會 ${name}：${r.message}`, level: "error" };
  }
}
