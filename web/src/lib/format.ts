// 顯示用的文字與格式。台股慣例：紅色是上漲、綠色是下跌。
// 自用研究工具：不使用「買進」「賣出」「目標價」等推介用語（spec「法規注意事項」）。

export const EVENT_TYPES: Record<string, string> = {
  EARN: "財報與財測",
  ORDER: "訂單與產品",
  CAPEX: "資本支出",
  TRADE: "貿易與出口管制",
  GEO: "地緣政治",
  MACRO: "總經與央行",
  COMM: "商品與報價",
  REG: "監管與法律",
  SUPPLY: "供應中斷",
};

export const CONFIDENCE: Record<string, string> = { high: "高", medium: "中", low: "低" };

export const CREDIBILITY: Record<string, string> = {
  A: "A 官方",
  B: "B 通訊社",
  C: "C 傳聞",
};

export const SURPRISE_SOURCE: Record<string, string> = {
  consensus: "共識預期",
  market_implied: "市場隱含",
  guidance: "財測",
  llm: "模型判斷",
};

export const BUCKETS: Record<string, string> = {
  before_us_close: "美股收盤前",
  after_us_close: "美股收盤後",
  intraday: "台股盤中",
};

/** 已反映程度：隔夜市場（照抄隔夜基準）隱含的方向與幅度，和判斷比較 */
export const REFLECTION: Record<string, string> = {
  mostly: "多半已反映",
  partial: "部分反映",
  not_yet: "尚未反映",
};

export const RELATIONS: Record<string, string> = {
  self: "自身",
  supplier: "供應商",
  customer: "客戶",
  competitor: "競爭者",
  price_peer: "同業報價",
  theme: "主題曝險",
  industry: "產業",
  factor: "因子曝險",
};

const TAIPEI = "Asia/Taipei";

export function taipeiTime(iso: string): string {
  return new Date(iso).toLocaleString("zh-TW", {
    timeZone: TAIPEI,
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

export function taipeiDate(iso: string): string {
  return new Date(iso).toLocaleDateString("zh-TW", {
    timeZone: TAIPEI,
    month: "2-digit",
    day: "2-digit",
    weekday: "short",
  });
}

export function pct(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined) return "—";
  const sign = value > 0 ? "+" : "";
  return `${sign}${(value * 100).toFixed(digits)}%`;
}

export function rate(value: number | null | undefined): string {
  return value === null || value === undefined ? "—" : `${Math.round(value * 100)}%`;
}

export function signed(value: number, digits = 2): string {
  return `${value > 0 ? "+" : ""}${value.toFixed(digits)}`;
}

export function arrow(direction: number): string {
  return direction > 0 ? "▲" : direction < 0 ? "▼" : "—";
}

export function tone(direction: number | null | undefined): string {
  if (!direction) return "flat";
  return direction > 0 ? "up" : "down";
}

/** 預測方向和實際報酬是否一致：命中、沒中、或還不知道 */
export function verdictOf(direction: number, actual: number | null | undefined): string {
  if (actual === null || actual === undefined) return "pending";
  return direction * actual > 0 ? "hit" : "miss";
}

/** 股數 → 張（1 張 = 1,000 股），帶正負號 */
export function lots(shares: number | null | undefined): string {
  if (shares === null || shares === undefined) return "—";
  const n = Math.round(shares / 1000);
  return `${n > 0 ? "+" : ""}${n.toLocaleString("zh-TW")}`;
}

/** 元 → 億元，帶正負號 */
export function yi(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  const n = value / 1e8;
  return `${n > 0 ? "+" : ""}${n.toFixed(Math.abs(n) >= 10 ? 0 : 1)}`;
}

/** 比率的變化 → 個百分點 */
export function points(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  const n = value * 100;
  return `${n > 0 ? "+" : ""}${n.toFixed(2)}`;
}

export const MARKETS: Record<string, string> = { TWSE: "上市", TPEx: "上櫃" };
