// 幫學過的物件改名（rename）。成功與否看樹莓派回的 status.names 或 error

import { customName, defaultName, labelName, objectCode } from "./core50.js";
import { checkName } from "./identify.js";

const TIMEOUT_MS = 5000;

export class Renamer {
  constructor({ conn, els, getLearned, log }) {
    Object.assign(this, { conn, els, getLearned, log });
    this.pending = null; // {label, name, from, timer}
    els.form.addEventListener("submit", (e) => {
      e.preventDefault();
      const { name, error } = checkName(els.name.value);
      this._message(error);
      if (error) els.name.focus();
      else this._send(name);
    });
    els.reset.addEventListener("click", () => this._send(""));
    els.cancel.addEventListener("click", () => els.dialog.close());
    els.dialog.addEventListener("close", () => this._clear());
    els.select.addEventListener("change", () => this._fillName());
    els.name.addEventListener("input", () => this._message(null));
  }

  open(label = null) {
    const { els } = this;
    const learned = this._fillSelect();
    if (!learned.length) return;
    els.select.value = String(learned.includes(label) ? label : learned[0]);
    this._fillName();
    els.dialog.showModal();
    els.name.select();
  }

  _fillSelect() {
    const learned = [...this.getLearned()].sort((a, b) => a - b);
    this.els.select.replaceChildren(...learned.map((l) => {
      const o = document.createElement("option");
      o.value = String(l);
      o.textContent = `${labelName(l)}　${objectCode(l)}`;
      return o;
    }));
    return learned;
  }

  _fillName() {
    const label = Number(this.els.select.value);
    this.els.name.value = labelName(label);
    this.els.name.placeholder = defaultName(label);
    this.els.reset.hidden = customName(label) === null;
    this.els.reset.textContent = `改回「${defaultName(label)}」`;
    this._message(null);
  }

  _send(name) {
    if (this.pending) return;
    const label = Number(this.els.select.value);
    if (name === labelName(label)) {
      this.els.dialog.close();
      return;
    }
    if (!this.conn.send({ type: "rename", label, name })) {
      this._message("沒有連線，沒有改成。");
      return;
    }
    this.pending = {
      label, name, from: labelName(label),
      timer: setTimeout(() => this._fail("樹莓派沒有回應，請再試一次。"), TIMEOUT_MS),
    };
    this.els.save.disabled = this.els.reset.disabled = true;
  }

  /** 樹莓派送來新的 names（已經套用）；其他 client 改名也會到這裡 */
  onNames() {
    const p = this.pending;
    if (p && labelName(p.label) === (p.name || defaultName(p.label))) {
      this.log(`${p.from} 改名為 ${labelName(p.label)}`);
      this.els.dialog.close();
      return;
    }
    if (this.els.dialog.open) {
      const keep = this.els.select.value;
      this._fillSelect();
      this.els.select.value = keep;
    }
  }

  onError(m) {
    if (this.pending) this._fail(m.message || "樹莓派不接受這個名稱。");
  }

  onClosed() {
    if (this.pending) this._fail("連線中斷，不確定有沒有改成。");
  }

  _fail(text) {
    this._clear();
    this._message(text);
  }

  _clear() {
    clearTimeout(this.pending?.timer);
    this.pending = null;
    this.els.save.disabled = this.els.reset.disabled = false;
  }

  _message(text) {
    this.els.message.textContent = text ?? "";
    this.els.message.hidden = !text;
    if (text) this.els.name.setAttribute("aria-invalid", "true");
    else this.els.name.removeAttribute("aria-invalid");
  }
}
