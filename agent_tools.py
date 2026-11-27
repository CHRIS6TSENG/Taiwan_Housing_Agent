"""把 weather / 591 / housing 三個工具集合成 agent 能直接呼叫的函式工具（不走 MCP stdio）。

放在專案根目錄（和 main.py 同層）。MCP/ 底下的資料夾名稱必須是：
    MCP/weather   MCP/mcp_591   MCP/housing
（591 的程式碼內部用 `from mcp_591.xxx import ...`，所以資料夾一定要叫 mcp_591，不能叫 591_agent。）

每個工具都包了兩層保護：
  1. 單次對話回合的呼叫次數上限（環境變數 MAX_TOOL_CALLS_PER_TURN，預設 40），避免無限迴圈狂打 591。
  2. 例外不往外丟，改回傳 {"error": ...}，讓 agent 能自己修正參數再試。
每次呼叫都會把工具名稱與參數寫進 log（stderr）。
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Annotated

# 讓 weather、mcp_591、housing 都能以頂層套件名稱 import（它們內部是這樣寫的）
sys.path.insert(0, str(Path(__file__).resolve().parent / "MCP"))

from agent_framework import tool  # noqa: E402

from housing import core as housing_core  # noqa: E402
try:  # 591 搜尋模組（改寫自開源專案、因 591 服務條款未納入公開版）；沒有就進入「受限模式」
    from mcp_591 import server as s591  # noqa: E402
except ImportError:
    s591 = None
HAS_591 = s591 is not None
from weather import core as weather_core  # noqa: E402

log = logging.getLogger("agent.tools")

MAX_CALLS = int(os.getenv("MAX_TOOL_CALLS_PER_TURN", "40"))
_lock = threading.Lock()
_calls = 0


# 記住每個 post_id 是從售屋還是租屋搜尋出來的（跨回合保留）。
# 模型常忘記替租屋物件帶 kind="rent"，結果 591 回「找不到物件」。
_KIND: dict[str, str] = {}
# 實價登錄資料庫不存在時，租屋的屋齡查詢每一筆都會失敗；知道之後就不要一筆筆重打。
_LVR_MISSING = False
# building_age（Postgres 版）回報「設定問題」的字串；出現就代表每一筆都會失敗。
# 「無法連線資料庫」是暫時性的，刻意不列入，避免一次斷線就讓整個程式停用屋齡查詢。
_LVR_SETUP_ERRORS = ("資料表不存在", "缺少環境變數 DATABASE_URL")
# 記住每組搜尋條件已經給過哪些 post_id，用來偵測翻頁時重複出現的物件。
_SEEN: dict[tuple, tuple[set, set]] = {}
# 「疑似相同」分組：每組搜尋條件下，關鍵欄位都相同的物件編號（跨翻頁累積）。
_SIMILAR: dict[tuple, dict[tuple, list[int]]] = {}


def _content_key(x: dict) -> tuple:
    """同一間房常被刊成兩則（例如廣告置頂加上原本的一則）：用內容判斷是不是同一間。"""
    return (
        str(x.get("title") or "").strip(),
        str(x.get("price") or ""),
        str(x.get("area_str") or x.get("area_name") or ""),
        str(x.get("layout_str") or x.get("layoutStr") or ""),
        str(x.get("address") or x.get("community_addr") or ""),
    )


def _remember(result, kind: str, sig: tuple) -> dict:
    if not isinstance(result, dict):
        return result
    seen_ids, seen_keys = _SEEN.setdefault(sig, (set(), set()))
    kept, dup_ids, dup_content = [], [], 0
    for x in result.get("listings", []):
        pid = str(x.get("post_id") or "")
        key = _content_key(x)
        if pid and pid in seen_ids:
            dup_ids.append(pid)          # 先前翻頁已給過同一個 post_id
            continue
        if key in seen_keys:
            dup_content += 1             # 內容完全相同的另一則刊登（常見：置頂廣告重複列）
            continue
        if pid:
            seen_ids.add(pid)
            _KIND[pid] = kind
        seen_keys.add(key)
        kept.append(x)
    result["listings"] = kept
    if dup_ids:
        result["already_shown"] = dup_ids
        result["paging_warning"] = (
            f"這一頁有 {len(dup_ids)} 筆物件在先前翻頁已出現過，已從結果移除。"
            "請告知使用者 591 的分頁有重疊，實際新增幾筆。"
        )
    if dup_content:
        result["duplicates_removed"] = dup_content
        result["duplicate_note"] = (
            f"有 {dup_content} 筆和其他物件的標題、價格、坪數、格局完全相同（同一間房被重複刊登或置頂），"
            "已移除。計算筆數時以移除後為準。"
        )
    return result


# ── 清單由程式直接顯示 ───────────────────────────────────────────────
# AI 重新打字抄表格時會改字（例如把「麟光站」抄成「麒光站」）。所以搜尋結果的表格改由程式
# 用原始資料直接印給使用者，AI 只用編號（no）與 post_id 引用，並補充說明。
_NUM: dict[tuple, int] = {}       # 每組搜尋條件下一個編號（翻頁時編號接續）
PRINT_LISTINGS = os.getenv("PRINT_LISTINGS", "1") != "0"


def _cell(v) -> str:
    return str(v if v not in (None, "") else "—").replace("|", "／").replace("\n", " ")


def _floor_features(floor_name, floor=None, all_floor=None) -> list[str]:
    """由程式依樓層欄位算出樓層特徵，不讓模型自己逐筆對應（曾對錯編號）。

    輸入：租屋 floor_name（例如「1F /4F」「頂層加蓋 /4F」「B1 /5F」）或售屋的 floor / all_floor。
    回傳：["頂層加蓋"|"地下室"|"1樓"|"頂樓"] 的子集；看不出來就是空 list。
    """
    feats: list[str] = []
    name = str(floor_name or "")
    if "加蓋" in name:
        feats.append("頂層加蓋")
    cur = total = None
    m = re.match(r"^\s*(B\d+|\d+)\s*F?\s*/\s*(\d+)\s*F?", name, re.I)
    if m:
        cur, total = m.group(1).upper(), int(m.group(2))
    elif floor not in (None, ""):
        cur = str(floor).upper()
        total = int(all_floor) if str(all_floor or "").isdigit() else None
    if cur is not None:
        if cur.startswith("B"):
            feats.append("地下室")
        elif cur.isdigit():
            n = int(cur)
            if n == 1:
                feats.append("1樓")
            if total and n == total and "加蓋" not in name:
                feats.append("頂樓")
    return feats


def _similar_key(x: dict, kind: str) -> tuple | None:
    """價格、坪數、樓層、位置、捷運距離（售屋為格局、社區）都相同 → 同一個 key。
    只用來提醒「請確認」：不同 post_id 只代表不同刊登，可能是重複刊登，也可能是同棟不同房間。
    缺少價格或樓層時不比對，避免亂配對。"""
    if kind == "rent":
        key = (x.get("price"), x.get("area_name"), x.get("floor_name"),
               x.get("address"), x.get("near_metro"))
        need = (key[0], key[2])
    else:
        key = (x.get("price"), x.get("area_str"), x.get("layout_str"), x.get("floor"),
               x.get("all_floor"), x.get("community_addr") or x.get("address"))
        need = (key[0], key[3])
    if any(v in (None, "") for v in need):
        return None
    return tuple(str(v or "") for v in key)


def _row_rent(x: dict) -> list[str]:
    return [_cell(x.get("title")), _cell(x.get("kind_name")), _cell(x.get("price")), _cell(x.get("area_name")),
            _cell(x.get("floor_name")), _cell(str(x.get("address", "")).split("-")[-1] or None),
            _cell(x.get("near_metro")), _cell(x.get("post_id"))]


def _row_sale(x: dict) -> list[str]:
    floor = f"{x.get('floor')}/{x.get('all_floor')}F" if x.get("floor") else None
    return [_cell(x.get("title")), _cell(x.get("price")), _cell(x.get("area_str")),
            _cell(x.get("layout_str")), _cell(floor),
            _cell(x.get("community_addr") or x.get("address")), _cell(x.get("post_id"))]


def _number_and_print(result, kind: str, sig: tuple) -> dict:
    if not isinstance(result, dict) or not result.get("listings"):
        return result
    n = _NUM.get(sig, 1)
    for x in result["listings"]:
        x["no"] = n
        n += 1
    _NUM[sig] = n
    # 樓層特徵由程式計算：每筆加 floor_features，另給「特徵 → 編號」總表
    by_feature: dict[str, list[int]] = {}
    for x in result["listings"]:
        if kind == "rent":
            feats = _floor_features(x.get("floor_name"))
        else:
            feats = _floor_features(None, x.get("floor"), x.get("all_floor"))
        x["floor_features"] = feats
        for f in feats:
            by_feature.setdefault(f, []).append(x["no"])
    groups = _SIMILAR.setdefault(sig, {})
    for x in result["listings"]:
        k = _similar_key(x, kind)
        if k is not None:
            groups.setdefault(k, []).append(x["no"])
    shown = {x["no"] for x in result["listings"]}
    similar = sorted(
        (g for g in groups.values() if len(g) >= 2 and shown & set(g)),
        key=lambda g: g[0],
    )
    for x in result["listings"]:
        for g in similar:
            if x["no"] in g:
                x["possibly_same_as"] = [n for n in g if n != x["no"]]
    result["possible_same_groups"] = similar
    result["floor_feature_index"] = by_feature
    result["floor_feature_note"] = (
        "floor_features 與 floor_feature_index 是程式依樓層欄位算出來的，分析樓層風險時直接引用，"
        "不要自己重新對應編號。「頂樓」＝所在樓層等於總樓層（不含頂層加蓋）。樓層欄位缺漏的物件不在此列。"
    )
    if PRINT_LISTINGS:
        if kind == "rent":
            head, row = ["#", "標題", "類型", "租金(元)", "坪數", "樓層", "位置", "捷運", "post_id"], _row_rent
        else:
            head, row = ["#", "標題", "總價", "坪數", "格局", "樓層", "社區/地址", "post_id"], _row_sale
        lines = ["", "", "【591 原始清單（程式直接顯示，標題未經改寫）】",
                 "| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
        lines += ["| " + " | ".join([str(x["no"])] + row(x)) + " |" for x in result["listings"]]
        lines.append("")
        if similar:
            lines.append("【疑似相同，請確認】價格、坪數、樓層、位置、捷運距離都相同："
                         + "；".join("、".join(map(str, g)) for g in similar)
                         + "。可能是重複刊登，也可能是同棟不同房間，程式無法判斷。")
            lines.append("")
        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()
        if similar:
            result["possible_same_note"] = (
                "possible_same_groups 是程式依價格、坪數、樓層、位置、捷運距離相同標出的「疑似相同」物件，"
                "已印在表格下方。post_id 不同只代表不同刊登，不能斷定是同一間或不同間：只說「疑似相同，請向房東確認」，"
                "不要自行合併或扣除筆數，也不要說它們一定是重複或一定不同。"
            )
        result["displayed_to_user"] = True
        result["display_note"] = (
            "這些物件的完整表格（含原始標題）已由程式直接顯示給使用者。回答時**不要重新列出表格或重打標題**，"
            "請用編號 no 與 post_id 引用物件，只補充說明（符合條件的筆數、提醒、風險、下一步）。"
            "使用者看不到你沒有轉述的欄位，但看得到上面的表格。"
        )
    return result


def _log_result(name: str, kwargs: dict, result) -> None:
    """把每次工具呼叫的『原始回傳』存成 JSON Lines，方便事後核對：
    AI 顯示的內容和工具實際回傳的是不是一樣（分辨是模型的問題還是程式／資料的問題）。
    路徑由環境變數 TOOL_LOG 指定，預設 /data/tool_log.jsonl（有掛 volume 才會保留）。"""
    try:
        path = Path(os.getenv("TOOL_LOG", "/data/tool_log.jsonl"))
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "tool": name,
               "args": {k: v for k, v in kwargs.items() if v is not None}, "result": result}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:  # noqa: BLE001  記錄失敗不能影響正常流程
        log.debug("tool log write failed", exc_info=True)


def reset_budget() -> None:
    """每次使用者送出新訊息前呼叫一次。"""
    global _calls
    with _lock:
        _calls = 0


def _guard(fn):
    @functools.wraps(fn)
    def inner(*args, **kwargs):
        global _calls
        with _lock:
            _calls += 1
            n = _calls
        if n > MAX_CALLS:
            log.warning("tool budget exceeded: %s", fn.__name__)
            return {"error": f"本回合工具呼叫已達上限（{MAX_CALLS} 次）。請用目前已取得的資料回答，"
                             "或告訴使用者要縮小範圍後再繼續。"}
        log.info("tool %s %s", fn.__name__, {k: v for k, v in kwargs.items() if v is not None})
        try:
            out = fn(*args, **kwargs)
        except Exception as e:  # noqa: BLE001  讓 agent 看到錯誤並自行修正
            log.exception("tool %s failed", fn.__name__)
            out = {"error": f"{type(e).__name__}: {e}"}
        _log_result(fn.__name__, kwargs, out)
        return out

    return inner


def _raw(t):
    """FastMCP 版本不同，@mcp.tool() 回傳的可能是 FunctionTool（函式在 .fn）或原函式本身。"""
    return getattr(t, "fn", t)


def _doc(t) -> str:
    return (_raw(t).__doc__ or "").strip()


_NEVER = {"approval_mode": "never_require"}  # 全部是唯讀查詢；之後若加入有副作用的工具請改 always_require


if s591 is not None:
    # ───────────── 591 ─────────────

    @tool(name="search_sale", description=_doc(s591.search_sale), **_NEVER)
    @_guard
    def search_sale(
        region: Annotated[str, "縣市，例如：台北市"],
        section: Annotated[str | None, "行政區，例如：信義區；不填搜整個縣市"] = None,
        kind: Annotated[str, "物件類型，預設 住宅"] = "住宅",
        shape: Annotated[str | None, "建物型態：公寓/電梯大樓/透天厝/別墅"] = None,
        pattern: Annotated[str | None, "房數：1房/2房/3房/4房/5房以上"] = None,
        toilet: Annotated[str | None, "衛浴數：1衛/2衛/3衛/4衛/5衛以上"] = None,
        area: Annotated[str | None, "坪數區間，例如 30_40"] = None,
        age: Annotated[str | None, "屋齡區間：_5/5_10/10_20/20_30/30_40/40_"] = None,
        price_str: Annotated[str | None, "總價區間（萬），例如 1000_1500"] = None,
        keywords: Annotated[str | None, "關鍵字，例如 捷運、學區"] = None,
        page_size: Annotated[int, "回傳筆數，預設 10，最大 30"] = 10,
        first_row: Annotated[int, "分頁 offset；下一批用上次回傳的 next_first_row"] = 0,
        halls: Annotated[int | None, "廳數（程式端篩選），例如 2 = 兩廳"] = None,
    ) -> dict:
        res = _raw(s591.search_sale)(
            region=region, section=section, kind=kind, shape=shape, pattern=pattern, toilet=toilet,
            area=area, age=age, price_str=price_str, keywords=keywords, page_size=page_size,
            first_row=first_row, halls=halls,
        )
        sig = ("sale", region, section, kind, shape, pattern, toilet, area, age, price_str, keywords, halls)
        return _number_and_print(_remember(res, "sale", sig), "sale", sig)


    @tool(name="get_sale_detail", description=_doc(s591.get_sale_detail), **_NEVER)
    @_guard
    def get_sale_detail(post_id: Annotated[str, "search_sale 結果裡的 post_id"]) -> dict:
        if _KIND.get(str(post_id)) == "rent":  # 租屋物件被當成售屋查：自動改用租屋詳情
            return _raw(s591.get_rent_detail)(post_id)
        return _raw(s591.get_sale_detail)(post_id)


    @tool(name="search_rent", description=_doc(s591.search_rent), **_NEVER)
    @_guard
    def search_rent(
        region: Annotated[str, "縣市，例如：台北市"],
        section: Annotated[str | None, "行政區，例如：信義區"] = None,
        kind: Annotated[str | None, "整層住家/獨立套房/分租套房/雅房/車位"] = None,
        shape: Annotated[str | None, "建物型態：公寓/電梯大樓/透天厝/別墅"] = None,
        pattern: Annotated[str | None, "房數：1房/2房/3房/4房/5房以上"] = None,
        price_str: Annotated[str | None, "月租金區間（元），例如 10000_20000"] = None,
        keywords: Annotated[str | None, "關鍵字，例如 捷運、學區"] = None,
        first_row: Annotated[int, "分頁 offset；下一批請直接用上次回傳的 next_first_row，不要自己算"] = 0,
        min_area: Annotated[float | None, "坪數下限（含），由程式逐筆篩選"] = None,
        max_area: Annotated[float | None, "坪數上限（含），由程式逐筆篩選"] = None,
        subsidy: Annotated[bool | None, "True = 只要標示可租補的物件，由程式逐筆篩選"] = None,
    ) -> dict:
        res = _raw(s591.search_rent)(
            region=region, section=section, kind=kind, shape=shape, pattern=pattern,
            price_str=price_str, keywords=keywords, first_row=first_row,
            min_area=min_area, max_area=max_area, subsidy=subsidy,
        )
        sig = ("rent", region, section, kind, shape, pattern, price_str, keywords, min_area, max_area, subsidy)
        return _number_and_print(_remember(res, "rent", sig), "rent", sig)


    @tool(name="get_rent_detail", description=_doc(s591.get_rent_detail), **_NEVER)
    @_guard
    def get_rent_detail(post_id: Annotated[str, "search_rent 結果裡的 post_id"]) -> dict:
        if _KIND.get(str(post_id)) == "sale":
            return _raw(s591.get_sale_detail)(post_id)
        return _raw(s591.get_rent_detail)(post_id)


    @tool(name="get_building_age", description=_doc(s591.get_building_age), **_NEVER)
    @_guard
    def get_building_age(
        post_id: Annotated[str | None, "591 物件 ID；填了會自動帶入地址、座標與 591 屋齡"] = None,
        kind: Annotated[str, "post_id 的類型：sale（預設）或 rent"] = "sale",
        address: Annotated[str | None, "完整地址（可覆寫 591 的地址）"] = None,
        region: Annotated[str | None, "縣市"] = None,
        section: Annotated[str | None, "行政區"] = None,
        lat: Annotated[float | None, "緯度"] = None,
        lng: Annotated[float | None, "經度"] = None,
    ) -> dict:
        if post_id and str(post_id) in _KIND and _KIND[str(post_id)] != kind:
            log.info("get_building_age: %s 是 %s 物件，kind 由 %s 自動改正", post_id, _KIND[str(post_id)], kind)
            kind = _KIND[str(post_id)]
        global _LVR_MISSING
        if kind == "rent" and _LVR_MISSING:
            return {"age_years": None, "is_estimate": False, "skipped": True,
                    "reason": "租屋沒有屋齡，且實價登錄資料表尚未建立或缺少 DATABASE_URL，無法推估（已確認，不再逐筆查詢；修好後需重新啟動程式）。"}
        res = _raw(s591.get_building_age)(
            post_id=post_id, kind=kind, address=address, region=region, section=section, lat=lat, lng=lng,
        )
        if kind == "rent" and isinstance(res, dict) and res.get("age_years") is None \
                and any(k in str(res) for k in _LVR_SETUP_ERRORS):
            _LVR_MISSING = True
        return res


else:
    # 受限模式：沒有 591 搜尋，使用者直接提供地址，只用實價登錄推估屋齡。
    from mcp_591 import building_age as _ba  # noqa: E402

    @tool(name="get_building_age", description=(
        "用實價登錄推估建物屋齡。需要使用者提供地址（含路名與門牌）；總樓層數可選，用來縮小同路段樣本。"
        "回傳的屋齡都是推估值，請標示信心程度與資料來源。"), **_NEVER)
    @_guard
    def get_building_age(
        address: Annotated[str, "完整地址，例如：台北市信義區中坡南路10號"],
        region: Annotated[str | None, "縣市"] = None,
        section: Annotated[str | None, "行政區"] = None,
        floors: Annotated[int | None, "總樓層數"] = None,
    ) -> dict:
        return _ba.resolve_age(address=address, city=region, district=section, total_floors=floors)


# ───────────── weather ─────────────

@tool(name="get_coordinates", description=weather_core.GET_COORDINATES_DESC, **_NEVER)
@_guard
def get_coordinates(address: Annotated[str, "地址或地名，例如：台中市西屯區"]) -> dict:
    return weather_core.get_coordinates(address)


@tool(name="get_weather", description=weather_core.GET_WEATHER_DESC, **_NEVER)
@_guard
def get_weather(
    start_date: Annotated[str, "開始日期 YYYY-MM-DD"],
    end_date: Annotated[str, "結束日期 YYYY-MM-DD"],
    latitude: Annotated[float, "緯度"],
    longitude: Annotated[float, "經度"],
    timezone: Annotated[str, "IANA 時區"] = "Asia/Taipei",
) -> dict:
    return weather_core.get_weather(start_date, end_date, latitude, longitude, timezone)


# ───────────── housing 知識庫 ─────────────

@tool(name="search_housing_kb", description=housing_core.SEARCH_HOUSING_KB_DESC, **_NEVER)
@_guard
def search_housing_kb(
    query: Annotated[str, "完整的口語問句，含具體條件，例如：民國70年完工的公寓，耐震設計適用哪個規範？"],
    topic: Annotated[housing_core.TopicName | None, "主題過濾；不帶則搜尋全部主題"] = None,
    audience: Annotated[housing_core.AudienceName | None, "對象過濾：買方/承租人/出租人/屋主；不帶則不過濾"] = None,
    k: Annotated[int, "回傳筆數，1~10"] = 5,
) -> dict:
    return housing_core.search_housing_kb(query, topic, audience, k)


_COMMON = [get_building_age, get_coordinates, get_weather, search_housing_kb]
ALL_TOOLS = ([search_sale, get_sale_detail, search_rent, get_rent_detail] + _COMMON) if HAS_591 else _COMMON


def preload_models() -> None:
    """背景載入 embedding 模型，避免第一次查知識庫等很久。"""
    threading.Thread(target=housing_core.preload, daemon=True).start()
