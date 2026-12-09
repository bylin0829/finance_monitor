import Link from "next/link";
import { api } from "@/lib/api";
import { MARKETS, lots, pct, points, tone, yi } from "@/lib/format";
import type { ForeignRank } from "@/lib/types";
import ErrorBox from "@/components/ErrorBox";

type Search = Promise<Record<string, string | string[] | undefined>>;

const DAYS = [1, 5, 20];

function one(value: string | string[] | undefined): string {
  return typeof value === "string" ? value : "";
}

/** 外資買賣超排行（spec「外資籌碼觀察」v0.26）：最近 1／5／20 個交易日，依金額排序。 */
export default async function ForeignRankPage({ searchParams }: { searchParams: Search }) {
  const sp = await searchParams;
  const days = DAYS.includes(Number(sp.days)) ? Number(sp.days) : 5;
  const side = one(sp.side) === "sell" ? "sell" : "buy";
  const market = ["TWSE", "TPEx"].includes(one(sp.market)) ? one(sp.market) : "";

  const params = new URLSearchParams({ days: String(days), side, limit: "50" });
  if (market) params.set("market", market);
  let rank: ForeignRank;
  try {
    rank = await api.foreignRank(params);
  } catch (error) {
    return <ErrorBox error={error} />;
  }

  return (
    <>
      <h1>外資買賣超</h1>
      <nav className="tabs">
        <Link href="/foreign" aria-current="page">
          買賣超排行
        </Link>
        <Link href="/foreign/accumulation">布局候選</Link>
      </nav>
      <form className="filters" method="get">
        <select name="days" defaultValue={String(days)}>
          {DAYS.map((d) => (
            <option key={d} value={d}>
              最近 {d} 個交易日
            </option>
          ))}
        </select>
        <select name="side" defaultValue={side}>
          <option value="buy">買超</option>
          <option value="sell">賣超</option>
        </select>
        <select name="market" defaultValue={market}>
          <option value="">上市＋上櫃</option>
          <option value="TWSE">上市</option>
          <option value="TPEx">上櫃</option>
        </select>
        <button type="submit">顯示</button>
        <span className="muted">資料日期 {rank.day ?? "—"}（交易所收盤後公布，排程每天 22:30 更新）</span>
      </form>
      {rank.rows.length ? (
        <div className="card">
          <table>
            <thead>
              <tr>
                <th className="num">#</th>
                <th>個股</th>
                <th className="num">外資（張）</th>
                <th className="num">金額（億元）</th>
                <th className="num">占成交量</th>
                <th className="num">投信（張）</th>
                <th className="num">持股比率</th>
                <th className="num">變化（百分點）</th>
                <th className="num">同期漲跌</th>
              </tr>
            </thead>
            <tbody>
              {rank.rows.map((r, i) => (
                <tr key={r.code}>
                  <td className="num muted">{i + 1}</td>
                  <td>
                    <Link href={`/foreign/${r.code}`}>
                      {r.code} {r.name}
                    </Link>{" "}
                    <span className="tag">{MARKETS[r.market] ?? r.market}</span>
                  </td>
                  <td className={`num ${tone(r.net)}`}>{lots(r.net)}</td>
                  <td className={`num ${tone(r.net_value)}`}>{yi(r.net_value)}</td>
                  <td className="num">{pct(r.net_pct)}</td>
                  <td className={`num ${tone(r.trust_net)}`}>{lots(r.trust_net)}</td>
                  <td className="num">{r.ratio === null ? "—" : `${(r.ratio * 100).toFixed(2)}%`}</td>
                  <td className={`num ${tone(r.ratio_change)}`}>{points(r.ratio_change)}</td>
                  <td className={`num ${tone(r.ret)}`}>{pct(r.ret)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="muted">
          還沒有外資買賣超資料，先執行 <code>uv run finance-monitor foreign-flows</code>。
        </p>
      )}
      <p className="muted">
        外資指外資及陸資，不含外資自營商。金額是逐日買賣超張數乘上當天收盤價的加總；
        占成交量是同期買賣超股數除以成交股數。
      </p>
    </>
  );
}
