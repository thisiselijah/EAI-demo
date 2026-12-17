// WebSocket 連線：自動重連、ping 量延遲、太久沒收到訊息就重連

export class Emitter {
  #handlers = new Map();

  on(type, fn) {
    if (!this.#handlers.has(type)) this.#handlers.set(type, new Set());
    this.#handlers.get(type).add(fn);
    return () => this.#handlers.get(type)?.delete(fn);
  }

  emit(type, data) {
    for (const fn of this.#handlers.get(type) ?? []) {
      try {
        fn(data);
      } catch (err) {
        console.error(`處理「${type}」時出錯`, err);
      }
    }
  }
}

const PING_MS = 2000;
const SILENT_MS = 15000; // 這麼久沒收到任何訊息就當作斷線（樹莓派每 0.25–0.5 s 會送 telemetry）

export class PiConnection extends Emitter {
  constructor() {
    super();
    this.url = null;
    this.ws = null;
    this.state = "idle"; // idle | connecting | open | closed
    this.rtt = null;
    this.lastMessageAt = 0;
    this.nextRetryAt = 0;
    this._retry = 0;
    this._manual = false;
    this._timers = [];
    this._retryTimer = null;
  }

  get isOpen() {
    return this.state === "open";
  }

  connect(url) {
    this.url = url;
    this._manual = false;
    this._retry = 0;
    this._drop(null);
    this._open();
  }

  disconnect() {
    this._manual = true;
    clearTimeout(this._retryTimer);
    this._drop(null);
    this._setState("idle");
  }

  /** 送出 JSON；沒連線時回傳 false */
  send(msg) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return false;
    this.ws.send(JSON.stringify(msg));
    return true;
  }

  /** 還沒送出去的位元組（大訊息時用來顯示上傳進度） */
  get buffered() {
    return this.ws ? this.ws.bufferedAmount : 0;
  }

  _open() {
    clearTimeout(this._retryTimer);
    let ws;
    try {
      ws = new WebSocket(this.url);
    } catch (err) {
      this.emit("problem", { kind: "bad_url", message: `位址格式不對：${this.url}` });
      this._setState("closed");
      return;
    }
    this.ws = ws;
    this._setState("connecting");

    ws.onopen = () => {
      if (ws !== this.ws) return;
      this._retry = 0;
      this.lastMessageAt = performance.now();
      this._setState("open");
      this._startTimers();
    };

    ws.onmessage = (ev) => {
      if (ws !== this.ws) return;
      this.lastMessageAt = performance.now();
      if (typeof ev.data !== "string") return;
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        this.emit("problem", { kind: "bad_json", message: "收到無法解析的訊息（不是 JSON）" });
        return;
      }
      if (!msg || typeof msg.type !== "string") return;
      if (msg.type === "pong" && typeof msg.ts === "number") {
        this.rtt = performance.now() - msg.ts;
        this.emit("rtt", this.rtt);
      }
      this.emit("message", msg);
      this.emit(msg.type, msg);
    };

    ws.onclose = (ev) => {
      if (ws !== this.ws) return;
      this._closed(ev.code, ev.reason);
    };

    ws.onerror = () => {
      /* 接著一定會有 close 事件 */
    };
  }

  _closed(code, reason) {
    const wasOpen = this.state === "open";
    this._stopTimers();
    this.ws = null;
    this.rtt = null;
    this.emit("closed", { code, reason, wasOpen });
    this._setState("closed");
    if (!this._manual) this._scheduleRetry();
  }

  _drop(code) {
    const ws = this.ws;
    if (!ws) return;
    ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null;
    try {
      ws.close();
    } catch {
      /* 已經關了 */
    }
    if (code === null) {
      this._stopTimers();
      this.ws = null;
    } else {
      this.ws = ws; // 讓 _closed 認得
      this._closed(code, "");
    }
  }

  _scheduleRetry() {
    const delay = Math.min(10000, 1000 * 2 ** Math.min(this._retry, 4));
    this._retry += 1;
    this.nextRetryAt = Date.now() + delay;
    clearTimeout(this._retryTimer);
    this._retryTimer = setTimeout(() => this._open(), delay);
    this.emit("retry", delay);
  }

  _startTimers() {
    this._stopTimers();
    this._timers.push(
      setInterval(() => this.send({ type: "ping", ts: performance.now() }), PING_MS),
      setInterval(() => {
        if (this.isOpen && performance.now() - this.lastMessageAt > SILENT_MS) {
          this.emit("problem", { kind: "silent", message: `${SILENT_MS / 1000} 秒沒有收到樹莓派的訊息，重新連線` });
          this._drop(4000);
        }
      }, 1000),
    );
    this.send({ type: "ping", ts: performance.now() });
  }

  _stopTimers() {
    this._timers.forEach(clearInterval);
    this._timers = [];
  }

  _setState(state) {
    if (this.state === state) return;
    this.state = state;
    this.emit("state", state);
  }
}
