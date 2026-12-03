"use client";

import { useState } from "react";
import { API_BASE } from "@/lib/api";

type Verdict = "agree" | "disagree";

/** 同意／不同意：寫入 reviews，之後調整權重用。每按一次新增一筆，畫面顯示最新的。 */
export default function ReviewButtons({
  impactId,
  initial,
}: {
  impactId: number;
  initial: Verdict | null;
}) {
  const [verdict, setVerdict] = useState<Verdict | null>(initial);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(next: Verdict) {
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(`${API_BASE}/api/impacts/${impactId}/reviews`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ verdict: next }),
      });
      if (!res.ok) throw new Error(String(res.status));
      setVerdict(next);
    } catch {
      setError("沒有存到");
    } finally {
      setBusy(false);
    }
  }

  return (
    <span style={{ display: "inline-flex", gap: 4, whiteSpace: "nowrap" }}>
      <button aria-pressed={verdict === "agree"} disabled={busy} onClick={() => submit("agree")}>
        同意
      </button>
      <button
        aria-pressed={verdict === "disagree"}
        disabled={busy}
        onClick={() => submit("disagree")}
      >
        不同意
      </button>
      {error && <span className="miss">{error}</span>}
    </span>
  );
}
