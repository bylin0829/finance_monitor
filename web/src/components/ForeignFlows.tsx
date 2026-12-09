import { lots, pct } from "@/lib/format";
import type { ForeignStock } from "@/lib/types";
import ConditionList from "@/components/ConditionList";
import FlowChart from "@/components/FlowChart";

/** 個股的外資走勢：線圖、布局條件、最近 10 個交易日的買賣超。個股頁與外資個股頁共用。 */
export default function ForeignFlows({ data }: { data: ForeignStock }) {
  const recent = data.series.slice(-10).reverse();
  const signal = data.signal;
  return (
    <>
      <div className="card">
        <FlowChart series={data.series} />
      </div>
      <div className="grid2">
        <div className="card">
          <div className="muted">
            布局條件（{data.day ?? "—"}）
            {signal && (
              <>
                ：{signal.conditions.length} 項中 {signal.met} 項成立，
                {signal.candidate ? (
                  <strong>列為布局候選</strong>
                ) : signal.eligible ? (
                  "不是布局候選"
                ) : (
                  "成交太少或資料不齊，不列入"
                )}
              </>
            )}
          </div>
          {signal ? <ConditionList conditions={signal.conditions} /> : <p className="muted">沒有資料。</p>}
        </div>
        <div className="card">
          <div className="muted">最近 10 個交易日（張）</div>
          <table>
            <thead>
              <tr>
                <th>日期</th>
                <th className="num">外資</th>
                <th className="num">投信</th>
                <th className="num">持股比率</th>
                <th className="num">收盤</th>
              </tr>
            </thead>
            <tbody>
              {recent.map((p) => (
                <tr key={p.date}>
                  <td>{p.date.slice(5)}</td>
                  <td className={`num ${(p.foreign_net ?? 0) > 0 ? "up" : (p.foreign_net ?? 0) < 0 ? "down" : "flat"}`}>
                    {lots(p.foreign_net)}
                  </td>
                  <td className="num">{lots(p.trust_net)}</td>
                  <td className="num">{p.foreign_ratio === null ? "—" : pct(p.foreign_ratio, 2).replace("+", "")}</td>
                  <td className="num">{p.close ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </>
  );
}
