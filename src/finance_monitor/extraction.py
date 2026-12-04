"""事件抽取（spec「LLM 事件抽取」）：一則新聞 → 固定格式的 JSON。

LLM 只負責抽取：事件類型、實體（只能從候選名單選）、主題、因子（最多 2 個）、surprise、
evidence。挑個股、給信心度不是它的工作。

用 structured outputs 保證輸出是合法 JSON；其餘規則（實體在候選名單、因子與主題最多 2 個、
surprise 在 ±2 之間）在這裡檢查。不合規則就帶著錯誤說明重跑一次，再失敗記為 invalid 送人工。
不在候選名單的實體不算錯，移到 unknown_entities。

模型由呼叫端指定（設定 EXTRACT_MODEL，或 extract-eval --model），先用測試集比較再決定。
"""

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from finance_monitor.candidates import EntityDictionary
from finance_monitor.extraction_prompt import build_system_prompt, format_article, output_schema
from finance_monitor.graph import Theme, read_themes

log = logging.getLogger(__name__)

MAX_TOKENS = 8000
MAX_SUBJECTS = 2
MAX_THEMES = 2
MAX_FACTORS = 2
# 這些模型拒答時改由其他模型接手（server-side fallback）；Haiku 沒有這個功能
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5")


@dataclass(frozen=True)
class ArticleInput:
    source: str  # 例：gdelt/reuters.com、rss/fed_press
    title: str
    summary: str | None = None
    published_at: datetime | None = None


@dataclass
class Usage:
    input_tokens: int = 0  # 未快取的輸入
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0

    def add(self, usage: Any) -> None:
        self.input_tokens += getattr(usage, "input_tokens", 0) or 0
        self.cache_read_tokens += getattr(usage, "cache_read_input_tokens", 0) or 0
        self.cache_write_tokens += getattr(usage, "cache_creation_input_tokens", 0) or 0
        self.output_tokens += getattr(usage, "output_tokens", 0) or 0

    @property
    def total_input(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


@dataclass(frozen=True)
class PreparedArticle:
    user_text: str
    candidate_ids: frozenset[str]
    input_mode: str  # full：標題＋摘要；title：只有標題


@dataclass
class ExtractionResult:
    status: str  # ok、irrelevant、invalid、refused
    input_mode: str  # full：標題＋摘要；title：只有標題
    output: dict | None = None  # 檢查與整理後的輸出（ok、irrelevant）
    raw: dict | None = None  # 最後一次的原始輸出
    error: str | None = None
    model: str | None = None  # 實際回應的模型（有 fallback 時可能不同）
    candidates: list[str] = field(default_factory=list)
    attempts: int = 0
    usage: Usage = field(default_factory=Usage)


def prompt_version(themes: list[Theme] | None = None) -> str:
    """提示內容（含範例、主題清單與 JSON schema）的雜湊。提示一改就變。"""
    themes = themes if themes is not None else read_themes()
    text = build_system_prompt(themes) + json.dumps(output_schema(themes), sort_keys=True)
    return "p-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


def source_label(source: str) -> str:
    return f"{source}（官方）" if source.startswith("rss/") else source


def validate(raw: dict, candidate_ids: set[str]) -> tuple[dict, list[str]]:
    """檢查模型輸出，回傳（整理後的輸出, 錯誤清單）。錯誤清單非空就是不合規則。"""
    if not raw.get("relevant"):
        return {"relevant": False}, []
    errors = []
    if raw.get("event_type") is None:
        errors.append("relevant 為 true 時 event_type 不能是 null")
    for key in ("summary_zh", "evidence"):
        if not (raw.get(key) or "").strip():
            errors.append(f"{key} 不能是空字串")
    surprise = raw.get("surprise")
    if not isinstance(surprise, int | float) or not -2 <= surprise <= 2:
        errors.append(f"surprise 必須在 -2 到 2 之間：{surprise}")
        surprise = 0.0
    for key, id_key, limit in (
        ("themes", "theme_id", MAX_THEMES),
        ("factors", "factor_id", MAX_FACTORS),
    ):
        ids = [x[id_key] for x in raw.get(key, [])]
        if len(ids) > limit:
            errors.append(f"{key} 最多 {limit} 個，輸出了 {len(ids)} 個")
        if len(set(ids)) != len(ids):
            errors.append(f"{key} 有重複的 {id_key}")

    # 實體：不在候選名單的移到 unknown_entities；同一實體同時是 subject 與 related 時留 subject
    unknown = [u for u in raw.get("unknown_entities", []) if u.strip()]
    roles: dict[str, str] = {}
    for item in raw.get("entities", []):
        entity_id, role = item["entity_id"], item["role"]
        if entity_id not in candidate_ids:
            unknown.append(entity_id)
        elif roles.get(entity_id) != "subject":
            roles[entity_id] = role
    subjects = [e for e, r in roles.items() if r == "subject"]
    if len(subjects) > MAX_SUBJECTS:
        errors.append(f"subject 最多 {MAX_SUBJECTS} 個，輸出了 {len(subjects)} 個")

    clean = {
        "relevant": True,
        "event_type": raw.get("event_type"),
        "summary_zh": (raw.get("summary_zh") or "").strip(),
        "entities": [{"entity_id": e, "role": r} for e, r in roles.items()],
        "themes": raw.get("themes", []),
        "factors": raw.get("factors", []),
        "surprise": round(float(surprise) * 2) / 2,
        "surprise_basis": (raw.get("surprise_basis") or "").strip(),
        "is_rumor": bool(raw.get("is_rumor")),
        "evidence": (raw.get("evidence") or "").strip(),
        "unknown_entities": list(dict.fromkeys(unknown)),
    }
    return clean, errors


class Extractor:
    """呼叫 Claude API 抽取事件。client 是 anthropic.Anthropic（測試時換成假的）。"""

    def __init__(
        self,
        client: Any,
        model: str,
        entities: EntityDictionary,
        *,
        effort: str = "low",
        themes: list[Theme] | None = None,
    ) -> None:
        self.client = client
        self.model = model
        self.effort = effort
        self.entities = entities
        self.themes = themes if themes is not None else read_themes()
        self.system_prompt = build_system_prompt(self.themes)
        self.schema = output_schema(self.themes)
        self.prompt_version = prompt_version(self.themes)

    def request_params(self, user_text: str) -> dict[str, Any]:
        """一則新聞的請求內容（即時呼叫與 Message Batches 共用；fallback 另外加）。"""
        return {
            "model": self.model,
            "max_tokens": MAX_TOKENS,
            # 系統提示每則新聞都一樣，快取起來
            "system": [
                {"type": "text", "text": self.system_prompt, "cache_control": {"type": "ephemeral"}}
            ],
            "messages": [{"role": "user", "content": user_text}],
            "output_config": {
                "effort": self.effort,
                "format": {"type": "json_schema", "schema": self.schema},
            },
        }

    @staticmethod
    def read_response(response: Any, usage: Usage) -> tuple[str, str | None, str]:
        """回傳（stop_reason, 文字輸出, 實際回應的模型）。"""
        usage.add(response.usage)
        text = next((b.text for b in response.content if b.type == "text"), None)
        return response.stop_reason, text, response.model

    def _call(self, user_text: str, usage: Usage) -> tuple[str, str | None, str]:
        """即時呼叫。API 錯誤直接往外丟。"""
        kwargs = self.request_params(user_text)
        if self.model in FALLBACK_MODELS:
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"
        return self.read_response(self.client.beta.messages.create(**kwargs), usage)

    def prepare(self, article: ArticleInput, *, title_only: bool = False) -> PreparedArticle:
        summary = None if title_only else article.summary
        candidates = self.entities.candidates(article.title, summary)
        published = f"{article.published_at:%Y-%m-%d %H:%M} UTC" if article.published_at else ""
        user_text = format_article(
            source_label(article.source),
            article.title,
            summary,
            [c.label() for c in candidates],
            published,
        )
        return PreparedArticle(
            user_text=user_text,
            candidate_ids=frozenset(c.id for c in candidates),
            input_mode="title" if title_only or not article.summary else "full",
        )

    def extract(self, article: ArticleInput, *, title_only: bool = False) -> ExtractionResult:
        return self.complete(self.prepare(article, title_only=title_only))

    def complete(self, prepared: PreparedArticle, first: Any | None = None) -> ExtractionResult:
        """檢查輸出、不合規則時帶著錯誤說明即時重跑一次。first 是已經拿到的第一次回應
        （Message Batches 的結果）；沒有時第一次也即時呼叫。"""
        result = ExtractionResult(
            status="invalid",
            input_mode=prepared.input_mode,
            candidates=sorted(prepared.candidate_ids),
        )
        feedback = ""
        for attempt in (1, 2):
            result.attempts = attempt
            if attempt == 1 and first is not None:
                stop_reason, text, result.model = self.read_response(first, result.usage)
            else:
                stop_reason, text, result.model = self._call(
                    prepared.user_text + feedback, result.usage
                )
            if stop_reason == "refusal":
                result.status, result.error = "refused", "模型拒答"
                return result
            errors: list[str] = []
            if stop_reason == "max_tokens" or text is None:
                errors = [f"輸出不完整（stop_reason = {stop_reason}）"]
            else:
                try:
                    result.raw = json.loads(text)
                    result.output, errors = validate(result.raw, set(prepared.candidate_ids))
                except (json.JSONDecodeError, KeyError, TypeError) as exc:
                    errors = [f"無法解析輸出：{exc}"]
            if not errors:
                result.status = "ok" if result.output["relevant"] else "irrelevant"
                result.error = None
                return result
            result.error = "；".join(errors)
            log.info("抽取不合規則（第 %d 次）：%s", attempt, result.error)
            feedback = (
                "\n\n注意：上一次對這則新聞的輸出不符合規則："
                + result.error
                + "。請依規則重新輸出完整的 JSON。"
            )
        result.output = None
        return result
