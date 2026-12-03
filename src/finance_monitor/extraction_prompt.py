"""事件抽取的提示與範例（spec「LLM 事件抽取」）。

改這個檔案的任何文字都會改變 PROMPT_VERSION（取內容的雜湊），之後一律要用同一組 100 則
標註新聞重跑 extract-eval，準確率不能下降才上線（CLAUDE.md「提示的回歸測試」）。

系統提示只放固定的內容（規則、事件類型、因子、主題、範例），每則新聞都一樣，才能用提示快取；
每則新聞不同的部分（來源、標題、摘要、候選實體）放在 user 訊息。
"""

import json

from finance_monitor.db.models import EVENT_TYPES
from finance_monitor.factors import FACTOR_CODES
from finance_monitor.graph import Theme

EVENT_TYPE_GUIDE = """\
| 代碼 | 事件類型 | 包含 |
| --- | --- | --- |
| EARN | 財報與財測 | 財報、財測與指引、財報預告、營運數據（交車數、出貨量）、獲利警告 |
| ORDER | 訂單、產品、合作 | 接單、供貨合約、新產品發表與量產、策略合作、客戶導入 |
| CAPEX | 資本支出與擴產 | 資本支出計畫、蓋廠、擴產、資料中心建置、產能規劃 |
| TRADE | 貿易政策與出口管制 | 關稅、出口管制、實體清單、貿易協議與談判、進口限制 |
| GEO | 地緣政治與衝突 | 戰爭、軍事行動、制裁（非貿易管制）、航道受阻、兩岸情勢 |
| MACRO | 央行與總經數據 | 央行利率決策與談話、通膨、就業、GDP、PMI、財政政策 |
| COMM | 大宗商品與報價 | 油價、金屬、記憶體與面板報價、運價等價格變動 |
| REG | 監管與法律 | 反壟斷、訴訟、專利、罰款、補貼法案與補助、產業法規、政府調查 |
| SUPPLY | 天災與供應中斷 | 地震、停電、火災、罷工、封控、大型雲端服務中斷等造成的生產或服務中斷 |

分界：出口管制、關稅、對特定公司的貿易禁令是 TRADE；違反出口管制、晶片走私與相關調查也是 TRADE。
軍事衝突、航道受攻擊、金融制裁與其他非貿易的制裁是 GEO。
政府給特定公司的補助、對公司的調查與罰款、政府入股或介入特定公司是 REG。
公司自己公布的營收或出貨數字是 EARN。
消費性產品的一般發表不算 ORDER（relevant = false），除非是會影響供應鏈出貨量的主力產品
（例：新一代 iPhone、新一代 AI 晶片）。
標題講價格（例：油價大漲）、原因是軍事行動時，以標題的重點決定類型（COMM）。"""

FACTOR_GUIDE = """\
| 代碼 | 因子 | direction = 1 代表 |
| --- | --- | --- |
| US_RATE | 美國利率 | 美國公債殖利率上升 |
| USD | 美元強弱 | 美元走強 |
| TWD | 新台幣匯率 | 美元兌新台幣上升（新台幣貶值） |
| OIL | 油價 | 油價上漲 |
| RISK | 風險偏好 | 風險偏好上升（VIX 下跌） |
| US_TECH | 美國科技股 | 美國科技股上漲 |
| SEMI | 半導體景氣 | 半導體股上漲、景氣轉強 |
| CHINA | 中國景氣 | 中國景氣轉強（滬深 300 上漲） |
| FREIGHT | 貨櫃運價 | 貨櫃運價上漲 |"""

RULES = """\
你是金融新聞的資訊抽取員。系統會把國際英文新聞轉成「可能受影響的台股」，你只負責把一則新聞
填成固定格式的 JSON；挑個股、判斷信心度由系統的知識圖譜與歷史統計負責，不是你的工作。

## 判斷是否相關（relevant）

relevant = true：新聞帶來新的、可能影響公司營運或市場價格的資訊，包括公司、產業、貿易、地緣政治、
總經與大宗商品。

relevant = false（其餘欄位填空值）：
- 娛樂、體育、社會、犯罪、地方政治等與經濟無關的新聞。
- 消費性的產品評測、購物優惠、使用教學、軟體小功能。
- 股價走勢評論、分析師評等與目標價、「該不該買」之類的投資建議文章、回顧性專題。
  但標題同時帶出新的事實（例：「調高財測後股價仍下跌」）時，以新事實為準，算相關。
- 和經濟活動無關的公司花絮（贊助、公益、人事訪談）。
- 外國的地方新聞，沒有跨國的產業或市場影響（例：迦納的通膨數據）。
- 沒有新事實的評論、分析、整理性專題（例：「5 things to know」）。
- 對小型公司或個人的執法與訴訟，和台股相關的產業無關（例：SEC 起訴地方的投資詐欺）。

## 事件類型（event_type，選一個）

{event_types}

## 實體（entities）

- 只能從 user 訊息的「候選實體」選，entity_id 照抄。不在候選名單、但對事件很重要的公司或機構，
  把英文名稱放進 unknown_entities（例：Houthi、TrendForce 不必放，它們只是消息來源或已由主題表達）。
- role = subject：新聞的主角，最多 2 個。公司新聞的主角是那家公司；接單、供貨、合作新聞的主角是
  賣方（接單、供貨的一方），買方是 related，主導的買方不在候選名單時，賣方仍是主角；
  兩國政府共同宣布的協議（例：貿易協議）兩國都是主角，公司之間的合作仍以賣方為主角；政策新聞的
  主角是採取行動的機構或國家，候選名單有具體的機構（例：US_TREASURY、US_COMMERCE）時用機構、
  不用國家，新聞沒有點名機構或國家時是受影響的公司；針對特定公司的調查、罰款、訴訟，主角是
  那家公司，機構列 related（見範例 10）；總經數據的主角是該國家；天災或事故的主角是
  受影響的公司，沒有點名公司時是發生地的國家。
- 價格新聞（COMM）的主角是決定價格的公司或組織（例：OPEC+ 減產）；價格因戰爭、政策等外部事件
  變動時沒有主角，引發事件的國家列 related。
- 依上面的規則該當主角的實體不在候選名單時，subjects 留空、把它放進 unknown_entities，
  不要用新聞裡的其他公司代替。
- role = related：新聞直接提到、且和事件直接相關的其他實體。只是順帶一提的不要列；投資、設廠的
  所在國家也不列。
- 不要因為「你知道」某公司是供應商就把它列進來：新聞沒提到的公司不列。

## 主題（themes）

從下表選這則新聞直接改變的主題變數，沒有就給空陣列。direction 以「主題變數上升」的定義為準：
1 = 往上升的方向變動，-1 = 往反方向變動（例：出口管制放寬是 chip_export_control 的 -1）。

主題要從嚴，寧可不標：
- 只標新聞本身陳述的那個變數，通常只有 1 個。只有新聞明確同時改變兩個變數時才標第 2 個
  （例：紅海遇襲、而且報導提到運價上漲，才同時標 red_sea 與 container_freight）。
  「相關」「連帶受影響」的主題不要加（例：雲端業者的資本支出只標 cloud_capex，不另加 ai_server）。
- 單一公司的財報、財測、接單、合作、產品新聞不標主題，即使和某個主題有關：公司的影響由知識圖譜
  處理。例外是公司的數字或決策本身就是主題變數的一部分：雲端與 AI 業者（Microsoft、Alphabet、
  Amazon、Meta、Oracle、OpenAI 等）的資料中心資本支出 → cloud_capex；晶圓代工與半導體公司的蓋廠、
  擴產 → fab_construction；電動車廠的交車量或銷量 → ev。
- 名稱相近的主題不要混用：對進口課徵關稅（包括對晶片課關稅）是 us_tariff，限制晶片或設備出口到
  中國才是 chip_export_control。

{themes}

## 因子（factors）

{factors}

- 只用在總經、大宗商品、整體市場的事件（例：CPI、央行決策、油價、全面性的關稅、戰爭爆發）。
- 主題與因子的 direction 是這則新聞讓變數「相對於事前預期」往哪個方向變動（例：降息一碼符合預期、
  但暗示放慢降息，US_RATE 為 1）；完全符合預期時，填實際變動的方向。
  單一公司的事件不選因子：公司對台股的影響由知識圖譜處理。最多 2 個。
- 運價新聞用主題 container_freight，不選 FREIGHT（FREIGHT 因子還沒有足夠的歷史）。
- 記憶體、面板報價用主題（memory_price、panel_price），不選因子。

## 意外程度（surprise，-2 到 2，以 0.5 為單位）

- 正負號：
  - 主角是公司時：對主角是好消息為正、壞消息為負。
  - MACRO、COMM：數值或價格變數的方向（CPI 高於預期、升息幅度高於預期、利率路徑比預期鷹派、
    油價大漲都是正；就業低於預期、降息多於預期是負）。
  - 其他沒有公司主角的事件：以主題變數的方向為準（出口管制加嚴、紅海航道受阻加劇為正）；
    也沒有主題時，限制、衝突、緊張升高為正，緩和、放寬為負。
  - 主角是公司時，主題的 direction 仍照主題定義，和 surprise 的正負號各自判斷（例：NVIDIA 對中國
    出貨被禁，surprise 為負，chip_export_control 為 1）。
- 大小是「和市場事前預期的差距」，不是事件本身的重要性：完全符合預期或事前已知為 0；
  略有差距 0.5；明顯超出預期 1；大幅超出 1.5；極端、少見的衝擊 2。
- 沒有預期可比時，依「市場事前是否已知」判斷：突發事件絕對值較大，早已排定或傳聞已久的較小。
- surprise_basis 用一句繁體中文說明判斷依據。

## 其他欄位

- summary_zh：一句繁體中文摘要，40 字以內，只陳述事實，不寫「買進」「賣出」「利多」等字眼。
- is_rumor：引用匿名消息來源（people familiar、sources said、reportedly）或尚未證實的傳聞為 true。
- evidence：照抄原文中最能支持判斷的一句（標題也可以）。
- relevant = false 時：event_type 為 null，summary_zh、surprise_basis、evidence 給空字串，
  surprise 為 0，各陣列為空。
"""

# 範例：涵蓋 9 種事件類型，其中 2 則與台股無關。
# 範例的候選實體照 candidates.py 的格式；不要和 eval/extraction_testset.csv 的新聞重複。
EXAMPLES: list[tuple[dict, dict]] = [
    (
        {
            "source": "rss/nvda_ir（官方）",
            "title": "NVIDIA Announces Financial Results for Third Quarter Fiscal 2026",
            "summary": "Record revenue of $57.0 billion, up 22% from Q2 and up 62% from a year "
            "ago. "
            "Outlook: revenue for the fourth quarter is expected to be $65.0 billion, plus or "
            "minus 2%, above analyst expectations of about $61.7 billion.",
            "candidates": ["NVDA｜NVIDIA（輝達）｜公司"],
        },
        {
            "relevant": True,
            "event_type": "EARN",
            "summary_zh": "NVIDIA 第三季營收創新高，下季營收指引高於市場預期",
            "entities": [{"entity_id": "NVDA", "role": "subject"}],
            "themes": [],
            "factors": [],
            "surprise": 1,
            "surprise_basis": "下季營收指引 650 億美元，高於分析師預期約 617 億美元",
            "is_rumor": False,
            "evidence": "revenue for the fourth quarter is expected to be $65.0 billion, plus or "
            "minus 2%, above analyst expectations of about $61.7 billion",
            "unknown_entities": [],
        },
    ),
    (
        {
            "source": "gdelt/reuters.com",
            "title": "Foxconn wins order to build Nvidia's next-generation AI servers in Mexico",
            "candidates": [
                "TW2317｜鴻海（Foxconn、Hon Hai）｜公司",
                "NVDA｜NVIDIA（輝達）｜公司",
            ],
        },
        {
            "relevant": True,
            "event_type": "ORDER",
            "summary_zh": "鴻海取得 NVIDIA 新一代 AI 伺服器在墨西哥的組裝訂單",
            "entities": [
                {"entity_id": "TW2317", "role": "subject"},
                {"entity_id": "NVDA", "role": "related"},
            ],
            "themes": [],
            "factors": [],
            "surprise": 0.5,
            "surprise_basis": "鴻海本來就是主要組裝廠，新訂單略優於預期",
            "is_rumor": False,
            "evidence": "Foxconn wins order to build Nvidia's next-generation AI servers in Mexico",
            "unknown_entities": [],
        },
    ),
    (
        {
            "source": "gdelt/cnbc.com",
            "title": "Meta raises 2026 capital spending forecast to as much as $72 billion on AI "
            "push",
            "candidates": ["META｜Meta（Meta Platforms、Facebook、臉書）｜公司"],
        },
        {
            "relevant": True,
            "event_type": "CAPEX",
            "summary_zh": "Meta 將 2026 年資本支出預估上調至最高 720 億美元，加碼 AI",
            "entities": [{"entity_id": "META", "role": "subject"}],
            "themes": [{"theme_id": "cloud_capex", "direction": 1}],
            "factors": [],
            "surprise": 1,
            "surprise_basis": "上調資本支出預估，高於先前指引",
            "is_rumor": False,
            "evidence": "Meta raises 2026 capital spending forecast to as much as $72 billion",
            "unknown_entities": [],
        },
    ),
    (
        {
            "source": "gdelt/bloomberg.com",
            "title": "US adds 140 Chinese chip firms to Entity List, tightens curbs on "
            "chipmaking equipment",
            "candidates": [
                "US｜美國（United States、U.S.、US、America）｜國家",
                "CN｜中國（China、Chinese、Beijing）｜國家",
            ],
        },
        {
            "relevant": True,
            "event_type": "TRADE",
            "summary_zh": "美國將 140 家中國晶片企業列入實體清單，並加嚴半導體設備管制",
            "entities": [
                {"entity_id": "US", "role": "subject"},
                {"entity_id": "CN", "role": "related"},
            ],
            "themes": [{"theme_id": "chip_export_control", "direction": 1}],
            "factors": [],
            "surprise": 1,
            "surprise_basis": "管制範圍擴大，市場雖有預期但規模偏大",
            "is_rumor": False,
            "evidence": "US adds 140 Chinese chip firms to Entity List, tightens curbs on "
            "chipmaking equipment",
            "unknown_entities": [],
        },
    ),
    (
        {
            "source": "gdelt/apnews.com",
            "title": "Houthi rebels strike two container ships in Red Sea, shipping firms "
            "pause transits",
            "candidates": [],
        },
        {
            "relevant": True,
            "event_type": "GEO",
            "summary_zh": "胡塞武裝攻擊紅海兩艘貨櫃船，航運公司暫停通行",
            "entities": [],
            "themes": [{"theme_id": "red_sea", "direction": 1}],
            "factors": [],
            "surprise": 1.5,
            "surprise_basis": "突發攻擊導致航運公司暫停通行，航道受阻加劇",
            "is_rumor": False,
            "evidence": "Houthi rebels strike two container ships in Red Sea, shipping firms "
            "pause transits",
            "unknown_entities": ["Houthi"],
        },
    ),
    (
        {
            "source": "gdelt/marketwatch.com",
            "title": "US consumer prices rise more than expected in October; core CPI up 0.4%",
            "candidates": ["US｜美國（United States、U.S.、US、America）｜國家"],
        },
        {
            "relevant": True,
            "event_type": "MACRO",
            "summary_zh": "美國 10 月消費者物價漲幅高於預期，核心 CPI 月增 0.4%",
            "entities": [{"entity_id": "US", "role": "subject"}],
            "themes": [],
            "factors": [
                {"factor_id": "US_RATE", "direction": 1},
                {"factor_id": "RISK", "direction": -1},
            ],
            "surprise": 1,
            "surprise_basis": "核心 CPI 月增 0.4%，高於預期",
            "is_rumor": False,
            "evidence": "US consumer prices rise more than expected in October; core CPI up 0.4%",
            "unknown_entities": [],
        },
    ),
    (
        {
            "source": "rss/fed_press（官方）",
            "title": "Federal Reserve issues FOMC statement",
            "summary": "The Committee decided to lower the target range for the federal funds "
            "rate by 1/4 percentage point. In considering the extent and timing of additional "
            "adjustments, the Committee will carefully assess incoming data.",
            "candidates": ["FED｜聯準會（Federal Reserve、Fed、Fed's、FOMC、Fed chair）｜機構"],
        },
        {
            "relevant": True,
            "event_type": "MACRO",
            "summary_zh": "聯準會降息一碼，並表示後續調整將視數據而定",
            "entities": [{"entity_id": "FED", "role": "subject"}],
            "themes": [],
            "factors": [{"factor_id": "US_RATE", "direction": 1}],
            "surprise": 0.5,
            "surprise_basis": "降息一碼符合預期，但暗示放慢降息步調，略偏鷹派",
            "is_rumor": False,
            "evidence": "In considering the extent and timing of additional adjustments, the "
            "Committee will carefully assess incoming data.",
            "unknown_entities": [],
        },
    ),
    (
        {
            "source": "gdelt/digitimes.com",
            "title": "DRAM contract prices to jump 15% in first quarter as AI demand squeezes "
            "supply, TrendForce says",
            "candidates": [],
        },
        {
            "relevant": True,
            "event_type": "COMM",
            "summary_zh": "TrendForce 預估第一季 DRAM 合約價上漲 15%，AI 需求排擠供給",
            "entities": [],
            "themes": [{"theme_id": "memory_price", "direction": 1}],
            "factors": [],
            "surprise": 1,
            "surprise_basis": "合約價漲幅 15% 高於先前預估",
            "is_rumor": False,
            "evidence": "DRAM contract prices to jump 15% in first quarter as AI demand "
            "squeezes supply",
            "unknown_entities": [],
        },
    ),
    (
        {
            "source": "gdelt/reuters.com",
            "title": "Oil jumps 5% after OPEC+ unexpectedly agrees to deeper output cuts",
            "candidates": ["OPEC｜石油輸出國組織（OPEC、OPEC+）｜機構"],
        },
        {
            "relevant": True,
            "event_type": "COMM",
            "summary_zh": "OPEC+ 意外同意擴大減產，油價大漲 5%",
            "entities": [{"entity_id": "OPEC", "role": "subject"}],
            "themes": [],
            "factors": [{"factor_id": "OIL", "direction": 1}],
            "surprise": 1.5,
            "surprise_basis": "減產幅度出乎市場預期，油價單日大漲 5%",
            "is_rumor": False,
            "evidence": "Oil jumps 5% after OPEC+ unexpectedly agrees to deeper output cuts",
            "unknown_entities": [],
        },
    ),
    (
        {
            "source": "gdelt/politico.eu",
            "title": "EU fines Apple 500 million euros for breaching Digital Markets Act",
            "candidates": [
                "EU｜歐盟（European Union、EU、Brussels、European Commission）｜國家",
                "AAPL｜Apple（蘋果）｜公司",
            ],
        },
        {
            "relevant": True,
            "event_type": "REG",
            "summary_zh": "歐盟以違反數位市場法為由，對蘋果開罰 5 億歐元",
            "entities": [
                {"entity_id": "AAPL", "role": "subject"},
                {"entity_id": "EU", "role": "related"},
            ],
            "themes": [],
            "factors": [],
            "surprise": -0.5,
            "surprise_basis": "罰款早有預期，金額相對蘋果規模不大",
            "is_rumor": False,
            "evidence": "EU fines Apple 500 million euros for breaching Digital Markets Act",
            "unknown_entities": [],
        },
    ),
    (
        {
            "source": "gdelt/taipeitimes.com",
            "title": "Magnitude 7.1 quake hits eastern Taiwan; TSMC evacuates some fabs, "
            "checks equipment",
            "candidates": [
                "TW｜台灣（Taiwan、Taiwanese、Taipei）｜國家",
                "TW2330｜台積電（TSMC、Taiwan Semiconductor Manufacturing、Taiwan "
                "Semiconductor）｜公司",
            ],
        },
        {
            "relevant": True,
            "event_type": "SUPPLY",
            "summary_zh": "台灣東部規模 7.1 地震，台積電部分廠區疏散並檢查設備",
            "entities": [
                {"entity_id": "TW2330", "role": "subject"},
                {"entity_id": "TW", "role": "related"},
            ],
            "themes": [],
            "factors": [],
            "surprise": -1,
            "surprise_basis": "突發地震造成廠區疏散，影響程度待確認",
            "is_rumor": False,
            "evidence": "TSMC evacuates some fabs, checks equipment",
            "unknown_entities": [],
        },
    ),
    (
        {
            "source": "gdelt/fool.com",
            "title": "Is Nvidia Stock a Buy Before Earnings? Here's What Wall Street Thinks",
            "candidates": ["NVDA｜NVIDIA（輝達）｜公司"],
        },
        {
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
        },
    ),
    (
        {
            "source": "gdelt/usmagazine.com",
            "title": "Taylor Swift's concert film breaks streaming record in the US",
            "candidates": ["US｜美國（United States、U.S.、US、America）｜國家"],
        },
        {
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
        },
    ),
]


def format_article(
    source: str, title: str, summary: str | None, candidates: list[str], published: str = ""
) -> str:
    """user 訊息：一則新聞與它的候選實體。"""
    lines = [f"來源：{source}"]
    if published:
        lines.append(f"時間：{published}")
    lines.append(f"標題：{title}")
    if summary:
        lines.append(f"摘要：{summary}")
    lines.append("候選實體：")
    if candidates:
        lines.extend(f"- {c}" for c in candidates)
    else:
        lines.append("（無）")
    return "\n".join(lines)


def build_system_prompt(themes: list[Theme]) -> str:
    theme_table = "\n".join(
        ["| theme_id | 主題 | direction = 1 代表 |", "| --- | --- | --- |"]
        + [f"| {t.id} | {t.name} | {t.positive_means} |" for t in themes]
    )
    parts = [
        RULES.format(event_types=EVENT_TYPE_GUIDE, themes=theme_table, factors=FACTOR_GUIDE),
        "## 範例",
    ]
    for i, (article, answer) in enumerate(EXAMPLES, start=1):
        text = format_article(
            article["source"], article["title"], article.get("summary"), article["candidates"]
        )
        parts.append(f"### 範例 {i}\n\n{text}\n\n輸出：\n{json.dumps(answer, ensure_ascii=False)}")
    return "\n\n".join(parts)


def output_schema(themes: list[Theme]) -> dict:
    """structured outputs 的 JSON schema。數值範圍、實體是否在候選名單等，由 extraction.py 檢查。"""
    direction = {"type": "integer", "enum": [-1, 1]}

    def item(key: str, values: list[str]) -> dict:
        return {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {key: {"type": "string", "enum": values}, "direction": direction},
                "required": [key, "direction"],
                "additionalProperties": False,
            },
        }

    return {
        "type": "object",
        "properties": {
            "relevant": {"type": "boolean"},
            "event_type": {
                "anyOf": [{"type": "string", "enum": list(EVENT_TYPES)}, {"type": "null"}]
            },
            "summary_zh": {"type": "string"},
            "entities": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "entity_id": {"type": "string"},
                        "role": {"type": "string", "enum": ["subject", "related"]},
                    },
                    "required": ["entity_id", "role"],
                    "additionalProperties": False,
                },
            },
            "themes": item("theme_id", [t.id for t in themes]),
            "factors": item("factor_id", list(FACTOR_CODES)),
            "surprise": {"type": "number"},
            "surprise_basis": {"type": "string"},
            "is_rumor": {"type": "boolean"},
            "evidence": {"type": "string"},
            "unknown_entities": {"type": "array", "items": {"type": "string"}},
        },
        "required": [
            "relevant",
            "event_type",
            "summary_zh",
            "entities",
            "themes",
            "factors",
            "surprise",
            "surprise_basis",
            "is_rumor",
            "evidence",
            "unknown_entities",
        ],
        "additionalProperties": False,
    }
