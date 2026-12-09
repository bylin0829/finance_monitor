import type { Metadata } from "next";
import Link from "next/link";
import "./globals.css";

export const metadata: Metadata = {
  title: "國際新聞 → 台股",
  description: "國際新聞對台股個股的可能影響（自用研究工具）",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-Hant-TW">
      <body>
        <header className="site">
          <Link href="/" className="brand">
            國際新聞 → 台股
          </Link>
          <nav>
            <Link href="/">事件流</Link>
            <Link href="/calendar">行事曆</Link>
            <Link href="/stocks">個股</Link>
            <Link href="/foreign">外資</Link>
          </nav>
        </header>
        <main>{children}</main>
        <footer className="site">
          自用研究工具，只呈現事件、關聯與歷史統計，非投資建議。信心度來自歷史回測；回測完成前一律為「低」。
        </footer>
      </body>
    </html>
  );
}
