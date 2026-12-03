"""事件抽取的測試集評估（spec 里程碑 3、CLAUDE.md「提示的回歸測試」）。

eval/extraction_testset.csv 是 100 則人工標註的新聞。每改一次提示（extraction_prompt.py），
或要換模型時，用同一組新聞重跑：

    uv run finance-monitor extract-eval --model claude-haiku-5-5
    uv run finance-monitor extract-eval --model claude-haiku-5-5 --title-only

主要指標（spec「建議的成功指標」：事件類型與實體都正確的比例，目標 ≥ 85%）定義為「完全正確」：
1. 是否相關判斷正確；不相關的新聞，判斷為不相關就算完全正確。
2. 相關的新聞：事件類型相同、主角（subject）集合相同、主題集合相同（只比 id，不比方向）。

另外列出：主題方向、因子（含方向）、相關實體、surprise 正負號的一致率，以及「正確的主角
不在候選名單」的次數（代表 tw_aliases.csv、agencies.csv 等字典要補別名，不是提示的問題）。

每次執行的逐則結果存到 eval/results/，摘要附加到 eval/results/history.csv，並和同一模型、
同一模式的歷史最佳比較。標註狀態還有「待確認」時，準確率只能當參考（標註是 Claude 起草的）。
"""

import csv
import hashlib
import json
import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from finance_monitor.clock import utc_now
from finance_monitor.config import ROOT
from finance_monitor.db.models import EVENT_TYPES
from finance_monitor.extraction import ArticleInput, ExtractionResult, Extractor

log = logging.getLogger(__name__)

TESTSET_CSV = ROOT / "eval" / "extraction_testset.csv"
RESULTS_DIR = ROOT / "eval" / "results"
HISTORY_CSV = RESULTS_DIR / "history.csv"
CONFIRMED = "已確認"
HISTORY_FIELDS = (
    "run_at", "testset", "prompt_version", "model", "effort", "mode", "n", "confirmed", "strict",
    "relevance", "event_type", "subjects", "themes", "factors", "invalid", "missing_candidate",
    "cost_usd", "results_file",
)  # fmt: skip

# 每百萬 token 的美元價格：（輸入, 輸出, 快取讀取, 快取寫入）。只用來估算評估成本
PRICES = {
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}


@dataclass(frozen=True)
class TestItem:
    id: str
    source: str
    published_at: datetime | None
    title: str
    summary: str | None
    relevant: bool
    event_type: str | None
    subjects: frozenset[str]
    related: frozenset[str]
    themes: dict[str, int]
    factors: dict[str, int]
    surprise_sign: str | None  # +、-、0
    confirmed: bool


def _ids(text: str) -> frozenset[str]:
    return frozenset(x.strip() for x in text.split("|") if x.strip())


def _signed(text: str, where: str) -> dict[str, int]:
    result = {}
    for part in _ids(text):
        key, _, sign = part.partition(":")
        if sign not in ("+1", "-1"):
            raise ValueError(f"{where}：方向要寫成 :+1 或 :-1：{part}")
        result[key] = int(sign)
    return result


def load_testset(path: Path = TESTSET_CSV) -> list[TestItem]:
    with path.open(encoding="utf-8", newline="") as f:
        rows = [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]
    items, seen = [], set()
    for i, r in enumerate(rows, start=2):
        where = f"{path.name} 第 {i} 行"
        if r["id"] in seen:
            raise ValueError(f"{where} id 重複：{r['id']}")
        seen.add(r["id"])
        if r["relevant"] not in ("0", "1"):
            raise ValueError(f"{where} relevant 必須是 0 或 1")
        relevant = r["relevant"] == "1"
        if relevant and r["event_type"] not in EVENT_TYPES:
            raise ValueError(f"{where} event_type 不合法：{r['event_type']}")
        published = (
            datetime.fromisoformat(r["published_at"].replace("Z", "+00:00"))
            if r["published_at"]
            else None
        )
        items.append(
            TestItem(
                id=r["id"],
                source=r["source"],
                published_at=published,
                title=r["title"],
                summary=r["summary"] or None,
                relevant=relevant,
                event_type=r["event_type"] or None,
                subjects=_ids(r["subjects"]),
                related=_ids(r["related"]),
                themes=_signed(r["themes"], where),
                factors=_signed(r["factors"], where),
                surprise_sign=r["surprise_sign"] or None,
                confirmed=r["status"] == CONFIRMED,
            )
        )
    return items


def testset_hash(path: Path = TESTSET_CSV) -> str:
    """測試集內容的雜湊：標註改過後，準確率只和同一版測試集的紀錄比較。"""
    return "t-" + hashlib.sha256(path.read_bytes()).hexdigest()[:10]


def check_ids(items: list[TestItem], known_ids: set[str]) -> list[str]:
    """標註用到、但實體字典沒有的 id（通常是打錯或還沒執行 universe-sync／graph-sync）。"""
    problems = []
    for item in items:
        used = item.subjects | item.related | set(item.themes) | set(item.factors)
        problems += [f"{item.id}：{x}" for x in sorted(used - known_ids)]
    return problems


# ---------- 評分 ----------


def _sign(x: float) -> str:
    return "+" if x > 0 else "-" if x < 0 else "0"


@dataclass
class Score:
    strict: bool
    relevance: bool
    event_type: bool | None = None  # 只在標註與模型都判斷為相關時有值
    subjects: bool | None = None
    themes: bool | None = None
    theme_directions: bool | None = None
    factors: bool | None = None
    related: bool | None = None
    surprise_sign: bool | None = None
    missing_candidate: list[str] = field(default_factory=list)


def score(item: TestItem, result: ExtractionResult) -> Score:
    missing = sorted(item.subjects - set(result.candidates))
    if result.status not in ("ok", "irrelevant"):
        return Score(strict=False, relevance=False, missing_candidate=missing)
    out = result.output
    predicted_relevant = result.status == "ok"
    if not item.relevant or not predicted_relevant:
        ok = item.relevant == predicted_relevant
        return Score(strict=ok, relevance=ok, missing_candidate=missing)

    roles: dict[str, set[str]] = {"subject": set(), "related": set()}
    for e in out["entities"]:
        roles[e["role"]].add(e["entity_id"])
    themes = {t["theme_id"]: t["direction"] for t in out["themes"]}
    factors = {f["factor_id"]: f["direction"] for f in out["factors"]}
    s = Score(
        strict=False,
        relevance=True,
        event_type=out["event_type"] == item.event_type,
        subjects=roles["subject"] == item.subjects,
        themes=set(themes) == set(item.themes),
        theme_directions=themes == item.themes,
        factors=factors == item.factors,
        related=roles["related"] == item.related,
        surprise_sign=(
            _sign(out["surprise"]) == item.surprise_sign if item.surprise_sign else None
        ),
        missing_candidate=missing,
    )
    s.strict = bool(s.event_type and s.subjects and s.themes)
    return s


# ---------- 執行 ----------


@dataclass
class EvalRun:
    model: str
    effort: str
    mode: str
    prompt_version: str
    items: list[TestItem]
    results: list[ExtractionResult]
    scores: list[Score]
    errors: dict[str, str]  # 呼叫 API 失敗的題目
    testset: str = ""  # testset_hash()

    def rate(self, attr: str) -> tuple[int, int]:
        values = [getattr(s, attr) for s in self.scores if getattr(s, attr) is not None]
        return sum(values), len(values)

    def cost(self) -> float | None:
        price = PRICES.get(self.model)
        if price is None:
            return None
        total = 0.0
        for r in self.results:
            u = r.usage
            total += (
                u.input_tokens * price[0]
                + u.output_tokens * price[1]
                + u.cache_read_tokens * price[2]
                + u.cache_write_tokens * price[3]
            ) / 1e6
        return total


def run_eval(
    extractor: Extractor,
    items: list[TestItem],
    *,
    title_only: bool = False,
    workers: int = 4,
    testset: str = "",
) -> EvalRun:
    def one(item: TestItem) -> ExtractionResult:
        article = ArticleInput(item.source, item.title, item.summary, item.published_at)
        return extractor.extract(article, title_only=title_only)

    results: list[ExtractionResult] = []
    errors: dict[str, str] = {}
    # 第一則先單獨跑，把系統提示寫進快取，其餘的才讀得到
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = []
        for i, item in enumerate(items):
            future = pool.submit(one, item)
            if i == 0:
                future.exception()
            futures.append(future)
        for item, future in zip(items, futures, strict=True):
            try:
                results.append(future.result())
            except Exception as exc:  # API 錯誤：記下來，算答錯
                errors[item.id] = f"{type(exc).__name__}: {exc}"
                results.append(ExtractionResult(status="error", input_mode="title", error=str(exc)))
    scores = [score(item, r) for item, r in zip(items, results, strict=True)]
    return EvalRun(
        model=extractor.model,
        effort=extractor.effort,
        mode="title" if title_only else "full",
        prompt_version=extractor.prompt_version,
        items=items,
        results=results,
        scores=scores,
        errors=errors,
        testset=testset,
    )


def _pct(hit: int, n: int) -> str:
    return f"{hit / n:.1%}（{hit}/{n}）" if n else "—"


def report(run: EvalRun) -> str:
    n = len(run.items)
    strict, _ = run.rate("strict")
    lines = [
        f"模型 {run.model}（effort {run.effort}）、模式 {run.mode}、提示 {run.prompt_version}",
        f"已確認的標註 {sum(i.confirmed for i in run.items)}/{n}"
        + (
            "；有「待確認」的標註，準確率只能當參考"
            if not all(i.confirmed for i in run.items)
            else ""
        ),
        "",
        f"完全正確（目標 ≥ 85%）：{_pct(strict, n)}",
    ]
    for attr, name in (
        ("relevance", "是否相關"),
        ("event_type", "事件類型"),
        ("subjects", "主角"),
        ("themes", "主題"),
        ("theme_directions", "主題含方向"),
        ("factors", "因子含方向"),
        ("related", "相關實體"),
        ("surprise_sign", "surprise 正負號"),
    ):
        lines.append(f"  {name}：{_pct(*run.rate(attr))}")
    statuses = Counter(r.status for r in run.results)
    lines.append(f"  狀態：{dict(statuses)}")
    missing = [
        (i.id, m) for i, s in zip(run.items, run.scores, strict=True) for m in s.missing_candidate
    ]
    if missing:
        lines.append(
            f"  正確的主角不在候選名單 {len(missing)} 次（要補字典別名）："
            + "、".join(f"{i} {m}" for i, m in missing)
        )
    if (cost := run.cost()) is not None:
        lines.append(f"  估計成本：US${cost:.3f}（每則 US${cost / n:.4f}）")

    by_type: dict[str, list[bool]] = {}
    for item, s in zip(run.items, run.scores, strict=True):
        by_type.setdefault(item.event_type or "無關", []).append(s.strict)
    lines.append("")
    lines.append("依標註的事件類型：")
    for key in (*EVENT_TYPES, "無關"):
        if key in by_type:
            lines.append(f"  {key}：{_pct(sum(by_type[key]), len(by_type[key]))}")

    lines.append("")
    lines.append("答錯的題目：")
    for item, r, s in zip(run.items, run.results, run.scores, strict=True):
        if s.strict:
            continue
        got = "無關" if r.status == "irrelevant" else r.status
        if r.status == "ok":
            subj = sorted(e["entity_id"] for e in r.output["entities"] if e["role"] == "subject")
            themes = sorted(t["theme_id"] for t in r.output["themes"])
            got = f"{r.output['event_type']} 主角 {subj} 主題 {themes}"
        want = (
            f"{item.event_type} 主角 {sorted(item.subjects)} 主題 {sorted(item.themes)}"
            if item.relevant
            else "無關"
        )
        lines.append(f"  {item.id} {item.title[:70]}")
        lines.append(f"      標註：{want}")
        lines.append(f"      模型：{got}" + (f"（{r.error}）" if r.error else ""))
    if run.errors:
        lines.append("")
        lines.append(f"API 錯誤 {len(run.errors)} 題：{run.errors}")
    return "\n".join(lines)


def save(run: EvalRun, now: datetime | None = None) -> tuple[Path, dict]:
    """逐則結果寫成 JSONL，摘要附加到 history.csv。回傳（結果檔, 摘要列）。"""
    now = now or utc_now()
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{now:%Y%m%d-%H%M%S}_{run.model}_{run.mode}_{run.prompt_version}.jsonl"
    path = RESULTS_DIR / name
    with path.open("w", encoding="utf-8") as f:
        for item, r, s in zip(run.items, run.results, run.scores, strict=True):
            record = {
                "id": item.id,
                "status": r.status,
                "model": r.model,
                "attempts": r.attempts,
                "candidates": r.candidates,
                "output": r.output if r.output is not None else r.raw,
                "error": r.error,
                "score": asdict(s),
            }
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def rate(attr: str) -> str:
        hit, total = run.rate(attr)
        return f"{hit / total:.4f}" if total else ""

    cost = run.cost()
    row = {
        "run_at": now.isoformat(timespec="seconds"),
        "testset": run.testset,
        "prompt_version": run.prompt_version,
        "model": run.model,
        "effort": run.effort,
        "mode": run.mode,
        "n": len(run.items),
        "confirmed": sum(i.confirmed for i in run.items),
        "strict": rate("strict"),
        "relevance": rate("relevance"),
        "event_type": rate("event_type"),
        "subjects": rate("subjects"),
        "themes": rate("themes"),
        "factors": rate("factors"),
        "invalid": sum(r.status not in ("ok", "irrelevant") for r in run.results),
        "missing_candidate": sum(len(s.missing_candidate) for s in run.scores),
        "cost_usd": f"{cost:.4f}" if cost is not None else "",
        "results_file": name,
    }
    new_file = not HISTORY_CSV.exists()
    with HISTORY_CSV.open("a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        if new_file:
            writer.writeheader()
        writer.writerow(row)
    return path, row


def previous_best(
    model: str, mode: str, testset: str, exclude_file: str | None = None
) -> dict | None:
    """history.csv 裡同一模型、同一模式、同一版測試集的最佳紀錄。"""
    if not HISTORY_CSV.exists():
        return None
    with HISTORY_CSV.open(encoding="utf-8", newline="") as f:
        rows = [
            r
            for r in csv.DictReader(f)
            if r["model"] == model
            and r["mode"] == mode
            and r["testset"] == testset
            and r["results_file"] != exclude_file
        ]
    return max(rows, key=lambda r: float(r["strict"] or 0), default=None)
