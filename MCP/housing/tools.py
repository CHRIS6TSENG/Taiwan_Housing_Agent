"""把 core.py 包成 agent_framework 的函式工具(不走 MCP、直接給 agent 使用時才需要)。

邏輯全在 core.py;若 agent 改走 MCP,可以不再用這個檔案。
"""

from typing import Annotated

from agent_framework import tool

from . import core


@tool(name="search_housing_kb", description=core.SEARCH_HOUSING_KB_DESC)
def search_housing_kb(
    query: Annotated[str, "完整的口語問句,含具體條件,例如:民國85年完工的集合住宅,耐震設計適用哪個規範?"],
    topic: Annotated[core.TopicName | None, "主題過濾;不帶則搜尋全部主題"] = None,
    audience: Annotated[core.AudienceName | None, "對象過濾:買方/承租人/出租人/屋主;不帶則不過濾"] = None,
    k: Annotated[int, "回傳筆數,1~10"] = 5,
) -> dict:
    return core.search_housing_kb(query, topic, audience, k)
