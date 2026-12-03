"""事件抽取的候選實體（spec「LLM 事件抽取」）：名稱或別名出現在標題、摘要裡的公司、國家與機構。

LLM 只能從候選名單選實體，不在名單裡的放進 unknown_entities。用關鍵字比對而不是把整本
字典給模型，是為了讓「實體一定是新聞裡提到的」，避免模型憑印象補上供應鏈上的公司。

主題與因子是抽象概念，新聞不一定會照字面寫出來，所以不用比對：完整清單直接寫在提示裡
（extraction_prompt.py）。

別名開頭是 = 的詞區分大小寫（例：=UMC 不會比對到 umc），和 news_watchlist.csv 的規則相同。
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from finance_monitor.db.models import Entity
from finance_monitor.ingest.news import compile_terms

CANDIDATE_TYPES = ("company", "country", "agency")
MAX_CANDIDATES = 25  # 超過時保留在文中最早出現的
TYPE_NAMES = {"company": "公司", "country": "國家", "agency": "機構"}


@dataclass(frozen=True)
class EntityInfo:
    id: str
    type: str
    name: str
    aliases: tuple[str, ...]
    us_ticker: str | None = None
    tw_code: str | None = None

    def label(self) -> str:
        """提示裡的一行，例：「TW2330｜台積電（TSMC、Taiwan Semiconductor）｜公司」。"""
        alias_text = "、".join(a.removeprefix("=") for a in self.aliases)
        name = f"{self.name}（{alias_text}）" if alias_text else self.name
        return f"{self.id}｜{name}｜{TYPE_NAMES.get(self.type, self.type)}"


class EntityDictionary:
    """實體字典。candidates() 回傳文字裡提到的公司、國家與機構。"""

    def __init__(self, entities: list[EntityInfo]) -> None:
        self.entities = {e.id: e for e in entities}
        self._patterns = []
        for e in entities:
            if e.type not in CANDIDATE_TYPES:
                continue
            terms = [e.name, *e.aliases]
            if e.us_ticker:
                terms.append("=" + e.us_ticker)  # 代碼區分大小寫（MU、BA 才不會比對到一般字）
            pattern = compile_terms("|".join(t.replace("|", " ") for t in terms))
            if pattern is not None:
                self._patterns.append((e, pattern))

    @classmethod
    def from_db(cls, session: Session) -> "EntityDictionary":
        rows = session.scalars(select(Entity).order_by(Entity.id))
        return cls(
            [
                EntityInfo(e.id, e.type, e.name, tuple(e.aliases or ()), e.us_ticker, e.tw_code)
                for e in rows
            ]
        )

    def ids(self, entity_type: str | None = None) -> set[str]:
        return {i for i, e in self.entities.items() if entity_type in (None, e.type)}

    def candidates(self, *texts: str | None) -> list[EntityInfo]:
        text = "\n".join(t for t in texts if t)
        found: list[tuple[int, str, EntityInfo]] = []
        for entity, pattern in self._patterns:
            if m := pattern.search(text):
                found.append((m.start(), entity.id, entity))
        found.sort(key=lambda x: (x[0], x[1]))
        return [e for _, _, e in found[:MAX_CANDIDATES]]
