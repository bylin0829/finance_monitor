import Link from "next/link";
import { notFound } from "next/navigation";
import { api, ApiError } from "@/lib/api";
import { MARKETS } from "@/lib/format";
import type { ForeignStock } from "@/lib/types";
import ErrorBox from "@/components/ErrorBox";
import ForeignFlows from "@/components/ForeignFlows";

/** 個股的外資走勢：全市場個股都有（股票池以外的個股沒有個股頁）。 */
export default async function ForeignStockPage({ params }: { params: Promise<{ code: string }> }) {
  const { code } = await params;
  let data: ForeignStock;
  try {
    data = await api.foreignStock(decodeURIComponent(code));
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) notFound();
    return <ErrorBox error={error} />;
  }
  return (
    <>
      <h1>
        {data.code} {data.name} <span className="tag">{MARKETS[data.market] ?? data.market}</span>
      </h1>
      <nav className="tabs">
        <Link href="/foreign">買賣超排行</Link>
        <Link href="/foreign/accumulation">布局候選</Link>
        {data.asset_id && <Link href={`/stocks/${encodeURIComponent(data.asset_id)}`}>個股頁（新聞事件）</Link>}
      </nav>
      <ForeignFlows data={data} />
    </>
  );
}
