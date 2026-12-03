import Link from "next/link";
import { api } from "@/lib/api";
import type { Asset } from "@/lib/types";
import ErrorBox from "@/components/ErrorBox";

/** 個股搜尋：代號開頭或名稱包含。 */
export default async function Stocks({
  searchParams,
}: {
  searchParams: Promise<{ q?: string }>;
}) {
  const { q } = await searchParams;
  let assets: Asset[];
  try {
    assets = await api.assets(q);
  } catch (error) {
    return <ErrorBox error={error} />;
  }
  return (
    <>
      <h1>個股</h1>
      <form className="filters" method="get">
        <input type="search" name="q" defaultValue={q ?? ""} placeholder="代號或名稱" />
        <button type="submit">搜尋</button>
        <span className="muted">{assets.length} 檔</span>
      </form>
      <div className="card">
        <table>
          <tbody>
            {assets.map((a) => (
              <tr key={a.id}>
                <td>
                  <Link href={`/stocks/${encodeURIComponent(a.id)}`}>{a.code}</Link>
                </td>
                <td>{a.name}</td>
                <td className="muted">{a.market}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
