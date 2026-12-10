import Link from "next/link";
import { api } from "@/lib/api";
import { MARKETS, lots, pct } from "@/lib/format";
import type { ForeignAccumulation } from "@/lib/types";
import ConditionList from "@/components/ConditionList";
import ErrorBox from "@/components/ErrorBox";

type Search = Promise<Record<string, string | string[] | undefined>>;

/** 布局候選（spec「外資籌碼觀察」v0.26）：外資持續、低調地買進，但股價還沒反映的個股。 */
export default async function Accumulation({ searchParams }: { searchParams: Search }) {
  const sp = await searchParams;
  const market = typeof sp.market === "string" && ["TWSE", "TPEx"].includes(sp.market) ? sp.market : "";
  const params = new URLSearchParams();
  if (market) params.set("market", market);
  let data: ForeignAccumulation;
  try {
    data = await api.foreignAccumulation(params);
  } catch (error) {
    return <ErrorBox error={error} />;
  }
  const r = data.rules;

  return (
    <>
      <h1>外資布局候選</h1>
      <nav className="tabs">
        <Link href="/foreign">買賣超排行</Link>
        <Link href="/foreign/accumulation" aria-current="page">
          布局候選
        </Link>
      </nav>
      <form className="filters" method="get">
        <select name="market" defaultValue={market}>
          <option value="">上市＋上櫃</option>
          <option value="TWSE">上市</option>
          <option value="TPEx">上櫃</option>
        </select>
        <button type="submit">顯示</button>
        <span className="muted">
          資料日期 {data.day ?? "—"}；{data.candidates.length} 檔
        </span>
      </form>
      <div className="card muted">
        看最近 {r.window} 個交易日：① 持續買超（≥ {r.min_buy_days} 天，必要）② 累積買超 ≥ 成交量的{" "}
        {pct(r.min_net_pct, 0).replace("+", "")} ③ 外資持股比率上升 ≥ {(r.min_ratio_change * 100).toFixed(1)}{" "}
        個百分點 ④ 股價比同市場平均多漲不到 {pct(r.max_excess_return, 0).replace("+", "")}（必要）⑤
        進入當日外資買超金額前 {r.top_n} 名不超過 {r.max_top_days} 天。至少 {r.min_conditions} 項成立才列出，
        依成立項數與買超占成交量排序；日均成交金額不到 {(r.min_avg_value / 1e6).toFixed(0)} 百萬元的不列。
        門檻是事先訂的，是否有參考價值要看 <code>foreign-eval</code> 的歷史驗證。
      </div>
      {data.candidates.map((s) => (
        <div className="card" key={s.code}>
          <div className="summary">
            <Link href={`/foreign/${s.code}`}>
              {s.code} {s.name}
            </Link>{" "}
            <span className="tag">{MARKETS[s.market] ?? s.market}</span>{" "}
            <span className="tag">
              {s.met}/{s.conditions.length} 項
            </span>
          </div>
          <div className="meta">
            <span>
              {r.window} 日累積買超 {lots(s.net_sum)} 張，占成交量 {pct(s.net_pct)}
            </span>
            {s.asset_id && <Link href={`/stocks/${encodeURIComponent(s.asset_id)}`}>個股頁</Link>}
          </div>
          <ConditionList conditions={s.conditions} />
        </div>
      ))}
      {!data.candidates.length && <p className="muted">目前沒有符合條件的個股。</p>}
    </>
  );
}
