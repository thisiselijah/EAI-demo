// CORe50 的物件編號和名稱，和 EAI-project src/core50.py 一致：
// 標籤 0–49 對應 o1–o50，每 5 個物件是同一類。

export const NUM_CLASSES = 50;

export const CATEGORIES = [
  "插頭轉接器", "手機", "剪刀", "燈泡", "罐子",
  "眼鏡", "球", "麥克筆", "杯子", "遙控器",
];

export const BACKGROUND_NAME = "背景";

// 自訂名稱（樹莓派 hello、status 的 names），整頁共用一份
let customNames = new Map();

/** names 物件（key 是 label 的字串）→ 換掉整份；有變才回傳 true */
export function setCustomNames(names) {
  const next = new Map();
  for (const [k, v] of Object.entries(names ?? {})) {
    if (/^\d+$/.test(k) && typeof v === "string" && v.trim()) next.set(Number(k), v);
  }
  const same = next.size === customNames.size && [...next].every(([k, v]) => customNames.get(k) === v);
  customNames = next;
  return !same;
}

/** 「沒有物件」的類別（樹莓派 hello、status 的 background），還沒學過是 null。它不是物件，選單裡不列 */
let background = null;

/** 有變才回傳 true */
export function setBackground(label) {
  const next = Number.isInteger(label) ? label : null;
  const changed = next !== background;
  background = next;
  return changed;
}

export function backgroundLabel() {
  return background;
}

export function isBackground(label) {
  return background !== null && label === background;
}

export function customName(label) {
  return customNames.get(label) ?? null;
}

/** 標籤 → 「剪刀 #2」；依序用：樹莓派這次給的 name、自訂名稱、CORe50 的名稱 */
export function labelName(label, piName) {
  if (isBackground(label)) return BACKGROUND_NAME;
  return piName || customNames.get(label) || defaultName(label);
}

/** CORe50 的名稱，不管有沒有改過名 */
export function defaultName(label) {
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
  const group = (title, labels) => {
    if (!labels.length) return;
    const g = document.createElement("optgroup");
    g.label = title;
    for (const label of labels) {
      const o = document.createElement("option");
      o.value = String(label);
      const mark = learned && learned.has(label) ? "（已學過）" : "";
      o.textContent = `${labelName(label)}　${objectCode(label)}${mark}`;
      g.append(o);
    }
    select.append(g);
  };
  // 自己取名的不一定屬於那個位置原本的類別，另外放一組
  group("自訂名稱", [...customNames.keys()].filter((l) => l < NUM_CLASSES && !isBackground(l)).sort((a, b) => a - b));
  CATEGORIES.forEach((cat, c) => {
    group(cat, [0, 1, 2, 3, 4].map((i) => c * 5 + i).filter((l) => !customNames.has(l) && !isBackground(l)));
  });
  select.value = keep;
  if (select.selectedIndex < 0 && emptyText !== null) select.value = ""; // 原本選的變成背景了
}
