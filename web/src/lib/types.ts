// 和後端 src/finance_monitor/api/schemas.py 對應。時間一律是 UTC 的 ISO 字串。

export type Article = {
  id: number;
  title: string;
  url: string;
  source: string;
  first_seen_at: string;
};

export type Outcome = {
  day: string;
  bucket: "before_us_close" | "after_us_close" | "intraday";
  car1: number | null;
  car3: number | null;
  car5: number | null;
  drift5: number | null;
  baseline: number;
  overlap: boolean;
};

export type Review = {
  id: number;
  verdict: "agree" | "disagree";
  note: string | null;
  created_at: string;
};

export type Reflection = {
  level: "mostly" | "partial" | "not_yet";
  implied: number;
  sigma: number;
  regressor_id: string;
  regressor_name: string;
  taken_at: string;
};

export type Path = {
  relation_type: string;
  source_id: string;
  contribution: number;
  path_explain: string;
};

export type Impact = {
  id: number;
  asset_id: string;
  code: string;
  name: string;
  direction: number;
  score: number;
  confidence: "high" | "medium" | "low";
  path_explain: string;
  reflection: Reflection | null;
  outcome: Outcome | null;
  paths: Path[];
  review: Review | null;
};

export type EventCard = {
  id: number;
  event_type: string;
  summary_zh: string;
  surprise: number;
  surprise_source: string;
  novelty: number;
  credibility: "A" | "B" | "C";
  first_seen_at: string;
  article: Article;
  article_count: number;
  model_version: string | null;
  impacts: Impact[];
};

export type EntityRef = {
  id: string;
  name: string;
  role: "subject" | "related" | "theme" | "factor";
  direction: number | null;
};

export type EventDetail = EventCard & {
  articles: Article[];
  entities: EntityRef[];
};

export type EventPage = { events: EventCard[]; total: number };

export type Asset = {
  id: string;
  code: string;
  name: string;
  asset_type: string;
  market: string | null;
};

export type StockPage = {
  asset: Asset;
  prices: { date: string; close: number }[];
  events: {
    event_id: number;
    first_seen_at: string;
    event_type: string;
    summary_zh: string;
    impact_id: number;
    direction: number;
    score: number;
    confidence: "high" | "medium" | "low";
    path_explain: string;
  }[];
  relations: {
    from_id: string;
    from_name: string;
    relation_type: string;
    relation_name: string;
    direction: number;
    weight: number;
    exposure: number | null;
    role: string | null;
    verified_at: string;
    source_note: string;
  }[];
  exposures: {
    factor_id: string;
    factor_name: string;
    rho: number;
    t_stat: number;
    window_end: string;
  }[];
  track_record: { n: number; hit_rate: number | null; baseline_hit_rate: number | null };
};

export type ScenarioItem = {
  asset_id: string;
  code: string;
  name: string;
  score: number;
  path_explain: string;
};

export type CalendarItem = {
  id: number;
  scheduled_at: string;
  kind: string;
  indicator: string;
  name: string;
  consensus: number | null;
  previous: number | null;
  actual: number | null;
  released_at: string | null;
  event_id: number | null;
  above: ScenarioItem[];
  below: ScenarioItem[];
};

export type OvernightQuote = {
  asset_id: string;
  name: string;
  last_price: number;
  ref_close: number | null;
  change: number | null;
  last_trade_at: string | null;
};

export type Overnight = { taken_at: string | null; quotes: OvernightQuote[] };

export type Status = {
  model_version: string;
  latest_price_date: string | null;
  latest_article_at: string | null;
  events_24h: number;
};

// ---------- 外資籌碼（spec「外資籌碼觀察」v0.26）：股數是「股」，比率與報酬是小數 ----------

export type ForeignRankRow = {
  code: string;
  name: string;
  market: string;
  asset_id: string | null;
  net: number;
  net_value: number;
  trust_net: number;
  net_pct: number | null;
  ratio: number | null;
  ratio_change: number | null;
  ret: number | null;
  close: number | null;
};

export type ForeignRank = {
  day: string | null;
  days: number;
  side: "buy" | "sell";
  market: string | null;
  rows: ForeignRankRow[];
};

export type Condition = {
  key: string;
  label: string;
  met: boolean;
  required: boolean;
  detail: string;
};

export type Signal = {
  code: string;
  name: string;
  market: string;
  asset_id: string | null;
  candidate: boolean;
  met: number;
  eligible: boolean;
  net_sum: number;
  net_pct: number | null;
  conditions: Condition[];
};

export type ForeignAccumulation = {
  day: string | null;
  rules: Record<string, number>;
  candidates: Signal[];
};

export type FlowPoint = {
  date: string;
  close: number | null;
  foreign_net: number | null;
  trust_net: number | null;
  foreign_ratio: number | null;
};

export type ForeignStock = {
  code: string;
  name: string;
  market: string;
  asset_id: string | null;
  day: string | null;
  series: FlowPoint[];
  signal: Signal | null;
};
