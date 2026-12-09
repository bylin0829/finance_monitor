import type { FlowPoint } from "@/lib/types";

const W = 960;
const PAD = { left: 56, right: 12 };
const PANELS = { price: 140, flow: 110, ratio: 80 };
const GAP = 22;
const H = PANELS.price + PANELS.flow + PANELS.ratio + GAP * 3 + 8;
const TOP = GAP;

function extent(values: number[]): [number, number] {
  const lo = Math.min(...values);
  const hi = Math.max(...values);
  return lo === hi ? [lo - 1, hi + 1] : [lo, hi];
}

/** 外資走勢：收盤價、外資每日買賣超（張，紅色買超、綠色賣超）、外資持股比率，共用時間軸。 */
export default function FlowChart({ series }: { series: FlowPoint[] }) {
  if (series.length < 2) return <p className="muted">還沒有足夠的資料。</p>;
  const n = series.length;
  const step = (W - PAD.left - PAD.right) / n;
  const cx = (i: number) => PAD.left + step * (i + 0.5);

  const top = {
    price: TOP,
    flow: TOP + PANELS.price + GAP,
    ratio: TOP + PANELS.price + PANELS.flow + GAP * 2,
  };
  const scale = (lo: number, hi: number, y0: number, h: number) => (v: number) =>
    y0 + (1 - (v - lo) / (hi - lo)) * h;

  const closes = series.map((p) => p.close).filter((v): v is number => v !== null);
  const [plo, phi] = extent(closes);
  const py = scale(plo, phi, top.price, PANELS.price);
  const priceLine = series
    .map((p, i) => (p.close === null ? null : `${cx(i).toFixed(1)},${py(p.close).toFixed(1)}`))
    .filter(Boolean)
    .map((pt, i) => `${i ? "L" : "M"}${pt}`)
    .join("");

  const flows = series.map((p) => (p.foreign_net ?? 0) / 1000);
  const fmax = Math.max(...flows.map(Math.abs), 1);
  const fy = scale(-fmax, fmax, top.flow, PANELS.flow);

  const ratios = series.map((p) => p.foreign_ratio).filter((v): v is number => v !== null);
  const [rlo, rhi] = ratios.length ? extent(ratios) : [0, 1];
  const ry = scale(rlo, rhi, top.ratio, PANELS.ratio);
  const ratioLine = series
    .map((p, i) =>
      p.foreign_ratio === null ? null : `${cx(i).toFixed(1)},${ry(p.foreign_ratio).toFixed(1)}`,
    )
    .filter(Boolean)
    .map((pt, i) => `${i ? "L" : "M"}${pt}`)
    .join("");

  const label = (y: number, text: string) => (
    <text x={PAD.left} y={y - 8} fontSize="12" fill="var(--muted)">
      {text}
    </text>
  );
  const axis = (y: number, text: string) => (
    <text x={PAD.left - 6} y={y + 4} textAnchor="end" fontSize="11" fill="var(--muted)">
      {text}
    </text>
  );
  const ticks = [0, Math.floor((n - 1) / 2), n - 1];

  return (
    <svg className="chart" viewBox={`0 0 ${W} ${H}`} role="img" aria-label="收盤價、外資買賣超與持股比率">
      {label(top.price, "收盤價")}
      {[plo, phi].map((v) => (
        <g key={`p${v}`}>
          <line x1={PAD.left} x2={W - PAD.right} y1={py(v)} y2={py(v)} stroke="var(--line)" />
          {axis(py(v), v.toFixed(v >= 100 ? 0 : 1))}
        </g>
      ))}
      <path d={priceLine} fill="none" stroke="var(--text)" strokeWidth="1.5" />

      {label(top.flow, "外資買賣超（張）")}
      <line x1={PAD.left} x2={W - PAD.right} y1={fy(0)} y2={fy(0)} stroke="var(--line)" />
      {axis(fy(fmax), `+${Math.round(fmax).toLocaleString("zh-TW")}`)}
      {axis(fy(-fmax), `-${Math.round(fmax).toLocaleString("zh-TW")}`)}
      {flows.map((v, i) => (
        <rect
          key={series[i].date}
          x={cx(i) - Math.max(step * 0.35, 0.5)}
          width={Math.max(step * 0.7, 1)}
          y={Math.min(fy(v), fy(0))}
          height={Math.abs(fy(v) - fy(0))}
          fill={v >= 0 ? "var(--up)" : "var(--down)"}
        >
          <title>{`${series[i].date} 外資 ${Math.round(v).toLocaleString("zh-TW")} 張`}</title>
        </rect>
      ))}

      {label(top.ratio, "外資持股比率")}
      {ratios.length > 0 &&
        [rlo, rhi].map((v) => (
          <g key={`r${v}`}>
            <line x1={PAD.left} x2={W - PAD.right} y1={ry(v)} y2={ry(v)} stroke="var(--line)" />
            {axis(ry(v), `${(v * 100).toFixed(1)}%`)}
          </g>
        ))}
      <path d={ratioLine} fill="none" stroke="var(--accent)" strokeWidth="1.5" />

      {ticks.map((i) => (
        <text key={i} x={cx(i)} y={H - 2} textAnchor="middle" fontSize="11" fill="var(--muted)">
          {series[i].date.slice(5)}
        </text>
      ))}
    </svg>
  );
}
