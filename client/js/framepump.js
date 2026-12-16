// 把輸入畫面送去辨識。一次只有一張在路上：收到同 id 的 prediction 或等了 3 秒才送下一張，
// 樹莓派慢的時候不會越積越多。

const TIMEOUT_MS = 3000;
const BUSY_BACKOFF_MS = 1000;

export class FramePump {
  /**
   * @param {object} o
   * @param {import('./connection.js').PiConnection} o.conn
   * @param {() => Promise<object|null>|object|null} o.encode  產生 frame 的欄位（image、format、w、h、gt）
   * @param {() => boolean} o.allowed  目前可不可以送（有來源、正在播放、樹莓派不忙…）
   * @param {(frame: object, id: number) => void} [o.onSent]
   * @param {(msg: object, info: {rtt: number, frame: object}) => void} [o.onResult]
   * @param {(msg: object) => void} [o.onSkipped]
   * @param {(id: number) => void} [o.onTimeout]
   */
  constructor(o) {
    Object.assign(this, o);
    this.maxFps = 5;
    this.inFlight = null;
    this.nextId = 1;
    this.lastSentAt = -Infinity;
    this.holdUntil = 0;
    this.encoding = false;
    this.doneAt = []; // 最近收到結果的時間，用來算每秒幾張
  }

  async tick(now) {
    if (this.inFlight) {
      if (now - this.inFlight.sentAt < TIMEOUT_MS) return;
      this.onTimeout?.(this.inFlight.id);
      this.inFlight = null;
    }
    if (this.encoding || now < this.holdUntil) return;
    if (now - this.lastSentAt < 1000 / this.maxFps) return;
    if (!this.conn.isOpen || !this.allowed()) return;
    this.encoding = true;
    try {
      const frame = await this.encode();
      if (!frame || !this.conn.isOpen || !this.allowed()) return;
      const id = this.nextId++;
      if (!this.conn.send({ type: "frame", id, ...frame })) return;
      this.inFlight = { id, sentAt: performance.now(), frame };
      this.lastSentAt = now;
      this.onSent?.(frame, id);
    } catch (err) {
      console.error("編碼畫面失敗", err);
      this.holdUntil = now + BUSY_BACKOFF_MS;
    } finally {
      this.encoding = false;
    }
  }

  /** 收到 prediction；不是在等的那張（例如逾時後才回來）就忽略 */
  handle(msg) {
    const f = this.inFlight;
    if (!f || msg.id !== f.id) return false;
    this.inFlight = null;
    const now = performance.now();
    if (msg.skipped) {
      this.holdUntil = now + BUSY_BACKOFF_MS;
      this.onSkipped?.(msg);
      return true;
    }
    this.doneAt.push(now);
    while (this.doneAt.length && now - this.doneAt[0] > 5000) this.doneAt.shift();
    this.onResult?.(msg, { rtt: now - f.sentAt, frame: f.frame });
    return true;
  }

  /** 最近 5 秒每秒收到幾張結果 */
  get rate() {
    const now = performance.now();
    const recent = this.doneAt.filter((t) => now - t <= 5000);
    if (recent.length < 2) return recent.length ? null : 0;
    return (recent.length - 1) / ((recent[recent.length - 1] - recent[0]) / 1000);
  }

  reset() {
    this.inFlight = null;
    this.doneAt = [];
  }
}
