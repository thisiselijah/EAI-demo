// 輸入來源：CORe50 圖片資料夾（影格序列）、影片檔、攝影機。
// 三種都提供同樣的介面：目前畫面（drawable）、播放/暫停、把目前畫面編成要送的影像（encode）、
// 平均取樣 n 張給 Learn mode（sample）。送出去的都是中央正方形、縮成 size × size。

import { parseLabel, parseSession } from "./core50.js";

const MAX_SEQUENCE_FRAMES = 3000;

export function centerSquare(w, h) {
  const s = Math.min(w, h);
  return { sx: (w - s) / 2, sy: (h - s) / 2, s };
}

const scratch = document.createElement("canvas");

/** 取中央正方形、縮放、編碼；回傳協定裡 frame 需要的欄位 */
function encodeDrawable(drawable, w, h, size, format, quality) {
  scratch.width = size;
  scratch.height = size;
  const ctx = scratch.getContext("2d");
  const { sx, sy, s } = centerSquare(w, h);
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(drawable, sx, sy, s, s, 0, 0, size, size);
  const url = scratch.toDataURL(format === "png" ? "image/png" : "image/jpeg", quality);
  return { image: url.slice(url.indexOf(",") + 1), format, w: size, h: size };
}

function readBase64(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).slice(String(r.result).indexOf(",") + 1));
    r.onerror = () => reject(r.error ?? new Error(`讀不到 ${file.name}`));
    r.readAsDataURL(file);
  });
}

function waitFor(target, okEvent, failEvent = "error", timeoutMs = 10000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => done(new Error("等候逾時")), timeoutMs);
    const ok = () => done(null);
    const fail = () => done(new Error("載入失敗"));
    function done(err) {
      clearTimeout(timer);
      target.removeEventListener(okEvent, ok);
      target.removeEventListener(failEvent, fail);
      err ? reject(err) : resolve();
    }
    target.addEventListener(okEvent, ok);
    target.addEventListener(failEvent, fail);
  });
}

const nextFrame = () => new Promise((r) => requestAnimationFrame(() => r()));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------------------------------------------------------------------
// 影格序列（CORe50 的 PNG）
// ---------------------------------------------------------------------

/** 選到的檔案依所在資料夾分組，例如選了 s11 會得到 s11/o1 … s11/o50 五十組 */
export function groupImageFiles(entries) {
  const groups = new Map();
  for (const { file, path } of entries) {
    if (!/^image\//.test(file.type) && !/\.(png|jpe?g|webp|bmp)$/i.test(file.name)) continue;
    const dir = path.includes("/") ? path.slice(0, path.lastIndexOf("/")) : "";
    if (!groups.has(dir)) groups.set(dir, []);
    groups.get(dir).push({ file, path });
  }
  const out = [];
  for (const [dir, items] of groups) {
    items.sort((a, b) => a.path.localeCompare(b.path, undefined, { numeric: true }));
    const sample = items[0].path;
    out.push({
      key: dir || items[0].file.name,
      name: dir ? dir.split("/").slice(-2).join("/") : `${items.length} 張圖片`,
      items,
      label: parseLabel(sample),
      session: parseSession(sample),
    });
  }
  out.sort((a, b) => a.key.localeCompare(b.key, undefined, { numeric: true }));
  return out;
}

export class SequenceSource {
  constructor(group, fps = 20) {
    this.kind = "sequence";
    this.group = group; // 換片段再換回來時，還記得自動標記的結果（group.taught）
    this.name = group.name;
    this.gt = group.label;
    this.session = group.session;
    this.items = group.items.slice(0, MAX_SEQUENCE_FRAMES);
    this.truncated = group.items.length > MAX_SEQUENCE_FRAMES;
    this.fps = fps;
    this.bitmaps = [];
    this.index = 0;
    this.playing = false;
    this._clock = 0;
    this._last = null;
    this._b64 = new Map();
    this._dead = false;
    const types = new Set(this.items.map((it) => it.file.type));
    this.originalFormat = types.size === 1 && types.has("image/png") ? "png"
      : types.size === 1 && types.has("image/jpeg") ? "jpeg" : null;
  }

  async load(onProgress) {
    const n = this.items.length;
    for (let i = 0; i < n; i += 24) {
      if (this._dead) return;
      const chunk = this.items.slice(i, i + 24);
      const bitmaps = await Promise.all(chunk.map((it) => createImageBitmap(it.file)));
      this.bitmaps.push(...bitmaps);
      onProgress?.(Math.min(n, i + 24), n);
    }
  }

  get length() {
    return this.bitmaps.length;
  }

  get frameSize() {
    const b = this.bitmaps[this.index];
    return b ? { w: b.width, h: b.height } : { w: 0, h: 0 };
  }

  get drawable() {
    return this.bitmaps[this.index] ?? null;
  }

  get position() {
    return { index: this.index, length: this.length };
  }

  describe() {
    return `${this.length} 張，${this.fps} fps${this.truncated ? `（只載入前 ${MAX_SEQUENCE_FRAMES} 張）` : ""}`;
  }

  play() {
    this.playing = true;
    this._last = null;
  }

  pause() {
    this.playing = false;
  }

  /** 每個 animation frame 呼叫，依經過的時間前進 */
  tick(now) {
    if (!this.playing || this.length === 0) return;
    if (this._last !== null) this._clock += (now - this._last) / 1000;
    this._last = now;
    const step = Math.floor(this._clock * this.fps);
    if (step > 0) {
      this._clock -= step / this.fps;
      this.index = (this.index + step) % this.length;
    }
  }

  async _encodeIndex(i, size, opts) {
    const bmp = this.bitmaps[i];
    if (opts.preferOriginal && this.originalFormat && bmp.width === size && bmp.height === size) {
      if (!this._b64.has(i)) this._b64.set(i, await readBase64(this.items[i].file));
      return { image: this._b64.get(i), format: this.originalFormat, w: size, h: size };
    }
    const format = this.originalFormat === "png" && opts.preferOriginal ? "png" : opts.format;
    return encodeDrawable(bmp, bmp.width, bmp.height, size, format, opts.quality);
  }

  encode(size, opts) {
    if (!this.length) return null;
    return this._encodeIndex(this.index, size, opts);
  }

  /** 平均取樣：300 張取 60 張時是第 0、5、10…295 張，和 src.core50.subsample(keep=0.2) 一樣 */
  async sample(n, size, opts, onFrame) {
    const len = this.length;
    const idx = len <= n ? [...Array(len).keys()] : [...Array(n).keys()].map((i) => Math.floor((i * len) / n));
    const out = [];
    for (let k = 0; k < idx.length; k++) {
      const i = idx[k];
      out.push(await this._encodeIndex(i, size, opts));
      const b = this.bitmaps[i];
      onFrame?.(k, idx.length, b, b.width, b.height);
    }
    return out;
  }

  destroy() {
    this._dead = true;
    this.bitmaps.forEach((b) => b.close?.());
    this.bitmaps = [];
    this._b64.clear();
  }
}

// ---------------------------------------------------------------------
// 影片檔
// ---------------------------------------------------------------------

export class VideoSource {
  constructor(file) {
    this.kind = "video";
    this.name = file.name;
    this.gt = parseLabel(file.name);
    this.session = parseSession(file.name);
    this.url = URL.createObjectURL(file);
    this.video = Object.assign(document.createElement("video"), {
      muted: true, loop: true, playsInline: true, preload: "auto", src: this.url,
    });
  }

  async load() {
    try {
      await waitFor(this.video, "loadeddata");
    } catch {
      throw new Error(`瀏覽器無法播放「${this.name}」，請換成 MP4（H.264）或 WebM`);
    }
  }

  get frameSize() {
    return { w: this.video.videoWidth, h: this.video.videoHeight };
  }

  get drawable() {
    return this.video.readyState >= 2 ? this.video : null;
  }

  get playing() {
    return !this.video.paused && !this.video.ended;
  }

  get position() {
    const v = this.video;
    return { time: v.currentTime, duration: Number.isFinite(v.duration) ? v.duration : null };
  }

  describe() {
    const d = this.video.duration;
    const { w, h } = this.frameSize;
    return `${w}×${h}${Number.isFinite(d) ? `，${d.toFixed(1)} 秒` : ""}`;
  }

  play() {
    this.video.play().catch(() => {});
  }

  pause() {
    this.video.pause();
  }

  tick() {}

  encode(size, opts) {
    const { w, h } = this.frameSize;
    if (!this.drawable || !w) return null;
    return encodeDrawable(this.video, w, h, size, opts.format, opts.quality);
  }

  /** 用另一個 video 元素跳到平均分布的時間點擷取，不影響畫面上的播放 */
  async sample(n, size, opts, onFrame) {
    const d = this.video.duration;
    if (!Number.isFinite(d) || d <= 0) return sampleLive(this, n, size, opts, onFrame);
    const v = Object.assign(document.createElement("video"), { muted: true, preload: "auto", src: this.url });
    await waitFor(v, "loadeddata");
    const out = [];
    try {
      for (let i = 0; i < n; i++) {
        v.currentTime = (d * (i + 0.5)) / n;
        await waitFor(v, "seeked", "error", 5000);
        await nextFrame();
        out.push(encodeDrawable(v, v.videoWidth, v.videoHeight, size, opts.format, opts.quality));
        onFrame?.(i, n, v, v.videoWidth, v.videoHeight);
      }
    } finally {
      v.removeAttribute("src");
      v.load();
    }
    return out;
  }

  destroy() {
    this.video.pause();
    this.video.removeAttribute("src");
    this.video.load();
    URL.revokeObjectURL(this.url);
  }
}

// ---------------------------------------------------------------------
// 攝影機
// ---------------------------------------------------------------------

export class CameraSource {
  constructor() {
    this.kind = "camera";
    this.name = "攝影機";
    this.gt = null;
    this.session = null;
    this.stream = null;
    this.video = Object.assign(document.createElement("video"), { muted: true, playsInline: true });
    this.liveCapture = true; // 學習時是即時連續擷取，要請使用者轉動物體
  }

  async load() {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error("瀏覽器只允許在 https 或 http://localhost 使用攝影機，請改用 localhost 開這個頁面");
    }
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({
        video: { width: { ideal: 640 }, height: { ideal: 480 } },
        audio: false,
      });
    } catch (err) {
      throw new Error(err?.name === "NotAllowedError" ? "沒有攝影機權限，請在網址列旁允許使用攝影機" : `打不開攝影機：${err?.message ?? err}`);
    }
    this.video.srcObject = this.stream;
    await this.video.play();
  }

  get frameSize() {
    return { w: this.video.videoWidth, h: this.video.videoHeight };
  }

  get drawable() {
    return this.video.readyState >= 2 ? this.video : null;
  }

  get playing() {
    return !this.video.paused;
  }

  get position() {
    return {};
  }

  describe() {
    const { w, h } = this.frameSize;
    return w ? `${w}×${h}，即時` : "即時";
  }

  play() {
    this.video.play().catch(() => {});
  }

  pause() {
    this.video.pause();
  }

  tick() {}

  encode(size, opts) {
    const { w, h } = this.frameSize;
    if (!this.drawable || !w) return null;
    return encodeDrawable(this.video, w, h, size, opts.format, opts.quality);
  }

  sample(n, size, opts, onFrame) {
    return sampleLive(this, n, size, opts, onFrame);
  }

  destroy() {
    this.stream?.getTracks().forEach((t) => t.stop());
    this.video.srcObject = null;
  }
}

/** 即時來源：每 0.1 秒擷取一張（60 張約 6 秒） */
async function sampleLive(src, n, size, opts, onFrame) {
  src.play();
  const out = [];
  for (let i = 0; i < n; i++) {
    const { w, h } = src.frameSize;
    out.push(encodeDrawable(src.drawable ?? src.video, w, h, size, opts.format, opts.quality));
    onFrame?.(i, n, src.drawable ?? src.video, w, h);
    await sleep(100);
  }
  return out;
}

// ---------------------------------------------------------------------
// 拖放：資料夾要自己走訪
// ---------------------------------------------------------------------

/** DataTransfer → [{file, path}]，資料夾會遞迴展開 */
export async function filesFromDrop(dt) {
  const entries = [...dt.items].map((it) => it.webkitGetAsEntry?.()).filter(Boolean);
  if (!entries.length) return [...dt.files].map((file) => ({ file, path: file.name }));
  const out = [];
  async function walk(entry, prefix) {
    if (entry.isFile) {
      const file = await new Promise((res, rej) => entry.file(res, rej));
      out.push({ file, path: prefix + entry.name });
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      for (;;) {
        const batch = await new Promise((res, rej) => reader.readEntries(res, rej));
        if (!batch.length) break;
        for (const e of batch) await walk(e, `${prefix}${entry.name}/`);
      }
    }
  }
  for (const e of entries) await walk(e, "");
  return out;
}

/** <input type=file> → [{file, path}] */
export function filesFromInput(input) {
  return [...input.files].map((file) => ({ file, path: file.webkitRelativePath || file.name }));
}
