import Link from "next/link";
import { notFound } from "next/navigation";
import { api, ApiError } from "@/lib/api";
import { CONFIDENCE, EVENT_TYPES, arrow, rate, signed, taipeiTime, tone } from "@/lib/format";
import type { ForeignStock, StockPage } from "@/lib/types";
import ErrorBox from "@/components/ErrorBox";
import ForeignFlows from "@/components/ForeignFlows";
import PriceChart from "@/components/PriceChart";

/** 個股頁（spec「畫面規劃」3）：線圖與事件點、圖譜關係、因子敏感度、歷史命中率與基準。 */
export default async function Stock({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  let page: StockPage;
  try {
    page = await api.stock(decodeURIComponent(id));
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) notFound();
    return <ErrorBox error={error} />;
  }
  const { asset, track_record: track } = page;
  // 外資走勢：沒有資料（還沒抓、或不是台股）時不顯示這一節
  let flows: ForeignStock | null = null;
  if (asset.asset_type === "tw_stock") {
    flows = await api.foreignStock(asset.code).catch(() => null);
  }

  return (
    <>
      <h1>
        {asset.code} {asset.name} <span className="tag">{asset.market}</span>
      </h1>

      <div className="card">
        <PriceChart prices={page.prices} events={page.events} />
      </div>

      <div className="grid2">
        <div className="card">
          <div className="muted">系統的 1 日命中率（上線後）</div>
          <div className="stat">{rate(track.hit_rate)}</div>
          <div className="meta">
            <span>同一批樣本的「照抄隔夜」基準 {rate(track.baseline_hit_rate)}</span>
            <span>樣本 {track.n} 天（同一天的事件合併成淨方向）</span>
          </div>
        </div>
        <div className="card">
          <div className="muted">因子敏感度（只列 |t| ≥ 2）</div>
          {page.exposures.length ? (
            <table>
              <thead>
                <tr>
                  <th>因子</th>
                  <th className="num">ρ</th>
                  <th className="num">t</th>
                </tr>
              </thead>
              <tbody>
                {page.exposures.map((e) => (
                  <tr key={e.factor_id}>
                    <td>{e.factor_name}</td>
                    <td className={`num ${tone(e.rho)}`}>{signed(e.rho)}</td>
                    <td className="num">{e.t_stat.toFixed(1)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <p className="muted">沒有顯著的因子敏感度。</p>
          )}
          {page.exposures[0] && (
            <div className="meta">估計區間到 {page.exposures[0].window_end}</div>
          )}
        </div>
      </div>

      <h2>知識圖譜</h2>
      <div className="card">
        {page.relations.length ? (
          <table>
            <thead>
              <tr>
                <th>來源</th>
                <th>關係</th>
                <th>說明</th>
                <th className="num">權重</th>
                <th className="num">曝險</th>
                <th>確認</th>
              </tr>
            </thead>
            <tbody>
              {page.relations.map((r) => (
                <tr key={`${r.from_id}-${r.relation_type}`}>
                  <td>{r.from_name}</td>
                  <td>
                    {r.relation_name}
                    {r.relation_type === "theme" && (
                      <span className={tone(r.direction)}> {r.direction > 0 ? "同向" : "反向"}</span>
                    )}
                  </td>
                  <td className="muted">{r.role ?? ""}</td>
                  <td className="num">{r.weight.toFixed(1)}</td>
                  <td className="num">{r.exposure === null ? "—" : rate(r.exposure)}</td>
                  <td className="muted">
                    {r.verified_at}
                    {r.source_note.includes("待確認") ? "（待確認）" : ""}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="muted">知識圖譜裡沒有指向這檔個股的邊。</p>
        )}
      </div>

      {flows && flows.series.length > 0 && (
        <>
          <h2>
            外資動向 <Link href={`/foreign/${asset.code}`} className="muted">（外資個股頁）</Link>
          </h2>
          <ForeignFlows data={flows} />
        </>
      )}

      <h2>過去 90 天的事件</h2>
      <div className="card">
        {page.events.length ? (
          <table>
            <tbody>
              {page.events.map((e) => (
                <tr key={e.impact_id}>
                  <td className="muted" style={{ whiteSpace: "nowrap" }}>
                    {taipeiTime(e.first_seen_at)}
                  </td>
                  <td>
                    <span className="tag">{EVENT_TYPES[e.event_type]}</span>
                  </td>
                  <td>
                    <Link href={`/events/${e.event_id}`}>{e.summary_zh}</Link>
                    <div className="muted">{e.path_explain}</div>
                  </td>
                  <td className={tone(e.direction)}>{arrow(e.direction)}</td>
                  <td>{CONFIDENCE[e.confidence]}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="muted">過去 90 天沒有影響這檔個股的事件。</p>
        )}
      </div>
    </>
  );
}
