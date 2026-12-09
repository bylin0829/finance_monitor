import type { Condition } from "@/lib/types";

/** 布局訊號的五項條件：✔ 成立、✘ 不成立；必要條件標「必要」。 */
export default function ConditionList({ conditions }: { conditions: Condition[] }) {
  return (
    <ul className="conditions">
      {conditions.map((c) => (
        <li key={c.key} className={c.met ? "met" : "unmet"}>
          <span className="mark">{c.met ? "✔" : "✘"}</span>
          <span className="label">
            {c.label}
            {c.required && <span className="tag">必要</span>}
          </span>
          <span className="muted">{c.detail}</span>
        </li>
      ))}
    </ul>
  );
}
