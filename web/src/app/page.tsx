import Link from "next/link";
import { api } from "@/lib/api";
import { EVENT_TYPES, taipeiTime } from "@/lib/format";
import type { EventPage, Status } from "@/lib/types";
import EventMeta from "@/components/EventMeta";
import ErrorBox from "@/components/ErrorBox";
import ImpactTable from "@/components/ImpactTable";

const PAGE_SIZE = 30;

type Search = Promise<Record<string, string | string[] | undefined>>;

function list(value: string | string[] | undefined): string[] {
  if (value === undefined) return [];
  return Array.isArray(value) ? value : [value];
}

/** 事件流（spec「畫面規劃」1）：依時間排列的事件卡片，每張列出前 5 檔受影響個股。 */
export default async function EventFeed({ searchParams }: { searchParams: Search }) {
  const sp = await searchParams;
  const types = list(sp.event_type);
  const minConfidence = typeof sp.min_confidence === "string" ? sp.min_confidence : "";
  const firstOnly = sp.first_only === "true";
  const offset = Number(sp.offset ?? 0) || 0;

  const params = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(offset) });
  types.forEach((t) => params.append("event_type", t));
  if (minConfidence) params.set("min_confidence", minConfidence);
  if (firstOnly) params.set("first_only", "true");

  let page: EventPage;
  let status: Status | null = null;
  try {
    [page, status] = await Promise.all([api.events(params), api.status()]);
  } catch (error) {
    return <ErrorBox error={error} />;
  }

  const pageLink = (nextOffset: number) => {
    const q = new URLSearchParams(params);
    q.delete("limit");
    q.set("offset", String(nextOffset));
    return `/?${q}`;
  };

  return (
    <>
      <h1>事件流</h1>
      {status && (
        <p className="meta">
          <span>最近 24 小時 {status.events_24h} 個事件</span>
          <span>
            最新新聞 {status.latest_article_at ? taipeiTime(status.latest_article_at) : "—"}
          </span>
          <span>行情到 {status.latest_price_date ?? "—"}</span>
          <span>計分 {status.model_version}</span>
        </p>
      )}

      <form className="filters" method="get">
        <fieldset>
          {Object.entries(EVENT_TYPES).map(([code, name]) => (
            <label key={code}>
              <input
                type="checkbox"
                name="event_type"
                value={code}
                defaultChecked={types.includes(code)}
              />{" "}
              {name}
            </label>
          ))}
        </fieldset>
        <label>
          信心度{" "}
          <select name="min_confidence" defaultValue={minConfidence}>
            <option value="">全部</option>
            <option value="medium">中以上</option>
            <option value="high">高</option>
          </select>
        </label>
        <label>
          <input type="checkbox" name="first_only" value="true" defaultChecked={firstOnly} />{" "}
          只看首發
        </label>
        <button type="submit">篩選</button>
      </form>

      {page.events.length === 0 && <p className="muted">沒有符合條件的事件。</p>}
      {page.events.map((e) => (
        <article key={e.id} className="card">
          <EventMeta event={e} />
          <div className="summary">
            <Link href={`/events/${e.id}`}>{e.summary_zh}</Link>
          </div>
          <div className="meta">
            <a href={e.article.url} target="_blank" rel="noreferrer">
              {e.article.title}
            </a>
            <span>{e.article.source.replace(/^(gdelt|rss)\//, "")}</span>
          </div>
          <ImpactTable impacts={e.impacts} />
        </article>
      ))}

      <div className="pager">
        {offset > 0 && <Link href={pageLink(Math.max(0, offset - PAGE_SIZE))}>較新</Link>}
        <span className="muted">
          {page.total ? `${offset + 1}–${Math.min(offset + PAGE_SIZE, page.total)}` : 0} /{" "}
          {page.total}
        </span>
        {offset + PAGE_SIZE < page.total && <Link href={pageLink(offset + PAGE_SIZE)}>較舊</Link>}
      </div>
    </>
  );
}
