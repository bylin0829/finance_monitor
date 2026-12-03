"""事件抽取：提示的範例、輸出檢查、重跑與拒答。用假的 API client，不連網。"""

import json
from types import SimpleNamespace

import pytest

from finance_monitor.candidates import EntityDictionary, EntityInfo
from finance_monitor.db.models import EVENT_TYPES
from finance_monitor.extraction import (
    FALLBACK_BETA,
    ArticleInput,
    Extractor,
    prompt_version,
    validate,
)
from finance_monitor.extraction_prompt import EXAMPLES, build_system_prompt, output_schema
from finance_monitor.factors import FACTOR_CODES
from finance_monitor.graph import Theme, read_themes

THEMES = read_themes()
ENTITIES = EntityDictionary(
    [
        EntityInfo("NVDA", "company", "NVIDIA", ("輝達",), "NVDA"),
        EntityInfo("TW2330", "company", "台積電", ("TSMC",), None, "2330"),
        EntityInfo("FED", "agency", "聯準會", ("Federal Reserve",)),
    ]
)
IRRELEVANT = {
    "relevant": False,
    "event_type": None,
    "summary_zh": "",
    "entities": [],
    "themes": [],
    "factors": [],
    "surprise": 0,
    "surprise_basis": "",
    "is_rumor": False,
    "evidence": "",
    "unknown_entities": [],
}


def _answer(**kw) -> dict:
    base = {
        "relevant": True,
        "event_type": "EARN",
        "summary_zh": "NVIDIA 財測高於預期",
        "entities": [{"entity_id": "NVDA", "role": "subject"}],
        "themes": [{"theme_id": "ai_server", "direction": 1}],
        "factors": [],
        "surprise": 1,
        "surprise_basis": "指引高於共識",
        "is_rumor": False,
        "evidence": "Nvidia forecast beats estimates",
        "unknown_entities": [],
    }
    return {**base, **kw}


class FakeClient:
    """記下每次呼叫的參數，依序回傳準備好的回應。"""

    def __init__(self, *responses: dict | str) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs) -> SimpleNamespace:
        self.calls.append(kwargs)
        r = self.responses.pop(0)
        stop_reason, text = ("refusal", None) if r == "refusal" else ("end_turn", json.dumps(r))
        content = [SimpleNamespace(type="thinking", thinking="")]
        if text is not None:
            content.append(SimpleNamespace(type="text", text=text))
        usage = SimpleNamespace(
            input_tokens=100, output_tokens=50, cache_read_input_tokens=3000,
            cache_creation_input_tokens=0,
        )  # fmt: skip
        return SimpleNamespace(
            stop_reason=stop_reason, content=content, model=kwargs["model"], usage=usage
        )


def _extractor(client: FakeClient, model: str = "claude-haiku-5-5") -> Extractor:
    return Extractor(client, model, ENTITIES, themes=THEMES)


ARTICLE = ArticleInput("gdelt/reuters.com", "Nvidia forecast beats estimates; TSMC rises")


# ---------- 提示與範例 ----------


@pytest.mark.parametrize("index", range(len(EXAMPLES)))
def test_examples_follow_the_rules(index: int):
    """範例本身要通過檢查：範例錯了，模型會學到錯的規則。"""
    article, answer = EXAMPLES[index]
    candidate_ids = {c.split("｜")[0] for c in article["candidates"]}
    clean, errors = validate(answer, candidate_ids)
    assert errors == []
    assert set(answer) == set(output_schema(THEMES)["required"])
    if answer["relevant"]:
        assert not clean["unknown_entities"] or answer["unknown_entities"]
        assert {t["theme_id"] for t in answer["themes"]} <= {t.id for t in THEMES}
        assert {f["factor_id"] for f in answer["factors"]} <= set(FACTOR_CODES)
        assert answer["surprise"] * 2 == int(answer["surprise"] * 2)
    else:
        assert answer == IRRELEVANT


def test_examples_cover_every_event_type_and_two_irrelevant():
    types = [a["event_type"] for _, a in EXAMPLES]
    assert set(EVENT_TYPES) <= set(types)
    assert types.count(None) >= 2


def test_system_prompt_lists_all_themes_and_factors():
    prompt = build_system_prompt(THEMES)
    for t in THEMES:
        assert f"| {t.id} | {t.name} | {t.positive_means} |" in prompt
    for code in FACTOR_CODES:
        assert f"| {code} |" in prompt


def test_prompt_version_changes_with_content():
    assert prompt_version(THEMES) == prompt_version(THEMES)
    changed = [*THEMES[:-1], Theme(THEMES[-1].id, "改名", [], THEMES[-1].positive_means)]
    assert prompt_version(changed) != prompt_version(THEMES)


# ---------- 輸出檢查 ----------


def test_validate_moves_unknown_entities_and_prefers_subject():
    raw = _answer(
        entities=[
            {"entity_id": "NVDA", "role": "related"},
            {"entity_id": "NVDA", "role": "subject"},
            {"entity_id": "LRCX", "role": "related"},
        ],
        unknown_entities=["Houthi"],
        surprise=1.3,
    )
    clean, errors = validate(raw, {"NVDA"})
    assert errors == []
    assert clean["entities"] == [{"entity_id": "NVDA", "role": "subject"}]
    assert clean["unknown_entities"] == ["Houthi", "LRCX"]
    assert clean["surprise"] == 1.5


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (_answer(event_type=None), "event_type"),
        (_answer(summary_zh=" "), "summary_zh"),
        (_answer(surprise=3), "surprise"),
        (_answer(factors=[{"factor_id": f, "direction": 1} for f in FACTOR_CODES[:3]]), "最多 2"),
        (
            _answer(
                themes=[{"theme_id": "hbm", "direction": 1}, {"theme_id": "hbm", "direction": -1}]
            ),
            "重複",
        ),
    ],
)
def test_validate_rejects_rule_violations(raw: dict, message: str):
    _, errors = validate(raw, {"NVDA"})
    assert any(message in e for e in errors)


def test_validate_irrelevant_ignores_other_fields():
    assert validate({**IRRELEVANT, "surprise": 9}, set()) == ({"relevant": False}, [])


# ---------- 呼叫 API ----------


def test_extract_ok_sends_candidates_and_caches_system_prompt():
    client = FakeClient(_answer())
    result = _extractor(client).extract(ARTICLE)
    assert result.status == "ok" and result.attempts == 1
    assert result.candidates == ["NVDA", "TW2330"]
    call = client.calls[0]
    assert "NVDA｜NVIDIA（輝達）｜公司" in call["messages"][0]["content"]
    assert "FED" not in call["messages"][0]["content"]
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert call["output_config"]["effort"] == "low"
    assert "fallbacks" not in call  # Haiku 沒有 server-side fallback
    assert result.usage.total_input == 3100 and result.usage.output_tokens == 50


def test_extract_uses_fallback_on_opus():
    client = FakeClient(_answer())
    _extractor(client, "claude-opus-5-5").extract(ARTICLE)
    assert client.calls[0]["betas"] == [FALLBACK_BETA]
    assert client.calls[0]["fallbacks"] == "default"


def test_extract_title_only_drops_summary():
    client = FakeClient(_answer(), _answer())
    article = ArticleInput("rss/nvda_ir", "NVIDIA results", "Fed and TSMC mentioned here")
    full = _extractor(client).extract(article)
    title = _extractor(client).extract(article, title_only=True)
    assert full.input_mode == "full" and title.input_mode == "title"
    assert "摘要：" in client.calls[0]["messages"][0]["content"]
    assert "rss/nvda_ir（官方）" in client.calls[0]["messages"][0]["content"]
    assert "摘要：" not in client.calls[1]["messages"][0]["content"]
    assert title.candidates == ["NVDA"]


def test_extract_retries_once_with_feedback():
    client = FakeClient(_answer(surprise=5), _answer())
    result = _extractor(client).extract(ARTICLE)
    assert result.status == "ok" and result.attempts == 2
    assert "不符合規則" in client.calls[1]["messages"][0]["content"]
    assert "surprise" in client.calls[1]["messages"][0]["content"]


def test_extract_invalid_after_two_attempts():
    client = FakeClient(_answer(surprise=5), _answer(event_type=None))
    result = _extractor(client).extract(ARTICLE)
    assert result.status == "invalid" and result.output is None
    assert "event_type" in result.error and result.raw["event_type"] is None


def test_extract_irrelevant_and_refusal():
    assert _extractor(FakeClient(IRRELEVANT)).extract(ARTICLE).status == "irrelevant"
    refused = _extractor(FakeClient("refusal")).extract(ARTICLE)
    assert refused.status == "refused" and refused.attempts == 1
