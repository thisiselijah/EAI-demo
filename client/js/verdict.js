// 一則 prediction（topk 加 gate）要怎麼說：認得、不確定、沒看過、沒有物件，見 ../../PROTOCOL.md「沒看過和背景」。
// 分類模型一定會選一個學過的類別，所以不能只看 topk[0]。

const HOLD_MS = 500; // 新的說法最多晚這麼久才換上去

/**
 * 回傳 {kind, top, other, unsure, key}：
 * - kind：object（top 是答案）、new（沒看過）、background（沒有物件）
 * - other：另一個判斷說的類別 {label, name}，和 top 不同時才有；可能是背景
 * - key：一樣就是同一種說法
 */
export function judge(topk, gate, background) {
  const first = topk[0];
  const isBg = (label) => background !== null && label === background;
  const g = gate && typeof gate === "object" ? gate : null;
  const d = g?.decision;
  const gated = ["new", "known", "unsure", "background"].includes(d);
  const out = (kind, top, o = {}) => {
    const v = { kind, top, other: null, unsure: false, gated, ...o };
    v.key = [kind, kind === "object" ? top.label : "", v.other?.label ?? "", v.unsure].join("|");
    return v;
  };
  if (d === "new") return out("new", first);
  if (d === "background") return out("background", first);
  if (d === "known" && Number.isInteger(g.label)) {
    if (isBg(g.label)) return out("background", first);
    if (g.label !== first.label) {
      const said = topk.find((k) => k.label === g.label) ?? { label: g.label, name: g.name };
      // 分類說沒有物件、把關說有：答案是把關認出來的那個
      return isBg(first.label) ? out("object", said, { other: first, unsure: true })
        : out("object", first, { other: said, unsure: true });
    }
  }
  if (isBg(first.label)) return out("background", first);
  return out("object", first, { unsure: d === "unsure" });
}

/**
 * 答對了嗎：true、false，null 是不計入正確率。
 * 照畫面上的答案算；沒學過的物件說「沒看過」是對的反應，但不是認出來，所以不計。
 */
export function score(v, gt, learned) {
  if (gt === null) return null;
  if (v.kind === "new") return learned.has(gt) ? false : null;
  return v.kind === "object" && v.top.label === gt;
}

/**
 * 不讓單獨一張奇怪的結果改掉大字。連續兩張都是同一種新說法才換；
 * 一直沒有穩定下來，或結果來得很慢時，最多等 HOLD_MS 就換。
 */
export class Steady {
  /** @param {(item: {v: object}) => void} show */
  constructor(show) {
    this.show = show;
    this.reset();
  }

  /** 下一張直接顯示（換了輸入、斷線、停了一陣子） */
  reset() {
    this._settle();
    this.current = null;
  }

  push(item) {
    const cur = this.current?.v;
    const plain = cur && !cur.gated && !item.v.gated; // 沒有把關的樹莓派：和以前一樣，每張都更新
    if (!cur || plain || item.v.key === cur.key || item.v.key === this.waiting?.v.key) {
      this._commit(item);
      return;
    }
    this.waiting = item;
    this._timer ||= setTimeout(() => this._commit(this.waiting), HOLD_MS);
  }

  _commit(item) {
    this._settle();
    this.current = item;
    this.show(item);
  }

  _settle() {
    clearTimeout(this._timer);
    this._timer = 0;
    this.waiting = null;
  }
}
