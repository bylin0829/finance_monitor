import Link from "next/link";
import { api } from "@/lib/api";
import { arrow, taipeiDate, taipeiTime, tone } from "@/lib/format";
import type { CalendarItem, ScenarioItem } from "@/lib/types";
import ErrorBox from "@/components/ErrorBox";

function Scenario({ title, items }: { title: string; items: ScenarioItem[] }) {
  return (
    <div>
      <div className="muted">{title}</div>
      {items.length ? (
        items.map((s) => (
          <div key={s.asset_id}>
            <span className={tone(s.score)}>{arrow(s.score)}</span>{" "}
            <Link href={`/stocks/${encodeURIComponent(s.asset_id)}`}>
              {s.code} {s.name}
            </Link>{" "}
            <span className="muted">{s.path_explain.split("；")[0]}</span>
          </div>
        ))
      ) : (
        <div className="muted">尚未計算</div>
      )}
    </div>
  );
}

/** 行事曆（spec「畫面規劃」4）：未來 7 天的排定事件、共識與前值，以及高於／低於預期的劇本
 *  （系統依指標的預設因子或財報公司的圖譜邊算出，scenarios.py）。 */
export default async function Calendar() {
  let items: CalendarItem[];
  try {
    items = await api.calendar(7);
  } catch (error) {
    return <ErrorBox error={error} />;
  }
  const days = new Map<string, CalendarItem[]>();
  for (const item of items) {
    const day = taipeiDate(item.scheduled_at);
    days.set(day, [...(days.get(day) ?? []), item]);
  }

  return (
    <>
      <h1>行事曆</h1>
      <p className="meta">台北時間；含過去 24 小時剛公布的。</p>
      {items.length === 0 && <p className="muted">未來 7 天沒有排定的事件。</p>}
      {[...days.entries()].map(([day, rows]) => (
        <section key={day}>
          <h2>{day}</h2>
          {rows.map((c) => (
            <div key={c.id} className="card">
              <div className="meta">
                <span>{taipeiTime(c.scheduled_at)}</span>
                <span className="tag">{c.kind === "earnings" ? "財報" : c.kind === "central_bank" ? "央行" : "數據"}</span>
              </div>
              <div className="summary">
                {c.event_id ? <Link href={`/events/${c.event_id}`}>{c.name}</Link> : c.name}
              </div>
              <div className="meta">
                <span>共識 {c.consensus ?? "—"}</span>
                <span>前值 {c.previous ?? "—"}</span>
                {c.actual !== null && <span>實際 {c.actual}</span>}
              </div>
              <div className="grid2" style={{ marginTop: 8 }}>
                <Scenario title={c.kind === "earnings" ? "財報優於預期" : "高於預期"} items={c.above} />
                <Scenario title={c.kind === "earnings" ? "財報不如預期" : "低於預期"} items={c.below} />
              </div>
            </div>
          ))}
        </section>
      ))}
    </>
  );
}
