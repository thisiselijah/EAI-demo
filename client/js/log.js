// 頁面底部的事件紀錄：平常只顯示最新一則，點開看全部

import { fmtClock } from "./format.js";

const MAX_ITEMS = 300;

export class EventLog {
  constructor({ toggle, count, last, list }) {
    this.els = { toggle, count, last, list };
    this.items = [];
    toggle.addEventListener("click", () => {
      const open = toggle.getAttribute("aria-expanded") !== "true";
      toggle.setAttribute("aria-expanded", String(open));
      list.hidden = !open;
      if (open) this._renderList();
    });
  }

  /** level：info、warn、error */
  add(text, level = "info") {
    const item = { time: new Date(), text, level };
    this.items.push(item);
    if (this.items.length > MAX_ITEMS) this.items.shift();
    const { count, last, list } = this.els;
    count.textContent = `紀錄 ${this.items.length}`;
    last.textContent = `${fmtClock(item.time)}　${text}`;
    last.dataset.level = level;
    if (!list.hidden) list.prepend(this._li(item));
    if (level === "error") console.warn(text);
  }

  _li(item) {
    const li = document.createElement("li");
    li.dataset.level = item.level;
    const t = document.createElement("time");
    t.dateTime = item.time.toISOString();
    t.textContent = fmtClock(item.time);
    const span = document.createElement("span");
    span.textContent = item.text;
    li.append(t, span);
    return li;
  }

  _renderList() {
    this.els.list.replaceChildren(...this.items.slice().reverse().map((it) => this._li(it)));
  }
}
