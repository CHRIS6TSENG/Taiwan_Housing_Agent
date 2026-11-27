"""把 core.py 包成 agent_framework 的函式工具(給 weather/agent.py 單獨使用)。

邏輯全在 core.py;若 agent 改走 MCP,可以不再用這個檔案。
"""

from typing import Annotated

from agent_framework import tool

from . import core


@tool(name="get_coordinates", description=core.GET_COORDINATES_DESC)
def get_coordinates(
    address: Annotated[str, "地址或地名,例如:台中市西屯區"],
) -> dict:
    return core.get_coordinates(address)


@tool(name="get_weather", description=core.GET_WEATHER_DESC)
def get_weather(
    start_date: Annotated[str, "開始日期,格式為 YYYY-MM-DD"],
    end_date: Annotated[str, "結束日期,格式為 YYYY-MM-DD"],
    latitude: Annotated[float, "該地點的緯度"],
    longitude: Annotated[float, "該地點的經度"],
    timezone: Annotated[str, "IANA 時區,例如 Asia/Taipei"] = "Asia/Taipei",
) -> dict:
    return core.get_weather(start_date, end_date, latitude, longitude, timezone)
