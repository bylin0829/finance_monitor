import type { StockPage } from "@/lib/types";

const W = 960;
const H = 260;
const PAD = { top: 12, right: 12, bottom: 24, left: 48 };

/** 收盤價線圖，事件點標在新聞後第一個有行情的日子（▲ 正向、▼ 負向）。 */
export default function PriceChart({
  prices,
  events,
}: {
  prices: StockPage["prices"];
  events: StockPage["events"];
}) {
  if (prices.length < 2) return <p className="muted">還沒有行情。</p>;
  const closes = prices.map((p) => p.close);
  const lo = Math.min(...closes);
  const hi = Math.max(...closes);
  const x = (i: number) => PAD.left + (i / (prices.length - 1)) * (W - PAD.left - PAD.right);
  const y = (v: number) => PAD.top + (1 - (v - lo) / (hi - lo || 1)) * (H - PAD.top - PAD.bottom);
  const line = prices.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(p.close).toFixed(1)}`);

  // 事件時間（UTC）→ 不早於該台北日期的第一個交易日
  const marks = events
    .map((e) => {
      const day = new Date(e.first_seen_at).toLocaleDateString("sv-SE", {
        timeZone: "Asia/Taipei",
      });
      const i = prices.findIndex((p) => p.date >= day);
      return i < 0 ? null : { ...e, i };
    })
    .filter((m) => m !== null);

  const ticks = [0, Math.floor((prices.length - 1) / 2), prices.length - 1];
  return (
    <svg className="chart" viewBox={`0 0 ${W} ${H}`} role="img" aria-label="收盤價與事件">
      {[lo, (lo + hi) / 2, hi].map((v) => (
        <g key={v}>
          <line x1={PAD.left} x2={W - PAD.right} y1={y(v)} y2={y(v)} stroke="var(--line)" />
          <text x={PAD.left - 6} y={y(v) + 4} textAnchor="end" fontSize="11" fill="var(--muted)">
            {v.toFixed(v >= 100 ? 0 : 1)}
          </text>
        </g>
      ))}
      {ticks.map((i) => (
        <text key={i} x={x(i)} y={H - 6} textAnchor="middle" fontSize="11" fill="var(--muted)">
          {prices[i].date.slice(5)}
        </text>
      ))}
      <path d={line.join("")} fill="none" stroke="var(--text)" strokeWidth="1.5" />
      {marks.map((m) => (
        <text
          key={m.impact_id}
          x={x(m.i)}
          y={m.direction > 0 ? y(prices[m.i].close) - 6 : y(prices[m.i].close) + 14}
          textAnchor="middle"
          fontSize="12"
          fill={m.direction > 0 ? "var(--up)" : "var(--down)"}
        >
          <title>{m.summary_zh}</title>
          {m.direction > 0 ? "▲" : "▼"}
        </text>
      ))}
    </svg>
  );
}
