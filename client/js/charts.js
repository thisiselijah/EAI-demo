// 記憶體記錄器（主圖）和溫度、時脈的小曲線。都用 canvas 自己畫，不依賴外部函式庫，離線也能用。

import { labelName } from "./core50.js";
import { fmt, fmtClock, fmtSeconds } from "./format.js";

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

let C = null;
function colors() {
  if (!C) {
    C = {
      paper: cssVar("--paper"), grid: cssVar("--grid"), gridMajor: cssVar("--grid-major"),
      ink: cssVar("--ink"), ink2: cssVar("--ink-2"), ink3: cssVar("--ink-3"),
      red: cssVar("--red"), amber: cssVar("--amber"), amberText: cssVar("--amber-text"), ok: cssVar("--ok"),
      font: cssVar("--font"),
    };
  }
  return C;
}

function setupCanvas(canvas) {
  const dpr = window.devicePixelRatio || 1;
  const { width, height } = canvas.getBoundingClientRect();
  const w = Math.max(1, Math.round(width * dpr));
  const h = Math.max(1, Math.round(height * dpr));
  if (canvas.width !== w || canvas.height !== h) {
    canvas.width = w;
    canvas.height = h;
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, w: width, h: height };
}

/** 依時間二分搜尋：回傳第一個 t >= x 的索引 */
function lowerBound(samples, t) {
  let lo = 0;
  let hi = samples.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (samples[mid].t < t) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function hatchPattern(ctx, color) {
  const p = document.createElement("canvas");
  p.width = p.height = 10;
  const g = p.getContext("2d");
  g.strokeStyle = color;
  g.globalAlpha = 0.22;
  g.lineWidth = 1;
  g.beginPath();
  g.moveTo(-2, 12);
  g.lineTo(12, -2);
  g.moveTo(-2, 2);
  g.lineTo(2, -2);
  g.moveTo(8, 12);
  g.lineTo(12, 8);
  g.stroke();
  return ctx.createPattern(p, "repeat");
}

const GAP_MS = 3000; // 兩點相隔超過這麼久（斷線）就斷開曲線

const TIME_STEPS = [
  // [視窗上限, 細格, 粗格]（毫秒）
  [90e3, 5e3, 15e3],
  [400e3, 15e3, 60e3],
  [1200e3, 60e3, 300e3],
  [3600e3, 300e3, 900e3],
  [Infinity, 900e3, 3600e3],
];

export class MemoryChart {
  /**
   * @param {HTMLCanvasElement} canvas
   * @param {HTMLElement} tooltip
   * @param {() => {samples: any[], runs: any[], limit: number, live: boolean}} getData
   */
  constructor(canvas, tooltip, getData) {
    this.canvas = canvas;
    this.tooltip = tooltip;
    this.getData = getData;
    this.windowMs = 5 * 60e3;
    this.hoverX = null;
    this._raf = 0;
    this._pattern = null;
    new ResizeObserver(() => this.schedule()).observe(canvas);
    canvas.addEventListener("pointermove", (e) => {
      const r = canvas.getBoundingClientRect();
      this.hoverX = e.clientX - r.left;
      this.schedule();
    });
    canvas.addEventListener("pointerleave", () => {
      this.hoverX = null;
      this.tooltip.hidden = true;
      this.schedule();
    });
  }

  setWindow(ms) {
    this.windowMs = ms;
    this.schedule();
  }

  schedule() {
    if (this._raf) return;
    this._raf = requestAnimationFrame(() => {
      this._raf = 0;
      this.draw();
    });
  }

  draw() {
    const c = colors();
    const { ctx, w, h } = setupCanvas(this.canvas);
    const { samples, runs, limit, live } = this.getData();
    const small = w < 480; // 寬螢幕版面右欄的小圖
    const pad = small ? { l: 38, r: 48, t: 10, b: 22 } : { l: 52, r: 78, t: 30, b: 26 };
    const pw = w - pad.l - pad.r;
    const ph = h - pad.t - pad.b;
    ctx.clearRect(0, 0, w, h);
    if (pw < 40 || ph < 40) return;

    // 時間範圍：連線中跟著現在走；斷線就停在最後一筆
    const last = samples[samples.length - 1];
    const tEnd = live || !last ? Date.now() : last.t;
    let tStart = this.windowMs ? tEnd - this.windowMs : samples.length ? samples[0].t : tEnd - 60e3;
    if (tEnd - tStart < 30e3) tStart = tEnd - 30e3;
    const span = tEnd - tStart;
    const i0 = Math.max(0, lowerBound(samples, tStart) - 1);
    const visible = samples.slice(i0);

    // 縱軸：至少到上限的 1.25 倍，超過時跟著資料放大
    let maxMem = 0;
    for (const s of visible) if (s.mem > maxMem) maxMem = s.mem;
    for (const r of runs) if (r.peak && r.start && (r.end ?? tEnd) >= tStart && r.peak > maxMem) maxMem = r.peak;
    const yMax = Math.max(limit * 1.25, Math.ceil((maxMem * 1.08) / 128) * 128);
    const X = (t) => pad.l + ((t - tStart) / span) * pw;
    const Y = (m) => pad.t + ph - (m / yMax) * ph;

    // 紙和格線
    ctx.fillStyle = c.paper;
    ctx.fillRect(pad.l, pad.t, pw, ph);
    const minorMem = ph / (yMax / 64) >= 7 ? 64 : 128;
    ctx.lineWidth = 1;
    for (let m = minorMem; m < yMax; m += minorMem) {
      const major = m % 256 === 0;
      ctx.strokeStyle = major ? c.gridMajor : c.grid;
      const y = Math.round(Y(m)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(pad.l + pw, y);
      ctx.stroke();
    }
    const [, minorT, majorT] = TIME_STEPS.find(([lim]) => span <= lim);
    const tz = new Date().getTimezoneOffset() * 60e3; // 粗格對齊本地時間的整分
    let labelRight = -Infinity; // 圖小的時候，放不下的時間標籤就跳過
    for (let t = Math.ceil((tStart - tz) / minorT) * minorT + tz; t <= tEnd; t += minorT) {
      const major = (t - tz) % majorT === 0;
      ctx.strokeStyle = major ? c.gridMajor : c.grid;
      const x = Math.round(X(t)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(x, pad.t);
      ctx.lineTo(x, pad.t + ph);
      ctx.stroke();
      if (major) {
        ctx.fillStyle = c.ink3;
        ctx.font = `11px ${c.font}`;
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        const clock = fmtClock(new Date(t));
        const label = majorT >= 60e3 ? clock.slice(0, 5) : clock;
        const half = ctx.measureText(label).width / 2;
        if (x - half >= labelRight + 6) {
          ctx.fillText(label, x, pad.t + ph + 7);
          labelRight = x + half;
        }
      }
    }

    // 上限以上：禁區
    const yLim = Y(limit);
    if (!this._pattern) this._pattern = hatchPattern(ctx, c.red);
    ctx.save();
    ctx.fillStyle = this._pattern;
    ctx.fillRect(pad.l, pad.t, pw, yLim - pad.t);
    ctx.restore();

    // 學習區段：底色先畫（在曲線下面），標籤和結束線最後畫（在曲線上面）
    const bands = [];
    for (const r of runs) {
      if (r.start === null || r.start === undefined) continue;
      const end = r.end ?? tEnd;
      if (end < tStart || r.start > tEnd) continue;
      const x0 = Math.max(pad.l, X(r.start));
      const x1 = Math.min(pad.l + pw, X(end));
      bands.push([r, x0, x1]);
      ctx.save();
      ctx.globalAlpha = r.remat === false ? 0.16 : 0.08;
      ctx.fillStyle = r.remat === false ? c.amber : c.ink;
      ctx.fillRect(x0, pad.t, Math.max(1, x1 - x0), ph);
      ctx.restore();
    }
    const drawBandMarks = () => {
      let lastLabelRight = -Infinity; // 結束標籤太近時往上疊，避免重疊
      let lastLevel = 0;
      for (const [r, x0, x1] of bands) {
        if (x1 - x0 >= 56) {
          ctx.save();
          ctx.beginPath();
          ctx.rect(x0, 0, Math.max(0, x1 - x0), h);
          ctx.clip();
          const title = `學習 ${r.label !== null && r.label !== undefined ? labelName(r.label, r.name) : r.name ?? ""}`;
          const sub = r.remat === false ? "remat 關" : r.remat === true ? "remat 開" : "";
          ctx.textAlign = "left";
          ctx.textBaseline = "top";
          ctx.font = `bold 12px ${c.font}`;
          const w1 = ctx.measureText(title).width;
          ctx.font = `12px ${c.font}`;
          const w2 = ctx.measureText(sub).width;
          ctx.fillStyle = c.paper; // 標籤底色，蓋住禁區的斜線
          ctx.globalAlpha = 0.9;
          ctx.fillRect(x0 + 3, pad.t + 3, Math.max(w1, w2) + 7, 35);
          ctx.globalAlpha = 1;
          ctx.fillStyle = r.remat === false ? c.amberText : c.ink;
          ctx.font = `bold 12px ${c.font}`;
          ctx.fillText(title, x0 + 6, pad.t + 6);
          ctx.font = `12px ${c.font}`;
          ctx.fillText(sub, x0 + 6, pad.t + 22);
          ctx.restore();
        }
        if (r.peak && r.status === "done") {
          const y = Math.round(Y(r.peak)) + 0.5;
          ctx.save();
          ctx.strokeStyle = c.ink;
          ctx.setLineDash([4, 3]);
          ctx.beginPath();
          ctx.moveTo(x0, y);
          ctx.lineTo(x1, y);
          ctx.stroke();
          ctx.restore();
        }
        if (r.end !== null && r.end !== undefined && r.end <= tEnd) {
          const xe = Math.round(X(r.end)) + 0.5;
          const bad = r.status !== "done";
          ctx.strokeStyle = bad ? c.red : c.ink;
          ctx.lineWidth = bad ? 2 : 1;
          ctx.beginPath();
          ctx.moveTo(xe, pad.t);
          ctx.lineTo(xe, pad.t + ph);
          ctx.stroke();
          ctx.lineWidth = 1;
          const text = r.status === "done" ? fmtSeconds(r.trainS) : r.status === "oom" ? "OOM" : "中止";
          ctx.font = `bold 12px ${c.font}`;
          ctx.textBaseline = "top";
          const tw = ctx.measureText(text).width;
          const right = xe + 4 + tw <= pad.l + pw;
          ctx.textAlign = right ? "left" : "right";
          const tx = right ? xe + 4 : xe - 4;
          const bx = right ? tx - 2 : tx - tw - 2;
          const level = bx < lastLabelRight + 4 ? Math.min(lastLevel + 1, 4) : 0;
          lastLabelRight = bx + tw + 4;
          lastLevel = level;
          const ty = pad.t + ph - 22 - level * 18;
          ctx.fillStyle = c.paper;
          ctx.fillRect(bx, ty, tw + 4, 16);
          ctx.fillStyle = bad ? c.red : c.ink;
          ctx.fillText(text, tx, ty + 2);
        }
      }
    };

    // 縱軸刻度
    ctx.font = `11px ${c.font}`;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let m = 256; m < yMax; m += 256) {
      if (Math.abs(m - limit) < 1) continue;
      ctx.fillStyle = c.ink3;
      ctx.fillText(String(m), pad.l - 8, Y(m));
    }
    ctx.textBaseline = "bottom";
    ctx.textAlign = "left";
    if (!small) ctx.fillText("MiB", 8, pad.t - 8);

    // 曲線：上限以下藍、以上紅
    const pts = [];
    for (const s of visible) pts.push([X(Math.max(s.t, tStart)), Y(s.mem), s.t]);
    const tracePath = (close) => {
      const p = new Path2D();
      let open = false;
      let startX = 0;
      let prevT = null;
      let lastX = 0;
      const flush = () => {
        if (open && close) {
          p.lineTo(lastX, pad.t + ph);
          p.lineTo(startX, pad.t + ph);
          p.closePath();
        }
      };
      for (const [x, y, t] of pts) {
        if (!open || t - prevT > GAP_MS) {
          flush();
          if (close) {
            p.moveTo(x, pad.t + ph);
            p.lineTo(x, y);
          } else p.moveTo(x, y);
          startX = x;
          open = true;
        } else p.lineTo(x, y);
        prevT = t;
        lastX = x;
      }
      flush();
      return p;
    };
    if (pts.length) {
      const area = tracePath(true);
      const line = tracePath(false);
      const stale = !live;
      ctx.save();
      ctx.beginPath();
      ctx.rect(pad.l, yLim, pw, pad.t + ph - yLim);
      ctx.clip();
      ctx.fillStyle = c.ink;
      ctx.globalAlpha = 0.07;
      ctx.fill(area);
      ctx.globalAlpha = stale ? 0.45 : 1;
      ctx.strokeStyle = c.ink;
      ctx.lineWidth = 2;
      ctx.lineJoin = "round";
      ctx.stroke(line);
      ctx.restore();
      ctx.save();
      ctx.beginPath();
      ctx.rect(pad.l, pad.t, pw, yLim - pad.t);
      ctx.clip();
      ctx.fillStyle = c.red;
      ctx.globalAlpha = 0.16;
      ctx.fill(area);
      ctx.globalAlpha = stale ? 0.5 : 1;
      ctx.strokeStyle = c.red;
      ctx.lineWidth = 2.5;
      ctx.lineJoin = "round";
      ctx.stroke(line);
      ctx.restore();
    }

    // 上限線
    ctx.strokeStyle = c.red;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(pad.l, Math.round(yLim) + 0.5);
    ctx.lineTo(pad.l + pw, Math.round(yLim) + 0.5);
    ctx.stroke();
    ctx.lineWidth = 1;
    ctx.font = `bold 11px ${c.font}`;
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    ctx.fillStyle = c.red;
    ctx.fillText(String(Math.round(limit)), pad.l - 8, yLim);
    ctx.textAlign = "left";
    ctx.textBaseline = "bottom";
    const limText = `上限 ${limit % 1024 === 0 ? `${limit / 1024} GiB` : `${Math.round(limit)} MiB`}`;
    const lw = ctx.measureText(limText).width;
    ctx.fillStyle = c.paper;
    ctx.fillRect(pad.l + 6, yLim - 18, lw + 8, 16);
    ctx.fillStyle = c.red;
    ctx.fillText(limText, pad.l + 10, yLim - 3);

    drawBandMarks();

    // 筆尖和右側數值
    if (last && last.t >= tStart) {
      const x = X(last.t);
      const y = Y(last.mem);
      const over = last.mem > limit;
      ctx.fillStyle = over ? c.red : c.ink;
      ctx.globalAlpha = live ? 1 : 0.5;
      ctx.beginPath();
      ctx.arc(x, y, 4.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.globalAlpha = 1;
      const text = fmt(last.mem);
      ctx.font = `bold 13px ${c.font}`;
      const tw = ctx.measureText(text).width;
      const ty = Math.min(Math.max(y, pad.t + 9), pad.t + ph - 9);
      ctx.fillStyle = over ? c.red : c.ink;
      ctx.beginPath();
      ctx.roundRect(pad.l + pw + 6, ty - 10, tw + 12, 20, 4);
      ctx.fill();
      ctx.fillStyle = "#fff";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(text, pad.l + pw + 12, ty + 0.5);
    }

    // 滑鼠所在位置
    this._drawHover(ctx, { pad, pw, ph, X, Y, samples, tStart, span, c });

    if (!samples.length) {
      ctx.fillStyle = c.ink2;
      ctx.font = `14px ${c.font}`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(small ? "連上樹莓派後開始畫" : "連上樹莓派後，記憶體曲線會從這裡開始畫", pad.l + pw / 2, pad.t + ph / 2);
    }
  }

  _drawHover(ctx, { pad, pw, ph, X, Y, samples, tStart, span, c }) {
    const hx = this.hoverX;
    if (hx === null || hx < pad.l || hx > pad.l + pw || !samples.length) {
      this.tooltip.hidden = true;
      return;
    }
    const t = tStart + ((hx - pad.l) / pw) * span;
    let i = lowerBound(samples, t);
    if (i >= samples.length) i = samples.length - 1;
    if (i > 0 && Math.abs(samples[i - 1].t - t) < Math.abs(samples[i].t - t)) i -= 1;
    const s = samples[i];
    if (Math.abs(s.t - t) > GAP_MS) {
      this.tooltip.hidden = true;
      return;
    }
    const x = X(s.t);
    ctx.save();
    ctx.strokeStyle = c.ink2;
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(Math.round(x) + 0.5, pad.t);
    ctx.lineTo(Math.round(x) + 0.5, pad.t + ph);
    ctx.stroke();
    ctx.restore();
    ctx.fillStyle = c.ink;
    ctx.beginPath();
    ctx.arc(x, Y(s.mem), 3.5, 0, Math.PI * 2);
    ctx.fill();

    const tip = this.tooltip;
    tip.hidden = false;
    tip.querySelector("[data-k=time]").textContent = fmtClock(new Date(s.t));
    tip.querySelector("[data-k=mem]").textContent = `${fmt(s.mem)} MiB`;
    tip.querySelector("[data-k=temp]").textContent = `${fmt(s.temp, 1)} °C`;
    tip.querySelector("[data-k=mhz]").textContent = `${fmt(s.mhz)} MHz`;
    const box = this.canvas.getBoundingClientRect();
    const tw = tip.offsetWidth;
    const left = x + 14 + tw > box.width ? x - 14 - tw : x + 14;
    tip.style.transform = `translate(${Math.round(left)}px, ${Math.round(pad.t + 8)}px)`;
  }
}

export class Sparkline {
  /**
   * @param {HTMLCanvasElement} canvas
   * @param {{min:number, max:number, threshold?:number, decimals?:number}} opts
   */
  constructor(canvas, opts) {
    this.canvas = canvas;
    this.opts = opts;
    new ResizeObserver(() => this.redraw?.()).observe(canvas);
  }

  draw(samples, key, tStart, tEnd, color) {
    this.redraw = () => this.draw(samples, key, tStart, tEnd, color);
    const c = colors();
    const { ctx, w, h } = setupCanvas(this.canvas);
    ctx.clearRect(0, 0, w, h);
    const i0 = Math.max(0, lowerBound(samples, tStart) - 1);
    const pts = samples.slice(i0).filter((s) => Number.isFinite(s[key]));
    let lo = this.opts.min;
    let hi = this.opts.max;
    for (const s of pts) {
      lo = Math.min(lo, s[key]);
      hi = Math.max(hi, s[key]);
    }
    const X = (t) => ((t - tStart) / (tEnd - tStart)) * (w - 4) + 1;
    const Y = (v) => h - 2 - ((v - lo) / (hi - lo || 1)) * (h - 4);

    if (this.opts.threshold !== undefined && this.opts.threshold <= hi) {
      const y = Math.round(Y(this.opts.threshold)) + 0.5;
      ctx.save();
      ctx.strokeStyle = c.red;
      ctx.globalAlpha = 0.7;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
      ctx.restore();
    }
    if (!pts.length) return;
    ctx.strokeStyle = color || c.ink;
    ctx.lineWidth = 1.5;
    ctx.lineJoin = "round";
    ctx.beginPath();
    let prev = null;
    for (const s of pts) {
      const x = X(Math.max(s.t, tStart));
      const y = Y(s[key]);
      if (prev === null || s.t - prev > GAP_MS) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
      prev = s.t;
    }
    ctx.stroke();
    const lastPt = pts[pts.length - 1];
    ctx.fillStyle = color || c.ink;
    ctx.beginPath();
    ctx.arc(X(lastPt.t), Y(lastPt[key]), 2.5, 0, Math.PI * 2);
    ctx.fill();
  }
}

/** 在小格子裡畫一張縮圖（學習用的 60 張） */
export function drawTile(ctx, drawable, srcW, srcH, x, y, size) {
  const s = Math.min(srcW, srcH);
  ctx.drawImage(drawable, (srcW - s) / 2, (srcH - s) / 2, s, s, x, y, size, size);
}
