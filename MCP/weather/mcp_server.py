"""天氣 MCP server:提供 get_coordinates、get_weather 兩個工具。

啟動:python -m weather.mcp_server
注意:stdio 模式下 stdout 是 MCP 的通訊管道,這個檔案和 core.py 都不可以 print()。
"""

from typing import Annotated

from dotenv import load_dotenv
from fastmcp import FastMCP
from pydantic import Field

from . import core

load_dotenv()  # 讀 .env 的 project_name(Nominatim 的 user_agent)

mcp = FastMCP("weather")


@mcp.tool(name="get_coordinates", description=core.GET_COORDINATES_DESC)
def get_coordinates(
    address: Annotated[str, Field(description="地址或地名,例如:台中市西屯區")],
) -> dict:
    return core.get_coordinates(address)


@mcp.tool(name="get_weather", description=core.GET_WEATHER_DESC)
def get_weather(
    start_date: Annotated[str, Field(description="開始日期,格式為 YYYY-MM-DD")],
    end_date: Annotated[str, Field(description="結束日期,格式為 YYYY-MM-DD")],
    latitude: Annotated[float, Field(description="該地點的緯度")],
    longitude: Annotated[float, Field(description="該地點的經度")],
    timezone: Annotated[str, Field(description="IANA 時區,例如 Asia/Taipei")] = "Asia/Taipei",
) -> dict:
    return core.get_weather(start_date, end_date, latitude, longitude, timezone)


def main() -> None:
    mcp.run()  # 預設 stdio


if __name__ == "__main__":
    main()
