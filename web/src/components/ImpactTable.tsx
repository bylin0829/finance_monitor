import Link from "next/link";
import type { Impact } from "@/lib/types";
import { CONFIDENCE, REFLECTION, arrow, pct, taipeiTime, tone, verdictOf } from "@/lib/format";
import ReviewButtons from "./ReviewButtons";

function reflectionTitle(i: Impact): string | undefined {
  const r = i.reflection;
  if (!r) return "反應日開盤前沒有隔夜快照或基準係數";
  return (
    `隔夜隱含異常報酬 ${pct(r.implied, 2)}（${r.regressor_name}），` +
    `這檔個股日異常報酬的標準差 ${pct(r.sigma, 2)}；快照 ${taipeiTime(r.taken_at)}`
  );
}

/** 受影響個股：方向、信心度、理由、已反映程度、事後的 1 日異常報酬與「照抄隔夜」基準。 */
export default function ImpactTable({
  impacts,
  detailed = false,
}: {
  impacts: Impact[];
  detailed?: boolean;
}) {
  if (!impacts.length) {
    return <p className="muted">沒有受影響的個股（沒有對應的圖譜路徑或因子敏感度）。</p>;
  }
  return (
    <table className="impacts">
      <thead>
        <tr>
          <th>個股</th>
          <th>方向</th>
          <th className="num">分數</th>
          <th>信心度</th>
          <th>理由</th>
          <th title="反應日開盤前的隔夜行情，是否已經往判斷的方向動了">已反映</th>
          <th className="num" title="反應日的異常報酬">1 日</th>
          {detailed && (
            <>
              <th className="num">3 日</th>
              <th className="num">5 日</th>
              <th className="num" title="反應日開盤到第 5 個交易日收盤">開盤後漂移</th>
              <th title="照抄隔夜基準預測的方向">基準</th>
              <th>覆核</th>
            </>
          )}
        </tr>
      </thead>
      <tbody>
        {impacts.map((i) => {
          const o = i.outcome;
          return (
            <tr key={i.id}>
              <td>
                <Link href={`/stocks/${encodeURIComponent(i.asset_id)}`}>
                  {i.code} {i.name}
                </Link>
              </td>
              <td className={tone(i.direction)}>{arrow(i.direction)}</td>
              <td className="num">{i.score.toFixed(2)}</td>
              <td>{CONFIDENCE[i.confidence]}</td>
              <td className="explain">
                {detailed && i.paths.length
                  ? i.paths.map((p, k) => (
                      <div key={k} className={p.contribution === 0 ? "muted" : undefined}>
                        {p.path_explain}
                        {p.contribution === 0 ? "（不計分）" : ""}
                      </div>
                    ))
                  : i.path_explain}
                {o?.overlap && <div className="muted">同一天還有其他事件影響這檔個股</div>}
              </td>
              <td className={i.reflection ? `reflect-${i.reflection.level}` : "muted"}
                  title={reflectionTitle(i)}>
                {i.reflection ? REFLECTION[i.reflection.level] : "—"}
              </td>
              <td className={`num ${verdictOf(i.direction, o?.car1)}`}>{pct(o?.car1)}</td>
              {detailed && (
                <>
                  <td className={`num ${verdictOf(i.direction, o?.car3)}`}>{pct(o?.car3)}</td>
                  <td className={`num ${verdictOf(i.direction, o?.car5)}`}>{pct(o?.car5)}</td>
                  <td className={`num ${verdictOf(i.direction, o?.drift5)}`}>
                    {pct(o?.drift5)}
                  </td>
                  <td className={o?.baseline ? verdictOf(o.baseline, o.car1) : "muted"}>
                    {o?.baseline ? arrow(o.baseline) : "—"}
                  </td>
                  <td>
                    <ReviewButtons impactId={i.id} initial={i.review?.verdict ?? null} />
                  </td>
                </>
              )}
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
