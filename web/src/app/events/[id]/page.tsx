import { notFound } from "next/navigation";
import { api, ApiError } from "@/lib/api";
import { BUCKETS, arrow, taipeiTime, tone } from "@/lib/format";
import type { EventDetail } from "@/lib/types";
import EventMeta from "@/components/EventMeta";
import ErrorBox from "@/components/ErrorBox";
import ImpactTable from "@/components/ImpactTable";

const ROLES: Record<string, string> = {
  subject: "主角",
  related: "相關",
  theme: "主題",
  factor: "因子",
};

/** 事件詳情（spec「畫面規劃」2）：所有報導、完整受影響個股與路徑、事後實際走勢與基準對照。 */
export default async function EventPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  let event: EventDetail;
  try {
    event = await api.event(id);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) notFound();
    return <ErrorBox error={error} />;
  }
  const bucket = event.impacts.find((i) => i.outcome)?.outcome?.bucket;

  return (
    <>
      <EventMeta event={event} />
      <h1>{event.summary_zh}</h1>

      <div className="meta">
        {event.entities.map((e) => (
          <span key={`${e.role}-${e.id}`}>
            {ROLES[e.role]}：{e.name}
            {e.direction ? <span className={tone(e.direction)}> {arrow(e.direction)}</span> : null}
          </span>
        ))}
      </div>

      <h2>受影響的個股</h2>
      <p className="meta">
        <span>顏色：實際異常報酬和預測方向一致為綠、相反為紅。</span>
        {bucket && <span>新聞時間：{BUCKETS[bucket]}</span>}
        {event.model_version && <span>計分 {event.model_version}</span>}
      </p>
      <div className="card">
        <ImpactTable impacts={event.impacts} detailed />
      </div>

      <h2>相關報導</h2>
      <div className="card">
        <table>
          <tbody>
            {event.articles.map((a) => (
              <tr key={a.id}>
                <td className="muted" style={{ whiteSpace: "nowrap" }}>
                  {taipeiTime(a.first_seen_at)}
                </td>
                <td>
                  <a href={a.url} target="_blank" rel="noreferrer">
                    {a.title}
                  </a>
                </td>
                <td className="muted">{a.source.replace(/^(gdelt|rss)\//, "")}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
