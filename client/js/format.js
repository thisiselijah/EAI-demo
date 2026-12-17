// 數字格式、vcgencmd get_throttled 解讀、下載檔案

export function fmt(n, digits = 0) {
  return Number.isFinite(n) ? n.toFixed(digits) : "—";
}

/** 秒數 → 「8.9 s」「2 分 17 秒」 */
export function fmtSeconds(s) {
  if (!Number.isFinite(s)) return "—";
  if (s < 59.5) return `${s.toFixed(s < 9.95 ? 1 : 0)} s`;
  const m = Math.floor(s / 60);
  const r = Math.round(s - m * 60);
  return r === 60 ? `${m + 1} 分 0 秒` : `${m} 分 ${r} 秒`;
}

export function fmtClock(date) {
  return date.toLocaleTimeString("zh-TW", { hour12: false });
}

// vcgencmd get_throttled 的位元（Raspberry Pi 官方文件）
const NOW_BITS = [
  [0, "電壓不足"],
  [1, "ARM 限頻"],
  [2, "降頻中"],
  [3, "溫度軟限制"],
];
const PAST_BITS = [
  [16, "曾電壓不足"],
  [17, "曾限頻"],
  [18, "曾降頻"],
  [19, "曾達溫度軟限制"],
];

/** "0x50000"（也接受 vcgencmd 原始輸出 "throttled=0x50000" 或數字）→ { ok, now: [...], past: [...] }；沒有資料回傳 null */
export function decodeThrottled(hex) {
  if (hex === undefined || hex === null || hex === "") return null;
  let v = NaN;
  if (typeof hex === "number") v = hex;
  else {
    const m = /0x([0-9a-f]+)/i.exec(String(hex));
    v = m ? parseInt(m[1], 16) : Number(hex);
  }
  if (!Number.isFinite(v)) return null;
  const now = NOW_BITS.filter(([b]) => v & (1 << b)).map(([, t]) => t);
  const past = PAST_BITS.filter(([b]) => v & (1 << b)).map(([, t]) => t);
  return { value: v, ok: v === 0, now, past };
}

export function download(filename, text, type = "text/plain") {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function stamp(date = new Date()) {
  const p = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}${p(date.getMonth() + 1)}${p(date.getDate())}-${p(date.getHours())}${p(date.getMinutes())}${p(date.getSeconds())}`;
}

/** localStorage 在某些情境會丟例外（隱私模式、file://），失敗就當作沒有 */
export const store = {
  get(key, fallback = null) {
    try {
      const v = localStorage.getItem(key);
      return v === null ? fallback : v;
    } catch {
      return fallback;
    }
  },
  set(key, value) {
    try {
      localStorage.setItem(key, value);
    } catch {
      /* 不保存也沒關係 */
    }
  },
};
