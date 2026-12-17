// CORe50 的物件編號和名稱，和 EAI-project src/core50.py 一致：
// 標籤 0–49 對應 o1–o50，每 5 個物件是同一類。

export const NUM_CLASSES = 50;

export const CATEGORIES = [
  "插頭轉接器", "手機", "剪刀", "燈泡", "罐子",
  "眼鏡", "球", "麥克筆", "杯子", "遙控器",
];

/** 標籤 → 「剪刀 #2」；樹莓派有給 name 就用它的 */
export function labelName(label, piName) {
  if (piName) return piName;
  if (!Number.isInteger(label) || label < 0) return "未知";
  const cat = CATEGORIES[Math.floor(label / 5)];
  return cat ? `${cat} #${(label % 5) + 1}` : `類別 ${label}`;
}

/** 標籤 → 「o12」 */
export function objectCode(label) {
  return Number.isInteger(label) && label >= 0 ? `o${label + 1}` : "";
}

const CORE50_FILE = /C_(\d{2})_(\d{2})_(\d{3})/;
const OBJECT_TOKEN = /(?:^|[\\/_\-\s.])o(\d{1,2})(?=$|[\\/_\-\s.])/i;
const SESSION_TOKEN = /(?:^|[\\/_\-\s.])s(\d{1,2})(?=$|[\\/_\-\s.])/i;

/**
 * 從檔名或路徑找出物件標籤（0–49），找不到回傳 null。
 * 認得 CORe50 的 `C_11_12_000.png`（session 11、物件 12），以及路徑裡的 `o12`。
 */
export function parseLabel(path) {
  if (!path) return null;
  const m = CORE50_FILE.exec(path);
  if (m) return inRange(Number(m[2]) - 1);
  const o = OBJECT_TOKEN.exec(path);
  return o ? inRange(Number(o[1]) - 1) : null;
}

/** 從檔名或路徑找出 session（1–11），找不到回傳 null */
export function parseSession(path) {
  if (!path) return null;
  const m = CORE50_FILE.exec(path);
  if (m) return Number(m[1]);
  const s = SESSION_TOKEN.exec(path);
  return s ? Number(s[1]) : null;
}

function inRange(label) {
  return label >= 0 && label < NUM_CLASSES ? label : null;
}

/** 依類別分組的 <optgroup>，給選單用 */
export function fillLabelSelect(select, { emptyText = null, learned = null } = {}) {
  const keep = select.value;
  select.replaceChildren();
  if (emptyText !== null) {
    const o = document.createElement("option");
    o.value = "";
    o.textContent = emptyText;
    select.append(o);
  }
  CATEGORIES.forEach((cat, c) => {
    const g = document.createElement("optgroup");
    g.label = cat;
    for (let i = 0; i < 5; i++) {
      const label = c * 5 + i;
      const o = document.createElement("option");
      o.value = String(label);
      const mark = learned && learned.has(label) ? "（已學過）" : "";
      o.textContent = `${labelName(label)}　${objectCode(label)}${mark}`;
      g.append(o);
    }
    select.append(g);
  });
  select.value = keep;
}
