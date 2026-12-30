// 沒看過或一直不確定的東西放著一段時間，就自己開始「這是什麼？」。有把握會直接學，沒把握才問使用者（由 identify.js 處理）。
// 這裡只決定「什麼時候開始」。

export const HOLD_MS = 5000; // 「沒看過」要持續多久
const CLEAR_MS = 1000; // 認得或沒有物件持續這麼久，才算畫面換過了
const UNSURE_RATE = 0.5; // 「不確定」也算，但慢一半：可能是學過的，多等一下看會不會認出來

export class AutoLearn {
  constructor() {
    this.armed = true; // 同一個東西只自動開始一次，被取消也不會一直問
    this._last = null;
    this._restart();
  }

  /** 換了輸入來源，或剛學會一個物件：下一個沒看過的東西可以再自動開始 */
  rearm() {
    this.armed = true;
    this._restart();
  }

  /**
   * 定期呼叫。seen 是畫面上現在的說法：new、unsure、clear（認得或沒有物件）、null（沒有新的結果）；
   * ready 是現在能不能開始。回傳 true 表示該開始了。
   */
  tick(seen, ready, now) {
    const dt = this._last === null ? 0 : Math.min(now - this._last, 1000); // 分頁在背景時計時器會變慢，不能一次補上
    this._last = now;
    this._clear = seen === "clear" ? this._clear + dt : 0;
    if (this._clear >= CLEAR_MS) this.armed = true;
    if (!ready || !this.armed || seen === null || seen === "clear") {
      this._held = 0;
      return false;
    }
    this._rate = seen === "new" ? 1 : UNSURE_RATE;
    this._held += dt * this._rate;
    if (this._held < HOLD_MS) return false;
    this.armed = false;
    this._held = 0;
    return true;
  }

  /** 還有幾秒開始；沒有在倒數回傳 null */
  get left() {
    return this._held > 0 ? Math.ceil((HOLD_MS - this._held) / this._rate / 1000) : null;
  }

  _restart() {
    this._held = 0;
    this._clear = 0;
    this._rate = 1;
  }
}
