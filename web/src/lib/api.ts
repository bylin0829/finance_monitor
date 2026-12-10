// 後端 API（uv run finance-monitor serve）。頁面在伺服器端取資料，每次都拿最新的。

import type {
  Asset,
  CalendarItem,
  EventDetail,
  EventPage,
  ForeignAccumulation,
  ForeignRank,
  ForeignStock,
  Overnight,
  StockPage,
  Status,
} from "./types";

export const API_BASE = process.env.NEXT_PUBLIC_API_BASE ?? "http://127.0.0.1:8000";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

async function get<T>(path: string, params?: URLSearchParams): Promise<T> {
  const query = params && params.size ? `?${params}` : "";
  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}${query}`, { cache: "no-store" });
  } catch {
    throw new ApiError(0, `連不上後端（${API_BASE}），先執行 uv run finance-monitor serve`);
  }
  if (!res.ok) {
    throw new ApiError(res.status, `${path}：${res.status}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  status: () => get<Status>("/api/status"),
  overnight: () => get<Overnight>("/api/overnight"),
  events: (params: URLSearchParams) => get<EventPage>("/api/events", params),
  event: (id: string) => get<EventDetail>(`/api/events/${id}`),
  assets: (q?: string) =>
    get<Asset[]>("/api/assets", q ? new URLSearchParams({ q }) : undefined),
  stock: (id: string) => get<StockPage>(`/api/assets/${encodeURIComponent(id)}`),
  foreignRank: (params: URLSearchParams) => get<ForeignRank>("/api/foreign/rank", params),
  foreignAccumulation: (params: URLSearchParams) =>
    get<ForeignAccumulation>("/api/foreign/accumulation", params),
  foreignStock: (code: string) =>
    get<ForeignStock>(`/api/foreign/stocks/${encodeURIComponent(code)}`),
  calendar: (days = 7) => get<CalendarItem[]>("/api/calendar", new URLSearchParams({ days: String(days) })),
};
